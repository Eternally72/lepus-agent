"""Bounded local checks of registered skills. Links never load content or contact a host."""

import json
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from time import time
from urllib.parse import unquote

from markdown_it import MarkdownIt

from lepus_agent.config import environment
from lepus_agent.memory.engine import MemoryEngine
from lepus_agent.memory.policy import MemoryPolicy
from lepus_agent.storage.transaction import write_transaction
from lepus_agent.tools import Permission, ToolPolicy, build_tools

from .audit import MaintenanceRun, recording
from .management import plain, state_label
from .models import SkillDocument, text_hash
from .policy import required_tools
from .proposals import step_bodies
from .store import SkillInfo, SkillRegistry

MAX_ITEMS = 20
IDLE_ITEMS = 5
MAX_REFERENCES = 24
WINDOW = 30 * 86400


@dataclass(frozen=True)
class Inspection:
    item: SkillInfo
    loads: int
    failed: int
    helpful: int
    unhelpful: int
    issues: tuple[tuple[str, str], ...]

    def counts(self) -> str:
        return f"近 30 天加载 {self.loads} 轮 · 失败或超时 {self.failed} · 有帮助 {self.helpful} · 无帮助 {self.unhelpful}"

    def evidence(self) -> str:
        totals = Counter(label for label, _ in self.issues)
        return " · ".join(
            [self.counts(), *(f"{label} {count}" for label, count in totals.items())]
        )

    def describe(self) -> str:
        lines = [
            f"{self.item.ref} v{self.item.version} · {state_label(self.item)}",
            "  " + self.counts(),
        ]
        if self.item.importance is None:
            lines[0] += " · 重要性未标注"
        lines.extend(f"  {label} · {detail[:160]}" for label, detail in self.issues)
        return plain("\n".join(lines))


def _links(doc: SkillDocument):
    for block in MarkdownIt("commonmark").parse(doc.body):
        for token in block.children or ():
            if token.type not in {"link_open", "image"}:
                continue
            url = str(
                token.attrGet("href" if token.type == "link_open" else "src") or ""
            )
            # Skip anchors and network resources. Never interpret a path as a shell argument.
            if re.match(r"^(?:[a-z][a-z0-9+.-]*:|//)", url, re.IGNORECASE):
                continue
            path = unquote(re.split(r"[?#]", url, maxsplit=1)[0])
            if path:
                yield path


def _exists(folder: Path, name: str) -> bool:
    path = Path(name)
    if path.anchor or not path.parts or len(path.parts) > 16 or "\\" in name:
        return False
    try:
        for part in path.parts:
            if part.startswith("."):
                return False
            folder /= part
            if folder.is_symlink():
                return False
        return (
            folder.is_file(follow_symlinks=False)
            and folder.stat(follow_symlinks=False).st_nlink == 1
        )
    except OSError, ValueError:
        return False


def _requirements(
    registry: SkillRegistry, item: SkillInfo, doc: SkillDocument, tools: set[str]
):
    metadata = doc.frontmatter.get("metadata", {}).get("lepus", {})
    required = metadata.get("required-skills", []) if isinstance(metadata, dict) else []
    if not isinstance(required, list):
        yield "依赖声明无效", "metadata.lepus.required-skills"
        required = []
    try:
        names = required_tools(doc)
    except ValueError:
        yield "工具声明无效", "metadata.lepus.required-tools"
        names = ()
    directory = "bundled" if item.origin == "bundled" else item.ref.split("/")[0]
    folder = registry._dirs[directory].path / item.name
    remaining = MAX_REFERENCES
    for name in names:
        if not remaining:
            yield "检查未完成", "超过引用检查上限"
            return
        remaining -= 1
        if name not in tools:
            yield "必需工具不可用", name
    for value in required:
        if not remaining:
            yield "检查未完成", "超过引用检查上限"
            return
        remaining -= 1
        match = (
            re.fullmatch(r"((?:project|global)/[^@]+)(?:@v([1-9][0-9]{0,18}))?", value)
            if isinstance(value, str)
            else None
        )
        if not match:
            yield "依赖声明无效", "metadata.lepus.required-skills"
            continue
        try:
            dependency = registry.get(match[1])
            if dependency.id == item.id or not dependency.enabled:
                raise ValueError
            registry._check_file(dependency)
        except ValueError:
            yield "技能引用不可用", value
        else:
            if match[2] and dependency.version != int(match[2]):
                yield "依赖版本过期", f"{value}（当前 v{dependency.version}）"
    for path in _links(doc):
        if not remaining:
            yield "检查未完成", "超过引用检查上限"
            return
        remaining -= 1
        if not _exists(folder, path):
            yield "本地引用不可用", path


def _signature(doc: SkillDocument) -> tuple[str, str | None]:
    steps = step_bodies(doc)
    return (
        text_hash(doc.body.replace("\r\n", "\n").strip()),
        text_hash(json.dumps(steps)) if len(steps) >= 2 and all(steps) else None,
    )


