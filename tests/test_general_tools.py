"""Exercise optional workspace tools through the Agent's public model boundary."""

import asyncio
import json
import shutil
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

import httpx2

from lepus_agent import api


class Scenario:
    def __init__(self, *calls):
        self.calls = iter(calls)
        self.names = []
        self.results = []

    async def complete(self, messages, *, tools=()):
        self.names.append([tool.name for tool in tools])
        if isinstance(messages[-1], api.ToolResult):
            self.results.append(messages[-1].content)
        request = next(self.calls, None)
        if not request:
            return api.AssistantMessage("完成")
        name, args = request
        call = api.ToolCall(str(len(self.names)), name, json.dumps(args))
        return api.AssistantMessage(tool_calls=(call,))


class GeneralToolsTests(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(shutil.which("git"), "requires Git")
    async def test_auto_uses_only_the_selected_repository_without_running_git_for_discovery(
        self,
    ):
        # Explicitly request the same selection as a terminal. Raw run_agent stays opt-in.
        self.assertFalse(api.tool_grants(""))
        self.assertFalse(api.tool_grants("none"))
        before = api.tool_grants("auto", workspace=self.root)
        self.assertNotIn("git_status", before)
        self.assertEqual(before["web_fetch"], api.Permission.ASK)
        self.git("init", "-q")
        nested = self.root / "nested"
        nested.mkdir()
        with patch("subprocess.Popen") as spawn:
            grants = api.tool_grants("auto", workspace=self.root)
            self.assertEqual(api.tool_grants("auto", workspace=nested), before)
            (nested / ".git").symlink_to(self.root / ".git", target_is_directory=True)
            self.assertEqual(api.tool_grants("auto", workspace=nested), before)
            spawn.assert_not_called()
        self.assertEqual(set(grants) - set(before), {"git_status", "git_diff"})
        self.assertTrue(
            all(
                grants[name] == api.Permission.ALLOW
                for name in ("git_status", "git_diff")
            )
        )
        policy = api.ToolPolicy(
            api.tool_grants(
                "auto", {"read_file": api.Permission.DENY}, workspace=self.root
            )
        )
        result = await self.run_calls(("git_status", {}), policy=policy)
        self.assertIn("git_status", result.names[0])
        self.assertNotIn("git_diff", result.names[0])
        self.assertNotIn("search_text", result.names[0])
        self.assertNotIn("工具调用失败", result.results[0])

    async def test_search_needs_an_endpoint_even_with_an_individual_grant(self):
        granted = {"web_search": api.Permission.ALLOW}
        result = await self.run_calls(
            ("web_search", {"query": "sensitive"}),
            policy=api.ToolPolicy(granted),
        )
        self.assertNotIn("web_search", result.names[0])
        self.assertIn("权限拒绝", result.results[0])
        self.assertEqual(
            api.tool_grants("web", granted), {"web_fetch": api.Permission.ASK}
        )

    async def test_explicitly_denied_tools_are_hidden_and_audited_as_denials(self):
        policy = api.ToolPolicy({"git_diff": api.Permission.DENY})
        result = await self.run_calls(
            ("git_diff", {"path": "private-name"}),
            policy=policy,
            record_runs=True,
        )
        self.assertNotIn("git_diff", result.names[0])
        self.assertIn("权限拒绝", result.results[0])
        spans = api.read_run(**self.scope, number=1)
        tool = next(s for s in spans if s.kind == "tool.execute")
        self.assertEqual(
            (tool.data["name"], tool.data["outcome"]), ("git_diff", "tool.denied")
        )
        self.assertNotIn("private-name", repr(spans))

    async def test_search_uses_configured_service_and_does_not_open_results(self):
        body = json.dumps(
            {
                "results": [
                    {"title": "Local", "url": "https://127.0.0.1/"},
                    {
                        "title": "First",
                        "url": "https://example.com/1",
                        "content": "说明",
                    },
                    {"title": "Second", "url": "https://example.com/2"},
                ]
            }
        )
        _, transport = self.network(
            self.response(body, "application/json"),
            self.response("[]", "application/json"),
        )
        policy = api.ToolPolicy(
            {"web_search": api.Permission.ALLOW},
            search_url="https://search.example.org/search",
        )
        result = await self.run_calls(
            ("web_search", {"query": "兔子 & 星", "limit": 1}),
            ("web_search", {"query": "bad response"}),
            ("web_search", {"query": "short", "limit": 0}),
            policy=policy,
        )
        self.assertEqual(transport.await_count, 2)
        request = transport.await_args_list[0].args[0]
        self.assertEqual(request.headers["Host"], "search.example.org")
        self.assertEqual(request.url.path, "/search")
        self.assertEqual(dict(request.url.params), {"q": "兔子 & 星", "format": "json"})
        self.assertIn("https://example.com/1", result.results[0])
        self.assertIn("说明", result.results[0])
        self.assertNotIn("Local", result.results[0])
        self.assertNotIn("Second", result.results[0])
        for line in result.results[1:]:
            self.assertIn("工具调用失败", line)

    async def test_network_rejects_nonpublic_targets_and_mixed_answers_before_http(
        self,
    ):
        dns, transport = self.network()
        dns.return_value.append((2, 1, 6, "", ("10.0.0.1", 443)))
        urls = [
            "http://example.org",
            "https://example.org:8443",
            "https://user@example.org",
            "https://169.254.169.254/",
            "https://localhost",
            "https://127.0.0.1/",
            "https://[::ffff:a00:1]/",
            "https://224.0.0.1/",
            "https://example.org/",
        ]
        provider = await self.run_calls(*(("web_fetch", {"url": url}) for url in urls))
        for line in provider.results:
            self.assertIn("工具调用失败", line)
        dns.assert_awaited_once()
        transport.assert_not_awaited()

    async def test_network_blocks_redirects_bad_content_and_oversize_and_tracks_timeouts(
        self,
    ):
        _, transport = self.network(
            self.response("", status=302, location="https://example.org/second"),
            self.response("png", mime="image/png"),
            self.response("zipped", **{"Content-Encoding": "gzip"}),
            self.response("x" * (512 * 1024 + 1)),
            self.response("x" * 8100, "text/plain"),
            httpx2.ReadTimeout("private-query"),
        )
        with self.assertNoLogs("lepus_agent.tools.executor", level="ERROR"):
            provider = await self.run_calls(
                *(("web_fetch", {"url": "https://example.org/first"}),) * 6,
                record_runs=True,
            )
        self.assertEqual(transport.await_count, 6)
        for line in provider.results[:4]:
            self.assertIn("工具调用失败", line)
        self.assertIn("已截断", provider.results[4])
        self.assertIn("超时", provider.results[5])
        events = api.read_run(**self.scope, number=1)
        self.assertNotIn("private-query", repr(events))
        failures = [s.data.get("reason") for s in events if s.kind == "tool.execute"]
        self.assertEqual(failures[-1], "timeout")

    async def test_fetch_bounds_raw_html_and_visible_text_separately(self):
        hidden = '<input type="hidden" value="' + "x" * 700_000 + '">'
        _, transport = self.network(
            self.response(hidden + "<p>学生寒假 1 月 18 日至 2 月 28 日</p>"),
            self.response(hidden * 3),
            self.response("字" * 180_000),
            self.response("x" * 530_000, mime="text/plain"),
        )
        provider = await self.run_calls(
            *(
                ("web_fetch", {"url": f"https://example.org/calendar/{i}"})
                for i in range(4)
            )
        )
        self.assertEqual(transport.await_count, 4)
        self.assertIn("学生寒假 1 月 18 日至 2 月 28 日", provider.results[0])
        self.assertNotIn("xxx", provider.results[0])
        self.assertIn("2 MiB", provider.results[1])
        for result in provider.results[2:]:
            self.assertIn("512 KiB", result)

    async def test_embedded_pages_are_same_origin_hints_never_implicit_requests(self):
        dns, transport = self.network(
            self.response(
                '<iframe src="../dates#top"></iframe><iframe src="/dates"></iframe>'
                '<iframe src="//other.org/path"></iframe><frame src="http://example.org/path">'
                '<iframe src="javascript:fake"></iframe><iframe src="/hidden" srcdoc="x"></iframe>'
                '<iframe src="https://private@example.org/no"></iframe>'
                '<template><iframe src="/template"></iframe></template>'
                '<iframe src="https://[broken"></iframe>'
            )
        )
        provider = await self.run_calls(
            ("web_fetch", {"url": "https://example.org/info/calendar"})
        )
        result = provider.results[0]
        self.assertIn("未读取", result)
        self.assertEqual(result.count("https://example.org/dates"), 1)
        for excluded in ("other.org", "path", "fake", "hidden", "private", "template"):
            self.assertNotIn(excluded, result)
        dns.assert_awaited_once()
        transport.assert_awaited_once()

    async def test_fetch_explains_tls_verification_failure_without_exposing_details(
        self,
    ):
        _, transport = self.network(
            httpx2.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] private-details")
        )
        provider = await self.run_calls(("web_fetch", {"url": "https://example.org/"}))
        self.assertIn("证书校验失败", provider.results[0])
        self.assertNotIn("private-details", provider.results[0])
        transport.assert_awaited_once()

    def network(self, *responses):
        dns = self.enterContext(patch.object(asyncio.get_running_loop(), "getaddrinfo"))
        dns.return_value = [(2, 1, 6, "", ("93.184.216.34", 443))]
        transport = self.enterContext(
            patch.object(httpx2.AsyncHTTPTransport, "handle_async_request")
        )
        transport.side_effect = responses
        return dns, transport

    def response(self, body, mime="text/html", status=200, **headers):
        return httpx2.Response(
            status,
            headers={"Content-Type": mime, **headers},
            stream=httpx2.ByteStream(body.encode()),
        )

    async def test_fetch_uses_approved_https_host_and_resolved_ip_and_returns_text(
        self,
    ):
        dns, transport = self.network(
            self.response(
                "<style>private-css</style><h1>说明</h1><script>private-js</script><p>第一行</p>"
            )
        )
        call = ("web_fetch", {"url": "https://example.org/path?q=term"})
        denied = await self.run_calls(
            call, policy=api.ToolPolicy({"web_fetch": api.Permission.ASK})
        )
        self.assertIn("权限拒绝", denied.results[0])
        dns.assert_not_awaited()
        transport.assert_not_awaited()
        provider = await self.run_calls(call, record_runs=True)
        request = transport.await_args.args[0]
        self.assertEqual(str(request.url), "https://93.184.216.34/path?q=term")
        self.assertEqual(request.headers["Host"], "example.org")
        self.assertEqual(request.extensions["sni_hostname"], "example.org")
        self.assertFalse(
            {"authorization", "cookie", "referer"} & request.headers.keys()
        )
        self.assertIn("说明", provider.results[0])
        self.assertIn("第一行", provider.results[0])
        self.assertNotIn("private", provider.results[0])
        self.assertNotIn("example.org", repr(api.read_run(**self.scope, number=1)))

    async def test_git_approvals_denial_failure_and_cancellation_are_observable(self):
        async def confirm(call):
            if call.name == "git_status":
                raise asyncio.CancelledError
            return False

        policy = api.ToolPolicy(
            {
                "git_diff": api.Permission.ALLOW,
                "read_file": api.Permission.ASK,
                "git_status": api.Permission.ALLOW,
            },
            confirm=confirm,
        )
        await self.run_calls(
            ("git_diff", {"path": "secret-name"}),
            ("git_status", {}),
            policy=policy,
            record_runs=True,
        )
        with self.assertRaises(asyncio.CancelledError):
            await self.run_calls(
                ("git_status", {}),
                record_runs=True,
                policy=api.ToolPolicy(
                    {"git_status": api.Permission.ASK}, confirm=confirm
                ),
            )
        spans = [
            s
            for n in (1, 2)
            for s in api.read_run(**self.scope, number=n)
            if s.kind == "tool.execute"
        ]
        self.assertEqual(
            [s.data["outcome"] for s in spans],
            ["tool.denied", "tool.failed", "tool.cancelled"],
        )
        self.assertNotIn("secret-name", repr(spans))

    @unittest.skipUnless(shutil.which("git"), "requires Git")
    async def test_git_only_accepts_local_visible_files_and_blocks_configured_commands(
        self,
    ):
        outside = await self.run_calls(("git_status", {}))
        self.assertIn("工具调用失败", outside.results[0])
        self.git("init", "-q")
        private = self.root / "removed/.env"
        private.parent.mkdir()
        private.write_text("DELETED_SECRET")
        self.git("add", "--", "removed")
        private.unlink()
        private.parent.rmdir()
        (self.root / "link").symlink_to(self.root / "private-profile")
        result = await self.run_calls(
            *(
                ("git_diff", {"path": path})
                for path in (
                    "removed",
                    "..",
                    ".",
                    "private-profile/state.db",
                    ".env",
                    "link/a",
                )
            )
        )
        for line in result.results:
            self.assertIn("工具调用失败", line)
            self.assertNotIn("DELETED_SECRET", line)
        self.git("config", "filter.custom.clean", "false")
        result = await self.run_calls(("git_status", {}))
        self.assertIn("工具调用失败", result.results[0])

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.root, check=True)

    @unittest.skipUnless(shutil.which("git"), "requires Git")
    async def test_status_and_single_file_diff_keep_the_index_and_private_paths_intact(
        self,
    ):
        self.git("init", "-q")
        target = self.root / "名字 with space.txt"
        target.write_text("before\n")
        self.git("add", "--", target.name)
        target.write_text("after\n")
        (self.root / ".env").write_text("private")
        (self.root / "other.txt").write_text("more")
        index = self.root / ".git/index"
        before = index.read_bytes()
        provider = await self.run_calls(
            ("git_status", {}),
            ("git_diff", {"path": target.name}),
            ("git_diff", {"path": target.name, "staged": True}),
            record_runs=True,
        )
        status, working, staged = provider.results
        self.assertIn("AM 名字 with space.txt", status)
        self.assertIn("?? other.txt", status)
        self.assertNotIn(".env", status)
        self.assertNotIn("private-profile", status)
        self.assertIn("+after", working)
        self.assertIn("+before", staged)
        self.assertNotIn("after", staged)
        self.assertEqual(before, index.read_bytes())

    async def test_current_time_is_explicit_about_zone_and_accepts_a_fixed_clock(self):
        result = await self.run_calls(
            ("current_time", {"timezone": "Asia/Shanghai"}),
            ("current_time", {"timezone": "../UTC"}),
            now=lambda: 0,
        )
        self.assertIn("1970-01-01T08:00:00+08:00", result.results[0])
        self.assertIn("Asia/Shanghai", result.results[0])
        self.assertIn("工具调用失败", result.results[1])

    async def test_content_search_cannot_bypass_denied_or_interactive_reads(self):
        (self.root / "doc.txt").write_text("sensitive")
        asked = []

        async def approve(call):
            asked.append(call.name)
            return False

        for mode in (api.Permission.DENY, api.Permission.ASK):
            policy = api.ToolPolicy(
                {"read_file": mode, "search_text": api.Permission.ALLOW},
                confirm=approve,
            )
            provider = await self.run_calls(
                ("search_text", {"query": "sensitive"}), policy=policy
            )
            self.assertIn("权限拒绝", provider.results[0])
        self.assertEqual(asked, ["search_text"])

    async def test_literal_text_search_returns_citable_lines_and_skips_binary_links_and_secrets(
        self,
    ):
        (self.root / "src").mkdir()
        for name in ("src/b.py", "a.txt", ".env", "secret.key"):
            (self.root / name).write_text("第一行\n含有 [a-z]+ 文字\n另一行")
        (self.root / "binary").write_bytes(b"\x00[a-z]+")
        (self.root / "external.py").symlink_to(".env")
        (self.root / "huge.txt").write_bytes(b"[a-z]+" + b"x" * 2097152)
        result = await self.run_calls(
            ("search_text", {"query": "[a-z]+"}),
            ("search_text", {"query": "[a-z]+", "pattern": "*.py"}),
            ("search_text", {"query": "[a-z]+", "limit": True}),
        )
        self.assertIn("a.txt:2: 含有 [a-z]+ 文字", result.results[0])
        self.assertNotIn("binary", result.results[0])
        self.assertNotIn(".env", result.results[0])
        self.assertNotIn(".key", result.results[0])
        self.assertNotIn("huge", result.results[0])
        self.assertEqual(result.results[1], "src/b.py:2: 含有 [a-z]+ 文字")
        self.assertIn("工具调用失败", result.results[2])

    async def test_recursive_search_stays_inside_scope_and_marks_partial_results(self):
        src = self.root / "src"
        src.mkdir()
        for name in ("a.py", "b.py", "data.txt"):
            (src / name).write_text("text")
        (self.root / "alias").symlink_to(src)
        provider = await self.run_calls(
            ("search_files", {"pattern": "*.py"}),
            ("search_files", {"pattern": "*.py", "path": "src", "limit": 1}),
            ("search_files", {"pattern": "*", "path": "alias"}),
            ("list_files", {"path": ".."}),
            ("list_files", {"path": "private-profile"}),
        )
        self.assertEqual(provider.results[0], "src/a.py\nsrc/b.py")
        self.assertIn("已截断", provider.results[1])
        self.assertNotIn("b.py", provider.results[1])
        for error in provider.results[2:]:
            self.assertIn("工具调用失败", error)

    async def test_failed_discovery_can_be_corrected_without_an_implicit_retry(self):
        (self.root / "借出登记.md").write_text("未还图书：《江边的树》")
        (self.root / ".env").write_text("不向模型提供的配置")
        events = []
        result = await self.run_calls(
            ("search_files", {"path": "项目文件", "pattern": r".*\.md"}),
            ("list_files", {"path": "."}),
            ("read_file", {"path": "借出登记.md"}),
            on_event=events.append,
        )
        failure, listing, read = result.results
        self.assertIn("工具调用失败", failure)
        self.assertIn("list_files", failure)
        self.assertIn('{"path":"."}', failure)
        self.assertIn("*.md", failure)
        self.assertNotIn("借出登记", failure)
        self.assertEqual(listing, "借出登记.md")
        self.assertEqual(read, "借出登记.md:1: 未还图书：《江边的树》")
        self.assertEqual(
            [e.kind for e in events if e.kind in {"tool.succeeded", "tool.failed"}],
            ["tool.failed", "tool.succeeded", "tool.succeeded"],
        )

    async def test_missing_subdirectory_never_suggests_a_denied_listing_or_scans_its_parent(
        self,
    ):
        (self.root / "受限").mkdir()
        (self.root / "受限/相邻.md").write_text("私人内容")
        policy = api.ToolPolicy(
            {
                "list_files": api.Permission.DENY,
                "search_files": api.Permission.ALLOW,
            }
        )
        result = await self.run_calls(
            ("search_files", {"path": "受限/不存在", "pattern": "*.md"}),
            ("search_files", {"path": "受限", "pattern": r".*\.md"}),
            ("search_files", {"path": "受限", "pattern": "*.md"}),
            policy=policy,
        )
        failure, empty, corrected = result.results
        self.assertIn("限定", failure)
        self.assertNotIn('{"path":"."}', failure)
        self.assertNotIn("list_files", failure)
        self.assertIn("未发现匹配项", empty)
        self.assertIn("通配符", empty)
        for report in (failure, empty):
            self.assertNotIn("相邻", report)
            self.assertNotIn("私人内容", report)
        self.assertEqual(corrected, "受限/相邻.md")

    async def test_known_file_can_be_recovered_in_the_default_turn_budget(self):
        (self.root / "借出登记.md").write_text("未还图书：《江边的树》")
        first = api.ToolCall(
            "search",
            "search_files",
            json.dumps({"path": "项目文件", "pattern": r".*\.md"}),
        )
        retry = (
            api.ToolCall("list", "list_files", "{}"),
            api.ToolCall("read", "read_file", '{"path": "借出登记.md"}'),
        )
        model = Mock(
            complete=AsyncMock(
                side_effect=[
                    api.AssistantMessage(tool_calls=(first,)),
                    api.AssistantMessage(tool_calls=retry),
                    api.AssistantMessage("还缺《江边的树》"),
                ]
            )
        )
        policy = api.ToolPolicy(api.tool_grants("workspace"))
        answer = await api.run_agent(
            "列出当前项目文件，读借出登记.md 并列出未还书目",
            model,
            **self.scope,
            policy=policy,
        )
        self.assertIn("江边的树", answer)
        _, retry_call, final = model.complete.await_args_list
        self.assertIn("read_file", retry_call.args[0][-1].content)
        self.assertIn("同批", retry_call.args[0][-1].content)
        self.assertIn("借出登记.md", final.args[0][-2].content)
        self.assertIn("江边的树", final.args[0][-1].content)

        denied = await self.run_calls(
            ("search_files", {"path": "文档", "pattern": "*.md"}),
            policy=api.ToolPolicy(
                api.tool_grants("workspace", {"read_file": api.Permission.DENY})
            ),
        )
        self.assertNotIn("read_file", denied.results[0])

    async def test_search_can_target_one_visible_file_without_scanning_neighbors(self):
        # The model supplied a filename as path, plus a directory-only name filter.
        (self.root / "移交清单.md").write_text("说明\n未结事项：清扫记录")
        (self.root / "other.txt").write_text("未结事项：邻接文件")
        (self.root / ".env").write_text("未结事项：禁止读取")
        (self.root / "alias").symlink_to("other.txt")
        file = {"path": "移交清单.md", "query": "未结事项"}
        provider = await self.run_calls(
            ("search_text", {**file, "pattern": "未结事项"}),
            ("search_text", {**file, "limit": 1}),
            ("list_files", {"path": "移交清单.md"}),
            ("search_files", {"path": "移交清单.md", "pattern": "*"}),
            ("search_text", {**file, "path": "alias"}),
            ("search_text", {**file, "path": ".env"}),
        )
        self.assertEqual(
            provider.results[:2], ["移交清单.md:2: 未结事项：清扫记录"] * 2
        )
        self.assertEqual(len(provider.results), 6)
        for denial in provider.results[2:]:
            self.assertIn("工具调用失败", denial)

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / "private-profile"
        self.scope = {"home": self.home, "workspace": self.root}

    async def run_calls(self, *calls, policy=None, **kwargs):
        provider = Scenario(*calls)
        if policy is None:
            policy = api.ToolPolicy({name: api.Permission.ALLOW for name, _ in calls})
        await api.run_agent(
            "请核对当前项目",
            provider,
            **self.scope,
            tool_policy=policy,
            max_steps=len(calls) + 1,
            **kwargs,
        )
        return provider

    async def test_list_files_is_opt_in_sorted_and_hides_private_entries(self):
        for name in ("src", ".git", ".lepus", ".venv"):
            (self.root / name).mkdir()
        for name in ("README.md", ".env", ".env.prod", ".env.example", "src/main.py"):
            (self.root / name).write_text("text")
        (self.root / "link").symlink_to("src")
        baseline = await self.run_calls()
        self.assertNotIn("list_files", baseline.names[0])
        result = await self.run_calls(
            ("list_files", {}), ("list_files", {"path": "src"})
        )
        self.assertIn("list_files", result.names[0])
        self.assertEqual(
            result.results, [".env.example\nREADME.md\nsrc/", "src/main.py"]
        )
