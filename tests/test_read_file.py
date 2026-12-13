import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from lepus_agent.tools.read_file import MAX_OUTPUT_CHARS, read_file_tool


class ReadFileTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.workspace = self.root / "project"
        self.workspace.mkdir()
        self.read = read_file_tool(self.workspace, self.root / "profile").handler

    def test_rejects_paths_outside_workspace_including_symlinks(self):
        outside = self.root / "outside.txt"
        outside.write_text("outside")
        (self.workspace / "link").symlink_to(outside)
        for path in [str(outside), "../outside.txt", "link"]:
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.read(path)

    def test_rejects_credentials_and_binary_files(self):
        (self.workspace / ".env").write_text("secret")
        (self.workspace / "alias").symlink_to(self.workspace / ".env")
        (self.workspace / "data").write_bytes(b"a\x00b")
        for path in [".env", "alias", "data"]:
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.read(path)

    def test_bounds_ranges_and_long_lines(self):
        (self.workspace / "text").write_text("a\nb\n" + "c" * 50_000)
        self.assertEqual(self.read("text", 2, 2), "text:2: b")
        self.assertIn("共 3 行", self.read("text", 4))
        self.assertLess(len(self.read("text", 3)), MAX_OUTPUT_CHARS + 40)
        for start, end in [(True, 2), (0, 2), (3, 1), (1, 201)]:
            with self.subTest(start=start, end=end), self.assertRaises(ValueError):
                self.read("text", start, end)
