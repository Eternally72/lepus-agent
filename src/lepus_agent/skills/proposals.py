"""Read-only S33 proposals. Never build a draft, edit a file or grant a tool."""

import json
import re
from dataclasses import asdict, dataclass, replace
from difflib import SequenceMatcher

from lepus_agent.learning.observation import classify_user, procedure_steps
from lepus_agent.learning.sources import sensitive
from lepus_agent.learning.workflows import Support, corroborate
from lepus_agent.shared.lexical import normalize
from lepus_agent.storage.migration import schema_version

from .admission import Procedure, procedures
from .edits import check_text, rule_parts
from .loader import parse_skill
from .management import plain
from .models import SkillDocument, text_hash
from .store import SkillInfo, SkillRegistry
from .versions import RuleRevision

_ACTIONS = {
    "reuse": "复用",
    "replace": "局部修订",
    "insert": "新增规则",
    "create": "新建项目技能",
    "hold": "暂缓",
}


@dataclass(frozen=True)
class Proposal:
    procedure: Procedure
    action: str
    ready: bool
    reason: str
    ref: str = ""
    version: int | None = None
    rule: RuleRevision | None = None
    number: int | None = None
    change: str = ""
    decision: str = ""
    support: Support | None = None

    @property
    def suggestion(self) -> str:
        """A repeated suggestion survives unrelated edits and changing marks."""
        return text_hash(
            json.dumps(
                [
                    self.procedure.fingerprint,
                    self.action,
                    self.ref,
                    self.rule.id if self.rule else None,
                ]
            )
        )

    def snapshot(self, registry: SkillRegistry) -> str:
        """Bind confirmation to this profile, exact evidence and target bytes."""
        target = registry.get(self.ref) if self.ref else None
        digest = target.content_hash if target else None
        # The decision is derived from this very snapshot. Preserve v18 codes
        # for both the pending and the accepted view of the same evidence.
        fields = asdict(self)
        fields["decision"] = ""
        if not self.support:
            fields.pop("support")
        if not self.procedure.topic:
            # Existing approval hashes predate model-selected scopes.
            fields["procedure"].pop("topic")
        if target and target.origin == "learned" and schema_version(registry.db) >= 22:
            change = registry.db.execute(
                "SELECT max(id) FROM skill_maintenance WHERE skill_id=?", (target.id,)
            ).fetchone()[0]
            if change:
                # Revocation and a subsequent handoff must never revive old consent.
                fields["maintenance"] = change
        return text_hash(
            json.dumps([str(registry.home), registry.workspace, digest, fields])
        )

    @property
    def tasks(self) -> set[str]:
        ids = {e.task_id for e in self.procedure.evidence}
        if self.support:
            ids.add(self.support.task_id)
        return ids

    @property
    def sources(self) -> tuple[str, ...]:
        turns = dict.fromkeys(
            turn
            for e in self.procedure.evidence
            for turn in (e.turn_id, e.target_turn_id)
        )
        if self.support:
            turns[self.support.turn_id] = None
        return tuple(turns)

    @property
    def counts(self) -> str:
        sessions = {e.session_id for e in self.procedure.evidence}
        if self.support:
            sessions.add(self.support.session_id)
        return f"{len(self.tasks)} 个任务 · {len(sessions)} 个会话"


@dataclass(frozen=True)
class _Document:
    ref: str
    item: SkillInfo | None
    steps: tuple[str, ...]
    revisions: tuple[RuleRevision, ...]
    document: SkillDocument

    def mentions(self, topic: str) -> bool:
        doc = self.document
        context = [doc.name, doc.description]
        context.extend(r.text for r in doc.rules if r.kind == "prerequisite")
        return any(normalize(topic) in normalize(text) for text in context)

    def covers(self, wanted: tuple[str, ...]) -> bool:
        position = 0
        for step in self.steps:
            if (
                procedure_steps(step) == wanted
                and classify_user(step, correction=True).category == "skill"
            ):
                return True
            if step == wanted[position]:
                position += 1
                if position == len(wanted):
                    return True
        return False


