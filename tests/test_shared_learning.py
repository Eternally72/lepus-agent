"""A single post-turn observation, independent review and domain-specific writes."""

import json
import unittest
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent.application.consolidation import consolidate_memory
from lepus_agent.application.runtime import open_session
from lepus_agent.core.agent import run_agent
from lepus_agent.memory import candidates
from lepus_agent.memory.policy import MemoryPolicy
from lepus_agent.provider.base import AssistantMessage
from lepus_agent.sessions.history import read_history
from lepus_agent.skills import SkillRegistry, admission, reviews
from lepus_agent.skills.policy import SkillPolicy

MEMORY = MemoryPolicy(write="review")
SKILLS = SkillPolicy(learning="review", observation_calls=0)
FLOW = "每次整理清单时，先按标签分组，再核对数量。"
FACT = "项目采用 uv 管理依赖"
DONE = AssistantMessage("已完成")
EXTRACTION = AssistantMessage(
    json.dumps(
        {
            "episodes": [
                {
                    "title": "依赖管理",
                    "kind": "fact",
                    "summary": "项目采用 uv",
                    "sources": [1],
                }
            ]
        }
    )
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

    async def test_failed_observation_cannot_reroute_a_procedure_to_memory(self):
        self.db.execute("""CREATE TRIGGER reject_observation BEFORE INSERT ON skill_observed_turns
            BEGIN SELECT RAISE(ABORT,'sensitive failure'); END""")
        self.complete.side_effect = [DONE, DONE, EXTRACTION]
        with self.assertLogs("lepus_agent.skills.observations", level="WARNING"):
            await self.turn(FLOW)
            self.assertEqual(self.complete.await_count, 1)
            await self.turn(FACT)
        self.assertEqual(self.complete.await_count, 3)
        [candidate] = candidates.pending(self.db, self.root, MEMORY)
        self.assertEqual(candidate.content, "项目采用 uv")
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
        self.assertFalse(candidates.pending(self.db, self.root, MEMORY))

    async def test_stale_or_cross_domain_reviews_cannot_promote_data(self):
        self.complete.side_effect = [DONE, EXTRACTION, DONE]
        first = await self.turn(FACT)
        turn = await self.turn(FLOW)
        admission.mark(self.registry, "demo", turn, "priority", policy=SKILLS)
        [candidate] = candidates.pending(self.db, self.root, MEMORY)
        [item] = reviews.pending(self.registry)
        with self.assertRaises(ValueError):
            reviews.decide(self.registry, candidate.id, "accept", policy=SKILLS)
        with self.assertRaises(ValueError):
            candidates.decide(self.db, self.root, MEMORY, item.code, approve=True)
        with self.db:
            self.db.execute(
                """UPDATE turns SET messages=json_set(messages,'$[0].content','已修改的要求') WHERE turn_id=?""",
                (first,),
            )
        with self.assertRaises(ValueError):
            candidates.decide(self.db, self.root, MEMORY, candidate.id, approve=True)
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
        [candidate] = candidates.pending(self.db, self.root, MEMORY)
        [item] = reviews.pending(self.registry)
        combined = describe_inbox(self.registry, MEMORY, SKILLS)
        for text in (
            "记忆候选",
            candidate.id,
            "技能提案",
            item.code,
            "demo · 第 1 轮",
            "demo · 第 2 轮",
        ):
            self.assertIn(text, combined)
        for private in ("采用 uv", "标签分组", DONE.content):
            self.assertNotIn(private, combined)
        no_memory = describe_inbox(self.registry, MemoryPolicy(read="off"), SKILLS)
        self.assertNotIn(candidate.id, no_memory)
        self.assertIn(item.code, no_memory)
        no_skill = describe_inbox(
            self.registry, MEMORY, SkillPolicy(activation="off", learning="review")
        )
        self.assertNotIn(item.code, no_skill)
        self.assertIn(candidate.id, no_skill)
        other = SkillRegistry(self.db, self.home, self.root / "other")
        empty = describe_inbox(other, MEMORY, SKILLS)
        self.assertNotIn(candidate.id, empty)
        self.assertNotIn(item.code, empty)
        candidates.decide(self.db, self.root, MEMORY, candidate.id, approve=False)
        self.assertNotIn(candidate.id, describe_inbox(self.registry, MEMORY, SKILLS))
        self.assertEqual(reviews.pending(self.registry), [item])
        self.assertEqual(self.complete.await_count, 3)

    async def test_memory_approval_rechecks_context_even_if_quote_is_still_present(
        self,
    ):
        self.complete.side_effect = [DONE, EXTRACTION]
        turn = await self.turn(FACT)
        [item] = candidates.pending(self.db, self.root, MEMORY)
        with self.db:
            self.db.execute(
                """UPDATE turns SET messages=json_set(messages,'$[0].content','项目不再采用 uv 管理依赖') WHERE turn_id=?""",
                (turn,),
            )
        with self.assertRaisesRegex(ValueError, "来源"):
            candidates.decide(self.db, self.root, MEMORY, item.id, approve=True)
        candidates.decide(self.db, self.root, MEMORY, item.id, approve=False)
        self.assertFalse(candidates.pending(self.db, self.root, MEMORY))

    async def test_changed_candidate_fields_cannot_be_approved(self):
        self.complete.side_effect = [DONE, EXTRACTION]
        await self.turn(FACT)
        [item] = candidates.pending(self.db, self.root, MEMORY)
        with self.db:
            self.db.execute("UPDATE memory_candidates SET entity_names='[\"another\"]'")
        with self.assertRaises(ValueError):
            candidates.decide(self.db, self.root, MEMORY, item.id, approve=True)
        self.assertFalse(self.db.execute("SELECT 1 FROM memories").fetchone())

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
        self.assertFalse(candidates.pending(self.db, self.root, MEMORY))
        self.assertFalse(reviews.pending(self.registry))

    async def test_invalid_decision_type_cannot_be_interpreted_as_consent(self):
        self.complete.side_effect = [DONE, EXTRACTION]
        await self.turn(FACT)
        [item] = candidates.pending(self.db, self.root, MEMORY)
        with self.assertRaises(ValueError):
            candidates.decide(self.db, self.root, MEMORY, item.id, approve="reject")
        self.assertEqual(candidates.pending(self.db, self.root, MEMORY), [item])
