"""Conversation state shared by the line-oriented and full-screen terminals."""

import argparse
import asyncio
import json
import sqlite3
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from time import time
from uuid import uuid4

from lepus_agent.application.migrations import open_state
from lepus_agent.application.runtime import open_local_memory, open_registry
from lepus_agent.application.schedule_history import (
    ScheduleNotice,
    has_work,
    list_schedule_notices,
)
from lepus_agent.cli import (
    ask,
    assess_from_model,
    draft_from_model,
    edit_from_model,
    scheduled_turns,
)
from lepus_agent.commands.links import Answer
from lepus_agent.commands.maintenance import MemoryMaintenance
from lepus_agent.commands.receipts import Receipt, receipt
from lepus_agent.config import Settings, environment, profile_home, skill_policy
from lepus_agent.core.loop import StepLimitExceeded
from lepus_agent.events import RunEvent
from lepus_agent.learning.inbox import describe_inbox
from lepus_agent.memory.candidates import Candidate, pending
from lepus_agent.memory.display import describe_due
from lepus_agent.memory.engine import MemoryEngine
from lepus_agent.memory.notes import MemoryStore
from lepus_agent.memory.policy import MemoryPolicy
from lepus_agent.memory.profiles import Profile, declare, profiles, review_profile
from lepus_agent.memory.reviews import review as review_memory
from lepus_agent.memory.store import AtomicStore
from lepus_agent.provider.base import AssistantMessage, ProviderError, TextMessage
from lepus_agent.provider.streaming import StreamSink
from lepus_agent.schedules.commands import manage, run_summary
from lepus_agent.sessions.history import (
    SessionSummary,
    list_sessions,
    read_history,
    read_turn,
    select_session,
    selected_session,
)
from lepus_agent.sessions.summary import read_digest
from lepus_agent.skills import (
    ReviewInstall,
    SkillInfo,
    learn_commands,
    learning,
)
from lepus_agent.skills.assessments import Configuration
from lepus_agent.skills.engine import activate
from lepus_agent.skills.idle import IdleMaintenance
from lepus_agent.skills.judgment import ReleasePolicy
from lepus_agent.skills.management import label
from lepus_agent.skills.policy import SkillPolicy
from lepus_agent.skills.releases import ReviewRelease
from lepus_agent.storage.database import read_timeout
from lepus_agent.tools import Permission, ToolCall, ToolPolicy, ToolResult, build_tools
from lepus_agent.tools.base import ApprovalCall, ToolResultSink
from lepus_agent.tools.permissions import tool_grants
from lepus_agent.tools.plugins.commands import plugin_command
from lepus_agent.tools.sandbox.backend import sandbox_status
from lepus_agent.tools.sandbox.review import review_sandbox
from lepus_agent.tools.search import terminal_search_url
from lepus_agent.tools.workflows.commands import workflow_command, workflow_preview

TURN_ERRORS = (ValueError, OSError, sqlite3.Error, ProviderError, StepLimitExceeded)


def _permission(value: str) -> tuple[str, Permission]:
    name, _, mode = value.partition("=")
    if not name or mode not in Permission:
        raise argparse.ArgumentTypeError("格式为 工具名=allow|ask|deny")
    return name, Permission(mode)


def tool_overrides(args: argparse.Namespace | None = None) -> dict[str, Permission]:
    values = environment()
    groups = values.get("LEPUS_TOOLS")
    if args is not None and args.tools is not None:
        groups = args.tools
    return tool_grants(
        groups,
        dict(args.tool_permission) if args is not None else None,
        search_url=terminal_search_url(values),
        workspace=Path.cwd(),
    )