def step_bodies(doc: SkillDocument, *, literal: bool = False) -> tuple[str, ...]:
    bodies = []
    steps = [rule for rule in doc.rules if rule.kind == "step"]
    if not steps and len(doc.sections) == 1 and not doc.sections[0].title:
        # A heading-free procedure can be reused but has no editable step IDs.
        steps = list(doc.rules)
    for rule in steps:
        try:
            _, text, _ = rule_parts(rule)
        except ValueError:
            # Preserve position but never propose an edit to a complex rule.
            text = ""
        if literal:
            bodies.append("" if sensitive(text) else text)
            continue
        body = " ".join(normalize(text).split()).strip(" 。.!")
        if sensitive(text):
            body = ""
        if not procedure_steps(body):
            body = re.sub(r"^(?:先|再|然后|接着|最后|first\b|then\b)[ ,:]*", "", body)
        bodies.append(body)
    return tuple(bodies)


def _library(registry: SkillRegistry, groups: list[Procedure]) -> list[_Document]:
    """Compare verified snapshots, including disabled skills and unpublished drafts."""
    originals = {g.skill_id for g in groups if g.skill_id is not None}
    steps_needed = {
        " ".join(normalize(step).split()) for g in groups for step in g.steps
    }

    def relevant(skill_id: int, source: str) -> bool:
        # Non-targets can only match by containing at least one verbatim
        # normalized step. Keep all possible matches for the exact parser.
        if skill_id in originals:
            return True
        text = " ".join(normalize(source).split())
        return any(step in text for step in steps_needed)

    docs = []
    for item, snap in registry.review_snapshots(relevant):
        rules = tuple(rule for rule in snap.rules if rule.kind == "step")
        # A damaged rule map cannot identify a safe edit, even when the
        # immutable document still matches the procedure for reuse.
        steps = [r for r in snap.document.rules if r.kind == "step"]
        if len({r.id for r in snap.rules}) != len(snap.rules) or any(
            (r.content_hash, r.start_line, r.end_line)
            != (s.content_hash, s.start_line, s.end_line)
            for r, s in zip(rules, steps)
        ):
            rules = ()
        docs.append(
            _Document(item.ref, item, step_bodies(snap.document), rules, snap.document)
        )
    for draft_id, name, source, digest in registry.db.execute(
        """SELECT id,name,source,content_hash FROM skill_candidates c WHERE workspace=? AND NOT EXISTS
        (SELECT 1 FROM skill_releases r WHERE r.draft_id=c.id) AND NOT EXISTS
        (SELECT 1 FROM skill_withdrawals w WHERE w.draft_id=c.id) ORDER BY id""",
        (registry.workspace,),
    ):
        if text_hash(source) != digest:
            raise ValueError("草稿校验失败")
        if not relevant(0, source):
            continue
        doc = parse_skill(source, directory_name=name)
        docs.append(_Document(f"draft/{draft_id}", None, step_bodies(doc), (), doc))
    return docs


def _local_change(doc: _Document, pair: tuple[str, str]) -> tuple[str, int, str] | None:
    """Require a unique unchanged anchor. Never replace an unrelated neighbor."""
    first, second = pair
    steps = doc.steps
    if steps.count(first) + steps.count(second) != 1:
        return None
    if first in steps:
        anchor = steps.index(first)
        neighbor, desired = anchor + 1, second
    else:
        anchor = steps.index(second)
        neighbor, desired = anchor - 1, first
    if 0 <= neighbor < len(steps):
        old = steps[neighbor]
        if not old:
            return None
        if SequenceMatcher(None, old, desired, autojunk=False).ratio() >= 0.6:
            return "replace", neighbor, desired
    if first in steps:
        return "insert", anchor, second
    return None


def _scoped_change(
    old: tuple[str, ...], new: tuple[str, ...]
) -> tuple[str, int, str] | None:
    """A complete taught sequence can identify one edit without a similarity guess."""
    if not all(old) or len(old) < 2 or len(set(old)) != len(old):
        return None
    if len(new) == len(old):
        delta = [i for i, step in enumerate(old) if step != new[i]]
        if len(delta) == 1:
            i = delta[0]
            return "replace", i, new[i]
    if len(new) == len(old) + 1:
        for i in range(1, len(new)):
            if new[:i] + new[i + 1 :] == old:
                return "insert", i - 1, new[i]
    return None


