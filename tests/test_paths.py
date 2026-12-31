import os
import unittest
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from lepus_agent.config import Settings, profile_home
from lepus_agent.terminal import Conversation
from lepus_agent.tools.read_file import read_file_tool


class ProfilePathsTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.root = directory / "lepus-agent"
        self.root.mkdir()
        self.enterContext(patch("lepus_agent.config.PROJECT_ROOT", self.root))
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.enterContext(chdir(directory))
        Path(".env").write_text("LEPUS_HOME=../other\n")
        (self.root / ".env").write_text(
            "LEPUS_BASE_URL=https://example.test/v1\nLEPUS_MODEL=test\nLEPUS_API_KEY=test\n"
        )

    def test_launch_from_elsewhere_uses_checkout_even_offline(self):
        home = self.root / ".lepus"
        self.assertEqual(Settings.load().home, home)
        self.assertEqual(profile_home(), home)
        os.environ["LEPUS_API_KEY"] = ""
        chat = Conversation(None, {})
        self.assertEqual(chat.home, home)
        self.assertIn("暂无会话索引", chat.session_details("index"))
        self.assertFalse((home / "state.db").exists())
        self.assertFalse(Path(".lepus").exists())
        os.environ["LEPUS_HOME"] = ".lepus/another"
        self.assertEqual(profile_home(), home / "another")

    def test_escape_and_redirected_storage_are_rejected(self):
        for value in ("..", ".", str(self.root.parent / "other")):
            os.environ["LEPUS_HOME"] = value
            with self.assertRaisesRegex(ValueError, "LEPUS_HOME"):
                profile_home()
        del os.environ["LEPUS_HOME"]
        home = profile_home()
        home.mkdir()
        (home / "memories").symlink_to(self.root.parent)
        with self.assertRaisesRegex(ValueError, "符号链接"):
            Settings.load()

    def test_read_tool_cannot_access_other_local_profiles(self):
        home = profile_home()
        home.mkdir()
        (home / "SOUL.md").write_text("private")
        (self.root / "alias").symlink_to(home / "SOUL.md")
        read = read_file_tool(self.root, home / "different").handler
        for name in (".lepus/SOUL.md", "alias"):
            with self.assertRaisesRegex(ValueError, "个人资料"):
                read(name)
