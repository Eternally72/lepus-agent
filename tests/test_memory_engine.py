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
from lepus_agent.provider.base import AssistantMessage, TextMessage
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
        complete = AsyncMock(side_effect=[*replies, AssistantMessage("ok")])
        await run_agent(
            "青禾构建",
            Mock(complete=complete),
            home=self.home,
            workspace=self.workspace,
            **kwargs,
        )
        return complete.await_args_list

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
        self.assertIn("没有匹配的会话摘要", calls[2].args[0][-1].content)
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
            memory_policy=MemoryPolicy("off", "off"),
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
        mode = MemoryPolicy("manual", "off")
        MemoryStore(self.home / "memories").update("user", "add", self.decision.content)
        query = request("memory_search", query="USER.md")
        blocked = await self.send(query, policy=policy, memory_policy=mode)
        approve.assert_awaited_once()
        self.assertNotIn(self.decision.content, str(blocked))
        self.assertIn("拒绝", blocked[1].args[0][-1].content)
        approve.return_value = True
        allowed = await self.send(query, policy=policy, memory_policy=mode)
        self.assertNotIn(self.decision.content, allowed[0].args[0][0].content)
        self.assertIn(self.decision.content, allowed[1].args[0][-1].content)

    async def test_legacy_deny_also_protects_project_memory(self):
        approve = AsyncMock(return_value=True)
        result = await self.send(
            request("memory", action="add", target="user", content="new"),
            policy=ToolPolicy({"memory": Permission.DENY}, approve),
        )
        self.assertIn("拒绝", result[1].args[0][-1].content)
        approve.assert_not_awaited()

    async def test_memory_tool_details_are_local_after_the_turn_even_when_resuming_chat(
        self,
    ):
        note = MemoryStore(self.home / "memories")
        note.update("user", "add", "活动地点是南塔会馆")
        lookup = ToolCall("private", "memory_search", '{"query":"USER.md"}')
        echo = ToolCall("echo", "echo", '{"text":"public-receipt"}')
        calls = await self.send(
            AssistantMessage(tool_calls=(lookup, echo)), session_id="replay"
        )
        self.assertIn("南塔会馆", str(calls[1].args[0]))
        note.update("user", "remove", old_text="活动地点是南塔会馆")
        replay = await self.send(
            session_id="replay", memory_policy=MemoryPolicy(read="off")
        )
        messages = replay[0].args[0]
        self.assertNotIn("南塔会馆", str(messages))
        self.assertNotIn("memory_search", str(messages))
        self.assertIn("public-receipt", str(messages))
        with open_session(self.home, "replay", self.workspace) as session:
            self.assertIn("南塔会馆", str(session.load()))

    async def test_read_then_approved_note_edit_completes_without_replaying_old_note(
        self,
    ):
        note = MemoryStore(self.home / "memories")
        note.update("user", "add", "回答首选 AsterTXT")
        approve = AsyncMock(return_value=True)
        calls = await self.send(
            request("memory_search", query="USER.md"),
            AssistantMessage(
                tool_calls=(
                    ToolCall(
                        "edit",
                        "memory",
                        json.dumps(
                            {
                                "target": "user",
                                "action": "replace",
                                "old_text": "回答首选 AsterTXT",
                                "content": "回答首选 FrostPDF",
                            }
                        ),
                    ),
                )
            ),
            memory_policy=MemoryPolicy(read="manual"),
            tool_policy=ToolPolicy(confirm=approve),
            session_id="edit",
        )
        self.assertEqual(note.read("user"), "回答首选 FrostPDF")
        self.assertEqual(approve.await_count, 2)
        self.assertIn("AsterTXT", str(calls[1].args[0]))
        self.assertNotIn("AsterTXT", str(calls[2].args[0]))
        replay = await self.send(session_id="edit")
        self.assertNotIn("AsterTXT", str(replay[0].args[0]))
        self.assertIn("FrostPDF", str(replay[0].args[0]))

    async def test_external_write_during_approval_is_not_mistaken_for_our_edit(self):
        note = MemoryStore(self.home / "memories")
        note.update("user", "add", "保留这一项")

        async def approve(call):
            if call.name == "memory":
                # Another editor appends an entry but leaves old_text intact.
                note.update("user", "add", "在审批期间补充")
            return True

        with self.assertRaisesRegex(ValueError, "记忆发生变化"):
            await self.send(
                request("memory_search", query="USER.md"),
                request(
                    "memory", action="remove", target="user", old_text="保留这一项"
                ),
                memory_policy=MemoryPolicy(read="manual"),
                tool_policy=ToolPolicy(confirm=approve),
            )
        self.assertEqual(note.read("user"), "保留这一项\n§\n在审批期间补充")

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
                ["--memory-read", "off", "--memory-write", "explicit"]
            )
            self.assertEqual(
                Settings.load(env, memory_options=memory_options(args)).memory,
                MemoryPolicy("off", "explicit", True),
            )
            os.environ["LEPUS_MEMORY_GRAPH"] = "typo"
            with self.assertRaisesRegex(ValueError, "LEPUS_MEMORY_GRAPH"):
                Settings.load(env)