def terminal_parser(prog: str, description: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=prog, description=description)
    sessions = parser.add_mutually_exclusive_group()
    sessions.add_argument(
        "--session", help="指定会话名称或 ID，默认续接当前工作区的上次会话"
    )
    sessions.add_argument(
        "--new",
        action="store_const",
        const=uuid4().hex,
        dest="session",
        help="新建空白会话",
    )
    parser.add_argument(
        "--no-loop-detection",
        dest="detect_loops",
        action="store_false",
        help="允许重复轮询，仍受工具审批、步数和 Token 上限约束",
    )
    parser.add_argument(
        "--tools",
        help="默认 auto 自动选择工具，联网、桌面操作、沙箱、委派、工作流和定时跟进逐次询问。可指定 workspace、git、web、desktop、browser、sandbox、plugins、agents、workflows、schedule，以逗号分隔。none 关闭附加组，覆盖 LEPUS_TOOLS",
    )
    parser.add_argument(
        "--skills",
        choices=("off", "explicit", "auto"),
        help="本次启动的技能模式，覆盖 LEPUS_SKILL_ACTIVATION",
    )
    parser.add_argument(
        "--memory-read", choices=("auto", "manual", "off"), help="长期记忆读取模式"
    )
    parser.add_argument(
        "--memory-write",
        choices=("auto", "explicit", "review", "off"),
        help="会话记忆默认 auto 自动保存，review 逐条审核，explicit 只按指令写入，off 关闭",
    )
    graph = parser.add_mutually_exclusive_group()
    graph.add_argument(
        "--memory-graph",
        action=argparse.BooleanOptionalAction,
        help="启用或关闭图检索",
    )
    graph.add_argument(
        "--memory-graph-mode",
        choices=("off", "on", "auto"),
        help="关闭、固定扩散或按问题选择关系和深度",
    )
    parser.add_argument(
        "--memory-lifecycle",
        action=argparse.BooleanOptionalAction,
        help="启用或关闭当前记忆的时效、重要性与可信度重排",
    )
    parser.add_argument(
        "--tool-permission",
        metavar="TOOL=MODE",
        action="append",
        type=_permission,
        default=[],
        help="工具权限 allow、ask 或 deny，可重复指定",
    )
    return parser


def memory_options(args: argparse.Namespace) -> dict[str, str]:
    options = {
        f"LEPUS_MEMORY_{name.upper()}": str(value).lower()
        for name in ("read", "write", "graph_mode", "lifecycle")
        if (value := getattr(args, "memory_" + name)) is not None
    }
    if args.memory_graph is not None:
        options["LEPUS_MEMORY_GRAPH_MODE"] = "on" if args.memory_graph else "off"
    return options


async def sandbox_command(
    home: Path, line: str, confirm: Callable[[str, str], Awaitable[bool]]
) -> str:
    parts = line.split(maxsplit=1)
    action = parts[1].strip() if len(parts) == 2 else "status"
    if action == "status":
        status = await sandbox_status()
        return (
            f"{status.detail}\n"
            "/sandbox diff  预览待审变更\n/sandbox apply  确认写回\n"
            "/sandbox discard  放弃待审变更\n/sandbox undo  撤回最近一次写回\n"
            "/sandbox check  检查中断的写入\n/sandbox reconcile  核对并补记结果"
        )

    async def review(preview: str) -> bool:
        question = {
            "apply": "确认写回以下变更？将替换上次的撤回记录。",
            "undo": "确认撤回最近一次写回？",
            "discard": "确认放弃这些待审变更？",
            "reconcile": "确认按当前文件状态更新记录？不会写入文件。",
        }[action]
        return await confirm(question, preview)

    return await review_sandbox(action, workspace=Path.cwd(), home=home, confirm=review)


