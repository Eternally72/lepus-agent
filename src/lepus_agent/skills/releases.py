"""Manual publication of a new project skill, draft or version-bound edit."""

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from time import time

from . import preview
from .decisions import review_new
from .drafting import Material, validate_draft
from .edits import Edit
from .judgment import ReleasePolicy
from .learning import draft_version, insert_draft, read_draft
from .loader import parse_skill
from .management import plain, source_diff
from .models import SkillDocument, text_hash
from .patches import approved_patch
from .policy import DEFAULT_SKILL_POLICY, SkillPolicy, required_tools
from .publication import publication
from .store import SkillInfo, SkillRegistry


@dataclass(frozen=True)
class ReleasePreview:
    request: str
    target: str
    version: int
    confirmation: str
    details: str

    def describe(self) -> str:
        return (
            f"{self.details}\n\n确认发布为停用版本   /learn publish {self.request} "
            f"--confirm {self.confirmation}"
        )


type ReviewRelease = Callable[[ReleasePreview], Awaitable[bool]]


@dataclass(frozen=True)
class _Plan:
    preview: ReleasePreview
    doc: SkillDocument
    current: SkillInfo | None
    draft_id: int | None
    patch_id: int | None
    edit: Edit | None
    author: str
    material: Material | None


def release_target(request: str) -> tuple[str, int]:
    match = re.fullmatch(r"(draft|patch|decision)/([1-9][0-9]{0,18})", request)
    if not match or int(match[2]) >= 2**63:
        raise ValueError("请指定 draft/草稿编号、patch/补丁编号 或 decision/判定编号")
    return match[1], int(match[2])


def _prepare(
    registry: SkillRegistry, request: str, policy: SkillPolicy | ReleasePolicy
) -> _Plan:
    kind, number = release_target(request)
    current = edit = draft_id = patch_id = inventory = material = None
    scope = "project"
    if kind == "decision":
        if not isinstance(policy, ReleasePolicy):
            raise ValueError("请按当前完整发布策略复核判定")
        decision, candidate = review_new(registry, number, policy=policy)
        doc = candidate.document
        validate_draft(doc)
        (proposal,) = candidate.proposals
        proof = [decision.id, decision.fingerprint, proposal.snapshot(registry)]
        material = Material(
            doc.source,
            "turns",
            json.dumps([{"turn_id": turn} for turn in proposal.sources]),
        )
        if registry.db.execute(
            "SELECT 1 FROM skill_candidates WHERE workspace=? AND (name=? OR input_hash=?)",
            (registry.workspace, doc.name, material.digest),
        ).fetchone():
            raise ValueError("已有同名或同内容草稿，请先核对")
        summary = decision.describe() + "\n来源   " + proposal.counts
        changes = ""
        method = "model"
    elif kind == "draft":
        draft_id = number
        name, kind, method, source = read_draft(registry, number)
        if draft_version(registry, number):
            raise ValueError("草稿已发布，请查看 /learn releases")
        active = registry.db.execute(
            """SELECT id FROM skill_patches WHERE workspace=? AND draft_id=?
               AND status IN ('pending','approved') ORDER BY id DESC LIMIT 1""",
            (registry.workspace, number),
        ).fetchone()
        if active:
            raise ValueError(
                f"草稿仍有补丁 #{active[0]}，请先审核并指定 patch/编号 发布，或拒绝待审补丁"
            )
        doc = parse_skill(source, directory_name=name)
        validate_draft(doc)
        proof = [kind, method]
        summary = f"原始草稿 #{draft_id} · {kind} · {method}"
        changes = ""
    else:
        patch_id = number
        row, base, edit, doc = approved_patch(registry, number)
        draft_id = base.draft_id
        method = row["method"]
        proof = dict(row)
        summary = (
            f"已批准补丁 #{number} · {base.title} · {method}\n"
            f"要求   {row['instruction']}\n理由   {row['reason']}\n"
            f"验证条件（待核对）   {row['verification']}"
        )
        if base.origin == "bundled":
            summary += "\n另存为项目技能，保留只读随附原件。"
        elif base.skill_id is not None:
            current = registry.get(base.skill_id)
            scope = base.ref.split("/")[0]
            if registry.db.execute(
                "SELECT 1 FROM skill_pending WHERE skill_id=?", (current.id,)
            ).fetchone():
                raise ValueError("请先处理该技能待发布的上游更新")
            if current.origin == "imported":
                inventory = preview.check_import(registry, current, doc)
                summary += "\n仅更新托管副本，保留上游原件。"
        changes = source_diff(base.doc.source, doc.source, base.title, "待发布")

    draft_identity = None
    if draft_id is not None:
        draft_identity = registry.db.execute(
            """SELECT input_hash,content_hash,kind,method,evidence,created_at FROM skill_candidates
               WHERE id=? AND workspace=?""",
            (draft_id, registry.workspace),
        ).fetchone()
        if draft_identity is None:
            raise ValueError("草稿已变化，请重新预览")
    target = f"{scope}/{doc.name}"
    if current is None:
        if any(
            item.ref == target or ((draft_id or material) and item.name == doc.name)
            for item in registry.list(include_disabled=True)
        ):
            raise ValueError("同名技能已存在，请改为编辑现有技能")
        folder = registry.project_dir / doc.name
        if folder.resolve() != folder or folder.exists():
            raise ValueError("发布目录已有同名内容或链接，不能覆盖")
    version = current.version + 1 if current else 1
    owner = current.owner if current else "user"
    author = "agent" if method == "model" else "user"
    # Confirm exactly the reviewed bytes, authority, base state and policy.
    token = text_hash(
        json.dumps(
            [
                str(registry.home),
                registry.workspace,
                request,
                target,
                version,
                owner,
                asdict(current) if current else None,
                doc.content_hash,
                proof,
                draft_identity,
                inventory,
                preview.CHECKER_VERSION,
                preview.POLICY_VERSION,
            ],
            sort_keys=True,
        )
    )[:20]
    lines = [f"{target} v{version} · 发布后停用 · 维护者 {owner}", summary]
    if scope == "global":
        lines.append("全局技能，影响所有项目。")
    if current:
        lines.append(f"保留回滚点 v{current.version}，原有启用授权不会继承。")
    lines.extend(
        [
            f"必需工具（不授予权限）   {'、'.join(required_tools(doc)) or '未声明'}",
            f"SHA-256   {doc.content_hash}",
        ]
    )
    details = plain("\n".join(lines))
    if changes:
        details += "\n\n" + changes
    details += "\n\n完整 SKILL.md\n" + plain(doc.source.replace("\r\n", "\n"))
    return _Plan(
        ReleasePreview(request, target, version, token, details),
        doc,
        current,
        draft_id,
        patch_id,
        edit,
        author,
        material,
    )


