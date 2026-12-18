import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent.application import migrations
from lepus_agent.application.runtime import open_session
from lepus_agent.core.agent import run_agent
from lepus_agent.core.context import ContextBudget, TurnContext, _message_cost
from lepus_agent.events import RunEvent
from lepus_agent.memory.store import AtomicStore
from lepus_agent.provider.base import AssistantMessage, TextMessage
from lepus_agent.sessions.history import REPLAY_TURNS
from lepus_agent.sessions.summary import load_digest, summarize_prefix
from lepus_agent.tools import ToolCall, ToolResult
from tests.legacy import schema_at


class SummaryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / "home"

    async def test_window_and_incremental_cursor(self):
        with open_session(self.home, "s", self.root) as session:
            for i in range(REPLAY_TURNS + 1):
                session.append_turn(
                    [
                        TextMessage("user", f"采用策略-{i:02}。下一步复核"),
                        AssistantMessage("收到"),
                    ]
                )
        complete = AsyncMock(return_value=AssistantMessage("ok"))
        for expected in (1, 2):
            await run_agent(
                "继续",
                Mock(complete=complete),
                home=self.home,
                workspace=self.root,
                session_id="s",
            )
            messages = complete.await_args.args[0]
            self.assertIn("采用策略-00", messages[0].content)
            self.assertIn("下一步复核", messages[0].content)
            self.assertNotIn(f"策略-{expected:02}", messages[0].content)
            self.assertIn(f"策略-{expected:02}", messages[1].content)
            self.assertEqual(len(messages), 2 * REPLAY_TURNS + 2)
            with open_session(self.home, "s", self.root) as session:
                self.assertEqual(
                    load_digest(session.db, str(self.root), "s").turn_count, expected
                )
        self.assertEqual(complete.await_count, 2)
        with open_session(self.home, "s", self.home) as other:
            self.assertEqual(summarize_prefix(other, 0), "")

    def test_budget_boundary_can_move_without_duplication(self):
        with open_session(self.home, "s", self.root) as session:
            for i in range(6):
                session.append_turn(
                    [
                        TextMessage("user", f"项目{i} 约定"),
                        AssistantMessage(
                            tool_calls=(ToolCall("a", "echo", "{}"),),
                            reasoning_content="hidden",
                        ),
                        ToolResult("a", "private" * 30),
                        AssistantMessage(f"答复{i}"),
                    ]
                )
            for size in (1200, 1800, 1200, 3000):
                budget = ContextBudget(size, 100)
                context = TurnContext(
                    TextMessage("system", "身份"),
                    session.load(),
                    [],
                    budget,
                    summary=lambda n: summarize_prefix(session, n),
                )
                result = context.prepare([TextMessage("user", "问题")])
                if size == 3000:
                    self.assertEqual(result[0].content, "身份")
                else:
                    self.assertIn("项目0", result[0].content)
                self.assertNotIn("hidden", result[0].content)
                self.assertNotIn("private", result[0].content)
                self.assertIn("项目5", str(result[1:]))
                for item in result[1:-1]:
                    if isinstance(item, TextMessage):
                        self.assertNotIn(item.content, result[0].content)
                self.assertLessEqual(
                    sum(_message_cost(m) for m in result) + budget.output + 16, size
                )
            self.assertEqual(len(session.load()), 24)

    def test_forget_purges_digest_and_blocks_regeneration(self):
        with open_session(self.home, "s", self.root) as session:
            session.record_event(
                RunEvent("turn.completed", "s", "one"),
                [TextMessage("user", "青禾"), AssistantMessage("ok")],
            )
            session.append_turn(
                [TextMessage("user", "api_key=private"), AssistantMessage("skip")]
            )
            store = AtomicStore(session.db, self.root, "one")
            item = store.record("青禾")
            self.assertIn("青禾", summarize_prefix(session, 0))
            self.assertNotIn("private", summarize_prefix(session, 0))
            store.forget(item.id, 1)
            self.assertEqual(load_digest(session.db, str(self.root), "s").turn_count, 0)
            self.assertEqual(summarize_prefix(session, 0), "")

    def test_upgrade_v1_preserves_data(self):
        with (
            schema_at(1),
            open_session(self.home, "s", self.root) as session,
        ):
            db = session.db
            # Seed the original schema directly. Today's writer needs the
            # classification columns that the migration is about to add.
            with db:
                db.execute(
                    "INSERT INTO memories VALUES ('id',?,'fact',1,0)", (str(self.root),)
                )
                db.execute("""INSERT INTO memory_versions VALUES
                    (1,'id',1,'old','[]',1,NULL,1,NULL,NULL)""")
                db.execute("INSERT INTO memory_sources VALUES(1,'run','op','hash')")
                db.execute(
                    "INSERT INTO memory_fts(rowid,terms,aliases) VALUES(1,'old','')"
                )
        with open_session(self.home, "s", self.root) as session:
            db = session.db
            store = AtomicStore(db, self.root, "run")
            migrations.migrate(db)
            item = store.get("id")
            self.assertEqual(item.content, "old")
            self.assertEqual(store.sources(item), ["run"])
            self.assertEqual((item.domain, item.signal, item.declared), ("", "", False))
            self.assertEqual(store.revise("id", 1, "new", domain="工具").version, 2)
            self.assertEqual(load_digest(db, str(self.root), "s").turn_count, 0)
            self.assertEqual(db.execute("pragma foreign_key_check").fetchall(), [])