def approval_question(call: ToolCall) -> str:
    if call.name == "web_search":
        service = call.target if isinstance(call, ApprovalCall) else "搜索服务"
        return f"允许用 {service} 搜索以下公开关键词？"
    if call.name == "sandbox_run":
        files = json.loads(call.arguments).get("files")
        scope = (
            "复制可见文本" if files is None else "只复制指定文件" if files else "空目录"
        )
        return f"允许在断网沙箱执行？{scope}，输出返回模型，不自动写回。"
    return {
        "open_app": "允许在 Windows 桌面启动这个应用？",
        "open_url": "允许使用 Windows 默认浏览器打开以下地址？将使用你的浏览器资料和登录状态。",
        "skill_install": "允许读取或下载技能以供预览？",
        "web_fetch": "允许联网读取以下网页？",
        "browser_open": "允许隔离浏览器联网读取这个地址？不使用已有浏览器资料。",
        "plugin_call": "允许在断网沙箱中把这些参数交给本地插件？",
        "workflow_run": "允许执行下列只读工作流？结果将返回模型。",
        "workflow_propose": "允许使用这些任务和固定参数创建待审工作流候选？不会执行或发布。",
        "schedule_followup": "允许安排这一次只读跟进？",
        "delegate_task": "允许子代理只读核查？最多额外请求模型 3 次，共用本轮额度。",
    }.get(call.name, f"允许执行 {call.name}？")


def tool_arguments(call: ToolCall, *, approval_home: Path | None = None) -> str:
    if call.name in {
        "workflow_propose",
        "workflow_run",
        "schedule_followup",
    } and isinstance(call, ApprovalCall):
        return call.target
    try:
        arguments = json.loads(call.arguments)
    except ValueError:
        # The history may include a failed call with malformed arguments.
        return call.arguments
    if approval_home is not None and isinstance(arguments, dict):
        key = {
            "web_search": "query",
            "web_fetch": "url",
            "open_url": "url",
            "browser_open": "url",
        }.get(call.name)
        if key and set(arguments) == {key}:
            value = arguments[key]
            if (
                isinstance(value, str)
                and value.isprintable()
                and value.strip() == value
            ):
                return value
    if (
        call.name == "open_app"
        and isinstance(arguments, dict)
        and set(arguments) == {"app"}
    ):
        from lepus_agent.tools.desktop import APPS, START_PAGE

        app = arguments["app"]
        if isinstance(app, str) and app in APPS:
            return APPS[app] + (f" · {START_PAGE}" if app == "browser" else "")
    if approval_home and call.name == "workflow_run" and isinstance(arguments, dict):
        return workflow_preview(approval_home, arguments.get("release"))
    text = json.dumps(arguments, ensure_ascii=False, indent=2)
    if not text.replace("\n", "").isprintable():
        return json.dumps(arguments, ensure_ascii=True, indent=2)
    return text


def render_answer(text: str, *, tui: bool = False) -> Answer:
    return Answer(text, tui=tui)


def describe_event(event: RunEvent) -> str:
    if event.kind == "skill.paused":
        return (
            f"两项任务收到负面反馈，已停用代批版本 · /learn rollout-info {event.detail}"
        )
    if event.kind == "skill.observing":
        return "回答已保存，正在核对纠正片段…"
    if event.kind == "skill.observation_failed":
        return "未能核对纠正片段，本轮回答已保存"
    if event.kind == "memory.extracting":
        return "回答已保存，正在提取待审记忆…"
    if event.kind == "memory.proposed":
        return f"新增 {event.detail} 条待审记忆"
    if event.kind == "memory.extraction_failed":
        return "未能提取候选，本轮回答已保存"
    if event.kind == "model.started":
        return f"正在请求模型 · 第 {event.step} 步"
    label = {
        "tool.approval_requested": "等待确认",
        "tool.started": "正在执行",
        "tool.succeeded": "已完成",
        "tool.failed": "执行失败",
        "tool.denied": "已拒绝",
        "tool.cancelled": "已取消",
    }.get(event.kind)
    return f"{event.tool_name} · {label}" if label else ""


@dataclass(frozen=True)
class SkillEntry:
    item: SkillInfo
    problem: str = ""

    @property
    def label(self) -> str:
        return label(self.item, self.problem)


