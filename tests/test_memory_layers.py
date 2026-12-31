"""Cross-layer behavior through the public memory interfaces."""

import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from lepus_agent import api


class MemoryLayerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / "home"
        self.db = self.enterContext(api.open_state(self.home))

    def test_inspection_never_initializes_an_absent_home_and_obeys_read_policy(self):
        missing = self.root / "missing"
        empty = asyncio.run(api.session_memory(home=missing, workspace=self.root))
        self.assertFalse(empty.index or empty.summaries or empty.unprocessed)
        self.assertFalse(missing.exists())
        with self.assertRaisesRegex(ValueError, "已关闭"):
            asyncio.run(
                api.session_memory(
                    home=self.home,
                    workspace=self.root,
                    policy=api.MemoryPolicy(read="off"),
                )
            )