def _plan(registry: SkillRegistry, docs: list[_Document], group: Procedure) -> Proposal:
    def hold(reason: str) -> Proposal:
        return Proposal(group, "hold", False, reason)

    if any(e.failed for e in group.evidence):
        return hold("存在验证失败或负面评价，先核对冲突")

    if group.topic:
        docs = [
            replace(d, steps=step_bodies(d.document, literal=True))
            for d in docs
            if d.mentions(group.topic)
        ]
    original = next((d for d in docs if d.item and d.item.id == group.skill_id), None)
    if group.skill_id is not None and (
        not original or original.item.version != group.version
    ):
        return hold("原技能版本已变化，旧证据不能用于当前版本")

    matches = [
        d
        for d in docs
        if (d.steps == group.steps if group.topic else d.covers(group.steps))
    ]
    if matches:
        # A disabled item is a reuse lead only, never an implicit activation.
        target = min(
            matches,
            key=lambda d: (
                d is not original,
                not d.item,
                not (d.item and d.item.enabled),
                not (d.item and d.item.workspace),
            ),
        )
        state = "已有相同步骤的项目草稿"
        if item := target.item:
            try:
                registry._check_file(item)
            except ValueError:
                return hold("相关技能文件不可用或已变化，请先核对")
            state = "已有技能覆盖所需步骤" if group.topic else "已有技能覆盖这两个步骤"
            if not item.enabled:
                state += "，当前未启用"
        return Proposal(
            group, "reuse", True, state, target.ref, item.version if item else None
        )

    related = [d for d in docs if any(step in d.steps for step in group.steps)]
    if not original and not related:
        ready, reason = group.decision(new=True)
        if not ready and group.topic:
            support = corroborate(
                registry.db,
                registry.workspace,
                tuple(e.turn_id for e in group.evidence),
            )
            if support:
                return Proposal(
                    group,
                    "create",
                    True,
                    "另一会话有相同场景和成功的只读示范",
                    support=support,
                )
        return Proposal(group, "create", ready, reason)
    if not original and len(related) != 1:
        return hold("同一步骤命中多个目标，无法唯一定位")
    doc = original or related[0]
    item = doc.item
    if not item:
        return hold(f"已有部分相同的草稿，请先核对 {doc.ref}")
    if not item.enabled:
        return hold(f"{item.ref} 已停用，请先核对当前版本")
    change = (
        _scoped_change(doc.steps, group.steps)
        if group.topic
        else _local_change(doc, group.steps)
    )
    if not change:
        return hold(f"{doc.ref} 缺少可唯一定位的相邻步骤")
    action, index, text = change
    try:
        check_text(text)
    except ValueError:
        return hold("候选内容无法安全定位为一条纯文本规则")
    try:
        registry._check_file(item)
    except ValueError:
        return hold("目标技能文件不可用或已变化，请先核对")
    if len(doc.steps) != len(doc.revisions):
        return hold("目标规则映射不完整")
    rule = doc.revisions[index]
    if registry.db.execute(
        """SELECT 1 FROM skill_pending WHERE skill_id=?
           UNION ALL SELECT 1 FROM skill_patches p
           WHERE p.workspace=? AND p.skill_id=? AND p.base_version=?
             AND p.status IN ('pending','approved') AND json_extract(p.binding,'$.rule.id')=?
             AND NOT EXISTS (SELECT 1 FROM skill_releases r WHERE r.patch_id=p.id)""",
        (item.id, registry.workspace, item.id, item.version, rule.id),
    ).fetchone():
        return hold("已有待处理的上游更新或同一规则的补丁")
    ready, reason = group.decision(new=False)
    return Proposal(
        group, action, ready, reason, doc.ref, item.version, rule, index + 1, text
    )


def _decision(registry: SkillRegistry, item: Proposal) -> str:
    rows = registry.db.execute(
        """SELECT decision,snapshot,tasks FROM skill_reviews WHERE workspace=? AND suggestion=?
           ORDER BY id DESC""",
        (registry.workspace, item.suggestion),
    )
    unseen = item.tasks
    current = None
    for decision, snapshot, tasks in rows:
        if decision == "accept":
            # Several independent evidence groups can point at the same rule.
            current = current or item.snapshot(registry)
            if current == snapshot:
                return "accept"
        else:
            unseen.difference_update(json.loads(tasks))
            if not unseen:
                return "reject"
    return ""


