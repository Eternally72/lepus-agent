import io
import json
import sqlite3
import unittest
from contextlib import chdir, closing, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

from lepus_agent.application.runtime import open_session
from lepus_agent.cli import main
from lepus_agent.core.agent import run_agent
from lepus_agent.core.context import ContextBudget
from lepus_agent.provider.base import AssistantMessage, ProviderError
from lepus_agent.tools import Permission, ToolCall, ToolPolicy, ToolResult


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / "profile"
        self.memory_call = ToolCall(
            "m1", "memory", '{"action":"add","target":"user","content":"中文"}'
        )

    async def turn(self, provider, **kwargs):
        return await run_agent(
            "问题",
            provider,
            home=self.home,
            workspace=self.root,
            session_id="test",
            **kwargs,
        )

    async def test_long_file_is_trimmed_on_wire_and_stored_in_full(self):
        (self.root / "long.txt").write_text("文字" * 1700, encoding="utf-8")
        call = ToolCall("f1", "read_file", '{"path":"long.txt"}')
        complete = AsyncMock(
            side_effect=[AssistantMessage(tool_calls=(call,)), AssistantMessage("ok")]
        )
        await self.turn(Mock(complete=complete), budget=ContextBudget(4000, 400))
        outbound = complete.await_args.args[0]
        self.assertEqual(outbound[-2].tool_calls, (call,))
        self.assertEqual(outbound[-1].tool_call_id, "f1")
        self.assertIn("已截断", outbound[-1].content)
        with open_session(self.home, "test") as session:
            self.assertEqual(
                session.load()[-2], ToolResult("f1", "long.txt:1: " + "文字" * 1700)
            )
        follow_up = AsyncMock(return_value=AssistantMessage("done"))
        await self.turn(Mock(complete=follow_up), budget=ContextBudget(4000, 400))
        replay = follow_up.await_args.args[0]
        self.assertEqual(replay[1:3], outbound[1:3])
        self.assertEqual(replay[3].tool_call_id, "f1")
        self.assertIn("已截断", replay[3].content)
        self.assertEqual(replay[4], AssistantMessage("ok"))
        with open_session(self.home, "test") as session:
            self.assertEqual(len(session.load()), 6)
            self.assertIn("文字" * 1700, session.load()[2].content)

    async def test_observer_sees_committed_turn_and_failure_cannot_undo_it(self):
        observed = []

        def observer(event):
            if event.kind == "turn.completed":
                with closing(sqlite3.connect(self.home / "state.db")) as db:
                    observed.append(
                        db.execute("SELECT COUNT(*) FROM turns").fetchone()[0]
                    )
                raise RuntimeError("listener failed")

        provider = Mock(complete=AsyncMock(return_value=AssistantMessage("ok")))
        with self.assertLogs(level="ERROR"):
            self.assertEqual(await self.turn(provider, on_event=observer), "ok")
        self.assertEqual(observed, [1])
        with open_session(self.home, "test") as session:
            self.assertEqual(len(session.load()), 2)

    async def test_failed_completion_event_rolls_back_the_turn(self):
        with open_session(self.home, "test") as session:
            session.db.execute("""
                CREATE TRIGGER reject_completion BEFORE INSERT ON run_events
                WHEN NEW.kind = 'turn.completed'
                BEGIN SELECT RAISE(ABORT, 'commit failed'); END
            """)
        events = []
        provider = Mock(complete=AsyncMock(return_value=AssistantMessage("ok")))
        with self.assertRaisesRegex(sqlite3.IntegrityError, "commit failed"):
            await self.turn(provider, on_event=events.append)
        self.assertEqual(
            [e.kind for e in events], ["turn.started", "model.started", "turn.failed"]
        )
        with open_session(self.home, "test") as session:
            self.assertEqual(session.load(), [])

    async def test_declined_and_denied_memory_never_execute_and_model_gets_result(self):
        for mode in [Permission.ASK, Permission.DENY]:
            with self.subTest(mode=mode):
                confirm = AsyncMock(return_value=False)
                events = []
                complete = AsyncMock(
                    side_effect=[
                        AssistantMessage(tool_calls=(self.memory_call,)),
                        AssistantMessage("ok"),
                    ]
                )
                await self.turn(
                    Mock(complete=complete),
                    policy=ToolPolicy({"memory": mode}, confirm),
                    on_event=events.append,
                )
                kinds = [e.kind for e in events]
                self.assertIn("tool.denied", kinds)
                self.assertNotIn("tool.started", kinds)
                self.assertEqual(confirm.await_count, int(mode == Permission.ASK))
                self.assertEqual(
                    complete.await_args.args[0][-1],
                    ToolResult("m1", "权限拒绝：memory 未执行"),
                )
                self.assertFalse((self.home / "memories" / "USER.md").exists())

    async def test_confirmed_write_is_recorded_even_when_next_request_fails(self):
        events = []
        complete = AsyncMock(
            side_effect=[
                AssistantMessage(tool_calls=(self.memory_call,)),
                ProviderError("timeout"),
            ]
        )
        confirm = AsyncMock(return_value=True)
        with self.assertRaises(ProviderError):
            await self.turn(
                Mock(complete=complete),
                policy=ToolPolicy(confirm=confirm),
                on_event=events.append,
            )
        confirm.assert_awaited_once_with(self.memory_call)
        self.assertEqual(
            (self.home / "memories" / "USER.md").read_text().strip(), "中文"
        )
        self.assertEqual(
            [e.kind for e in events],
            [
                "turn.started",
                "model.started",
                "tool.approval_requested",
                "tool.started",
                "tool.succeeded",
                "model.started",
                "turn.failed",
            ],
        )
        self.assertEqual({e.session_id for e in events}, {"test"})
        self.assertEqual(len({e.turn_id for e in events}), 1)
        success = events[4]
        self.assertEqual(
            (success.tool_name, success.tool_call_id, success.step), ("memory", "m1", 1)
        )
        with closing(sqlite3.connect(self.home / "state.db")) as db:
            rows = db.execute(
                "SELECT kind, tool_call_id FROM run_events WHERE turn_id=? ORDER BY id",
                (success.turn_id,),
            ).fetchall()
            self.assertEqual(rows, [(e.kind, e.tool_call_id) for e in events])
            self.assertEqual(db.execute("SELECT count(*) FROM turns").fetchone()[0], 0)


