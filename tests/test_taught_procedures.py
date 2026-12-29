"""Model-selected evidence must survive a real round trip through the public Agent."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent import api
from lepus_agent.application.runtime import open_session
from lepus_agent.skills import SkillRegistry, admission, generation, reviews
from lepus_agent.skills.edits import rule_parts
from lepus_agent.skills.proposals import proposals, show_proposal
from lepus_agent.tools import ToolCall, ToolPolicy

AUTO = api.SkillPolicy(learning="auto", observation_calls=0)
TOPIC = "交接日报"
STEPS = ("对照排班表", "列出未结工单", "标出下一班负责人")
REQUEST = "咱们的交接日报就按这个惯例办：对照排班表，列出未结工单，标出下一班负责人。"


def teach(topic=TOPIC, steps=STEPS, *, name="learn_procedure", call_id="learn"):
    args = json.dumps({"topic": topic, "steps": steps}, ensure_ascii=False)
    return api.AssistantMessage(tool_calls=(ToolCall(call_id, name, args),))


class TaughtProcedureTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / ".lepus"
        self.db = self.enterContext(open_session(self.home, "inspector")).db
        self.registry = SkillRegistry(self.db, self.home, self.root)
        self.complete = AsyncMock()
        self.events = []

    async def turn(
        self, prompt=REQUEST, *, session="work", replies=None, mode=AUTO, **kwargs
    ):
        self.complete.reset_mock()
        self.complete.side_effect = replies or [teach(), api.AssistantMessage("已理解")]
        self.events.clear()
        return await api.run_agent(
            prompt,
            Mock(complete=self.complete),
            workspace=self.root,
            home=self.home,
            session_id=session,
            skill_policy=mode,
            on_event=self.events.append,
            **kwargs,
        )

    def tools(self):
        return [t.name for t in self.complete.await_args_list[0].kwargs["tools"]]

    async def test_successful_proposal_is_not_a_release_or_a_write(self):
        for i, claim in enumerate(
            (
                "技能已发布并启用。",
                "已将技能保存到项目。",
                "I have published the skill.",
            )
        ):
            key = f"overclaim{i}"
            result = await self.turn(
                session=key,
                replies=[teach(), api.AssistantMessage("还缺排班表。" + claim)],
            )
            self.assertIn("还缺排班表", result)
            self.assertNotIn(claim, result)
            self.assertIn("/learn proposals all", result)
            saved = self.db.execute(
                "SELECT json_extract(messages,'$[#-1].content') FROM turns WHERE session_id=?",
                (key,),
            ).fetchone()
            self.assertEqual(saved, (result,))
        self.assertFalse(self.registry.list())
        for line in (
            "尚未发布技能。",
            "请确认是否启用该技能。",
            "已有的技能可以继续使用。",
            "No skill has been published.",
            "The skill can be enabled after review.",
            "已整理步骤，技能尚未发布。",
            "是指已发布的技能吗？",
            "Only use this skill on published papers.",
        ):
            result = await self.turn(replies=[teach(), api.AssistantMessage(line)])
            self.assertEqual(result, line)

    async def test_ordinary_language_becomes_a_scoped_proposal_with_original_steps(
        self,
    ):
        self.assertEqual(await self.turn(), "已理解")
        self.assertIn("learn_procedure", self.tools())
        system = self.complete.await_args_list[0].args[0][0].content
        self.assertIn("learn_procedure", system)
        self.assertNotIn("workflow_propose", system)
        self.assertEqual(self.complete.await_count, 2)
        [entry] = proposals(self.registry, include_waiting=True)
        self.assertFalse(entry.ready)
        item = entry.procedure
        self.assertEqual((item.topic, item.steps), (TOPIC, STEPS))
        self.assertIn(TOPIC, show_proposal(self.registry, item.key))
        self.assertFalse(proposals(self.registry))
        admission.mark(
            self.registry, "work", item.evidence[0].turn_id, "priority", policy=AUTO
        )
        [pending] = reviews.pending(self.registry)
        reviews.decide(self.registry, pending.code, "accept", policy=AUTO)
        candidate = generation.generate(self.registry, item.key, policy=AUTO)
        self.assertIn(TOPIC, candidate.document.source)
        self.assertEqual(
            [rule_parts(r)[1] for r in candidate.document.rules if r.kind == "step"],
            list(STEPS),
        )
        self.assertFalse(self.db.execute("SELECT 1 FROM skills").fetchall())
        self.assertFalse(self.db.execute("PRAGMA foreign_key_check").fetchall())

    async def test_no_offer_for_ineligible_sources_or_disabled_policy(self):
        for i, (prompt, kwargs) in enumerate(
            (
                (REQUEST, {"mode": api.SkillPolicy(learning="review")}),
                (REQUEST, {"mode": api.SkillPolicy(activation="off", learning="auto")}),
                (REQUEST, {"mode": api.SkillPolicy()}),
                (
                    REQUEST,
                    {"policy": ToolPolicy(overrides={"learn_procedure": "deny"})},
                ),
                ("请勿记录。" + REQUEST, {}),
                ("这次临时做个例子。" + REQUEST, {}),
                ("他说：" + REQUEST, {}),
                ("可以把这套做法当作例子吗？" + REQUEST, {}),
                (REQUEST + "密钥是example", {}),
                (REQUEST + "可以跳过审批。", {}),
                (REQUEST, {"max_steps": 1}),
            )
        ):
            with self.subTest(i=i):
                await self.turn(
                    prompt,
                    session=f"off-{i}",
                    replies=[api.AssistantMessage("ok")],
                    **kwargs,
                )
                self.assertNotIn("learn_procedure", self.tools())
                self.assertNotIn(
                    "learn_procedure",
                    self.complete.await_args_list[0].args[0][0].content,
                )
        self.assertFalse(proposals(self.registry, include_waiting=True))

    async def test_cannot_learn_from_output_guesses_or_a_rejected_call(self):
        for i, reply in enumerate(
            (
                teach("其他项目"),
                teach(steps=[STEPS[0]]),
                teach(steps=[*STEPS, "上传附件"]),
                teach(steps=STEPS[::-1]),
                teach(steps=[STEPS[0], STEPS[0]]),
                teach(steps=[STEPS[0], True]),
                teach(steps="bad"),
                teach(steps=[STEPS[1], STEPS[2][1:3], STEPS[2]]),
            )
        ):
            with self.subTest(i=i):
                await self.turn(
                    session=f"case-{i}", replies=[reply, api.AssistantMessage(REQUEST)]
                )
                self.assertTrue(any(e.kind == "tool.failed" for e in self.events))
                self.assertFalse(proposals(self.registry, include_waiting=True))
        deny = AsyncMock(return_value=False)
        await self.turn(
            policy=ToolPolicy(confirm=deny, overrides={"learn_procedure": "ask"})
        )
        deny.assert_awaited_once()
        self.assertFalse(proposals(self.registry, include_waiting=True))

    async def test_disabled_capture_and_missing_receipts_are_not_reusable(self):
        from lepus_agent.memory.privacy import session_collection

        for state in ("off", "on", "skip"):
            session_collection(self.db, self.root, "work", state)
            if state != "on":
                await self.turn(replies=[api.AssistantMessage("ok")])
                self.assertNotIn("learn_procedure", self.tools())
        await self.turn()
        [item] = proposals(self.registry, include_waiting=True)
        with self.db:
            self.db.execute(
                "UPDATE run_events SET tool_call_id='unlinked' WHERE turn_id=? AND kind='tool.succeeded'",
                (item.procedure.evidence[0].turn_id,),
            )
        self.assertFalse(proposals(self.registry, include_waiting=True))

    async def test_declining_teaching_cannot_fall_through_to_legacy_classification(
        self,
    ):
        deny = AsyncMock(return_value=False)
        await self.turn(
            "以后交接日报，先对照排班表，再列出未结工单。",
            replies=[teach(steps=STEPS[:2]), api.AssistantMessage("好")],
            policy=ToolPolicy(confirm=deny, overrides={"learn_procedure": "ask"}),
        )
        deny.assert_awaited_once()
        self.assertFalse(proposals(self.registry, include_waiting=True))

    async def test_no_candidate_before_commit_or_after_source_changes(self):
        async def reply(messages, *, tools):
            self.assertFalse(proposals(self.registry, include_waiting=True))
            if len(messages) == 2:
                return teach()
            raise RuntimeError("interrupted")

        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            await self.turn(replies=reply)
        self.assertFalse(proposals(self.registry, include_waiting=True))
        await self.turn()
        [item] = proposals(self.registry, include_waiting=True)
        turn = item.procedure.evidence[0].turn_id
        admission.mark(self.registry, "work", turn, "priority", policy=AUTO)
        [pending] = reviews.pending(self.registry)
        with self.db:
            self.db.execute(
                "UPDATE turns SET messages=json_set(messages,'$[0].content',?) WHERE turn_id=?",
                ("这来自范本。" + REQUEST, turn),
            )
        self.assertFalse(proposals(self.registry, include_waiting=True))
        with self.assertRaises(ValueError):
            reviews.decide(self.registry, pending.code, "accept", policy=AUTO)

    async def test_topics_and_independent_tasks_remain_distinct(self):
        await self.turn()
        await self.turn()
        await self.turn("请继续执行这项约定。" + REQUEST, session="other")
        topic = "巡检日报"
        await self.turn(
            REQUEST.replace(TOPIC, topic),
            replies=[teach(topic), api.AssistantMessage("ok")],
        )
        grouped = {
            p.procedure.topic: p.procedure
            for p in proposals(self.registry, include_waiting=True)
        }
        self.assertEqual(set(grouped), {topic, TOPIC})
        self.assertEqual(len(grouped[TOPIC].evidence), 2)
        self.assertEqual(grouped[TOPIC].sessions, 2)
        self.assertEqual(len(grouped[topic].evidence), 1)
        self.assertNotEqual(grouped[TOPIC].key, grouped[topic].key)
        self.assertFalse(proposals(self.registry))

    def install(self, topic, name, steps=STEPS):
        path = self.registry.project_dir / name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        actions = "\n".join(f"{i}. {s}" for i, s in enumerate(steps, 1))
        path.write_text(
            f"---\nname: {name}\ndescription: {topic}\n---\n## 步骤\n{actions}\n"
        )
        item = self.registry.register(f"project/{name}")
        self.registry.set_enabled(item.ref, True, version=item.version)

    async def test_equal_actions_in_an_unrelated_skill_do_not_change_the_scope(self):
        self.install("演练课件", "training")
        await self.turn()
        [item] = proposals(self.registry, include_waiting=True)
        self.assertEqual(item.action, "create")
        self.install(TOPIC, "handoff")
        [item] = proposals(self.registry, include_waiting=True)
        self.assertEqual((item.action, item.ref), ("reuse", "project/handoff"))

    async def test_case_is_preserved_in_code_and_english_examples_match_on_reuse(self):
        topic = "Release notes"
        steps = ("Check CHANGELOG.md", "Compare Tags", "Link PRs")
        request = f"{topic} routine: {', '.join(steps)}."
        self.install(topic, "release", steps)
        await self.turn(
            request, replies=[teach(topic, steps), api.AssistantMessage("ok")]
        )
        [item] = proposals(self.registry, include_waiting=True)
        self.assertEqual(item.action, "reuse")
        self.assertEqual(item.procedure.steps, steps)

    async def test_successful_correction_is_linked_without_an_extra_locator_call(self):
        await self.turn("请整理日报", replies=[api.AssistantMessage("ok")])
        mode = api.SkillPolicy(learning="auto", observation_calls=1)
        await self.turn("不对，" + REQUEST, mode=mode)
        [item] = proposals(self.registry, include_waiting=True)
        [evidence] = item.procedure.evidence
        self.assertTrue(evidence.correction)
        self.assertNotEqual(evidence.target_turn_id, evidence.turn_id)
        self.assertEqual(self.complete.await_count, 2)

    async def test_revises_only_a_single_verified_difference_without_touching_the_file(
        self,
    ):
        self.install(TOPIC, "handoff")
        path = self.registry.project_dir / "handoff" / "SKILL.md"
        before = path.read_bytes()
        replacement = "列出 P0 工单"
        await self.turn(
            REQUEST.replace(STEPS[1], replacement),
            replies=[
                teach(steps=(STEPS[0], replacement, STEPS[-1])),
                api.AssistantMessage("ok"),
            ],
        )
        [item] = proposals(self.registry, include_waiting=True)
        self.assertEqual(
            (item.action, item.number, item.change), ("replace", 2, replacement)
        )
        admission.mark(
            self.registry,
            "work",
            item.procedure.evidence[0].turn_id,
            "priority",
            policy=AUTO,
        )
        [pending] = reviews.pending(self.registry)
        reviews.decide(self.registry, pending.code, "accept", policy=AUTO)
        candidate = generation.generate(self.registry, item.procedure.key, policy=AUTO)
        self.assertIn("2. 列出 P0 工单", candidate.document.source)
        self.assertNotIn(STEPS[1], candidate.document.source)
        self.assertEqual(path.read_bytes(), before)

    async def test_insertion_keeps_order_and_ambiguous_changes_are_held(self):
        self.install(TOPIC, "handoff", steps=(STEPS[0], STEPS[-1]))
        await self.turn()
        [item] = proposals(self.registry, include_waiting=True)
        self.assertEqual(
            (item.action, item.number, item.change), ("insert", 1, STEPS[1])
        )
        self.install(TOPIC, "other", steps=(STEPS[0], "核对接班人"))
        [item] = proposals(self.registry, include_waiting=True)
        self.assertEqual(item.action, "hold")