def proposals(
    registry: SkillRegistry,
    *,
    include_waiting: bool = False,
    pending_only: bool = False,
) -> list[Proposal]:
    """Derive decisions from current evidence and snapshots, without a stale queue."""
    groups = list(procedures(registry))
    if pending_only:
        # Even the cheaper edit threshold must be met. Avoid opening the
        # skill library on every TUI refresh while evidence is accumulating.
        groups = [
            g
            for g in groups
            if (g.topic and g.skill_id is None) or g.decision(new=False)[0]
        ]
    if not groups:
        return []
    docs = _library(registry, groups)
    items = []
    for group in groups:
        item = _plan(registry, docs, group)
        if item.ready and item.action != "reuse":
            if decision := _decision(registry, item):
                if pending_only or not include_waiting:
                    continue
                item = replace(item, decision=decision)
        elif pending_only or not (include_waiting or item.ready):
            continue
        items.append(item)
    return items


def _summary(proposal: Proposal, *, show_ids: bool = True) -> str:
    group = proposal.procedure
    target = proposal.ref
    if proposal.version:
        target += f" v{proposal.version}"
    if proposal.number:
        target += f" · 步骤 #{proposal.number}"
    action = _ACTIONS[proposal.action]
    if proposal.decision:
        action = (
            "已采纳 · " if proposal.decision == "accept" else "已拒绝 · "
        ) + action
    if not proposal.ready and proposal.action != "hold":
        action = "待积累 · " + action
    prefix = f"{group.key} · " if show_ids else ""
    return (
        f"{prefix}{action} {target}".rstrip()
        + f"\n  {proposal.counts} · {proposal.reason}"
    )


def proposal_list(registry: SkillRegistry, *, include_waiting: bool) -> str:
    items = proposals(registry, include_waiting=include_waiting)
    return "\n".join(_summary(item) for item in items) or "当前项目暂无符合条件的提案"


def show_proposal(registry: SkillRegistry, key: str, *, show_ids: bool = True) -> str:
    matches = [
        item
        for item in proposals(registry, include_waiting=True)
        if item.procedure.key == key
    ]
    if len(matches) != 1:
        raise ValueError(
            "当前项目未找到唯一有效的提案，请重新查看 /learn proposals all"
        )
    return describe_proposal(matches[0], show_ids=show_ids)


def describe_proposal(item: Proposal, *, show_ids: bool = True) -> str:
    group = item.procedure
    lines = [
        _summary(item, show_ids=show_ids),
        "流程摘要（已规范化）",
        *([f"适用场景 · {group.topic}"] if group.topic else []),
        "  →  ".join(group.steps),
    ]
    if item.rule:
        verb = "在其后新增" if item.action == "insert" else "建议改为"
        if show_ids:
            lines.append(f"规则 {item.rule.id} · 修订 {item.rule.revision}")
        lines.append(f"{verb}  {item.change}")
    lines.append("来源依据")
    sources: dict[str, int] = {}
    for evidence in group.evidence:
        labels = ["纠正" if evidence.correction else "陈述"]
        if evidence.passed:
            labels.append("用户报告通过")
        if evidence.failed:
            labels.append("存在反例")
        if evidence.mark:
            labels.append("人工核验" if evidence.mark == "verified" else "低频高价值")
        if show_ids:
            session = evidence.session_id.replace("\n", r"\n")
            source = (
                f"{session} · 第 {evidence.number} 轮 · 任务 {evidence.task_id[:10]}"
            )
        else:
            number = sources.setdefault(evidence.session_id, len(sources) + 1)
            source = f"来源 {number} · 第 {evidence.number} 轮"
        lines.append(f"  {source} · " + " · ".join(labels))
    if item.support:
        prefix = f"任务 #{item.support.task} · " if show_ids else ""
        lines.append(f"  {prefix}只读示范 · " + " → ".join(item.support.tools))
    lines.append("仅供核对，未创建草稿、补丁或授权。")
    return plain("\n".join(lines))
