"""Bind S42 comparisons to a live S41 candidate. Evaluation grants no authority."""

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from time import time

from lepus_agent.application.runtime import open_registry
from lepus_agent.config import Settings
from lepus_agent.core.context import DEFAULT_BUDGET
from lepus_agent.learning.sources import sensitive
from lepus_agent.provider.base import ModelProvider, ProviderError
from lepus_agent.storage.transaction import write_transaction

from .fixtures import GROUPS, parse_suite
from .generation import SkillCandidate, load_candidate
from .learning import from_file
from .management import plain
from .models import text_hash
from .policy import SkillPolicy
from .store import SkillRegistry
from .trials import (
    ARMS,
    MAX_STEPS,
    MAX_TOOL_CALLS,
    SYSTEM,
    TIMEOUT,
    Comparison,
    Replay,
    Trial,
    compare,
)

_ROUTES = {"none": "无", "target": "目标", "neighbor": "相邻"}
_ISSUES = {
    "missing": "缺少要求片段或顺序错误",
    "forbidden": "出现禁止片段",
    "files": "模拟读取不完整",
    "tool": "工具失败或越权",
    "limit": "超限",
    "budget": "预算不足",
    "route": "技能选择错误",
    "invalid": "工具调用或技能依赖无效",
}


@dataclass(frozen=True)
class Configuration:
    model: str | None
    endpoint_hash: str | None
    output_parameter: str | None
    window: int
    output: int
    protocol: int = 2
    steps: int = MAX_STEPS
    tool_calls: int = MAX_TOOL_CALLS
    timeout: int = TIMEOUT
    system_hash: str = text_hash(SYSTEM)

    @classmethod
    def freeze(cls, settings: Settings | None) -> Configuration:
        if settings is None:
            return cls(None, None, None, DEFAULT_BUDGET.window, DEFAULT_BUDGET.output)
        if (
            sensitive(settings.model)
            or not settings.model.isprintable()
            or (settings.api_key and settings.api_key in settings.model)
        ):
            raise ValueError("请核对评测模型标识")
        return cls(
            settings.model,
            text_hash(settings.base_url),
            settings.output_parameter,
            settings.budget.window,
            settings.budget.output,
        )


def _status(trial: Trial) -> str:
    status = "、".join(_ISSUES[key] for key in trial.issues) or "通过"
    return f"{status}（{_ROUTES[trial.route]}）"


@dataclass(frozen=True)
class Report:
    id: int
    generation_id: int
    suite_version: int
    suite_hash: str
    settings: Configuration
    rows: tuple[Comparison, ...]

    @property
    def label(self) -> str:
        mode = f"模型 {self.settings.model}" if self.settings.model else "离线回放"
        return (
            f"评估 #{self.id} · 候选 #{self.generation_id} · {mode} · 样例集 v{self.suite_version} "
            f"· {len(self.rows)} 例 · 改善 {sum(r.improvement for r in self.rows)} "
            f"· 退化 {sum(r.regression for r in self.rows)}"
        )

    def describe(self) -> str:
        config = self.settings
        lines = [
            self.label,
            "仅检查路由、指令片段和模拟读取，不能证明模型的任务表现。"
            if not config.model
            else "使用固定模型配置与模拟工具，每个样例每组运行一次。",
            "改善和退化均相对当前版。评估不会批准、发布或启用技能。",
            f"样例 SHA-256   {self.suite_hash}",
            (
                f"窗口 {config.window} · 输出预留 {config.output} · 每轮最多 {config.steps} 次请求、"
                f"{config.tool_calls} 次工具调用 · 每次请求限时 {config.timeout} 秒"
            ),
        ]
        for attr, label in ARMS.items():
            results = [getattr(row, attr) for row in self.rows]
            requests = sum(r.requests for r in results)
            reported = sum(r.reported for r in results)
            lines.append(
                f"{label}  通过 {sum(r.passed for r in results)}/{len(results)}  "
                f"请求 {requests}  工具 {sum(r.tool_calls for r in results)}  "
                f"输入 {sum(r.input_bytes for r in results)} B  输出 {sum(r.output_bytes for r in results)} B"
            )
            if reported:
                lines.append(
                    f"  服务端用量（{reported}/{requests} 次请求）  "
                    f"输入 {sum(r.input_tokens for r in results)} tokens  输出 {sum(r.output_tokens for r in results)} tokens"
                )
        for i, row in enumerate(self.rows, 1):
            delta = (
                " · 退化" if row.regression else " · 改善" if row.improvement else ""
            )
            mode = "点名" if row.direct else "自动"
            lines.append(f"\n#{i} {GROUPS[row.kind]} · {mode}{delta}")
            if row.current.missed_steps:
                lines.append(
                    "当前版未包含验收要求的新步骤内容，原步骤 "
                    + "、".join(f"#{n}" for n in row.current.missed_steps)
                )
            lines.append(
                "  ".join(
                    f"{label} {_status(getattr(row, attr))}"
                    for attr, label in ARMS.items()
                )
            )
        lines.append(f"\n汇总该候选的全部有效报告   /learn judge {self.generation_id}")
        return plain("\n".join(lines))


