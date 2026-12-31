"""A single post-turn observation, independent review and domain-specific writes."""

import json
import unittest
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent.application.consolidation import consolidate_memory
from lepus_agent.application.runtime import open_session
from lepus_agent.application.session_memory import forget_summary, session_memory
from lepus_agent.core.agent import run_agent
from lepus_agent.memory.policy import MemoryPolicy
from lepus_agent.provider.base import AssistantMessage
from lepus_agent.sessions.history import read_history
from lepus_agent.skills import SkillRegistry, admission, reviews
from lepus_agent.skills.policy import SkillPolicy

MEMORY = MemoryPolicy(write="auto")
SKILLS = SkillPolicy(learning="review", observation_calls=0)
FLOW = "每次整理清单时，先按标签分组，再核对数量。"
FACT = "项目采用 uv 管理依赖"
DONE = AssistantMessage("已完成")
EXTRACTION = AssistantMessage(
    json.dumps({"title": "依赖管理", "summary": "项目采用 uv"})
)


class SharedLearningTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(self.root))
        self.home = self.root / ".lepus"
        self.db = self.enterContext(open_session(self.home, "setup")).db
        self.registry = SkillRegistry(self.db, self.home, self.root)
        self.complete = AsyncMock()
        self.events = []

    async def turn(self, prompt, session="demo", **kwargs):
        answer = await run_agent(
            prompt,
            Mock(complete=self.complete),
            home=self.home,
            workspace=self.root,
            session_id=session,
            skill_policy=SKILLS,
            memory_policy=MEMORY,
            on_event=self.events.append,
            **kwargs,
        )
        self.assertEqual(answer, DONE.content)
        await consolidate_memory(
            Mock(complete=self.complete),
            home=self.home,
            workspace=self.root,
            policy=MEMORY,
        )
        return self.events[-1].turn_id

    async def summaries(self):
        return (await session_memory(home=self.home, workspace=self.root)).summaries

    def forget(self, number):
        return forget_summary(number, home=self.home, workspace=self.root)

    async def test_failed_observation_cannot_reroute_a_procedure_to_memory(self):
        self.db.execute("""CREATE TRIGGER reject_observation BEFORE INSERT ON skill_observed_turns
            BEGIN SELECT RAISE(ABORT,'sensitive failure'); END""")
        self.complete.side_effect = [DONE, DONE, EXTRACTION]
        with self.assertLogs("lepus_agent.skills.observations", level="WARNING"):
            await self.turn(FLOW)
            self.assertEqual(self.complete.await_count, 1)
            await self.turn(FACT)
        self.assertEqual(self.complete.await_count, 3)
        [candidate] = await self.summaries()
        self.assertEqual(candidate.summary, "项目采用 uv")
        self.assertEqual(len(read_history(self.home, "demo", self.root)), 4)

    async def test_recheck_original_user_statement_after_extraction(self):
        async def provider(messages, *, tools):
            if tools:
                return DONE
            with self.db:
                self.db.execute(
                    """UPDATE turns SET messages=json_set(messages,'$[0].content','已修改的要求')"""
                )
            return EXTRACTION

        self.complete.side_effect = provider
        with self.assertRaisesRegex(ValueError, "来源"):
            await self.turn(FACT)
        self.assertFalse(await self.summaries())

    async def test_stale_or_cross_domain_reviews_cannot_promote_data(self):
        self.complete.side_effect = [DONE, EXTRACTION, DONE]
        first = await self.turn(FACT)
        turn = await self.turn(FLOW)
        admission.mark(self.registry, "demo", turn, "priority", policy=SKILLS)
        [candidate] = await self.summaries()
        [item] = reviews.pending(self.registry)
        with self.assertRaises(ValueError):
            reviews.decide(self.registry, str(candidate.id), "accept", policy=SKILLS)
        with self.assertRaises(ValueError):
            self.forget(item.code)
        with self.db:
            self.db.execute(
                """UPDATE turns SET messages=json_set(messages,'$[0].content','已修改的要求') WHERE turn_id=?""",
                (first,),
            )
        with self.assertRaises(ValueError):
            self.forget(candidate.id)
        self.assertEqual([item], reviews.pending(self.registry))
        reviews.decide(self.registry, item.code, "accept", policy=SKILLS)
        self.assertEqual(self.registry.list(include_disabled=True), [])

    async def test_read_only_inbox_uses_live_scoped_sources_and_separate_policy_switches(
        self,
    ):
        from lepus_agent.learning.inbox import describe_inbox

        self.complete.side_effect = [DONE, EXTRACTION, DONE]
        await self.turn(FACT)
        turn = await self.turn(FLOW)
        admission.mark(self.registry, "demo", turn, "priority", policy=SKILLS)
        [candidate] = await self.summaries()
        [item] = reviews.pending(self.registry)
        combined = describe_inbox(self.registry, SKILLS)
        for text in ("技能提案", item.code, "demo · 第 2 轮"):
            self.assertIn(text, combined)
        for private in (
            "采用 uv",
            "标签分组",
            DONE.content,
            "记忆候选",
            "demo · 第 1 轮",
        ):
            self.assertNotIn(private, combined)
        no_skill = describe_inbox(
            self.registry, SkillPolicy(activation="off", learning="review")
        )
        self.assertNotIn(item.code, no_skill)
        other = SkillRegistry(self.db, self.home, self.root / "other")
        self.assertNotIn(item.code, describe_inbox(other, SKILLS))
        self.forget(candidate.id)
        self.assertFalse(await self.summaries())
        self.assertEqual(reviews.pending(self.registry), [item])
        self.assertEqual(self.complete.await_count, 3)

    async def test_changed_source_withdraws_summary_even_if_quote_is_still_present(
        self,
    ):
        self.complete.side_effect = [DONE, EXTRACTION]
        turn = await self.turn(FACT)
        [item] = await self.summaries()
        with self.db:
            self.db.execute(
                """UPDATE turns SET messages=json_set(messages,'$[0].content','项目不再采用 uv 管理依赖') WHERE turn_id=?""",
                (turn,),
            )
        self.assertFalse(await self.summaries())
        with self.assertRaises(ValueError):
            self.forget(item.id)

    async def test_deleted_source_during_extraction_cannot_leave_evidence(self):
        async def provider(messages, *, tools):
            if tools:
                return DONE
            with self.db:
                self.db.execute(
                    "INSERT INTO memory_forgotten SELECT turn_id,'forgot' FROM turns"
                )
            return EXTRACTION

        self.complete.side_effect = provider
        with self.assertRaisesRegex(ValueError, "来源"):
            await self.turn(FACT)
        self.assertFalse(await self.summaries())
        self.assertFalse(reviews.pending(self.registry))

    async def test_invalid_summary_id_cannot_be_interpreted_as_consent(self):
        self.complete.side_effect = [DONE, EXTRACTION]
        await self.turn(FACT)
        [item] = await self.summaries()
        with self.assertRaises(ValueError):
            self.forget(True)
        self.assertEqual(await self.summaries(), (item,))
