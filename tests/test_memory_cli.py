import io
import json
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

    def test_episodes_preserve_repeated_events(self):
        os.environ["LEPUS_MEMORY_ARCHITECTURE"] = "legacy"
        for date in ("2026-10-01", "2026-11-01"):
            self.command("add", "周末骑行", "--kind", "event", "--occurred", date)
        text = self.command("episodes")
        self.assertEqual(text.count("L1 情境"), 2)
        for date in ("2026-10-01", "2026-11-01"):
            self.assertIn(date, text)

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

    def test_evaluate_needs_no_profile_or_api_credentials(self):
        report = json.loads(self.command("evaluate", "--json", "--k", "1"))
        self.assertEqual(report["k"], 1)
        self.assertTrue(report["isolated"])
        self.assertFalse(report["answers"])
        self.assertTrue(all(m["multihop"] == 0 for m in report["metrics"]))
        self.assertIn("K", self.command("evaluate", "--k", "21", expected=1))
        self.assertFalse(Path(os.environ["LEPUS_HOME"]).exists())

    def test_search_settings_and_explicit_limit(self):
        items = [
            self.command("add", name, "--id-only") for name in ("图纸甲", "图纸乙")
        ]
        os.environ["LEPUS_MEMORY_RECALL_LIMIT"] = "1"
        result = self.command("search", "图纸")
        self.assertEqual(sum(key in result for key in items), 1)
        result = self.command("search", "图纸", "--limit", "2")
        self.assertTrue(all(key in result for key in items))
        os.environ["LEPUS_MEMORY_CANDIDATE_LIMIT"] = "1"
        result = self.command("search", "图纸", "--limit", "2")
        self.assertEqual(sum(key in result for key in items), 1)

    def test_alias_graph_modes_time_and_disabled_writes(self):
        event = self.command(
            "add", "CI 出错", "--kind", "event", "--occurred", "2025-03-13", "--id-only"
        )
        self.command("add", "编译调整", "--related", event, "--relation", "caused_by")
        self.assertNotIn(event, self.command("search", "编译", "--no-graph"))
        self.assertIn(event, self.command("search", "编译", "--graph"))
        self.assertIn(
            event, self.command("search", "编译为何调整", "--graph-mode", "auto")
        )
        os.environ["LEPUS_MEMORY_GRAPH_MODE"] = "auto"
        self.assertNotIn(event, self.command("search", "编译调整"))
        self.assertNotIn(event, self.command("search", "编译为何调整", "--no-graph"))
        self.assertIn(event, self.command("search", "编译调整", "--graph"))
        self.assertNotIn(event, self.command("list", "--before", "2025-03-13"))
        self.assertIn(event, self.command("list", "--since", "2025-03-13"))
        os.environ["LEPUS_MEMORY_WRITE"] = "off"
        self.command("add", "禁止写入", expected=1)
        os.environ["LEPUS_MEMORY_READ"] = "off"
        self.command("list", expected=1)

    def test_domains_and_profile_work_without_model_configuration(self):
        for topic in ("脚本", "服务"):
            self.command(
                "add",
                f"{topic}使用 uv",
                "--topic",
                topic,
                "--domain",
                "开发",
                "--signal",
                "工具=uv",
            )
        domain = self.command("domains", "开发")
        self.assertIn("L2 · 开发", domain)
        for topic in ("脚本", "服务"):
            self.assertIn(topic, domain)
        inferred = self.command("profile")
        self.assertIn("待核对", inferred)
        self.command("confirm-profile", inferred.split()[0])
        confirmed = self.command("profile")
        self.assertIn("已确认", confirmed)
        self.command("reject-profile", confirmed.split()[0])
        self.assertNotIn("工具=uv", self.command("profile"))
        self.assertIn("已拒绝", self.command("profile", "--rejected"))
        self.command("declare", "工具=pip")
        self.assertIn("工具=pip", self.command("profile"))
        os.environ["LEPUS_MEMORY_WRITE"] = "off"
        self.command("declare", "工具=uv", expected=1)
        os.environ["LEPUS_MEMORY_READ"] = "off"
        for cmd in ("domains", "profile"):
            self.assertIn("关闭", self.command(cmd, expected=1))

    def test_topic_listing_collapses_identical_members_but_keeps_label_lookups(self):
        for text in ("研磨用粗粉。", "水温保持九十度。"):
            self.command(
                "add", text, "--topic", "咖啡", "--topic", "法压壶", "--domain", "冲泡"
            )
        grouped = self.command("topics")
        self.assertEqual(grouped.count("研磨用粗粉。"), 1)
        for name in ("咖啡", "法压壶"):
            self.assertIn(name, grouped)
            self.assertIn("水温保持九十度。", self.command("topics", name))
        summary = self.command("domains")
        self.assertIn("L1", summary)
        self.assertNotIn("研磨用粗粉。", summary)

    def test_implicit_practice_is_distinct_from_a_confirmed_profile(self):
        for name in ("青禾", "白鹭"):
            self.command(
                "add",
                f"我在{name}选择 uv 作为打包工具。",
                "--topic",
                name,
                "--kind",
                "decision",
                "--domain",
                "开发",
            )
        summary = self.command("domains", "开发")
        self.assertIn("共同记录", summary)
        self.assertNotIn("已确认", summary)
        profile = self.command("profile")
        self.assertIn("待核对", profile)
        self.assertIn("L2", profile)
        self.command("confirm-profile", profile.split()[0])
        self.assertIn("已确认", self.command("profile"))
        self.assertIn("不同场景下的选择", self.command("profile"))

    def test_validation_and_update_drop_unverified_signals(self):
        self.command("add", "旧内容", "--signal", "not a pair", expected=1)
        item = self.command(
            "add", "脚本选择 uv", "--domain", "开发", "--signal", "工具=uv", "--id-only"
        )
        self.command("add", "服务选择 uv", "--domain", "开发", "--signal", "工具=uv")
        self.assertIn("工具=uv", self.command("profile"))
        self.command("correct", item, "脚本采用 pip", "--version", "1")
        self.assertNotIn("工具=uv", self.command("profile"))
        self.assertIn("采用 pip", self.command("domains"))
        self.assertIn(
            "工具=uv", self.command("get", item, "--history", "--version", "1")
        )

    def test_transfer_preview_and_commit_across_workspaces(self):
        self.command("add", "青藤书目", "--domain", "图书")
        self.assertIn("已导出 1 条", self.command("export", "shelf.jsonl"))
        Path("other").mkdir()
        with chdir("other"):
            preview = self.command("import", "shelf.jsonl")
            self.assertIn("领域 图书", preview)
            self.assertIn("暂无记忆", self.command("list"))
            self.command("import", "shelf.jsonl", "--apply", "bad", expected=1)
            self.assertIn("暂无记忆", self.command("list"))
            self.command("import", "shelf.jsonl", "--apply", preview.split()[-1])
            self.assertIn("青藤书目", self.command("search", "青藤"))
            self.assertIn("重复 1", self.command("import", "shelf.jsonl"))

    def test_score_explanations_and_read_only_review(self):
        item = self.command(
            "add", "展览计划", "--importance", "0.9", "--confidence", "0.2", "--id-only"
        )
        self.assertIn(item, self.command("stale"))
        self.assertIn("可信度低", self.command("search", "展览计划"))
        self.assertNotIn("基础分", self.command("search", "展览计划", "--no-lifecycle"))
        self.command("rate", item, "--version", "1", "--confidence", "0.8", "--confirm")
        self.assertIn("最近确认", self.command("get", item))
        self.assertNotIn(item, self.command("stale"))
        os.environ["LEPUS_MEMORY_WRITE"] = "off"
        self.command("rate", item, "--version", "1", "--importance", "0.3", expected=1)
        os.environ["LEPUS_MEMORY_READ"] = "off"
        self.command("stale", expected=1)
