"""Use local execution evidence. Model text and command stdout cannot attest writes."""

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .evidence import Checkpoint, ToolReceipt


LABELS = {
    "executed": "工具已执行",
    "pending": "变更待审，尚未写回",
    "sandbox": "仅在沙箱执行",
    "applied": "变更已写回",
    "undone": "变更已撤回",
    "discarded": "变更已放弃",
    "denied": "已拒绝执行",
    "failed": "工具失败",
    "partial": "部分调用未成功",
    "unverified": "执行结果待核对",
    "skipped": "用户已跳过",
}


@dataclass(frozen=True)
class Verification:
    status: str = "none"
    write_confirmed: bool = False


def verify(
    points: tuple[Checkpoint, ...], receipts: tuple[ToolReceipt, ...]
) -> Verification:
    status = _status(points, receipts)
    wrote = any(
        r.change == "applied"
        or (r.effect == "write" and r.outcome in {"succeeded", "confirmed"})
        for r in receipts
    )
    return Verification(status, wrote)


def _status(points: tuple[Checkpoint, ...], receipts: tuple[ToolReceipt, ...]) -> str:
    if any(
        r.needs_confirmation or r.outcome == "unknown" or r.change == "uncertain"
        for r in receipts
    ):
        return "unverified"
    if any(r.change == "pending" for r in receipts):
        return "pending"
    if any(r.outcome == "skipped" for r in receipts):
        return "skipped"
    for receipt in reversed(receipts):
        if receipt.change:
            return receipt.change
    outcomes = {r.outcome for r in receipts}
    outcomes.update(
        p.kind.removeprefix("tool.") for p in points if p.rejected_before_start
    )
    if outcomes & {"failed", "denied"} and outcomes & {"succeeded", "confirmed"}:
        return "partial"
    if "denied" in outcomes:
        return "denied"
    if "failed" in outcomes:
        return "failed"
    if any(r.effect == "sandbox" for r in receipts):
        return "sandbox"
    return "executed" if receipts else "none"


_NEGATED = re.compile(
    r"\b(?:not|never)(?:\s+(?:yet|been|successfully))*\s+"
    r"(?:applied|saved|written|completed|passed|executed|modified|updated|created|deleted|successful|done|published|enabled)\b"
    r"|\bno (?:skill|workflow) (?:has been|was) (?:published|enabled|created|saved)\b"
    r"|(?:尚未|没有|未能|并未|未)(?:成功)?(?:完成|写回|通过|修改|应用|保存|写入|执行|发布|启用)",
    re.IGNORECASE,
)
_PENDING = re.compile(
    r"未写回|待审|等待确认|pending review|not yet applied", re.IGNORECASE
)
_SUCCESS = re.compile(
    r"已(?:经)?(?:成功)?(?:完成|执行|保存|更新|修改|写入|写回|应用|通过|创建|删除|发送|记住)"
    r"|(?:测试|检查|任务|操作|执行|写入|写回|修改|保存)(?:全部|均|都)?(?:成功|通过|完成)"
    r"|\b(?:done|success(?:ful(?:ly)?)?|succeeded|passed|completed|saved|applied|written)\b",
    re.IGNORECASE,
)


_HOST_WRITE = re.compile(
    r"已(?:经)?[^。！？\n]{0,40}(?:写回|写入|生效|修改|更新|应用|落盘|保存|创建|删除)"
    r"|(?:写回|写入|修改|保存|应用)(?:成功|完成|了)"
    r"|\b(?:applied|saved|written|modified|updated|created|deleted)\b",
    re.IGNORECASE,
)


_RELEASE = re.compile(
    r"已(?:经)?[^。！？\n]{0,24}(?:发布|启用|上线)(?!的)|(?:发布|启用)(?:成功|完成|了)"
    r"|\b(?:I|we|have|has|been|is|was|successfully)\s+(?:already\s+)?(?:published|enabled|activated)\b",
    re.IGNORECASE,
)


def claims_release(text: str, *, creation: bool = False) -> bool:
    """A proposal receipt is never proof of publication or activation."""
    plain = _NEGATED.sub("", text)
    return bool(_RELEASE.search(plain) or creation and _HOST_WRITE.search(plain))


def checked_answer(answer: str, result: Verification) -> str:
    status = result.status
    if status in {"none", "executed"}:
        return answer
    claims = _NEGATED.sub("", answer)
    wrote = _HOST_WRITE.search(claims) or _RELEASE.search(claims)
    if status == "partial":
        if not result.write_confirmed and wrote:
            return "只有部分工具调用成功，没有确认写入。请查看各项工具结果。"
        if re.search(r"全部成功|均已成功|all succeeded", claims, re.IGNORECASE):
            return "部分工具调用未成功。请查看各项工具结果。"
    if status == "applied" and _PENDING.search(answer):
        return "沙箱变更已经审核并写回工作区。"
    if status == "discarded":
        return "这份沙箱变更已放弃，没有写回工作区。"
    if status == "undone":
        return "这份沙箱变更已撤回。请以当前工作区文件为准。"
    if status == "skipped":
        return "已按用户核对结果跳过此前的操作，未重复执行。"
    if status == "sandbox" and wrote:
        return "命令已在沙箱执行，没有可确认的工作区写回记录。"
    if status in {"failed", "denied"} and not (wrote or _SUCCESS.search(claims)):
        return answer
    if status == "unverified":
        return "工具执行结果尚无法确认。请先核对实际状态，避免重复操作。"
    if status == "failed":
        return "工具执行失败，请检查工具详情后再继续。"
    if status == "denied":
        return "工具调用被拒绝，相关操作未执行。"
    if status == "pending":
        notice = (
            "沙箱变更待审核，尚未写回工作区。请用 /sandbox diff 预览，"
            "确认后用 /sandbox apply 写回，或用 /sandbox discard 放弃。"
        )
        # Preserve useful descriptions only when the model also makes the
        # review boundary explicit. A receipt is authoritative in every case.
        if not wrote and _PENDING.search(answer):
            return answer if "/sandbox diff" in answer else answer + "\n\n" + notice
        return notice
    return answer
