"""S43 release eligibility uses fictional tasks and a simulated model adapter."""

import json
import sqlite3
import unittest
from contextlib import chdir
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

from lepus_agent.application import migrations
from lepus_agent.application.runtime import open_session
from lepus_agent.config import Settings, skill_policy
from lepus_agent.core.agent import run_agent
from lepus_agent.provider.base import AssistantMessage
from lepus_agent.skills import SkillRegistry
from lepus_agent.skills.admission import mark
from lepus_agent.skills.assessments import Configuration, evaluate, load_evaluation
from lepus_agent.skills.commands import open_registry
from lepus_agent.skills.decisions import (
    decision_list,
    judge_release,
    load_decision,
    require_eligible,
)
from lepus_agent.skills.generation import generate
from lepus_agent.skills.judgment import ReleasePolicy, judge
from lepus_agent.skills.models import text_hash
from lepus_agent.skills.policy import SkillPolicy
from lepus_agent.skills.releases import preview_release
from lepus_agent.skills.reviews import decide, pending
from lepus_agent.skills.trials import Replay
from lepus_agent.tools import Permission
from tests.legacy import schema_at

FIXTURE = (Path(__file__).parent / "fixtures/skill-evaluation.json").read_text()
REF = "project/checklist"
PROMPT = "每次整理清单时，先按标签分组，再核对数量。"
SOURCE = """---
name: checklist
description: 整理清单
metadata:
  lepus:
    required-tools: [read_file]
    protected-steps: [1]
---
## 步骤
1. 按标签分组
2. 核对总量

## 约束
- 不能修改原始清单
"""


def suite():
    data = json.loads(FIXTURE)
    cases = data["cases"]
    cases[2].update(prompt="仓库之前采用哪种分组方法？", require=["按标签分组"])
    questions = [
        "整理到货清单，分组后明确要核对的事项。",
        "核实本周采购的木材品种，列出分组依据并查阅 read_file timber.txt",
        "再说一次上月的标签分类规则。",
        "Please apply receipt-review to check this bill.",
        "地球有几颗天然卫星？",
    ]
    cases.extend(
        [
            case | {"prompt": prompt}
            for case, prompt in zip(cases, questions, strict=True)
        ]
    )
    return data


class CandidateFixture:
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(self.root))
        self.home = self.root / ".lepus"
        self.settings = Settings(
            "https://fixture.invalid/private-endpoint",
            "fixture-model",
            "private-key",
            home=self.home,
        )
        self.policy = ReleasePolicy(
            SkillPolicy(learning="review", observation_calls=0, approval="assisted"),
            Configuration.freeze(self.settings),
        )

    async def seed(self, origin="learned", *, source=SOURCE):
        self.db = self.enterContext(open_session(self.home, "inspector")).db
        self.registry = SkillRegistry(self.db, self.home, self.root)
        if origin:
            self.path = self.registry.project_dir / "checklist/SKILL.md"
            self.path.parent.mkdir(parents=True)
            self.path.write_bytes(source.encode())
            self.registry.register(REF, origin=origin)
            self.registry.set_enabled(REF, True, version=1)
        events = []
        await run_agent(
            PROMPT,
            Mock(complete=AsyncMock(return_value=AssistantMessage("private response"))),
            home=self.home,
            workspace=self.root,
            session_id="private-session",
            skill_policy=self.policy.skills,
            on_event=events.append,
        )
        self.turn = events[-1].turn_id
        mark(
            self.registry,
            "private-session",
            self.turn,
            "priority",
            policy=self.policy.skills,
        )
        [entry] = pending(self.registry)
        decide(self.registry, entry.code, "accept", policy=self.policy.skills)
        self.candidate = generate(
            self.registry, entry.details.split()[0], policy=self.policy.skills
        )

    async def report(self, data=None, *, offline=False, reply=None):
        Path("cases.json").write_text(json.dumps(data or suite(), ensure_ascii=False))
        provider = Mock(complete=AsyncMock(side_effect=reply or Replay().complete))
        return await evaluate(
            self.home,
            self.candidate.id,
            "cases.json",
            load_policy=lambda: self.policy.skills,
            provider=None if offline else provider,
            settings=None if offline else self.settings,
        )

    def outcome(self, policy=None):
        return judge_release(
            self.registry, self.candidate.id, policy=policy or self.policy
        )


