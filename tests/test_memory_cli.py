import io
import os
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from lepus_agent.lepus_cli.memory import main


class MemoryCliTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.enterContext(patch("lepus_agent.config.PROJECT_ROOT", root))
        self.enterContext(
            patch.dict(os.environ, {"LEPUS_HOME": str(root / "home")}, clear=True)
        )

    def command(self, *args, expected=0):
        with (
            patch("sys.argv", ["lepus-memory", *args]),
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()) as err,
        ):
            self.assertEqual(main(), expected, err.getvalue())
            return (err if expected else out).getvalue().strip()

    def test_offline_project_and_global_history(self):
        item = self.command("add", "青禾旧方案", "--from", "2025-01-01", "--id-only")
        self.command("update", item, "青禾新方案", "--version", "1")
        self.assertIn("旧方案", self.command("search", "青禾", "--at", "2025-06-01"))
        self.assertNotIn("旧方案", self.command("list"))
        self.assertIn(
            "local-", self.command("get", item, "--version", "1", "--history")
        )
        self.command("add", "全局偏好", "--global")
        Path("other").mkdir()
        with chdir("other"):
            self.assertIn("全局偏好", self.command("list"))
            self.assertNotIn(item, self.command("list", "--history"))
            self.command("get", item, expected=1)
        self.command("archive", item, "--version", "2")
        self.assertNotIn(item, self.command("list"))
        self.command("restore", item, "--version", "2")
        self.assertIn(item, self.command("list"))
        self.command("forget", item, "--version", "1", "--yes", expected=1)
        self.assertIn(
            "会话历史", self.command("forget", item, "--version", "2", "--yes")
        )
        self.assertNotIn(item, self.command("list", "--history"))

    def test_alias_graph_modes_time_and_disabled_writes(self):
        event = self.command(
            "add", "CI 出错", "--kind", "event", "--occurred", "2025-03-13", "--id-only"
        )
        self.command("add", "编译调整", "--related", event, "--relation", "caused_by")
        self.assertNotIn(event, self.command("search", "编译", "--no-graph"))
        self.assertIn(event, self.command("search", "编译", "--graph"))
        self.assertNotIn(event, self.command("list", "--before", "2025-03-13"))
        self.assertIn(event, self.command("list", "--since", "2025-03-13"))
        os.environ["LEPUS_MEMORY_WRITE"] = "off"
        self.command("add", "禁止写入", expected=1)
        os.environ["LEPUS_MEMORY_READ"] = "off"
        self.command("list", expected=1)