def _duplicates(
    registry: SkillRegistry, item: SkillInfo, signature: tuple[str, str | None]
):
    body, steps = signature
    for name, workspace, version, same in registry.db.execute(
        """SELECT s.name,s.workspace,s.version,f.body=:body FROM skill_signatures f
           JOIN skills s ON s.id=f.skill_id AND s.version=f.version
           WHERE (f.body=:body OR f.steps=:steps) AND s.workspace IN ('',:workspace)
             AND s.id!=:id AND s.archived=0 AND s.status='ready'
           ORDER BY s.id LIMIT 3""",
        {"workspace": registry.workspace, "id": item.id, "body": body, "steps": steps},
    ):
        scope = "project" if workspace else "global"
        yield "正文重复" if same else "步骤重复", f"{scope}/{name} v{version}"


def available_tools(
    registry: SkillRegistry,
    overrides: dict[str, Permission] | None = None,
    memory_options: dict[str, str] | None = None,
) -> set[str]:
    policy = MemoryPolicy.from_values(environment() | (memory_options or {}))
    workspace = Path(registry.workspace)
    memory = MemoryEngine(registry.db, registry.home, workspace, "__check__", policy)
    tools = build_tools(
        memory=memory.notes, workspace=workspace, home=registry.home, engine=memory
    )
    permissions = ToolPolicy(overrides or {}).for_memory(policy)
    return {
        t.definition.name
        for t in tools
        if permissions.permission_for(t) != Permission.DENY
    }


def inspect_page(
    registry: SkillRegistry,
    *,
    overrides: dict[str, Permission] | None = None,
    memory_options: dict[str, str] | None = None,
    limit: int = MAX_ITEMS,
    after: int = 0,
    idle: bool = False,
) -> str:
    with recording(registry, "check", "idle" if idle else "manual") as run:
        tools = available_tools(registry, overrides, memory_options)
        return _inspect(run, tools, limit, after)


def _inspect(run: MaintenanceRun, tools: set[str], limit: int, after: int) -> str:
    registry = run.registry
    maximum = IDLE_ITEMS if run.trigger == "idle" else MAX_ITEMS
    if type(limit) is not int or not 1 <= limit <= maximum:
        raise ValueError(f"每次检查 1～{maximum} 项技能")
    if type(after) is not int or not 0 <= after < 2**63:
        raise ValueError("检查起点无效")
    page = registry._entries(
        " AND s.archived=0 AND s.id>? ORDER BY s.id LIMIT ?", after, limit + 1
    )
    signatures = {}
    findings = {}
    for item in page[:limit]:
        run.note(item)
        try:
            registry._check_file(item)
            doc = registry.snapshot(item.id, version=item.version).document
            findings[item.id] = tuple(_requirements(registry, item, doc, tools))
            signatures[item.id] = _signature(doc)
        except ValueError, OSError, RecursionError:
            findings[item.id] = (
                ("文件或快照不可用", "请检查来源和托管文件，再运行 /skills scan"),
            )

    reports = []
    since = time() - WINDOW
    # Keep expensive file reads and Markdown parsing out of the write transaction.
    with write_transaction(registry.db):
        for item in page[:limit]:
            if registry.get(item.id) != item:
                raise ValueError("检查期间技能状态变化，请重新检查")
            if item.id in signatures:
                registry.db.execute(
                    """INSERT INTO skill_signatures VALUES(?,?,?,?)
                       ON CONFLICT(skill_id) DO UPDATE SET version=excluded.version,
                       body=excluded.body,steps=excluded.steps""",
                    (item.id, item.version, *signatures[item.id]),
                )
            else:
                registry.db.execute(
                    "DELETE FROM skill_signatures WHERE skill_id=?", (item.id,)
                )
        for item in page[:limit]:
            issues = findings[item.id]
            if item.id in signatures:
                issues += tuple(_duplicates(registry, item, signatures[item.id]))
            counts = registry.db.execute(
                """SELECT count(*), count(*) FILTER(WHERE turn_status IN ('failed','timeout')),
                          count(*) FILTER(WHERE feedback='helpful'),count(*) FILTER(WHERE feedback='unhelpful')
                   FROM skill_usage u WHERE workspace=? AND skill_id=? AND skill_version=?
                     AND loaded_step IS NOT NULL AND created_at>=?
                     AND NOT EXISTS (SELECT 1 FROM skill_invalid_turns i WHERE i.turn_id=u.turn_id)""",
                (registry.workspace, item.id, item.version, since),
            ).fetchone()
            reports.append(Inspection(item, *counts, issues))
            run.note(item, reports[-1].evidence())
        cursor = page[limit - 1].id if len(page) > limit else None
        number = run.save(
            "issues" if any(r.issues for r in reports) else "ok", cursor=cursor
        )
    lines = [
        f"维护 #{number} · 当前项目及全局库 · 已检查 {len(reports)} 项 · 仅统计当前项目、本版"
    ]
    lines.extend(result.describe() for result in reports)
    if cursor is not None:
        lines.append(f"继续检查   /skills check --after {cursor}")
    return "\n".join(lines)