class Conversation:
    """Keep UI state per session. The agent owns persistence and context replay."""

    def __init__(
        self,
        session_id: str | None,
        overrides: dict[str, Permission]
        | Callable[[], dict[str, Permission]]
        | None = None,
        memory_options: dict[str, str] | None = None,
        skill_activation: str | None = None,
        *,
        detect_loops: bool = True,
    ):
        self.home = profile_home()
        self.memory_options = memory_options
        self.skill_activation = skill_activation
        self.detect_loops = detect_loops
        if overrides is None:
            overrides = tool_overrides
        if callable(overrides):
            self._scheduled_grants = overrides
            self.overrides = overrides()
        else:
            self.overrides = overrides
            self._scheduled_grants = lambda: self.overrides
        self.events: list[RunEvent] = []
        self.settings: Settings | None = None
        self.configuration_error = ""
        self.reload_settings()
        self.memory_jobs = MemoryMaintenance(
            self.home, memory_options, self._scheduled_grants
        )
        self.maintenance = IdleMaintenance(
            self.home, self.overrides, memory_options, skill_activation
        )
        self.select(
            selected_session(self.home, Path.cwd())
            if session_id is None
            else session_id,
            persist=False,
        )

    def reload_settings(self) -> None:
        try:
            settings = Settings.load(
                terminal=True,
                memory_options=self.memory_options,
                skill_activation=self.skill_activation,
            )
            if settings.home != self.home:
                raise ValueError("资料目录已变更，请重新打开终端")
        except (ValueError, OSError) as exc:
            self.settings = None
            self.configuration_error = str(exc)
        else:
            self.settings = settings
            self.configuration_error = ""

    def _configured(self) -> Settings:
        """Freeze a fresh configuration for one model operation, keeping the profile fixed."""
        self.reload_settings()
        if self.settings is None:
            raise ValueError(self.configuration_error)
        return self.settings

    async def workflow_command(self, line: str) -> str:
        return await workflow_command(self.home, line, ToolPolicy(self.overrides))

    async def plugin_command(self, line: str) -> str:
        return await plugin_command(
            self.home,
            line,
            can_read=self.overrides.get("read_file", Permission.ALLOW)
            == Permission.ALLOW,
        )

    def unread_notices(self) -> list[ScheduleNotice]:
        """A busy writer may delay a badge, never a keystroke."""
        try:
            with read_timeout.set(0.0):
                return list_schedule_notices(
                    home=self.home, workspace=Path.cwd(), limit=21
                )
        except TURN_ERRORS:
            return []

    async def schedule_command(self, line: str, progress: Callable[[str], None]) -> str:
        watch = line.split() == ["/schedule", "watch"]
        if not watch and line.split() != ["/schedule", "run"]:
            return manage(self.home, line)
        if watch:
            if self._configured().for_background() is None:
                raise ValueError("请通过 /model background 启用后台模型后再启动调度")
            progress("前台调度已启动 · 每 5 秒检查一次")
        project = Path.cwd()
        while True:
            runs = []
            if Path.cwd() != project:
                raise ValueError("工作目录已变更，请在目标项目重新启动调度")
            if has_work(self.home, project, time()):
                runs = await scheduled_turns(
                    self._configured(),
                    policy=ToolPolicy(self._scheduled_grants()),
                    detect_loops=self.detect_loops,
                )
            if not watch:
                return "\n".join(map(run_summary, runs)) or "暂无可领取的到期计划"
            for run in runs:
                progress(run_summary(run))
            await asyncio.sleep(5)

    @property
    def model(self) -> str:
        return self.settings.model if self.settings else "尚未配置模型"

    @property
    def memory_status(self) -> str:
        if self.settings is None:
            return ""
        mode = self.settings.memory
        graph = ""
        if mode.read != "off" and mode.summaries:
            graph = " + 会话摘要"
        elif mode.read != "off" and mode.graph_mode != "off":
            graph = " + 跨会话线索"
        return f"记忆 {mode.read}/{mode.write}{graph} · 会话仍保存"

    def sessions(self) -> list[SessionSummary]:
        return list_sessions(self.home, Path.cwd())

    def memory_policy(self) -> MemoryPolicy:
        return MemoryPolicy.from_values(
            environment(expected_home=self.home) | (self.memory_options or {}),
            terminal=True,
        )

    @property
    def skill_mode(self) -> str:
        return self.learning_policy().activation

    def learning_policy(self) -> SkillPolicy:
        return skill_policy(environment(expected_home=self.home), self.skill_activation)

    def release_policy(self) -> ReleasePolicy:
        # A long-lived terminal may have started before the user changed .env.
        try:
            settings = Settings.load(
                terminal=True,
                memory_options=self.memory_options,
                skill_activation=self.skill_activation,
            )
        except ValueError:
            skills, model = self.learning_policy(), None
        else:
            if settings.home != self.home:
                raise ValueError("资料目录已变更，请重新打开终端")
            skills, model = settings.skills, Configuration.freeze(settings)
        return ReleasePolicy(
            skills,
            model,
            self.overrides.get("read_file", Permission.ALLOW),
            self.overrides.get("skill_view", Permission.ALLOW),
        )

    async def learn(
        self,
        args: argparse.Namespace,
        *,
        review: ReviewRelease | None = None,
        progress: Callable[[str], None] | None = None,
        show_ids: bool = True,
    ) -> str:
        if args.operation == "help":
            return learn_commands.HELP
        if args.operation == "inbox":
            with open_registry(self.home) as registry:
                return describe_inbox(
                    registry,
                    self.memory_policy(),
                    self.learning_policy(),
                    tools=ToolPolicy(self.overrides),
                    show_ids=show_ids,
                )

        async def generate(material: learning.Material, name: str | None):
            return await draft_from_model(material, name, self._configured())

        async def rewrite(material: learning.Material):
            return await edit_from_model(material, self._configured())

        async def assess(number: int, path: str):
            return await assess_from_model(
                number, path, self._configured(), self.learning_policy, progress
            )

        return await learn_commands.execute(
            self.home,
            self.session_id,
            args,
            load_policy=self.learning_policy,
            load_release_policy=self.release_policy,
            allow_file=self.overrides.get("read_file") != Permission.DENY,
            draft=generate,
            rewrite=rewrite,
            model_assessment=assess,
            review=review,
            show_ids=show_ids,
        )

    def skill_entries(
        self,
        confirm: Callable[[ToolCall], Awaitable[bool]],
        *,
        include_disabled: bool = False,
    ) -> list[SkillEntry]:
        """Check enabled skills, using the same grants as an explicit turn."""
        workspace = Path.cwd()
        values = environment(expected_home=self.home)
        with open_registry(self.home) as registry:
            memory = MemoryEngine(
                registry.db,
                self.home,
                workspace,
                uuid4().hex,
                MemoryPolicy.from_values(
                    values | (self.memory_options or {}), terminal=True
                ),
            )
            policy = ToolPolicy(
                self.overrides, confirm, search_url=terminal_search_url(values)
            ).for_memory(memory.policy)
            tools = build_tools(
                memory=memory.notes,
                workspace=workspace,
                home=self.home,
                engine=memory,
                policy=policy,
            )
            entries = []
            for item in registry.list(include_disabled=include_disabled):
                if not item.enabled:
                    entries.append(SkillEntry(item))
                    continue
                try:
                    active = activate(item.ref, registry, tools, policy)
                    if active.snapshot.version != item.version:
                        raise ValueError("版本已变化，请刷新列表")
                except ValueError as exc:
                    entries.append(SkillEntry(item, str(exc)))
                else:
                    entries.append(SkillEntry(item))
            return entries

    @contextmanager
    def _inspect(self) -> Iterator[tuple[AtomicStore, MemoryPolicy]]:
        # The review UI also works offline, without model credentials.
        policy = self.memory_policy()
        with open_local_memory(self.home) as store:
            yield store, policy

    def collection(self, mode: str | None = None) -> str:
        from .memory.privacy import session_collection

        with self._inspect() as (store, _):
            status = session_collection(
                store.db, Path(store.workspace), self.session_id, mode
            )
        return {
            "on": "本会话允许自动整理，仍受全局读写策略限制。",
            "off": "本会话自动整理已关闭，已撤销队列、会话摘要和原文索引。已有候选和普通聊天历史保留。",
            "skip": "下一轮成功对话将跳过自动整理，普通聊天历史仍保存。",
        }[status]

    def prediction_feedback(self, *, restore: bool = False) -> str:
        from .memory.feedback import prediction_feedback

        with self._inspect() as (store, policy):
            return prediction_feedback(store, policy, self.session_id, restore=restore)

    def automatic_changes(self, *, undo: bool = False) -> str:
        from .memory.automatic import automatic_changes, undo_automatic

        with self._inspect() as (store, policy):
            return (
                undo_automatic(store, policy)
                if undo
                else automatic_changes(store, policy)
            )

    def candidates(self) -> list[Candidate]:
        with self._inspect() as (store, policy):
            return pending(store.db, Path(store.workspace), policy, now=store.now)

    def review(
        self,
        candidate_id: str,
        *,
        approve: bool,
        action: str | None = None,
        target_memory_id: str | None = None,
        target_version: int | None = None,
    ) -> str:
        with self._inspect() as (store, policy):
            return review_memory(
                store,
                policy,
                candidate_id,
                approve=approve,
                action=action,
                target_memory_id=target_memory_id,
                target_version=target_version,
            )

    def session_details(self, view: str, *, show_ids: bool = True) -> str:
        from .application.session_memory import read_sessions

        return read_sessions(
            self.home, Path.cwd(), time(), self.memory_policy()
        ).describe(view, show_ids=show_ids)

    def forget_summary(self, number: int) -> str:
        from .memory.session_index import forget

        with self._inspect() as (store, policy):
            if policy.read == "off" or policy.write == "off":
                raise ValueError("移除摘要需要开启记忆读写")
            count = forget(store.db, store.workspace, number)
        return f"已移除摘要 #{number} 和 {count} 轮原文索引。普通聊天历史仍保留。"

    def stale_details(self, *, show_ids: bool = True) -> str:
        with self._inspect() as (store, policy):
            if policy.read == "off":
                raise ValueError("已关闭长期记忆读取")
            return describe_due(
                store.review_due(config=policy.retrieval),
                config=policy.retrieval,
                show_ids=show_ids,
            )

    def profile_items(self) -> list[Profile]:
        return self.profile_overview()[1]

    def profile_overview(self) -> tuple[str, list[Profile]]:
        with self._inspect() as (store, policy):
            if policy.read == "off":
                raise ValueError("已关闭长期记忆读取")
            user = MemoryStore(self.home / "memories").read("user", bounded=True)
            return user, [
                item for item in profiles(store, user) if item.status != "rejected"
            ]

    def profile_review(self, profile_id: str, *, approve: bool) -> str:
        with self._inspect() as (store, policy):
            return review_profile(store, policy, profile_id, approve=approve)

    def declare(self, signal: str) -> str:
        with self._inspect() as (store, policy):
            if policy.read == "off" or policy.write == "off":
                raise ValueError("声明画像需要开启长期记忆读取和写入")
            item = declare(store, signal)
            return f"已保存项目声明 {item.signal} · {item.id} v{item.version}"

    def summary(self, number: int | None = None) -> str:
        from .application.session_memory import read_summary

        policy = self.memory_policy()
        if number is not None or policy.summaries:
            item = read_summary(self.home, Path.cwd(), self.session_id, policy, number)
            if item:
                return item.render()
            if number is not None:
                return "摘要不存在或已更新，请重新查看 /memory index"
            return "本会话尚无会话摘要。可用 /consolidate 整理已授权的对话。"
        digest = read_digest(self.home, Path.cwd(), self.session_id)
        return digest.render() or "本会话尚无压缩摘要"

    def select(self, session_id: str | None = None, *, persist: bool = True) -> None:
        if session_id is not None and not session_id.strip():
            raise ValueError("会话名称不能为空")
        messages = read_history(self.home, session_id, Path.cwd()) if session_id else []
        selected = session_id or uuid4().hex
        if persist:
            with open_state(self.home) as db:
                select_session(db, Path.cwd(), selected)
        self.session_id = selected
        self.history: list[tuple[str, str]] = []
        self.receipts: dict[int, Receipt] = {}
        self.events.clear()
        start = 0
        for index, message in enumerate(messages):
            if isinstance(message, TextMessage):
                start = index
                self.history.append(("user", message.content))
            elif (
                isinstance(message, AssistantMessage)
                and not message.tool_calls
                and message.content
            ):
                if preview := receipt(messages[start:index]):
                    self.receipts[len(self.history)] = preview
                self.history.append(("assistant", message.content))

    @property
    def latest_receipt(self) -> Receipt | None:
        return next(reversed(self.receipts.values()), None)

    def tool_details(self, *, show_ids: bool = True) -> str:
        latest = {
            (event.step, event.tool_call_id): event
            for event in self.events
            if event.tool_call_id
        }
        lines = [
            (f"{event.tool_call_id} · " if show_ids else "") + describe_event(event)
            for event in latest.values()
        ]
        calls = {}
        entries = []
        for message in read_history(self.home, self.session_id, Path.cwd()):
            if isinstance(message, AssistantMessage):
                calls = {call.id: call for call in message.tool_calls}
            elif isinstance(message, ToolResult) and message.tool_call_id in calls:
                call = calls[message.tool_call_id]
                heading = f"{call.name} · {call.id}" if show_ids else call.name
                entries.append(
                    f"{heading}\n参数\n{tool_arguments(call)}\n结果\n{message.content}"
                )
        if entries:
            lines.append("\n\n".join(reversed(entries)))
        return "\n".join(lines) or "本会话暂无工具调用"

    async def send(
        self,
        prompt: str,
        confirm: Callable[[ToolCall], Awaitable[bool]],
        on_event: Callable[[RunEvent], None],
        review_install: ReviewInstall | None = None,
        *,
        on_delta: StreamSink | None = None,
        on_tool_result: ToolResultSink | None = None,
        on_answer: Callable[[str], None] | None = None,
        resumable: bool = False,
        resume_number: int | None = None,
    ) -> str:
        self.events.clear()
        settings = self._configured()

        def receive(event: RunEvent) -> None:
            self.events.append(event)
            on_event(event)

        def committed(answer: str) -> None:
            if resume_number is None:
                self.history.extend([("user", prompt), ("assistant", answer)])
                # A busy or unavailable preview must never mask a committed answer.
                if any(event.tool_call_id for event in self.events):
                    with suppress(*TURN_ERRORS), read_timeout.set(0.0):
                        messages = read_turn(
                            self.home, Path.cwd(), self.events[-1].turn_id
                        )
                        if preview := receipt(messages, self.events):
                            self.receipts[len(self.history) - 1] = preview
            else:
                events = list(self.events)
                self.select(events[-1].session_id)
                self.events.extend(events)
            if on_answer is not None:
                on_answer(answer)

        return await ask(
            prompt,
            settings,
            session_id=self.session_id if resume_number is None else None,
            resumable=resumable,
            resume_number=resume_number,
            detect_loops=self.detect_loops,
            policy=ToolPolicy(self.overrides, confirm, review_install),
            on_event=receive,
            on_delta=on_delta,
            on_tool_result=on_tool_result,
            on_answer=committed,
        )
