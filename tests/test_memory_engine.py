import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

from lepus_agent.application.runtime import open_session
from lepus_agent.config import Settings
from lepus_agent.core.agent import run_agent
from lepus_agent.core.context import ContextBudget, TurnContext
from lepus_agent.memory.notes import MemoryStore
from lepus_agent.memory.policy import MemoryPolicy
from lepus_agent.memory.store import AtomicStore
from lepus_agent.provider.base import AssistantMessage, ProviderError, TextMessage
from lepus_agent.terminal import memory_options, terminal_parser
from lepus_agent.tools import Permission, ToolCall, ToolPolicy


def request(tool, **arguments):
    return AssistantMessage(
        tool_calls=(ToolCall("call-1", tool, json.dumps(arguments)),)
    )


class AgentRecallTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / "profile"
        self.workspace = self.root / "project"
        self.workspace.mkdir()
        session = self.enterContext(open_session(self.home, "fixture"))
        self.store = AtomicStore(session.db, self.workspace, "seed")
        self.reason = self.store.record("根因是上游网络超时")
        self.decision = self.store.record(
            "青禾采用离线构建", relation="caused_by", related_id=self.reason.id
        )

    async def send(self, *replies, **kwargs):
        kwargs.setdefault("memory_policy", MemoryPolicy(strategy="cards"))
        complete = AsyncMock(side_effect=[*replies, AssistantMessage("ok")])
        await run_agent(
            "青禾构建",
            Mock(complete=complete),
            home=self.home,
            workspace=self.workspace,
            **kwargs,
        )
        return complete.await_args_list

    async def test_local_recall_and_project_boundaries(self):
        plain = await self.send()
        self.assertIn(self.decision.content, plain[0].args[0][0].content)
        self.assertNotIn(self.reason.content, plain[0].args[0][0].content)
        calls = await self.send(
            request("memory_search", query="青禾"),
            memory_policy=MemoryPolicy(strategy="cards", graph=True),
            session_id="project",
        )
        self.assertIn(self.reason.content, calls[0].args[0][0].content)
        self.assertIn("caused_by", calls[1].args[0][-1].content)
        self.workspace = self.root / "other"
        self.workspace.mkdir()
        different = await self.send(
            request("memory_search", query=self.decision.id), session_id="project"
        )
        self.assertEqual(len(different[0].args[0]), 2)
        self.assertNotIn(self.decision.content, str(different))
        self.assertIn("未找到", different[1].args[0][-1].content)

    async def test_dynamic_block_is_not_persisted_or_replayed_after_removal(self):
        opts = {
            "session_id": "stable",
            "memory_policy": MemoryPolicy(strategy="cards", cache_history=True),
        }
        await self.send(**opts)
        events = []
        calls = await self.send(
            request("echo", text="ping"), on_trace=events.append, **opts
        )
        for call in calls:
            messages = call.args[0]
            self.assertEqual(
                messages[1:3], [TextMessage("user", "青禾构建"), AssistantMessage("ok")]
            )
            self.assertEqual(messages[3].role, "system")
            self.assertIn(self.decision.content, messages[3].content)
            self.assertEqual(messages[4], TextMessage("user", "青禾构建"))
        self.assertEqual(
            [
                e.data["memory_after_history"]
                for e in events
                if e.kind == "context.prepare"
            ],
            [True, True],
        )
        self.store.archive(self.decision.id, self.decision.version)
        later = await self.send(**opts)
        self.assertNotIn(self.decision.content, str(later))
        self.assertEqual(
            sum(getattr(m, "role", None) == "system" for m in later[0].args[0]), 1
        )

    async def test_search_keeps_the_record_but_rechecks_its_relevance_to_the_turn(self):
        note = self.store.record("工单 QA-824 的临时存放点是东楼。")
        for question, warn in (
            ("请确认工单 QA-824 的交货地址。", True),
            ("工单 QA-824 的临时存放点在哪里？", False),
        ):
            events = []
            mock = AsyncMock(
                side_effect=[
                    request("memory_search", query="QA-824"),
                    AssistantMessage("已核对"),
                ]
            )
            await run_agent(
                question,
                Mock(complete=mock),
                memory_policy=MemoryPolicy(strategy="cards"),
                home=self.home,
                workspace=self.workspace,
                on_trace=events.append,
            )
            first, second = [call.args[0] for call in mock.await_args_list]
            self.assertEqual(note.content not in first[0].content, warn)
            self.assertIn(note.content, second[-1].content)
            steps = [
                [r["key"] for r in e.data["injected"]]
                for e in events
                if e.kind == "context.prepare"
            ]
            self.assertNotIn("search_mismatch", steps[0])
            self.assertEqual("search_mismatch" in steps[1], warn)

    async def test_auto_and_tool_recall_share_lifecycle_policy(self):
        self.store.rate(self.reason.id, 1, confidence=0.1)
        for enabled in (True, False):
            for query in ("青禾", self.reason.id):
                calls = await self.send(
                    request("memory_search", query=query),
                    memory_policy=MemoryPolicy(
                        strategy="cards", graph=True, lifecycle=enabled
                    ),
                )
                prompt = calls[0].args[0][0].content
                tool_result = calls[1].args[0][-1].content
                for text in (prompt, tool_result):
                    self.assertIn(self.reason.content, text)
                    self.assertEqual("待复核（可信度低）" in text, enabled)
        self.assertIsNone(self.store.get(self.reason.id).confirmed_at)

    async def test_only_the_final_request_after_search_is_reserved_for_an_answer(self):
        searches = [
            AssistantMessage(
                tool_calls=(ToolCall(str(n), "memory_search", '{"query":"青禾"}'),)
            )
            for n in (1, 2)
        ]
        calls = await self.send(*searches, max_steps=3)
        self.assertTrue(all(call.kwargs["tools"] for call in calls[:2]))
        self.assertEqual(calls[2].kwargs["tools"], ())
        self.assertIn("工具调用已结束", calls[2].args[0][0].content)
        self.assertNotIn("工具调用已结束", calls[1].args[0][0].content)
        self.assertIn(self.decision.content, calls[2].args[0][-1].content)
        (first,) = await self.send(max_steps=1)
        self.assertTrue(first.kwargs["tools"])
        mixed = AssistantMessage(
            tool_calls=(*searches[0].tool_calls, ToolCall("e", "echo", '{"text":"X"}'))
        )
        last = (await self.send(mixed, max_steps=2))[-1]
        self.assertTrue(last.kwargs["tools"])

    async def test_off_disables_markdown_lookup_and_mutation_even_with_overrides(self):
        MemoryStore(self.home / "memories").update("user", "add", "hidden marker")
        calls = await self.send(
            request("memory_write", action="add", content="unexpected"),
            memory_policy=MemoryPolicy("off", "off", strategy="cards"),
            policy=ToolPolicy({"memory_write": Permission.ALLOW}),
        )
        names = {tool.name for tool in calls[0].kwargs["tools"]}
        self.assertFalse(names & {"memory", "memory_search", "memory_write"})
        self.assertNotIn("hidden marker", calls[0].args[0][0].content)
        self.assertNotIn(self.decision.content, calls[0].args[0][0].content)
        self.assertIn("未知工具", calls[1].args[0][-1].content)
        self.assertEqual(
            self.store.db.execute("SELECT count(*) FROM memories").fetchone()[0], 2
        )

    async def test_manual_mode_requires_per_query_confirmation(self):
        approve = AsyncMock(return_value=False)
        policy = ToolPolicy({"memory_search": Permission.ALLOW}, approve)
        mode = MemoryPolicy("manual", "off", strategy="cards")
        query = request("memory_search", query="青禾")
        blocked = await self.send(query, policy=policy, memory_policy=mode)
        approve.assert_awaited_once()
        self.assertNotIn(self.decision.content, str(blocked))
        self.assertIn("拒绝", blocked[1].args[0][-1].content)
        approve.return_value = True
        allowed = await self.send(query, policy=policy, memory_policy=mode)
        self.assertNotIn(self.decision.content, allowed[0].args[0][0].content)
        self.assertIn(self.decision.content, allowed[1].args[0][-1].content)

    async def test_approved_write_is_bound_to_host_turn_and_survives_timeout(self):
        proposal = request("memory_write", action="add", content="项目暗号红枫")
        events = []
        with self.assertRaises(ProviderError):
            await self.send(
                proposal,
                ProviderError("offline"),
                policy=ToolPolicy(confirm=AsyncMock(return_value=True)),
                on_event=events.append,
            )
        self.assertEqual(
            self.store.db.execute("SELECT count(*) FROM turns").fetchone()[0], 0
        )
        self.assertEqual(
            self.store.db.execute(
                "SELECT turn_id,operation_id FROM memory_sources WHERE turn_id!='seed'"
            ).fetchall(),
            [(events[0].turn_id, "call-1")],
        )
        found = await self.send(request("memory_search", query="红枫"))
        self.assertIn("项目暗号红枫", found[1].args[0][-1].content)

    async def test_legacy_deny_also_protects_project_memory(self):
        approve = AsyncMock(return_value=True)
        result = await self.send(
            request("memory_write", action="add", content="new"),
            policy=ToolPolicy({"memory": Permission.DENY}, approve),
        )
        self.assertIn("拒绝", result[1].args[0][-1].content)
        approve.assert_not_awaited()

    async def test_same_turn_correction_and_forget_remove_old_references(self):
        policy = ToolPolicy(confirm=AsyncMock(return_value=True))
        events = []
        item = self.decision
        calls = await self.send(
            request(
                "memory_write",
                action="correct",
                memory_id=item.id,
                version=1,
                content="青禾改为在线构建",
            ),
            policy=policy,
            on_event=events.append,
        )
        self.assertIn(item.content, calls[0].args[0][0].content)
        self.assertNotIn(item.content, calls[1].args[0][0].content)
        self.assertEqual(
            self.store.db.execute("SELECT turn_id FROM turns").fetchone()[0],
            events[0].turn_id,
        )
        current = self.store.get(item.id)
        self.assertEqual(self.store.sources(current), [events[0].turn_id])
        calls = await self.send(
            request("memory_write", action="forget", memory_id=item.id, version=2),
            policy=policy,
        )
        self.assertIn(current.content, calls[0].args[0][0].content)
        self.assertNotIn(current.content, calls[1].args[0][0].content)
        self.assertIn("原始会话", calls[1].args[0][-1].content)
        with self.assertRaises(ValueError):
            self.store.get(item.id, history=True)

    def test_optional_memory_cannot_displace_recent_exchange(self):
        system = TextMessage("system", "policy")
        history = [TextMessage("user", "question"), AssistantMessage("answer")]
        current = [TextMessage("user", "followup")]
        ctx = TurnContext(
            system, history, [], ContextBudget(300, 50), lambda: ["long" * 100, "short"]
        )
        result = ctx.prepare(current)
        self.assertIn("short", result[0].content)
        self.assertNotIn("long", result[0].content)
        self.assertEqual(result[1:], [*history, *current])

    def test_env_and_both_terminal_flags(self):
        env = self.root / ".env"
        env.write_text("LEPUS_MEMORY_GRAPH=true\nLEPUS_MEMORY_WRITE=off")
        with patch.dict(
            os.environ,
            {
                "LEPUS_MODEL": "test",
                "LEPUS_BASE_URL": "https://example.invalid",
                "LEPUS_API_KEY": "stub",
                "LEPUS_MEMORY_READ": "manual",
            },
            clear=True,
        ):
            self.assertEqual(
                Settings.load(env).memory, MemoryPolicy("manual", "off", True)
            )
            args = terminal_parser("test", "test").parse_args(
                ["--no-memory-graph", "--memory-read", "off"]
            )
            self.assertEqual(
                Settings.load(env, memory_options=memory_options(args)).memory,
                MemoryPolicy("off", "off", False),
            )
            os.environ["LEPUS_MEMORY_GRAPH"] = "typo"
            with self.assertRaisesRegex(ValueError, "LEPUS_MEMORY_GRAPH"):
                Settings.load(env)
