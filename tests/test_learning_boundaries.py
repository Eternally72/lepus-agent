"""Separate project facts and user-taught procedures in the same committed turn."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent import api
from lepus_agent.application.runtime import open_session
from lepus_agent.skills import SkillRegistry
from lepus_agent.skills.proposals import proposals
from tests.test_taught_procedures import AUTO, REQUEST, STEPS, TOPIC, teach

FIRST = "青崖项目使用 uv 管理依赖。"
LAST = "顾海的办公室在金松楼。"
MEMORY = api.MemoryPolicy(
    write="auto", extraction=api.ExtractionConfig(format="json_object")
)


class LearningBoundaries(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.workspace = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.workspace / ".lepus"
        self.kw = {"workspace": self.workspace, "home": self.home}
        self.db = self.enterContext(open_session(self.home, "inspect")).db
        self.registry = SkillRegistry(self.db, self.home, self.workspace)

    async def answer(self, prompt=REQUEST, *, policy=MEMORY, step=None):
        complete = AsyncMock(
            side_effect=[step or teach(), api.AssistantMessage("知道了。" + REQUEST)]
        )
        return await api.run_agent(
            prompt,
            Mock(complete=complete),
            session_id="handoff",
            skill_policy=AUTO,
            memory_policy=policy,
            **self.kw,
        )

    async def organize(self, *expect, policy=MEMORY, summary=None):
        async def complete(messages, *, tools):
            text = messages[-1].content
            self.assertNotIn(TOPIC, text)
            self.assertNotIn(STEPS[1], text)
            rows = json.loads(text)["turns"]
            self.assertEqual([r["user"] for r in rows], list(expect))
            self.assertTrue(all(not r["assistant"] for r in rows))
            return api.AssistantMessage(
                json.dumps(
                    {"title": "工作交接", "summary": summary or " ".join(expect)}
                )
            )

        return await api.consolidate_memory(
            Mock(complete=complete), policy=policy, **self.kw
        )

    def pending(self):
        return self.db.execute("SELECT count(*) FROM memory_inbox").fetchone()[0]

    async def test_taught_procedure_is_not_regenerated_as_a_fact(self):
        await self.answer()
        self.assertEqual(len(proposals(self.registry, include_waiting=True)), 1)
        self.assertEqual(self.pending(), 0)
        self.assertEqual(await self.organize(), 0)

    async def test_one_sentence_preserves_both_independent_clauses(self):
        left, right = FIRST.rstrip("。"), LAST
        text = left + "，" + REQUEST.rstrip("。") + "；" + right
        await self.answer(text)
        self.assertEqual(await self.organize(left, right), 1)
        self.assertEqual(self.summary(), left + " " + right)
        self.assertFalse(await api.search_history(TOPIC, **self.kw))

    def summary(self):
        return self.db.execute("SELECT summary FROM memory_digests").fetchone()[0]

    async def test_a_model_may_reuse_an_id_in_a_later_step_after_a_failed_guess(self):
        complete = AsyncMock(
            side_effect=[
                teach("不存在", call_id="same"),
                teach(call_id="same"),
                api.AssistantMessage("已处理"),
            ]
        )
        await api.run_agent(
            FIRST + REQUEST,
            Mock(complete=complete),
            session_id="teach",
            skill_policy=AUTO,
            memory_policy=MEMORY,
            max_steps=4,
            **self.kw,
        )
        [item] = proposals(self.registry, include_waiting=True)
        self.assertEqual(item.procedure.steps, STEPS)
        self.assertEqual(await self.organize(FIRST), 1)

    async def test_keep_facts_on_both_sides_without_indexing_private_instructions(self):
        text = FIRST + REQUEST + LAST
        await self.answer(text)
        self.assertEqual(self.pending(), 1)
        self.assertEqual(await self.organize(FIRST, LAST), 1)
        self.assertEqual(self.pending(), 0)
        self.assertEqual(self.summary(), FIRST + " " + LAST)
        self.assertEqual(len(proposals(self.registry, include_waiting=True)), 1)
        self.assertFalse(self.db.execute("SELECT * FROM memory_history_fts").fetchall())

    async def test_inferred_local_procedure_does_not_block_a_neighboring_fact(self):
        instruction = "每次交接日报，先对照排班表，再列出未结工单。"
        await self.answer(instruction + LAST, step=teach(steps=STEPS[:2]))
        self.assertEqual(self.pending(), 1)
        self.assertEqual(await self.organize(LAST), 1)
        self.assertEqual(self.summary(), LAST)

    async def test_correction_does_not_consume_a_separate_fact_from_the_same_turn(self):
        correction = "更正，我在棠梨使用 uv 是团队要求，不代表我的个人偏好。"
        text = correction + REQUEST + LAST
        await self.answer(text)
        await self.organize(
            correction, LAST, summary="棠梨要求使用 uv，不能据此判断个人偏好。" + LAST
        )
        self.assertFalse(self.pending())
        self.assertIn(LAST, self.summary())
        self.assertIn("棠梨要求", self.summary())

    async def test_organizer_can_keep_one_fact_and_skip_a_follow_up_request(self):
        call = "请按此执行并发我一份。"
        prompt = FIRST + REQUEST + call
        await self.answer(prompt)

        async def complete(messages, *, tools):
            records = json.loads(messages[-1].content)["turns"]
            self.assertEqual([r["user"] for r in records], [FIRST, call])
            return api.AssistantMessage(
                json.dumps({"title": "依赖管理", "summary": FIRST})
            )

        saved = await api.consolidate_memory(
            Mock(complete=complete), policy=MEMORY, **self.kw
        )
        self.assertEqual(saved, 1)
        self.assertEqual(self.pending(), 0)
        self.assertEqual(self.summary(), FIRST)
        self.assertFalse(self.db.execute("SELECT 1 FROM memory_history_fts").fetchall())

    async def test_denied_memory_retains_no_queue_or_raw_index(self):
        await self.answer(REQUEST + LAST, policy=api.MemoryPolicy(write="off"))
        self.assertEqual(self.pending(), 0)
        self.assertEqual(len(proposals(self.registry, include_waiting=True)), 1)
        self.assertFalse(self.db.execute("SELECT * FROM memory_history_fts").fetchall())

    async def test_forget_applies_to_the_original_mixed_turn(self):
        await self.answer(REQUEST + LAST)
        await self.organize(LAST)
        [entry] = (await api.session_memory(**self.kw)).summaries
        self.assertEqual(entry.summary, LAST)
        [proposal] = proposals(self.registry, include_waiting=True)
        [source] = self.db.execute(
            "SELECT turn_id FROM memory_summary_inputs"
        ).fetchone()
        self.assertEqual(proposal.procedure.evidence[0].turn_id, source)
        self.assertEqual(api.forget_summary(entry.id, **self.kw), 1)
        self.assertFalse(proposals(self.registry, include_waiting=True))
        self.assertEqual(self.db.execute("pragma foreign_key_check").fetchall(), [])

    async def test_no_raw_fallback_for_mixed_input_or_when_source_changes(self):
        await self.answer(REQUEST + LAST)
        with self.db:
            self.db.execute(
                "UPDATE turns SET messages=json_set(messages,'$[0].content','教学记录已变化')"
            )
        model = Mock(complete=AsyncMock())
        self.assertEqual(
            await api.consolidate_memory(model, policy=MEMORY, **self.kw), 0
        )
        model.complete.assert_not_awaited()
        self.assertFalse(proposals(self.registry, include_waiting=True))
        self.assertEqual(self.pending(), 0)

    async def test_automated_organizer_cannot_read_instructions_through_tool_receipts(
        self,
    ):
        from dataclasses import replace

        policy = replace(MEMORY, extraction=api.ExtractionConfig(format="text"))
        await self.answer(REQUEST + LAST, policy=policy)
        await self.organize(LAST, policy=policy)
        self.assertEqual(self.summary(), LAST)

    async def test_chunking_never_overlaps_excluded_text_or_loses_the_last_source(self):
        from lepus_agent.memory import inbox

        before = FIRST * 12
        after = LAST * 15
        await self.answer(before + REQUEST + after)
        parts = []
        for i in range(20):
            if not self.pending():
                break
            lease = f"test-{i}"
            turns = inbox.claim(
                self.db,
                str(self.workspace),
                2**31,
                lease,
                10,
                460,
                reserve=lambda _: 0,
                min_age=0,
            )
            self.assertTrue(turns)
            for t in turns:
                public = t.render(1)
                parts.append(public["user"])
                self.assertNotIn(TOPIC, str(public))
                self.assertNotIn(STEPS[1], str(public))
                offset = t.source.offset + (t.segment[0] if t.segment else 0)
                self.assertEqual(
                    (before + REQUEST + after)[offset : offset + len(t.quote)], t.quote
                )
            with self.db:
                inbox.advance(self.db, lease, turns)
        self.assertEqual(self.pending(), 0)
        self.assertGreater(len(parts), 2)
        self.assertEqual("".join(parts), before + after)
        self.assertFalse(self.db.execute("SELECT * FROM memory_history_fts").fetchall())

    async def test_frozen_v60_queue_never_implies_consent_to_summaries(self):
        from tests.legacy import schema_at

        old = self.workspace / "old"
        with (
            schema_at(60),
            api.open_session(old, "before", self.workspace) as session,
            session.db,
        ):
            session.append_turn(
                [api.TextMessage("user", FIRST), api.AssistantMessage("好")],
                turn_id="legacy",
            )
            session.db.execute(
                "INSERT INTO memory_inbox(turn_id,stated_at,automatic) VALUES('legacy',1,1)"
            )
        model = Mock(complete=AsyncMock())
        self.assertEqual(
            await api.consolidate_memory(
                model, policy=MEMORY, home=old, workspace=self.workspace
            ),
            0,
        )
        model.complete.assert_not_awaited()
        with api.open_session(old, "before", self.workspace) as session:
            self.assertEqual(session.load()[0].content, FIRST)
            self.assertFalse(
                session.db.execute("SELECT * FROM memory_summary_inputs").fetchall()
            )
            self.assertFalse(session.db.execute("PRAGMA foreign_key_check").fetchall())
