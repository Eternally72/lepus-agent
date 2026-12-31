"""Local views and version-bound edits shared by skill management interfaces."""

from datetime import datetime
from difflib import unified_diff
from io import StringIO

from lepus_agent.shared.lexical import normalize

from .store import SkillInfo, SkillRegistry


def plain(text: str) -> str:
    """Keep line breaks, but make terminal and bidi controls visible."""
    return "".join(c if c.isprintable() or c == "\n" else ascii(c)[1:-1] for c in text)


def matches(item: SkillInfo, query: str) -> bool:
    fields = (
        item.ref,
        item.origin,
        item.description,
        *item.categories,
        *item.aliases,
        *item.local_aliases,
    )
    haystack = normalize(" ".join(fields))
    return all(term in haystack for term in normalize(query).split())


def state_label(item: SkillInfo) -> str:
    state = "已归档" if item.archived else "已启用" if item.enabled else "未启用"
    if item.held:
        state = "来源示范收到负面评价，已暂停" + (
            " · 已停用" if not item.enabled else ""
        )
    if item.pinned:
        state += " · 已固定"
    if item.importance is not None:
        state += f" · 重要性 {item.importance:g}"
    return state


def label(item: SkillInfo, problem: str = "") -> str:
    state = state_label(item)
    if item.status != "ready":
        state += f" · {item.status}"
    text = f"不可用 · {problem}" if problem else item.description
    summary = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    return f"${item.ref}  v{item.version}  ·  {state} · {item.origin} · {summary[:120]}"


def _source(registry: SkillRegistry, item: SkillInfo, version: int) -> str:
    row = registry.db.execute(
        """SELECT workspace,kind,location,revision,commit_sha,subdir,version FROM skill_sources
           WHERE skill_id=? AND status='installed' AND version<=? ORDER BY version DESC LIMIT 1""",
        (item.id, version),
    ).fetchone()
    if not row:
        return item.origin
    workspace, kind, location, revision, sha, subdir, version = row
    if workspace != registry.workspace and kind != "github":
        return f"{item.origin} · v{version} · {kind} · 其他项目的本地来源"
    details = [item.origin, f"v{version}", kind, location, revision, sha, subdir]
    return " · ".join(value for value in details if value)


def show(registry: SkillRegistry, ref: str, version: int | None = None) -> str:
    item = registry.get(ref)
    snap = registry.snapshot(
        item.id, version=item.version if version is None else version
    )
    state = state_label(item)
    lines = [
        f"{item.ref} v{snap.version}  ·  当前 v{item.version}（{state} · {item.status}）",
        f"来源   {_source(registry, item, snap.version)}",
        f"维护者   {item.owner}  ·  本版 {snap.author} · {snap.reason}",
        f"SKILL.md SHA-256   {snap.document.content_hash}",
    ]
    if item.held:
        for task in registry.feedback_sources(item.id):
            lines.append(f"示范收到负面评价   /task impact {task}")
    if registry.db.execute(
        "SELECT 1 FROM skill_overrides WHERE skill_id=? AND version=?",
        (item.id, snap.version),
    ).fetchone():
        lines.append("本版包含本地覆盖")
    pending = registry.db.execute(
        """SELECT u.source_id FROM skill_pending u JOIN skill_sources s ON s.id=u.source_id
           WHERE u.skill_id=? AND (s.workspace=? OR s.kind='github')""",
        (item.id, registry.workspace),
    ).fetchone()
    if pending and snap.version == item.version:
        lines.append(f"待发布更新 #{pending[0]} · /skills pending {item.ref}")
    if item.local_aliases:
        lines.append("本地别名   " + "、".join(item.local_aliases))
    return plain("\n".join(lines) + "\n\n" + snap.document.source.replace("\r\n", "\n"))


def history(registry: SkillRegistry, ref: str) -> list[tuple[int, str]]:
    """Fetch metadata only, without reparsing the entire version chain."""
    item = registry.get(ref)
    rows = registry.db.execute(
        """SELECT version,created_at,author,reason,content_hash FROM skill_versions
           WHERE skill_id=? AND version<=? ORDER BY version DESC""",
        (item.id, item.version),
    )
    result = []
    for v, ts, author, reason, digest in rows:
        when = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
        mark = " 当前" if v == item.version else ""
        text = f"v{v}{mark} · {when} · {author} · {reason} · {digest[:12]}"
        result.append((v, plain(text)))
    return result


def diff(
    registry: SkillRegistry, ref: str, before: int, after: int | None = None
) -> str:
    item = registry.get(ref)
    old = registry.snapshot(item.id, version=before)
    new = registry.snapshot(item.id, version=item.version if after is None else after)
    return source_diff(
        old.document.source,
        new.document.source,
        f"{item.ref} v{old.version}",
        f"{item.ref} v{new.version}",
    )


def source_diff(before: str, after: str, old_label: str, new_label: str) -> str:
    changes = unified_diff(
        StringIO(before, newline="").readlines(),
        StringIO(after, newline="").readlines(),
        fromfile=old_label,
        tofile=new_label,
    )
    # A missing final newline must not join two diff lines or hide a change.
    lines = [
        line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
        for line in changes
    ]
    return plain("".join(lines)) or "两个版本内容相同"


def change(
    registry: SkillRegistry,
    action: str,
    ref: str,
    version: int,
    target: int | None = None,
) -> str:
    if "/" not in ref:
        raise ValueError("请指定 project/名称 或 global/名称")
    if action == "rollback" and target is not None:
        item = registry.rollback(ref, target, version=version)
        return f"已从 v{target} 恢复 {item.ref} 为 v{item.version}（未启用）"
    if action not in {"enable", "disable"}:
        raise ValueError("无效的技能操作")
    item = registry.set_enabled(ref, action == "enable", version=version)
    return f"{'已启用' if item.enabled else '已停用'} {item.ref} v{item.version}"
