import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent.core.agent import run_agent
from lepus_agent.memory.history import REPLAY_TURNS, open_session
from lepus_agent.memory.notes import MemoryStore
from lepus_agent.provider.base import AssistantMessage, ProviderError, TextMessage
from lepus_agent.tools import Permission, ToolCall, ToolPolicy, ToolResult


class AgentMemoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.workspace = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.workspace / "profile"
        self.home.mkdir()

    async def turn(self, prompt, *replies, session_id=None):
        provider = Mock()
        provider.complete = AsyncMock(side_effect=replies)
        await run_agent(
            prompt,
            provider,
            home=self.home,
            workspace=self.workspace,
            session_id=session_id,
            policy=ToolPolicy({"memory": Permission.ALLOW}),
        )
        return provider.complete.await_args_list

    async def test_new_sessions_share_notes_but_only_named_sessions_replay_messages(
        self,
    ):
        (self.home / "SOUL.md").write_text("Lepus identity")
        (self.workspace / "AGENTS.md").write_text("Project guidance")
        call = ToolCall(
            "pref",
            "memory",
            '{"target":"user","action":"add","content":"偏好中文回复"}',
        )
        request = AssistantMessage(
            tool_calls=(call,), reasoning_content="provider context"
        )
        final = AssistantMessage("已保存")
        first = await self.turn("记住偏好", request, final, session_id="planning")
        system = first[0].args[0][0]
        self.assertEqual(system.role, "system")
        self.assertLess(
            system.content.index("Lepus identity"),
            system.content.index("Project guidance"),
        )
        self.assertNotIn("偏好中文回复", system.content)
        self.assertEqual(first[1].args[0][0], system)
        result = first[1].args[0][-1]
        self.assertEqual(result, ToolResult("pref", "已更新 USER.md。"))

        second = await self.turn(
            "继续", AssistantMessage("好的"), session_id="planning"
        )
        messages = second[0].args[0]
        self.assertIn("偏好中文回复", messages[0].content)
        self.assertEqual(
            messages[1:],
            [
                TextMessage("user", "记住偏好"),
                request,
                result,
                final,
                TextMessage("user", "继续"),
            ],
        )
        fresh = await self.turn("新话题", AssistantMessage("你好"))
        self.assertEqual(fresh[0].args[0], [messages[0], TextMessage("user", "新话题")])

    async def test_failed_turn_is_not_partially_replayed(self):
        await self.turn("初始", AssistantMessage("ok"), session_id="s")
        with self.assertRaises(ProviderError):
            await self.turn(
                "未完成",
                AssistantMessage(tool_calls=(ToolCall("1", "echo", '{"text":"x"}'),)),
                ProviderError("offline"),
                session_id="s",
            )
        calls = await self.turn("重试", AssistantMessage("ok"), session_id="s")
        self.assertEqual(
            calls[0].args[0][1:],
            [
                TextMessage("user", "初始"),
                AssistantMessage("ok"),
                TextMessage("user", "重试"),
            ],
        )

    async def test_project_instructions_follow_workspace_read_boundaries(self):
        project = self.workspace / "project"
        project.mkdir()
        self.workspace = project
        instructions = project / "AGENTS.md"
        for target in [project.parent / "outside", project / ".env"]:
            target.write_text("private marker")
            instructions.symlink_to(target)
            with (
                self.subTest(target=target),
                self.assertLogs("lepus_agent.core.prompt", level="WARNING"),
            ):
                calls = await self.turn("问", AssistantMessage("答"))
                self.assertNotIn("private marker", calls[0].args[0][0].content)
            instructions.unlink()

        guide = project / "guide.md"
        guide.write_text("use local settings")
        instructions.symlink_to(guide)
        calls = await self.turn("问", AssistantMessage("答"))
        self.assertIn("use local settings", calls[0].args[0][0].content)

    def test_only_one_writer_can_run_the_same_session(self):
        with (
            open_session(self.home, "a"),
            open_session(self.home, "b"),
            self.assertRaisesRegex(ValueError, "会话正在运行"),
            open_session(self.home, "a"),
        ):
            self.fail("overlapping turns")

    def test_replay_window_keeps_complete_turns(self):
        with open_session(self.home, "test") as history:
            for i in range(REPLAY_TURNS + 1):
                history.append_turn(
                    [TextMessage("user", str(i)), AssistantMessage("ok")]
                )
            history_messages = history.load()
        self.assertEqual(len(history_messages), 2 * REPLAY_TURNS)
        self.assertEqual(history_messages[0], TextMessage("user", "1"))
        self.assertEqual(history_messages[-2], TextMessage("user", str(REPLAY_TURNS)))

    def test_curated_notes_can_be_corrected_and_forgotten(self):
        notes = MemoryStore(self.home / "memories")
        notes.update("memory", "add", "Python")
        notes.update("memory", "add", "Python")
        notes.update("memory", "replace", "Python 3.14", "Python")
        notes.update("user", "add", "中文")
        with self.assertRaises(ValueError):
            notes.update("memory", "add", "x" * 2201)
        self.assertEqual(notes.read("memory"), "Python 3.14")
        notes.update("memory", "remove", old_text="Python 3.14")
        self.assertEqual(notes.read("memory"), "")
        self.assertEqual(notes.read("user"), "中文")
