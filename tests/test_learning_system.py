"""Join facts, explicitly taught skills and demonstrated tools without sharing grants."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent import api
from lepus_agent.learning.inbox import describe_inbox
from lepus_agent.skills import SkillRegistry, generation, reviews
from lepus_agent.skills.proposals import proposals, show_proposal
from tests.test_general_tools import Scenario
from tests.test_workflow_learning import AUTO, FLOW, PRIVATE, QUERY

TOPIC = "交接日报"
STEPS = ["列出项目文件", "查看移交清单.md", "列出未结事项"]
FACT = "白桦项目的联系人是沈芳。"
PROMPT = FACT + TOPIC + "照这个惯例办：" + "，".join(STEPS) + "。"
TEACH = (
    "learn_procedure",
    {"topic": TOPIC, "steps": STEPS, "demonstrated_by": ["list_files", "read_file"]},
)
MEMORY = api.MemoryPolicy(
    write="auto", extraction=api.ExtractionConfig(format="json_object")
)
READ = api.MemoryPolicy(write="off")


class LearningSystemTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.work / ".lepus"
        self.scope = {"workspace": self.work, "home": self.home}
        (self.work / "移交清单.md").write_text(PRIVATE)
        self.approve = AsyncMock(return_value=True)
        self.policy = api.ToolPolicy(
            api.tool_grants("workspace,workflows"), confirm=self.approve
        )
        self.db = self.enterContext(api.open_state(self.home))
        self.registry = SkillRegistry(self.db, self.home, self.work)

    async def turn(self, session, prompt=QUERY, calls=FLOW, *, memory=READ):
        model = Scenario(*calls)
        await api.run_agent(
            prompt,
            model,
            **self.scope,
            session_id=session,
            policy=self.policy,
            skill_policy=AUTO,
            memory_policy=memory,
            max_steps=max(3, len(calls) + 1),
        )
        return model

    async def pair(self):
        await self.turn("morning")
        model = await self.turn("evening", PROMPT, (*FLOW, TEACH), memory=MEMORY)
        self.assertIn("核对流程依据", model.results[-1])

    async def fact(self):
        async def extract(messages, *, tools=()):
            rows = json.loads(messages[-1].content)["turns"]
            self.assertEqual([v["user"] for v in rows], [FACT])
            self.assertNotIn(PRIVATE, str(rows))
            return api.AssistantMessage(
                json.dumps({"title": "项目联系人", "summary": FACT})
            )

        await api.consolidate_memory(
            Mock(complete=extract), policy=MEMORY, **self.scope
        )
        [fact] = (await api.session_memory(**self.scope)).summaries
        return fact

    def inbox(self, **kw):
        return describe_inbox(self.registry, AUTO, tools=self.policy, **kw)

    async def test_task_feedback_holds_skill_and_workflow_but_keeps_independent_memory(
        self,
    ):
        await self.pair()
        [proposal] = proposals(self.registry)
        [flow] = api.suggest_workflows(**self.scope)
        task = api.read_task(number=2, **self.scope)
        api.record_task_feedback(2, "unhelpful", **self.scope)
        current = api.read_task(number=2, **self.scope)
        self.assertEqual(current.feedback, "unhelpful")
        self.assertEqual(
            (current.status, current.outcome, current.receipts),
            (task.status, task.outcome, task.receipts),
        )
        self.assertFalse(proposals(self.registry))
        [held] = proposals(self.registry, include_waiting=True)
        self.assertEqual(held.action, "hold")
        self.assertFalse(api.suggest_workflows(**self.scope))
        with self.assertRaises(ValueError):
            api.propose_workflow("handover", flow.tasks, authorized=True, **self.scope)
        self.assertIn(FACT, (await self.fact()).summary)
        self.assertNotIn(PRIVATE, self.inbox())
        api.record_task_feedback(2, None, **self.scope)
        [restored] = proposals(self.registry)
        self.assertEqual(restored.procedure, proposal.procedure)
        self.assertEqual(api.suggest_workflows(**self.scope), [flow])
        self.assertFalse(self.registry.list())

    async def test_task_ratings_cannot_create_permission_or_evidence(self):
        await api.run_agent(QUERY, Scenario(*FLOW), policy=self.policy, **self.scope)
        for rating in ("helpful", "helpful", "unhelpful", None, "helpful"):
            api.record_task_feedback(1, rating, **self.scope)
            self.assertEqual(api.read_task(number=1, **self.scope).feedback, rating)
        for number, rating in [
            (True, "helpful"),
            (0, None),
            (2, None),
            (1, "great"),
            (1, []),
        ]:
            with self.assertRaises(ValueError):
                api.record_task_feedback(number, rating, **self.scope)
        with self.assertRaises(ValueError):
            api.record_task_feedback(
                1, "unhelpful", home=self.home, workspace=self.work / "other"
            )
        self.assertEqual(api.list_tasks(**self.scope)[0].feedback, "helpful")
        for table in (
            "skill_observed_turns",
            "workflow_samples",
            "skill_usage",
            "memory_inbox",
        ):
            self.assertEqual(
                self.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0
            )

    async def test_model_identifies_a_repeat_and_each_domain_retains_its_own_consent(
        self,
    ):
        await self.pair()
        [proposal] = proposals(self.registry)
        self.assertEqual((proposal.action, proposal.procedure.topic), ("create", TOPIC))
        self.assertEqual(proposal.procedure.steps, tuple(STEPS))
        text = show_proposal(self.registry, proposal.procedure.key)
        self.assertIn("只读示范", text)
        self.assertIn("list_files → read_file", text)
        self.assertNotIn(PRIVATE, text)
        self.assertFalse(api.list_workflows(**self.scope))
        self.assertFalse(self.registry.list())
        [flow] = api.suggest_workflows(**self.scope)
        await self.turn(
            "propose",
            calls=(
                ("workflow_propose", {"name": "handover", "suggestion": flow.code}),
            ),
        )
        entry = await self.fact()
        full = self.inbox()
        compact = self.inbox(show_ids=False)
        for panel in (full, compact):
            self.assertNotIn("记忆候选", panel)
            for category in ("技能提案", "工作流候选"):
                self.assertIn(category, panel)
            for secret in (FACT, TOPIC, "移交清单.md", PRIVATE):
                self.assertNotIn(secret, panel)
        self.assertIn("morning · 第 1 轮", full)
        self.assertNotIn("morning", compact)
        self.assertNotIn(
            "工作流候选",
            describe_inbox(self.registry, AUTO, tools=api.ToolPolicy()),
        )
        [review] = reviews.pending(self.registry)
        reviews.decide(self.registry, review.code, "accept", policy=AUTO)
        skill = generation.generate(self.registry, proposal.procedure.key, policy=AUTO)
        self.assertIn(TOPIC, skill.document.source)
        self.assertNotIn(FACT, skill.document.source)
        self.assertNotIn(PRIVATE, skill.document.source)
        self.assertEqual(api.list_workflows(**self.scope)[0].state, "pending")
        self.assertFalse(api.active_workflows(**self.scope))
        self.assertFalse(self.registry.list())
        self.assertEqual((entry,), (await api.session_memory(**self.scope)).summaries)
        self.assertEqual(entry.summary, FACT)
        api.forget_summary(entry.id, **self.scope)
        self.assertFalse(reviews.accepted(self.registry))
        self.assertFalse(proposals(self.registry, include_waiting=True))
        self.assertEqual(api.list_workflows(**self.scope)[0].state, "invalid")
        with self.assertRaises(ValueError):
            generation.load_candidate(self.registry, skill.id)
        self.assertEqual(self.db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
        self.assertFalse(self.db.execute("PRAGMA foreign_key_check").fetchall())

    async def test_unsupported_claims_can_never_replace_an_independent_demonstration(
        self,
    ):
        await self.turn("unrelated", "清点同一清单里的待办")
        await self.turn("teaching", PROMPT, (*FLOW, TEACH))
        self.assertFalse(reviews.pending(self.registry))
        await self.turn("teaching")
        self.assertFalse(reviews.pending(self.registry))
        await self.turn("reversed", calls=tuple(reversed(FLOW)))
        self.assertFalse(reviews.pending(self.registry))
        await self.turn("other", calls=(*FLOW, ("read_file", {"path": "not-here"})))
        self.assertFalse(reviews.pending(self.registry))
        self.assertEqual(len(proposals(self.registry, include_waiting=True)), 1)
        await self.turn("valid")
        [pending] = reviews.pending(self.registry)
        await self.turn("valid", "验证失败。", ())
        self.assertFalse(reviews.pending(self.registry))
        with self.assertRaises(ValueError):
            reviews.decide(self.registry, pending.code, "accept", policy=AUTO)

    async def test_no_support_without_explicit_model_link_and_matching_prior_receipts(
        self,
    ):
        await self.turn("base")
        for i, (calls, mark) in enumerate(
            (
                (FLOW, {}),
                (FLOW, {"demonstrated_by": ["read_file", "list_files"]}),
                ((), {"demonstrated_by": ["list_files", "read_file"]}),
            )
        ):
            topic = TOPIC + str(i)
            await self.turn("topic" + str(i), QUERY + topic)
            lesson = ("learn_procedure", {"topic": topic, "steps": STEPS, **mark})
            await self.turn(
                "lesson" + str(i), PROMPT.replace(TOPIC, topic), (*calls, lesson)
            )
        self.assertEqual(len(proposals(self.registry, include_waiting=True)), 3)
        self.assertFalse(reviews.pending(self.registry))

    async def test_source_withdrawal_reaches_a_sandbox_tested_release(self):
        if not (await api.sandbox_status()).available:
            self.skipTest("需要断网沙箱")
        policy, request, _ = await self.new_skill_decision()
        plan = api.preview_skill_release(self.registry, request, policy=policy)
        api.publish_skill(self.registry, request, plan.confirmation, policy=policy)
        self.registry.set_enabled(plan.target, True, version=1)
        entry = await self.fact()
        [suggestion] = api.suggest_workflows(**self.scope)
        proposal = api.propose_workflow(
            "inspect", suggestion.tasks, authorized=True, **self.scope
        )
        api.review_workflow(proposal.number, approve=True, **self.scope)
        report = await api.evaluate_workflow(
            proposal.number, policy=self.policy, **self.scope
        )
        self.assertTrue(report.passed, report)
        self.assertEqual((report.baseline_calls, report.candidate_calls), (2, 1))
        release = api.publish_workflow(
            proposal.number, evaluation=report.number, approved=True, **self.scope
        )
        evidence = []

        async def apply(session, *calls):
            model = Scenario(*calls)

            async def complete(messages, *, tools):
                text = "\n".join(m.content or "" for m in messages)
                evidence.append(
                    (FACT in text, all(s in text for s in STEPS), PRIVATE in text)
                )
                return await model.complete(messages, tools=tools)

            await api.run_agent(
                "白桦项目的联系人是谁？请按交接日报检查未结事项。",
                Mock(complete=complete),
                **self.scope,
                session_id=session,
                memory_policy=READ,
                policy=self.policy,
                skill_policy=api.SkillPolicy(activation="auto", learning="auto"),
            )
            return model

        await apply(
            "replay",
            ("skill_view", {"ref": plan.target}),
            ("workflow_run", {"release": release.number}),
        )
        self.assertEqual(
            evidence, [(True, False, False), (True, True, False), (True, True, True)]
        )
        self.approve.assert_awaited_once()
        api.forget_summary(entry.id, **self.scope)
        self.assertFalse(api.active_workflows(**self.scope))
        final = await apply("future")
        self.assertEqual(evidence[-1], (False, False, False))
        self.assertNotIn("skill_view", final.names[0])
        self.assertNotIn("workflow_run", final.names[0])
        self.assertNotIn("workflow_propose", final.names[0])
        self.assertFalse(self.registry.list())
        self.assertFalse(reviews.pending(self.registry))

    async def new_skill_decision(self):
        await self.pair()
        [proposal] = api.skill_proposals(self.registry)
        [review] = api.pending_skill_reviews(self.registry)
        api.decide_skill_proposal(self.registry, review.code, "accept", policy=AUTO)
        new = api.generate_skill_candidate(
            self.registry, proposal.procedure.key, policy=AUTO
        )
        policy = api.SkillReleasePolicy(AUTO)
        decision = api.judge_skill_release(self.registry, new.id, policy=policy)
        self.assertEqual(decision.verdict, "review")
        return policy, f"decision/{decision.id}", new

    async def published_skill(self):
        policy, request, _ = await self.new_skill_decision()
        plan = api.preview_skill_release(self.registry, request, policy=policy)
        api.publish_skill(self.registry, request, plan.confirmation, policy=policy)
        item = self.registry.set_enabled(plan.target, True, version=1)
        return item, self.registry.resolve(plan.target)

    async def test_task_feedback_holds_released_procedure_until_cleared(self):
        item, approved = await self.published_skill()
        fact = await self.fact()
        api.record_task_feedback(2, "unhelpful", **self.scope)
        self.assertFalse(self.registry.list())
        held = self.registry.get(item.id)
        self.assertTrue(held.held)
        self.assertTrue(held.enabled)
        self.assertEqual(self.registry.feedback_sources(held.ref), (2,))
        from lepus_agent.skills.retrieval import search_skills, unique_label

        self.assertFalse(search_skills(self.registry, item.name))
        self.assertIsNone(unique_label(self.registry, item.name))
        self.assertFalse(list(self.registry.lessons()))
        model = Mock(complete=AsyncMock(return_value=api.AssistantMessage("不应请求")))
        with self.assertRaisesRegex(ValueError, "示范"):
            await api.run_agent(
                f"${item.ref} 整理任务",
                model,
                **self.scope,
                policy=self.policy,
                skill_policy=AUTO,
            )
        model.complete.assert_not_awaited()
        self.assertFalse(self.registry.still_authorized(approved, item.revocations))
        with self.assertRaisesRegex(ValueError, "示范"):
            self.registry.resolve(item.ref)
        with self.assertRaisesRegex(ValueError, "示范"):
            self.registry.set_enabled(item.ref, True, version=1)
        self.assertEqual(self.registry.snapshot(item.id), approved)
        self.assertEqual((await api.session_memory(**self.scope)).summaries[0], fact)
        self.registry.rebuild_index()
        api.record_task_feedback(2, None, **self.scope)
        self.assertEqual(self.registry.resolve(item.ref), approved)
        self.assertEqual(self.registry.list(), [item])
        self.assertFalse(self.registry.feedback_sources(held.ref))
        self.assertTrue(search_skills(self.registry, item.name))

    async def test_task_impact_exposes_links_without_copying_the_source(self):
        item, _ = await self.published_skill()
        [flow] = api.suggest_workflows(**self.scope)
        plan = api.propose_workflow(
            "handover", flow.tasks, authorized=True, **self.scope
        )
        impact = api.task_learning_impact(2, **self.scope)
        self.assertTrue(impact.summary_pending)
        self.assertIsNone(impact.summary_id)
        self.assertFalse(impact.held)
        self.assertEqual(impact.skills, ((item.ref, 1),))
        self.assertEqual(impact.workflows, (plan.number,))
        self.assertEqual(impact.related_tasks, (2,))
        self.assertFalse(api.task_learning_impact(1, **self.scope).summary_pending)
        fact = await self.fact()
        api.record_task_feedback(2, "unhelpful", **self.scope)
        after = api.task_learning_impact(2, **self.scope)
        self.assertFalse(after.summary_pending)
        self.assertEqual(after.summary_id, fact.id)
        self.assertEqual(after.feedback, "unhelpful")
        self.assertTrue(after.held)
        self.assertEqual(after.skills, impact.skills)
        self.assertEqual(after.workflows, impact.workflows)
        for label in (FACT, PRIVATE, TOPIC, "morning", "evening", STEPS[1]):
            self.assertNotIn(label, repr(after))
        with self.assertRaises(ValueError):
            api.task_learning_impact(2, home=self.home, workspace=self.work / "other")
        for invalid in (None, True, 0, 500, 1 << 65):
            with self.assertRaises(ValueError):
                api.task_learning_impact(invalid, **self.scope)

    async def test_task_impact_includes_flows_derived_via_loaded_skill(self):
        item, _ = await self.published_skill()
        await self.turn("before", f"${item.ref} 准备交接清单")
        await self.turn("after", f"${item.ref} 整理交接清单")
        candidate = api.propose_workflow(
            "by-skill", (3, 4), authorized=True, **self.scope
        )
        impact = api.task_learning_impact(2, **self.scope)
        self.assertEqual(impact.workflows, (candidate.number,))
        api.record_task_feedback(2, "unhelpful", **self.scope)
        self.assertTrue(api.task_learning_impact(3, **self.scope).held)
        self.assertEqual(api.list_workflows(**self.scope)[0].state, "invalid")
        api.record_task_feedback(2, None, **self.scope)
        self.assertEqual(api.list_workflows(**self.scope)[0].state, "pending")
        self.assertIsNone(api.task_learning_impact(4, **self.scope).feedback)

    async def test_hold_neither_rates_consumers_nor_overrides_explicit_disable(self):
        item, approved = await self.published_skill()
        await self.turn("consumer", f"${item.ref} 今日任务", ())
        api.record_task_feedback(3, "unhelpful", **self.scope)
        self.assertEqual(self.registry.resolve(item.ref), approved)
        for number in (1, 2):
            api.record_task_feedback(number, "unhelpful", **self.scope)
        api.record_task_feedback(2, "helpful", **self.scope)
        with self.assertRaises(ValueError):
            self.registry.resolve(item.ref)
        self.registry.set_enabled(item.ref, False, version=1)
        api.record_task_feedback(1, None, **self.scope)
        self.assertFalse(self.registry.get(item.id).enabled)
        self.assertFalse(self.registry.list())
        self.assertFalse(self.registry.get(item.id).held)

    async def test_task_feedback_cannot_revive_forgotten_source(self):
        item, _ = await self.published_skill()
        fact = await self.fact()
        api.record_task_feedback(2, "unhelpful", **self.scope)
        api.forget_summary(fact.id, **self.scope)
        api.record_task_feedback(2, None, **self.scope)
        self.assertFalse(self.registry.list())
        with self.assertRaises(ValueError):
            self.registry.set_enabled(item.ref, True, version=1)

    async def test_user_can_publish_and_reuse_the_exact_reviewed_procedure(self):
        policy, request, new = await self.new_skill_decision()
        plan = api.preview_skill_release(self.registry, request, policy=policy)
        self.assertIn(request, plan.describe())
        self.assertIn(new.document.source, plan.details)
        self.assertNotIn(PRIVATE, plan.details)
        self.assertNotIn(FACT, plan.details)
        self.assertFalse(self.registry.list())
        self.assertFalse(self.db.execute("SELECT * FROM skill_candidates").fetchall())
        with self.assertRaises(ValueError):
            api.publish_skill(self.registry, request, "wrong", policy=policy)
        api.publish_skill(self.registry, request, plan.confirmation, policy=policy)
        again = api.publish_skill(
            self.registry, request, plan.confirmation, policy=policy
        )
        self.assertIn("未重复", again)
        [item] = self.registry.list(include_disabled=True)
        self.assertEqual(
            (item.enabled, item.owner, item.origin), (False, "user", "learned")
        )
        self.assertEqual(item.content_hash, new.document.content_hash)
        self.assertEqual(
            {v[0] for v in self.db.execute("SELECT turn_id FROM skill_draft_turns")},
            set(new.proposals[0].sources),
        )
        self.assertEqual(len(new.proposals[0].sources), 2)
        self.registry.set_enabled(item.ref, True, version=1)
        model = Mock(
            complete=AsyncMock(return_value=api.AssistantMessage("已按步骤核对"))
        )
        await api.run_agent(
            f"${item.ref} 准备报告",
            model,
            policy=self.policy,
            skill_policy=AUTO,
            memory_policy=READ,
            session_id="new",
            **self.scope,
        )
        context = model.complete.await_args.args[0][0].content
        for step in STEPS:
            self.assertIn(step, context)
        self.assertNotIn(FACT, context)
        entry = await self.fact()
        api.forget_summary(entry.id, **self.scope)
        self.assertFalse(self.registry.list())
        with self.assertRaises(ValueError):
            api.publish_skill(self.registry, request, plan.confirmation, policy=policy)
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(), [])

    async def test_new_evaluation_in_an_explicit_workspace_invalidates_preview(self):
        policy, request, new = await self.new_skill_decision()
        previous = api.preview_skill_release(self.registry, request, policy=policy)
        fixture = Path(__file__).parent / "fixtures" / "skill-evaluation.json"
        suite = json.loads(fixture.read_text())
        for case in suite["cases"]:
            if case["kind"] in {"trigger", "history", "holdout"}:
                case["prompt"] = f"请按交接日报处理{case['kind']}。"
                case["require"] = STEPS
                case.pop("files", None)
        path = self.work / "checks.json"
        path.write_text(json.dumps(suite))
        report = await api.evaluate_skill_candidate(
            self.home, new.id, path.name, workspace=self.work, load_policy=lambda: AUTO
        )
        self.assertEqual(len(report.rows), len(suite["cases"]))
        with self.assertRaises(ValueError):
            api.publish_skill(
                self.registry, request, previous.confirmation, policy=policy
            )
        decision = api.judge_skill_release(self.registry, new.id, policy=policy)
        self.assertEqual(decision.reports, (report.id,))
        self.assertNotEqual(request, f"decision/{decision.id}")
        self.assertFalse(self.registry.list(include_disabled=True))

    async def test_a_natural_request_can_select_the_taught_topic_without_a_slug(self):
        policy, request, _ = await self.new_skill_decision()
        plan = api.preview_skill_release(self.registry, request, policy=policy)
        api.publish_skill(self.registry, request, plan.confirmation, policy=policy)
        [item] = self.registry.list(include_disabled=True)
        self.registry.set_enabled(item.ref, True, version=1)
        model = Scenario(("skill_view", {"ref": item.ref}))
        await api.run_agent(
            "白桦项目今晚要交付，麻烦帮忙准备交接日报并给每位接班的同事也发一份草稿。",
            model,
            policy=self.policy,
            skill_policy=api.SkillPolicy(activation="auto"),
            session_id="new",
            **self.scope,
        )
        [selection] = model.results
        self.assertIn(item.ref, selection)
        self.assertNotIn(FACT, selection)
        self.assertNotIn(PRIVATE, selection)

    async def test_confirmation_expires_when_policy_or_demonstration_changes(self):
        policy, request, _ = await self.new_skill_decision()
        plan = api.preview_skill_release(self.registry, request, policy=policy)
        with self.assertRaises(ValueError):
            api.publish_skill(
                self.registry,
                request,
                plan.confirmation,
                policy=api.SkillReleasePolicy(AUTO, read_file=api.Permission.DENY),
            )
        await self.turn("morning", "验证失败。", ())
        with self.assertRaises(ValueError):
            api.publish_skill(self.registry, request, plan.confirmation, policy=policy)
        self.assertFalse(self.registry.list(include_disabled=True))
        self.assertFalse(self.db.execute("SELECT * FROM skill_candidates").fetchall())
