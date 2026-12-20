"""Task-specific skill tools. Their results never contain instructions."""

import json
import logging
import re
from collections.abc import Sequence
from typing import TYPE_CHECKING

from .base import Permission, Tool, ToolDeclined, ToolDefinition, ToolResult
from .permissions import ToolPolicy

if TYPE_CHECKING:
    from lepus_agent.core.context import TurnContext
    from lepus_agent.provider.base import Message
    from lepus_agent.skills.engine import SkillChoices
    from lepus_agent.skills.store import SkillRegistry

logger = logging.getLogger(__name__)


def requests_install(prompt: str) -> bool:
    """Expose the installer only on a matching user turn. Approval is separate."""
    text = prompt.casefold()
    return bool(
        re.search(r"安装|导入|下载|\b(?:install|import|download)\b", text)
        and re.search(r"技能|(?<![a-z])skills?(?![a-z])", text)
        and not re.search(r"不要|不用|如何|怎么|\b(?:don't|do not|how|explain)\b", text)
    )


def skill_install_tool(
    registry: SkillRegistry, policy: ToolPolicy, turn_id: str
) -> Tool:
    from lepus_agent.skills import InstallDeclined, InstallRequest, install_skill

    async def install(**arguments) -> str:
        if policy.review_install is None:
            raise ValueError("缺少技能预览确认入口，未安装")
        request = InstallRequest(**arguments)
        if (
            request.kind != "github"
            and policy.overrides.get("read_file") == Permission.DENY
        ):
            raise ValueError("当前权限禁止读取本地文件")
        try:
            result = await install_skill(
                registry, request, turn_id=turn_id, review=policy.review_install
            )
        except InstallDeclined:
            raise ToolDeclined from None
        except ValueError, OSError:
            # Do not replay diagnostics derived from untrusted package contents.
            raise ValueError(
                "技能检查或安装失败，请在本地用 /skills preview 核对来源和内容"
            ) from None
        if result.created:
            return "已导入文本技能，未启用。未安装或执行随附文件。"
        return "内容相同，保留原版本和启用状态。"

    return Tool(
        ToolDefinition(
            "skill_install",
            "仅按用户明确指定的来源单独调用。用户允许读取并确认本地预览后导入单份 SKILL.md，默认项目范围。"
            "新技能未启用，不执行脚本。仅用户明确要求时使用 global。缺少来源时先询问。",
            {
                "type": "object",
                "properties": {
                    "source": {
                        "type": "string",
                        "description": "工作区内目录、SKILL.md、ZIP 的相对路径或 https://github.com/所有者/仓库",
                    },
                    "scope": {"type": "string", "enum": ["project", "global"]},
                    "ref": {
                        "type": "string",
                        "description": "GitHub 分支、标签或完整提交 SHA",
                    },
                    "subdir": {
                        "type": "string",
                        "description": "包含 SKILL.md 的包内目录",
                    },
                },
                "required": ["source"],
                "additionalProperties": False,
            },
        ),
        install,
        Permission.ASK,
        standalone=True,
        effect="write",
    )


def skill_view_tool(
    choices: SkillChoices, context: TurnContext, messages: Sequence[Message]
) -> Tool | None:
    # The base context excludes this one-shot schema. At dispatch messages also
    # includes the assistant's actual call, including any provider reasoning.
    offered = {}

    def select(*, ref: str, call_id: str) -> str:
        if not isinstance(ref, str) or ref not in offered or choices.selected:
            raise ValueError("只能选择本轮展示的一项技能")
        skill = offered[ref]
        choices.attempted = skill
        choices.skip_reason = "candidate_changed"
        skill.check_active()
        snapshot = skill.registry.resolve(skill.snapshot.skill_id)
        if (
            snapshot.version != skill.snapshot.version
            or snapshot.document.content_hash != skill.snapshot.document.content_hash
        ):
            raise ValueError("候选技能已变化，请下一轮重新选择")
        receipt = f"已选择 {ref} v{snapshot.version}"
        if not context.fits_skill(
            skill, [*messages, ToolResult(call_id, receipt)], reserve=0
        ):
            logger.info("选择工具占用超出剩余预算，跳过技能")
            choices.skip_reason = "budget"
            raise ValueError("剩余上下文预算不足，已跳过技能")
        choices.selected = skill
        return receipt

    definition = None
    summaries = {}
    for skill in choices.candidates:
        if not context.fits_skill(skill, messages):
            continue
        text = " ".join(skill.snapshot.document.description.split())
        summaries[skill.ref] = text if len(text) <= 120 else text[:119] + "…"
        candidate = ToolDefinition(
            "skill_view",
            "仅当任务明确适用时，单独调用一次选择本轮技能。可跳过。以下简介仅供匹配。\n"
            + json.dumps(summaries, ensure_ascii=False),
            {
                "type": "object",
                "properties": {"ref": {"type": "string", "enum": list(summaries)}},
                "required": ["ref"],
                "additionalProperties": False,
            },
        )
        if not context.fits_selector(candidate, messages):
            del summaries[skill.ref]
            continue
        definition = candidate
        offered[skill.ref] = skill
    if definition is None:
        logger.info("上下文预算不足，跳过技能候选")
        return None
    return Tool(
        definition,
        select,
        Permission.ALLOW,
        include_call_id=True,
        standalone=True,
        effect="read",
    )
