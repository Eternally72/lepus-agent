import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent.application.runtime import open_session
from lepus_agent.core.agent import run_agent
from lepus_agent.events import RunEvents
from lepus_agent.memory.candidates import decide, extract_candidates, pending
from lepus_agent.memory.policy import ExtractionConfig, MemoryPolicy
from lepus_agent.memory.retrieval import recall
from lepus_agent.memory.store import AtomicStore
from lepus_agent.provider.base import AssistantMessage, ProviderError
from lepus_agent.tools import Permission, ToolPolicy
from tests.legacy import schema_at

REVIEW = MemoryPolicy(write="review")
PROPOSAL = {
    "content": "青禾使用 uv",
    "kind": "decision",
    "evidence": "采用 uv",
    "topics": ["青禾"],
}
PROMPT = "青禾决定采用 uv"


def response(*entries):
    return AssistantMessage(json.dumps({"candidates": entries}, ensure_ascii=False))


class ReviewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / "home"
        self.db = self.enterContext(open_session(self.home, "admin")).db
        self.events = []

    async def send(self, reply, prompt=PROMPT, policy=REVIEW, tools=None):
        async def extract(messages, *, tools):
            self.assertFalse(self.db.in_transaction)
            self.assertTrue(self.db.execute("SELECT count(*) FROM turns").fetchone()[0])
            return reply

        async def complete(messages, *, tools):
            if tools:
                return AssistantMessage("私有助手回复", reasoning_content="private")
            if isinstance(reply, Exception):
                raise reply
            return await extract(messages, tools=tools)

        provider = Mock(complete=AsyncMock(side_effect=complete))
        result = await run_agent(
            prompt,
            provider,
            home=self.home,
            workspace=self.root,
            session_id="s",
            memory_policy=policy,
            on_event=self.events.append,
            policy=tools,
        )
        self.assertEqual(result, "私有助手回复")
        return provider.complete

    async def test_economy_skips_small_talk_but_not_user_assertions(self):
        policy = MemoryPolicy(write="review", extraction=ExtractionConfig(economy=True))
        for text in ("谢谢！", "好", "该项目的负责人是谁？", "Where is the office?"):
            complete = await self.send(response(), text, policy)
            self.assertEqual(complete.await_count, 1, text)
        for text in (
            "项目在东楼。负责人是谁？",
            "请记住我的代号是 A？",
            "我更喜欢 Python，你呢？",
        ):
            complete = await self.send(response(), text, policy)
            self.assertEqual(complete.await_count, 2, text)

    async def test_economy_quotes_are_still_grounded_and_reviewed(self):
        policy = MemoryPolicy(write="review", extraction=ExtractionConfig(economy=True))
        text = "星河的发布地点是东楼。"
        with self.assertLogs("lepus_agent.memory.candidates", level="WARNING"):
            await self.send(
                response({"kind": "fact", "evidence": "杜撰的值"}), text, policy
            )
        self.assertFalse(pending(self.db, self.root, policy))
        complete = await self.send(
            response({"kind": "fact", "evidence": text, "topics": ["星河"]}),
            text,
            policy,
        )
        self.assertEqual(complete.await_count, 2)
        [candidate] = pending(self.db, self.root, policy)
        self.assertEqual(candidate.content, text)
        self.assertEqual(candidate.claim.value, "东楼")
        self.assertFalse(recall(AtomicStore(self.db, self.root, "probe"), "星河").hits)

    async def test_only_approved_entries_are_visible_and_have_original_provenance(self):
        complete = await self.send(response(PROPOSAL, PROPOSAL))
        self.assertEqual(complete.await_count, 2)
        tools = {tool.name for tool in complete.await_args_list[0].kwargs["tools"]}
        self.assertFalse({"memory_write", "memory"} & tools)
        self.assertEqual(complete.await_args.kwargs["tools"], ())
        self.assertNotIn("私有助手回复", str(complete.await_args))
        self.assertNotIn("private", str(complete.await_args))
        self.assertEqual(complete.await_args.args[0][-1].content, PROMPT)
        self.assertEqual(self.events[-1].kind, "memory.proposed")
        self.assertEqual(self.events[-1].detail, "1")
        [candidate] = pending(self.db, self.root, REVIEW)
        store = AtomicStore(self.db, self.root, candidate.turn_id)
        self.assertFalse(recall(store, "青禾").hits)
        self.assertFalse(pending(self.db, self.home, REVIEW))
        with self.assertRaises(ValueError):
            decide(self.db, self.home, REVIEW, candidate.id, approve=True)
        with self.assertRaises(ValueError):
            decide(
                self.db,
                self.root,
                MemoryPolicy(write="off"),
                candidate.id,
                approve=True,
            )
        item = decide(self.db, self.root, REVIEW, candidate.id, approve=True)
        self.assertEqual(store.sources(item), [candidate.turn_id])
        self.assertEqual(recall(store, "青禾").hits[0].memory, item)
        self.assertFalse(pending(self.db, self.root, REVIEW))
        with self.assertRaises(ValueError):
            decide(self.db, self.root, REVIEW, candidate.id, approve=True)
        store.forget(item.id, 1)
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM memory_candidates").fetchone()[0], 0
        )
        provider = Mock(complete=AsyncMock())
        await extract_candidates(store, provider, RunEvents(), 9999)
        provider.complete.assert_not_awaited()
        self.assertFalse(pending(self.db, self.root, REVIEW))

    async def test_rejection_is_idempotent_and_clears_candidate_text(self):
        await self.send(response(PROPOSAL))
        [candidate] = pending(self.db, self.root, REVIEW)
        self.assertIsNone(
            decide(self.db, self.root, REVIEW, candidate.id, approve=False)
        )
        store = AtomicStore(self.db, self.root, candidate.turn_id)
        provider = Mock(complete=AsyncMock())
        await extract_candidates(store, provider, RunEvents(), 9999)
        provider.complete.assert_not_awaited()
        self.assertFalse(pending(self.db, self.root, REVIEW))
        self.assertFalse(store.recent())
        self.assertEqual(
            self.db.execute(
                "SELECT status,content,evidence FROM memory_candidates"
            ).fetchone(),
            ("rejected", None, None),
        )

    async def test_approval_is_atomic(self):
        await self.send(response(PROPOSAL))
        [item] = pending(self.db, self.root, REVIEW)
        self.db.execute("""CREATE TRIGGER fail_approval BEFORE UPDATE ON memory_candidates
            BEGIN SELECT raise(ABORT,'failed'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            decide(self.db, self.root, REVIEW, item.id, approve=True)
        self.assertEqual(pending(self.db, self.root, REVIEW), [item])
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM memory_fts").fetchone()[0], 0
        )

    async def test_only_reviewed_sources_form_a_topic_across_sessions(self):
        await self.send(response(PROPOSAL))
        [first] = pending(self.db, self.root, REVIEW)
        decide(self.db, self.root, REVIEW, first.id, approve=True)
        other = {
            "content": "青禾使用 SQLite",
            "kind": "fact",
            "evidence": "SQLite",
            "topics": ["青禾"],
        }
        provider = Mock(
            complete=AsyncMock(side_effect=[AssistantMessage("ok"), response(other)])
        )
        await run_agent(
            "使用 SQLite",
            provider,
            home=self.home,
            workspace=self.root,
            session_id="second",
            memory_policy=REVIEW,
        )
        [second] = pending(self.db, self.root, REVIEW)
        reader = Mock(complete=AsyncMock(return_value=AssistantMessage("ok")))
        await run_agent("青禾", reader, home=self.home, workspace=self.root)
        self.assertNotIn("SQLite", reader.complete.await_args.args[0][0].content)
        decide(self.db, self.root, REVIEW, second.id, approve=True)
        await run_agent("青禾", reader, home=self.home, workspace=self.root)
        combined = reader.complete.await_args.args[0][0].content
        self.assertIn("L1 · 青禾", combined)
        self.assertEqual(combined.count("青禾使用 uv"), 1)
        self.assertEqual(combined.count("青禾使用 SQLite"), 1)

    async def test_malformed_and_failed_extraction_do_not_fail_committed_turn(self):
        for reply in (
            ProviderError("offline"),
            AssistantMessage("bad"),
            response(PROPOSAL, dict(PROPOSAL, evidence="伪造")),
            TimeoutError(),
        ):
            with self.assertLogs("lepus_agent.memory.candidates", level="WARNING"):
                await self.send(reply)
            self.assertEqual(self.events[-1].kind, "memory.extraction_failed")
        self.assertEqual(self.db.execute("SELECT count(*) FROM turns").fetchone()[0], 4)
        self.assertFalse(pending(self.db, self.root, REVIEW))

    async def test_invalid_or_sensitive_classification_is_never_promoted(self):
        for fields in ({"domain": []}, {"signal": "无键值"}, {"signal": "密码=示例"}):
            with self.assertLogs("lepus_agent.memory.candidates", level="WARNING"):
                await self.send(response(dict(PROPOSAL, **fields)))
            self.assertEqual(self.events[-1].kind, "memory.extraction_failed")
        self.assertFalse(pending(self.db, self.root, REVIEW))

    async def test_project_decision_does_not_imply_a_personal_preference(self):
        for prompt, expected in (
            ("青藤项目决定采用 SQLite 存储书目。", ""),
            ("我们选择 SQLite", ""),
            ("我个人偏好 SQLite", "数据库=SQLite"),
        ):
            entry = dict(
                PROPOSAL, content=prompt, evidence=prompt, signal="数据库=SQLite"
            )
            await self.send(response(entry), prompt=prompt)
            [candidate] = pending(self.db, self.root, REVIEW)
            item = decide(self.db, self.root, REVIEW, candidate.id, approve=True)
            self.assertEqual((item.content, item.signal), (prompt, expected))

    def test_v3_pending_candidate_survives_upgrade_without_invented_signals(self):
        home = self.root / "legacy"
        with (
            schema_at(3),
            open_session(home, "before", self.root) as old,
            old.db,
        ):
            old.db.execute(
                "INSERT INTO turns(session_id,turn_id,workspace,messages) VALUES('before','t',?,'[]')",
                (str(self.root),),
            )
            old.db.execute("""INSERT INTO memory_candidates VALUES(
                'id','t','hash','pending','使用 uv','使用 uv','fact','["青禾"]',1)""")
        with open_session(home, "after", self.root) as new:
            [item] = pending(new.db, self.root, REVIEW)
            self.assertEqual((item.domain, item.signal), ("", ""))
            memory = decide(new.db, self.root, REVIEW, item.id, approve=True)
            self.assertEqual(
                (memory.aliases, memory.domain, memory.signal), (["青禾"], "", "")
            )

    async def test_defaults_off_denial_sensitive_or_failed_turn_skip_extraction(self):
        for opts in (
            {"prompt": "api_key=hidden"},
            {"policy": MemoryPolicy()},
            {"policy": MemoryPolicy(write="off")},
            {"tools": ToolPolicy({"memory": Permission.DENY})},
        ):
            complete = await self.send(response(PROPOSAL), **opts)
            self.assertEqual(complete.await_count, 1)
        provider = Mock(complete=AsyncMock(side_effect=ProviderError("offline")))
        with self.assertRaises(ProviderError):
            await run_agent(
                PROMPT,
                provider,
                home=self.home,
                workspace=self.root,
                memory_policy=REVIEW,
            )
        provider.complete.assert_awaited_once()
        self.assertFalse(pending(self.db, self.root, REVIEW))