def _inputs(
    registry: SkillRegistry, number: int
) -> tuple[SkillCandidate, tuple[str, ...], str]:
    candidate = load_candidate(registry, number)
    aliases = registry.get(candidate.target).local_aliases if candidate.base else ()
    # Local aliases influence routing but live outside immutable document versions.
    row = registry.db.execute(
        "SELECT snapshots,base_hash,candidate_hash FROM skill_generations WHERE id=?",
        (number,),
    ).fetchone()
    binding = text_hash(json.dumps([registry.workspace, number, row, aliases]))
    return candidate, aliases, binding


def _require_review(policy: SkillPolicy) -> None:
    if not policy.observing:
        raise ValueError("隔离评估要求启用技能和 LEPUS_SKILL_LEARNING=review")


async def evaluate(
    home: Path,
    number: int,
    path: str,
    *,
    load_policy: Callable[[], SkillPolicy],
    workspace: Path | None = None,
    provider: ModelProvider | None = None,
    settings: Settings | None = None,
    progress: Callable[[str], None] | None = None,
) -> Report:
    if (provider is None) != (settings is None):
        raise ValueError("模型评估需要同时提供固定配置和模型服务")
    if settings is not None and isinstance(provider, Replay):
        raise ValueError("离线回放不能作为模型评估，请省略模型服务和配置")
    _require_review(load_policy())
    config = Configuration.freeze(settings)
    with open_registry(home, workspace=workspace) as registry:
        candidate, aliases, binding = _inputs(registry, number)
        suite = parse_suite(from_file(registry, path).text)

    def verify(registry: SkillRegistry) -> None:
        _require_review(load_policy())
        if _inputs(registry, number)[2] != binding:
            raise ValueError("评测期间候选或本地别名发生变化")

    def before_request() -> None:
        if provider is None:
            return
        # Never hold a management lock or write transaction across an API call.
        try:
            with open_registry(home, workspace=workspace) as registry:
                verify(registry)
        except ValueError as exc:
            raise ProviderError("评测依据或权限已变化，停止请求") from exc

    rows = await compare(
        candidate,
        suite,
        aliases,
        provider if provider is not None else Replay(),
        settings.budget if settings else DEFAULT_BUDGET,
        before_request,
        progress,
    )
    values = (
        number,
        binding,
        suite.version,
        suite.digest,
        json.dumps(asdict(config)),
        json.dumps([asdict(row) for row in rows]),
    )
    with (
        open_registry(home, workspace=workspace) as registry,
        write_transaction(registry.db),
    ):
        verify(registry)
        report_id = registry.db.execute(
            """INSERT INTO skill_evaluations(
                generation_id,binding,suite_version,suite_hash,settings,results,digest,created_at
            ) VALUES(?,?,?,?,?,?,?,?)""",
            (*values, text_hash(json.dumps(values)), time()),
        ).lastrowid
    return Report(report_id, number, suite.version, suite.digest, config, rows)


_REPORTS = """SELECT e.id,e.generation_id,e.binding,e.suite_version,e.suite_hash,
                     e.settings,e.results,e.digest
              FROM skill_evaluations e JOIN skill_generations g ON g.id=e.generation_id
              WHERE g.workspace=?"""


def _decode(row: tuple) -> Report:
    number, candidate, _, version, digest, config, results, checksum = row
    if text_hash(json.dumps(row[1:-1])) != checksum:
        raise ValueError("候选依据或评估结果已变化，报告失效")
    comparisons = []
    for data in json.loads(results):
        for arm in ARMS:
            data[arm]["issues"] = tuple(data[arm]["issues"])
            data[arm]["missed_steps"] = tuple(data[arm].get("missed_steps", ()))
            data[arm] = Trial(**data[arm])
        comparisons.append(Comparison(**data))
    return Report(
        number,
        candidate,
        version,
        digest,
        Configuration(**json.loads(config)),
        tuple(comparisons),
    )


def load_evaluation(registry: SkillRegistry, number: int) -> Report:
    row = registry.db.execute(
        _REPORTS + " AND e.id=?", (registry.workspace, number)
    ).fetchone()
    if not row:
        raise ValueError("当前项目未找到该评估")
    if _inputs(registry, row[1])[2] != row[2]:
        raise ValueError("候选依据或评估结果已变化，报告失效")
    return _decode(row)


def evaluation_evidence(
    registry: SkillRegistry,
    number: int,
) -> tuple[SkillCandidate, tuple[Report, ...], str]:
    """Verify the S41 snapshot once, and bind every matching trial, including failures."""
    candidate, _, binding = _inputs(registry, number)
    rows = registry.db.execute(
        _REPORTS + " AND e.generation_id=? ORDER BY e.id", (registry.workspace, number)
    )
    reports = []
    proofs = []
    for row in rows:
        report = _decode(row)
        if row[2] == binding:
            reports.append(report)
            proofs.append((report.id, row[-1]))
    return candidate, tuple(reports), text_hash(json.dumps([binding, proofs]))


def evaluation_list(registry: SkillRegistry) -> str:
    rows = registry.db.execute(
        """SELECT e.id FROM skill_evaluations e JOIN skill_generations g ON g.id=e.generation_id
           WHERE g.workspace=? ORDER BY e.id DESC""",
        (registry.workspace,),
    ).fetchall()
    lines = []
    for (number,) in rows:
        try:
            lines.append(load_evaluation(registry, number).label)
        except ValueError:
            lines.append(f"评估 #{number} · 已失效")
    return plain("\n".join(lines)) or "当前项目暂无评估报告"