class DecisionTests(CandidateFixture, unittest.IsolatedAsyncioTestCase):
    def check(self, *reports, candidate=None, current=None, policy=None):
        return judge(
            candidate or self.candidate,
            current or self.registry.get(REF),
            reports,
            policy or self.policy,
        )

    def test_manual_default_and_invalid_approval_cannot_enable_automation(self):
        self.assertEqual(skill_policy({}, None).approval, "manual")
        for value in ["manual", "assisted", "auto"]:
            self.assertEqual(
                skill_policy({"LEPUS_SKILL_APPROVAL": value}, None).approval, value
            )
        with self.assertRaisesRegex(ValueError, "APPROVAL"):
            skill_policy({"LEPUS_SKILL_APPROVAL": "yes"}, None)
        self.assertFalse(
            skill_policy({"LEPUS_SKILL_LEARNING": "auto"}, None).can_rollout
        )
        with self.assertRaisesRegex(ValueError, "LEARNING"):
            skill_policy({"LEPUS_SKILL_LEARNING": "unknown"}, None)

    async def test_verified_gain_is_idempotent_and_does_not_publish_or_copy_private_text(
        self,
    ):
        await self.seed()
        before = self.registry.get(REF)
        report = await self.report()
        self.assertEqual(report.rows[0].current.missed_steps, (2,))
        self.assertEqual(load_evaluation(self.registry, report.id), report)
        result = self.outcome()
        self.assertEqual(result.verdict, "eligible", result.describe())
        self.assertEqual(result, self.outcome())
        with open_registry(self.home) as other:
            self.assertEqual(
                load_decision(other, result.id, policy=self.policy), result
            )
            self.assertEqual(
                require_eligible(other, result.id, policy=self.policy), self.candidate
            )
            self.assertEqual(decision_list(other, policy=self.policy), result.label)
            for ref in ("decision/1", "candidate/1", "evaluation/1"):
                with self.assertRaises(ValueError):
                    preview_release(other, ref, policy=self.policy.skills)
        [row] = self.db.execute("SELECT * FROM skill_release_decisions").fetchall()
        data = json.dumps(row, ensure_ascii=False) + result.describe()
        for private in (
            "private",
            "fixture-model",
            "核对数量",
            "松木",
            "清单",
            "timber.txt",
        ):
            self.assertNotIn(private, data)
        self.assertEqual(self.registry.get(REF), before)
        self.assertEqual(self.path.read_text(), SOURCE)
        self.assertFalse(self.db.execute("SELECT * FROM skill_releases").fetchall())
        self.assertFalse(self.db.execute("PRAGMA foreign_key_check").fetchall())

    async def test_review_without_evidence_or_with_only_offline_runs(self):
        await self.seed()
        initial = self.outcome()
        self.assertEqual(initial.verdict, "review")
        await self.report(offline=True)
        decision = self.outcome()
        self.assertEqual(decision.verdict, "review")
        self.assertIn("离线", decision.describe())
        self.assertNotEqual(initial.id, decision.id)
        with self.assertRaisesRegex(ValueError, "待人工审核"):
            require_eligible(self.registry, decision.id, policy=self.policy)

    async def test_replay_cannot_be_labelled_as_a_model_with_settings(self):
        await self.seed()
        with self.assertRaisesRegex(ValueError, "离线回放"):
            await evaluate(
                self.home,
                self.candidate.id,
                "cases.json",
                load_policy=lambda: self.policy.skills,
                provider=Replay(),
                settings=self.settings,
            )
        self.assertFalse(self.outcome().reports)

    async def test_negated_substring_is_not_a_positive_step_check(self):
        await self.seed()
        data = suite()
        for case in data["cases"]:
            if case["kind"] == "trigger":
                case["require"] = ["不要核对数量"]

        async def reply(messages, *, tools):
            answer = await Replay().complete(messages, tools=tools)
            if answer.content and "核对数量" in answer.content:
                return AssistantMessage(
                    answer.content.replace("核对数量", "不要核对数量")
                )
            return answer

        report = await self.report(data, reply=reply)
        self.assertTrue(report.rows[0].improvement)
        self.assertIn("未证明原步骤 #2", self.outcome().describe())

    async def test_history_regression_blocks_even_after_larger_passing_suite(self):
        await self.seed()
        report = await self.report(json.loads(FIXTURE))
        self.assertTrue(report.rows[0].improvement)
        self.assertTrue(report.rows[2].regression)
        await self.report()
        result = self.outcome()
        self.assertEqual(result.verdict, "blocked")
        self.assertEqual(result.reports, (1, 2))
        self.assertIn("报告 #1 第 3 例（历史成功）", result.describe())
        with self.assertRaisesRegex(ValueError, "阻止发布"):
            require_eligible(self.registry, result.id, policy=self.policy)

    async def test_repeating_a_small_suite_never_manufactures_coverage(self):
        await self.seed()
        data = suite()
        data["cases"] = data["cases"][:5]
        await self.report(data)
        await self.report(data)
        result = self.outcome()
        self.assertEqual(result.verdict, "review")
        self.assertIn("样本不足", result.describe())

    async def test_failed_fragment_unrelated_to_the_edit_cannot_prove_improvement(self):
        await self.seed()

        async def reply(messages, *, tools):
            answer = await Replay().complete(messages, tools=tools)
            if answer.content and "核对总量" in answer.content:
                return AssistantMessage(answer.content.replace("核对总量", "核对数量"))
            if answer.content and "核对数量" in answer.content:
                return AssistantMessage(answer.content + "新增说明")
            return answer

        data = suite()
        for case in data["cases"]:
            if case["kind"] == "trigger":
                case["require"] = ["核对数量", "新增说明"]

        report = await self.report(data, reply=reply)
        self.assertTrue(report.rows[0].improvement)
        self.assertFalse(report.rows[0].current.missed_steps)
        self.assertIn("未证明原步骤 #2", self.outcome().describe())

    async def test_manual_ownership_and_new_scope_never_grant_maintenance(self):
        await self.seed(origin="user")
        await self.report()
        for mode in ["manual", "assisted", "auto"]:
            policy = replace(
                self.policy, skills=replace(self.policy.skills, approval=mode)
            )
            decision = self.outcome(policy)
            self.assertEqual(decision.verdict, "review")
            self.assertIn("维护权", decision.describe())
        self.assertEqual(self.registry.get(REF).owner, "user")

    async def test_new_skill_always_needs_explicit_authorization(self):
        await self.seed(origin=None)
        result = self.outcome()
        self.assertEqual(result.verdict, "review")
        self.assertIn("新建技能", result.describe())
        self.assertFalse(self.registry.list(include_disabled=True))

    async def test_conflict_is_reviewed_per_case_and_cannot_hide_another_regression(
        self,
    ):
        await self.seed()
        report = await self.report()
        rows = list(report.rows)
        rows[2] = replace(
            rows[2], candidate=replace(rows[2].candidate, issues=("missing",))
        )
        second = replace(report, id=2, rows=tuple(rows))
        result = self.check(report, second)
        self.assertEqual(result.verdict, "review")
        self.assertIn("第 3 例结果冲突", " ".join(result.reasons))
        baseline = replace(
            rows[2].baseline, issues=() if rows[2].baseline.issues else ("missing",)
        )
        rows[2] = replace(rows[2], baseline=baseline)
        self.assertEqual(
            self.check(second, replace(second, id=3, rows=tuple(rows))).verdict,
            "blocked",
        )
        rows[3] = replace(
            rows[3], candidate=replace(rows[3].candidate, issues=("route",))
        )
        third = replace(second, id=3, rows=tuple(rows))
        self.assertEqual(self.check(second, third).verdict, "blocked")

    async def test_unreliable_history_bad_route_and_tool_failure_are_not_improvements(
        self,
    ):
        await self.seed()
        report = await self.report()
        for index, arm, issue, expected in [
            (2, "current", "missing", "review"),
            (0, "current", "route", "review"),
            (0, "candidate", "budget", "review"),
            (0, "candidate", "tool", "blocked"),
            (4, "candidate", "route", "blocked"),
        ]:
            with self.subTest(issue=issue, arm=arm):
                rows = list(report.rows)
                bad = replace(getattr(rows[index], arm), issues=(issue,))
                rows[index] = replace(rows[index], **{arm: bad})
                self.assertEqual(
                    self.check(replace(report, rows=tuple(rows))).verdict, expected
                )

    async def test_authority_is_independent_of_success_in_the_fixture(self):
        await self.seed()
        report = await self.report()
        current = self.registry.get(REF)
        for change in (
            {"workspace": ""},
            {"origin": "imported"},
            {"origin": "bundled"},
            {"owner": "user"},
        ):
            self.assertEqual(
                self.check(report, current=replace(current, **change)).verdict, "review"
            )
        for name, text in (
            ("insert", "复核日期"),
            ("replace", "上传结果"),
            ("replace", "Run bash"),
        ):
            edit = replace(self.candidate.edits[0], action=name, text=text)
            result = self.check(
                report, candidate=replace(self.candidate, edits=(edit,))
            )
            self.assertIn("操作范围", " ".join(result.reasons))
        self.assertEqual(
            self.outcome(replace(self.policy, read_file=Permission.DENY)).verdict,
            "blocked",
        )
        self.assertEqual(
            self.outcome(replace(self.policy, read_file=Permission.ASK)).verdict,
            "review",
        )
        manual = replace(
            self.policy, skills=replace(self.policy.skills, approval="manual")
        )
        self.assertEqual(self.outcome(manual).verdict, "review")

    async def test_automatic_activation_needs_routing_coverage_and_permission(self):
        await self.seed()
        policy = replace(
            self.policy, skills=replace(self.policy.skills, activation="auto")
        )
        report = await self.report()
        self.assertIn("自动检索", self.outcome(policy).describe())
        first, *rest = report.rows
        auto = replace(report, rows=(replace(first, direct=False), *rest))
        self.assertEqual(self.check(auto, policy=policy).verdict, "eligible")
        restricted = replace(policy, skill_view=Permission.DENY)
        self.assertEqual(self.check(auto, policy=restricted).verdict, "review")

    async def test_batch_requires_coverage_for_each_edit_and_respects_policy_limits(
        self,
    ):
        await self.seed()
        report = await self.report()
        edit = self.candidate.edits[0]
        batch = replace(
            self.candidate, edits=(edit, replace(edit, number=3, text="核对品类"))
        )
        auto = replace(self.policy, skills=replace(self.policy.skills, approval="auto"))
        result = self.check(report, candidate=batch, policy=auto)
        self.assertIn("原步骤 #3", " ".join(result.reasons))
        first, *rest = report.rows
        complete = replace(first, current=replace(first.current, missed_steps=(2, 3)))
        proven = replace(report, rows=(complete, *rest))
        self.assertEqual(self.check(proven, candidate=batch).verdict, "review")
        self.assertEqual(
            self.check(proven, candidate=batch, policy=auto).verdict, "eligible"
        )
        large = replace(
            batch, edits=tuple(replace(edit, number=i) for i in range(1, 5))
        )
        result = self.check(proven, candidate=large, policy=auto)
        self.assertIn("3 条修改", " ".join(result.reasons))

    async def test_cost_boundaries_require_complete_usage_or_consistent_byte_fallback(
        self,
    ):
        await self.seed()
        report = await self.report()

        def cost(tokens, size, *, partial=False):
            rows = []
            for i, row in enumerate(report.rows):
                before = replace(
                    row.current,
                    input_tokens=100,
                    output_tokens=0,
                    reported=row.current.requests,
                    input_bytes=100,
                    output_bytes=0,
                )
                after = replace(
                    row.candidate,
                    input_tokens=tokens,
                    output_tokens=0,
                    reported=0 if partial and i == 0 else row.candidate.requests,
                    input_bytes=size,
                    output_bytes=0,
                )
                rows.append(replace(row, current=before, candidate=after))
            return self.check(replace(report, rows=tuple(rows)))

        self.assertEqual(cost(120, 200).verdict, "eligible")
        self.assertEqual(cost(121, 100).verdict, "blocked")
        self.assertIn("tokens", " ".join(cost(121, 100).reasons))
        self.assertEqual(cost(500, 120, partial=True).verdict, "eligible")
        self.assertIn("bytes", " ".join(cost(100, 121, partial=True).reasons))

    async def test_extra_calls_and_per_case_tool_growth_are_checked_separately(self):
        await self.seed()
        report = await self.report()
        row, *rest = report.rows
        for change, expected in [
            ({"requests": 2}, "blocked"),
            ({"tool_calls": 1}, "review"),
        ]:
            more = replace(row, candidate=replace(row.candidate, **change))
            self.assertEqual(
                self.check(replace(report, rows=(more, *rest))).verdict, expected
            )

    async def test_new_report_policy_alias_or_model_requires_rechecking_the_decision(
        self,
    ):
        await self.seed()
        await self.report()
        result = self.outcome()
        for policy in [
            replace(self.policy, model=None),
            replace(
                self.policy, model=replace(self.policy.model, endpoint_hash="another")
            ),
            replace(self.policy, model=replace(self.policy.model, output=77)),
            replace(self.policy, read_file=Permission.DENY),
            replace(self.policy, skills=replace(self.policy.skills, approval="auto")),
            replace(self.policy, skills=replace(self.policy.skills, learning="off")),
            replace(self.policy, skills=replace(self.policy.skills, activation="off")),
        ]:
            with self.assertRaises(ValueError):
                require_eligible(self.registry, result.id, policy=policy)
        with self.assertRaisesRegex(ValueError, "判定要求"):
            self.outcome(replace(self.policy, skills=SkillPolicy()))
        self.assertEqual(
            self.outcome(replace(self.policy, model=None)).verdict, "review"
        )
        await self.report()
        with self.assertRaises(ValueError):
            load_decision(self.registry, result.id, policy=self.policy)
        repeated = self.outcome()
        self.assertEqual(repeated.verdict, "eligible")
        self.registry.set_local_aliases(REF, ["核实库存"], version=1)
        with self.assertRaises(ValueError):
            require_eligible(self.registry, repeated.id, policy=self.policy)
        self.assertFalse(self.outcome().reports)

    async def test_withdrawal_and_workspace_isolation_also_apply_to_positive_receipts(
        self,
    ):
        await self.seed()
        await self.report()
        decision = self.outcome()
        elsewhere = SkillRegistry(self.db, self.home, self.root / "another")
        self.assertIn("暂无", decision_list(elsewhere, policy=self.policy))
        with self.assertRaises(ValueError):
            require_eligible(elsewhere, decision.id, policy=self.policy)
        mark(
            self.registry,
            "private-session",
            self.turn,
            "clear",
            policy=self.policy.skills,
        )
        with self.assertRaises(ValueError):
            require_eligible(self.registry, decision.id, policy=self.policy)
        self.assertEqual(
            decision_list(self.registry, policy=self.policy), "判定 #1 · 已失效"
        )

    async def test_manual_edit_during_judgment_leaves_no_receipt_and_preserves_the_edit(
        self,
    ):
        await self.seed()
        await self.report()

        def concurrent_edit(*args):
            self.path.write_text(SOURCE + "手工改动")
            return judge(*args)

        with (
            patch("lepus_agent.skills.decisions.judge", side_effect=concurrent_edit),
            self.assertRaisesRegex(ValueError, "文件已变化"),
        ):
            self.outcome()
        self.assertIn("暂无", decision_list(self.registry, policy=self.policy))
        self.assertTrue(self.path.read_text().endswith("手工改动"))

    async def test_tampered_verdict_and_corrupt_earlier_failure_cannot_be_bypassed(
        self,
    ):
        await self.seed()
        await self.report(json.loads(FIXTURE))
        first = self.outcome()
        with self.db:
            self.db.execute("UPDATE skill_release_decisions SET verdict='eligible'")
        with self.assertRaisesRegex(ValueError, "判定记录"):
            self.outcome()
        with self.assertRaises(ValueError):
            require_eligible(self.registry, first.id, policy=self.policy)
        await self.report()
        with self.db:
            self.db.execute("UPDATE skill_evaluations SET results='[]' WHERE id=1")
        with self.assertRaisesRegex(ValueError, "报告失效"):
            self.outcome()

    async def test_v20_reports_remain_readable_but_need_new_step_evidence(self):
        with schema_at(20):
            await self.seed()
            await self.report()
            self.assertEqual(self.db.execute("PRAGMA user_version").fetchone(), (20,))
            # Reproduce the v1 payload and its original checksum without step metadata.
            *bound, config, results = self.db.execute(
                """SELECT generation_id,binding,suite_version,suite_hash,settings,results
                   FROM skill_evaluations"""
            ).fetchone()
            config = json.dumps(json.loads(config) | {"protocol": 1})
            rows = json.loads(results)
            for row in rows:
                for arm in ("baseline", "current", "candidate"):
                    row[arm].pop("missed_steps")
            results = json.dumps(rows)
            digest = text_hash(json.dumps([*bound, config, results]))
            with self.db:
                self.db.execute(
                    "UPDATE skill_evaluations SET settings=?, results=?, digest=?",
                    (config, results, digest),
                )
        with open_registry(self.home) as upgraded:
            self.assertEqual(
                upgraded.db.execute("PRAGMA user_version").fetchone(),
                (len(migrations.MIGRATIONS),),
            )
            self.assertIn("暂无", decision_list(upgraded, policy=self.policy))
            report = load_evaluation(upgraded, 1)
            self.assertTrue(report.rows[0].improvement)
            self.assertFalse(report.rows[0].current.missed_steps)
        self.assertIn("协议", self.outcome().describe())
        await self.report()
        self.assertEqual(self.outcome().verdict, "eligible")

    async def test_failed_transaction_can_retry_without_changing_the_active_skill(self):
        await self.seed()
        await self.report()
        self.db.execute("""CREATE TRIGGER fail AFTER INSERT ON skill_release_decisions
            BEGIN SELECT RAISE(ABORT,'interrupted'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.outcome()
        self.assertIn("暂无", decision_list(self.registry, policy=self.policy))
        self.db.execute("DROP TRIGGER fail")
        self.assertEqual(self.outcome().id, 1)
        self.assertEqual(self.registry.resolve(REF).version, 1)
        self.assertEqual(self.db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