def preview_release(
    registry: SkillRegistry,
    request: str,
    *,
    policy: SkillPolicy | ReleasePolicy = DEFAULT_SKILL_POLICY,
) -> ReleasePreview:
    (policy.skills if isinstance(policy, ReleasePolicy) else policy).require_learning()
    if _receipt(registry, request):
        raise ValueError("该候选已经发布，请查看 /learn releases")
    return _prepare(registry, request, policy).preview


def _receipt(registry: SkillRegistry, request: str) -> tuple | None:
    receipt = registry.db.execute(
        """SELECT skill_id,version,confirmation FROM skill_releases
           WHERE workspace=? AND request=?""",
        (registry.workspace, request),
    ).fetchone()
    if receipt and registry.withdrawn(skill_id=receipt[0]):
        raise ValueError("来源记忆已纠正或遗忘，原发布版本已暂停")
    return receipt


def publish_release(
    registry: SkillRegistry,
    request: str,
    confirmation: str,
    *,
    policy: SkillPolicy | ReleasePolicy = DEFAULT_SKILL_POLICY,
) -> str:
    """Recompute the candidate under the publication lock without calling a model."""
    (policy.skills if isinstance(policy, ReleasePolicy) else policy).require_learning()
    if registry.db.in_transaction:
        raise ValueError("请在事务外发布技能")
    if prior := _receipt(registry, request):
        if prior[2] != confirmation:
            raise ValueError("该候选已发布，请核对发布记录")
        return f"已发布 {registry.get(prior[0]).ref} v{prior[1]}，未重复写入"
    plan = _prepare(registry, request, policy)
    if confirmation != plan.preview.confirmation:
        raise ValueError("发布确认码不匹配，请重新预览")
    scope = plan.preview.target.split("/")[0]
    with publication(
        registry, scope, plan.doc, current=plan.current, create=plan.current is None
    ):
        if (
            _receipt(registry, request)
            or _prepare(registry, request, policy).preview != plan.preview
        ):
            raise ValueError("发布内容或授权已变化，请重新预览")
        draft_id = plan.draft_id
        if plan.material:
            # Reuse the same transitive withdrawal path as a manually taught
            # draft. No copy exists before confirmation or on a failed write.
            draft_id = insert_draft(registry, plan.material, plan.doc, method="model")
        item = registry._save(
            scope,
            plan.doc,
            None if plan.current else "learned",
            learning_author=plan.author,
            edit=plan.edit,
        )
        if item.version != plan.preview.version or item.enabled:
            raise ValueError("发布目标版本已变化")
        registry.db.execute(
            """INSERT INTO skill_releases(workspace,request,draft_id,patch_id,skill_id,version,
               content_hash,confirmation,reviewer,published_at) VALUES(?,?,?,?,?,?,?,?,'user',?)""",
            (
                registry.workspace,
                request,
                draft_id,
                plan.patch_id,
                item.id,
                item.version,
                item.content_hash,
                confirmation,
                time(),
            ),
        )
    return (
        f"已发布 {item.ref} v{item.version}（未启用）\n"
        f"核对后启用   /skills enable {item.ref} {item.version}"
    )


def release_list(registry: SkillRegistry, *, automatic: str = "") -> str:
    rows = registry.db.execute(
        """SELECT r.request,s.workspace,s.name,r.version,r.reviewer,r.published_at,r.content_hash,
                  EXISTS(SELECT 1 FROM skill_withdrawn_versions v WHERE v.skill_id=s.id AND v.version=r.version)
           FROM skill_releases r JOIN skills s ON s.id=r.skill_id
           WHERE r.workspace=? AND s.workspace IN ('',?) ORDER BY r.id DESC""",
        (registry.workspace, registry.workspace),
    )
    manual = plain(
        "\n".join(
            f"{datetime.fromtimestamp(ts):%Y-%m-%d %H:%M} · {ref} → "
            f"{'project' if workspace else 'global'}/{name} v{version} · {digest[:12]} · 确认人 {reviewer}"
            + (" · 来源失效，已暂停" if withdrawn else "")
            for ref, workspace, name, version, reviewer, ts, digest, withdrawn in rows
        )
    )
    return "\n".join(filter(None, (manual, automatic))) or "当前项目暂无学习发布记录"