class ProjectReadingTests(unittest.TestCase):
    def test_cli_reads_project_readme_and_traces_to_stderr(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        project = root / "sample"
        project.mkdir()
        command = "python -m unittest discover"
        line = 3
        (project / "README.md").write_text(
            f"# 示例项目\n运行测试\n{command}\n其他说明\n", encoding="utf-8"
        )

        async def complete(messages, *, tools):
            if not isinstance(messages[-1], ToolResult):
                self.assertIn("read_file", [t.name for t in tools])
                args = json.dumps(
                    {"path": "README.md", "start_line": line, "end_line": line}
                )
                return AssistantMessage(
                    tool_calls=(ToolCall("read1", "read_file", args),)
                )
            self.assertEqual(messages[-1].content, f"README.md:{line}: {command}")
            return AssistantMessage(messages[-1].content)

        with (
            chdir(project),
            patch("lepus_agent.config.PROJECT_ROOT", root),
            patch.dict(
                "os.environ",
                {
                    "LEPUS_HOME": "profile",
                    "LEPUS_MODEL": "fake",
                    "LEPUS_API_KEY": "test",
                    "LEPUS_BASE_URL": "https://example.test/v1",
                },
                clear=True,
            ),
            patch(
                "sys.argv",
                [
                    "lepus",
                    "--trace",
                    "--session",
                    "read",
                    "--tool-permission",
                    "read_file=allow",
                    "读 README，怎么运行测试？",
                ],
            ),
            patch("lepus_agent.cli.openai_provider") as connect,
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()) as err,
        ):
            connect.return_value.__aenter__.return_value.complete = complete
            self.assertEqual(main(), 0)
        self.assertEqual(out.getvalue().strip(), f"README.md:{line}: {command}")
        events = [
            json.loads(s) for s in err.getvalue().splitlines() if s.startswith("{")
        ]
        self.assertEqual(
            [e["kind"] for e in events],
            [
                "turn.started",
                "model.started",
                "tool.started",
                "tool.succeeded",
                "model.started",
                "turn.completed",
            ],
        )
