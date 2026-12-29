"""Sandbox contracts through the public API, with disposable inputs only."""

import asyncio
import errno
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from lepus_agent import api
from tests.test_general_tools import Scenario


class SandboxTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        base = Path(self.enterContext(TemporaryDirectory()))
        self.root = base / "project"
        self.root.mkdir()
        self.home = self.root / "profile"
        self.scope = {"workspace": self.root, "home": self.home}

    async def require_backend(self):
        status = await api.sandbox_status()
        if not status.available:
            if os.environ.get("LEPUS_REQUIRE_SANDBOX") == "1":
                self.fail(status.detail)
            self.skipTest(status.detail)

    async def test_probe_reports_isolation_or_an_actionable_unavailable_state(self):
        status = await api.sandbox_status()
        self.assertFalse(self.home.exists())
        if status.available:
            self.assertIn("Bubblewrap", status.detail)
            self.assertIn("512 MiB", status.detail)
            self.assertIn("断网", status.detail)
        else:
            self.assertIn("不可用", status.detail)
            self.assertNotEqual(
                os.environ.get("LEPUS_REQUIRE_SANDBOX"), "1", status.detail
            )

    async def test_host_rejects_untrusted_responses_even_when_exit_status_is_zero(self):
        with patch("lepus_agent.tools.sandbox.runner.exchange") as transport:
            result = {"exit_code": 0, "output": "", "truncated": False}
            for key in [
                "../outside",
                str(self.root / "absolute"),
                ".env",
                "profile/user.txt",
                "file\nname",
            ]:
                transport.return_value = json.dumps(
                    {**result, "changes": {key: "secret", "ok": "text"}}
                ).encode()
                reply = await api.run_sandbox(["true"], **self.scope)
                self.assertFalse(reply.changes)
                self.assertIn("未保留", reply.notice)
            for extra in [
                {"output": "X" * 65537},
                {"exit_code": True},
                {"truncated": "false"},
            ]:
                transport.return_value = json.dumps(
                    {**result, **extra, "changes": {"ok": "text"}}
                ).encode()
                with self.assertRaisesRegex(ValueError, "响应无效"):
                    await api.run_sandbox(["true"], **self.scope)
        self.assertIn("没有待审", await api.review_sandbox("diff", **self.scope))

    async def test_failed_multifile_write_compensates_and_retains_the_review(self):
        await self.require_backend()
        (self.root / "a").write_text("original")
        await api.run_sandbox(["sh", "-c", "echo changed > a; touch b"], **self.scope)
        with (
            patch("os.link", side_effect=OSError("file creation failed")),
            self.assertRaises(OSError),
        ):
            await api.review_sandbox(
                "apply", confirm=AsyncMock(return_value=True), **self.scope
            )
        self.assertEqual((self.root / "a").read_text(), "original")
        self.assertFalse((self.root / "b").exists())
        self.assertIn("+changed", await api.review_sandbox("diff", **self.scope))
        self.assertFalse(list(self.root.glob(".lepus-*")))

    async def test_undo_cannot_destroy_subsequent_manual_changes(self):
        await self.require_backend()
        await api.run_sandbox(["sh", "-c", "echo first > note"], **self.scope)
        approve = AsyncMock(return_value=True)
        await api.review_sandbox("apply", confirm=approve, **self.scope)
        (self.root / "note").write_text("mine")
        with self.assertRaisesRegex(ValueError, "变化"):
            await api.review_sandbox("undo", confirm=approve, **self.scope)
        self.assertEqual((self.root / "note").read_text(), "mine")

    async def test_unsafe_or_failed_guest_outputs_do_not_stage_partial_changes(self):
        await self.require_backend()
        (self.root / "unselected").write_text("mine")
        for cmd in (
            "echo X > .env",
            "ln -s /etc/passwd link",
            "touch credentials.json",
            "head -c 80000 /dev/zero | tr '\\0' a > huge",
            "echo X > unselected",
            "mkdir elsewhere; touch elsewhere/new",
            "exit 2",
        ):
            with self.subTest(cmd=cmd):
                result = await api.run_sandbox(
                    ["sh", "-c", "touch valid; " + cmd], files=[], **self.scope
                )
                self.assertFalse(result.changes)
                self.assertTrue(result.notice or result.exit_code)
                self.assertIn(
                    "没有待审", await api.review_sandbox("diff", **self.scope)
                )
                self.assertFalse((self.root / "valid").exists())
                self.assertFalse((self.root / ".env").exists())
                self.assertEqual((self.root / "unselected").read_text(), "mine")

    async def test_model_receives_a_pending_notice_without_a_write_tool(self):
        await self.require_backend()
        provider = Scenario(
            ("sandbox_run", {"argv": ["sh", "-c", "echo demo > output"]})
        )
        policy = api.ToolPolicy(
            api.tool_grants("sandbox"), AsyncMock(return_value=True)
        )
        await api.run_agent("测试", provider, **self.scope, tool_policy=policy)
        self.assertNotIn("sandbox_apply", provider.names[0])
        self.assertIn("/sandbox diff", provider.results[0])
        self.assertIn("尚未写回", provider.results[0])
        self.assertFalse((self.root / "output").exists())

    async def test_replacing_a_pending_patch_invalidates_open_reviews(self):
        await self.require_backend()
        job = ["sh", "-c", "echo one > change"]
        await api.run_sandbox(job, **self.scope)
        duplicate = await api.run_sandbox(
            ["sh", "-c", "echo two > change"], **self.scope
        )
        self.assertIn("已有待审", duplicate.notice)

        async def change_during_review(text):
            self.assertIn("+one", text)
            await api.review_sandbox(
                "discard", confirm=AsyncMock(return_value=True), **self.scope
            )
            await api.run_sandbox(job, **self.scope)
            return True

        with self.assertRaisesRegex(ValueError, "版本已变化"):
            await api.review_sandbox(
                "apply", confirm=change_during_review, **self.scope
            )
        self.assertFalse((self.root / "change").exists())
        self.assertIn("+one", await api.review_sandbox("diff", **self.scope))

    async def test_apply_rechecks_all_files_after_approval_and_refuses_swapped_parents(
        self,
    ):
        await self.require_backend()
        (self.root / "first").write_text("old")
        nested = self.root / "sub"
        nested.mkdir()
        last = nested / "last"
        last.write_text("old")
        await api.run_sandbox(
            ["sh", "-c", "echo next > first; echo next > sub/last"], **self.scope
        )

        async def edit_while_reviewing(_):
            last.write_text("mine")
            return True

        with self.assertRaisesRegex(ValueError, "变化"):
            await api.review_sandbox(
                "apply", confirm=edit_while_reviewing, **self.scope
            )
        self.assertEqual((self.root / "first").read_text(), "old")
        self.assertEqual(last.read_text(), "mine")
        outside = self.root.parent / "outside"
        last.write_text("old")
        nested.rename(outside)
        nested.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "变化"):
            await api.review_sandbox(
                "apply", confirm=AsyncMock(return_value=True), **self.scope
            )
        self.assertEqual(last.read_text(), "old")
        self.assertEqual((self.root / "first").read_text(), "old")

    async def test_apply_and_undo_require_separate_approval_and_preserve_modes(self):
        await self.require_backend()
        a, b, c = [self.root / name for name in ("a", "b", "c")]
        a.write_text("old\r\n")
        a.chmod(0o750)
        b.write_text("old")
        b.chmod(0o640)
        await api.run_sandbox(["sh", "-c", "echo new > a; rm b; touch c"], **self.scope)
        diff = await api.review_sandbox("diff", **self.scope)
        decline = AsyncMock(return_value=False)
        await api.review_sandbox("apply", confirm=decline, **self.scope)
        decline.assert_awaited_once_with(diff)
        self.assertEqual(a.read_bytes(), b"old\r\n")
        self.assertTrue(b.exists())
        self.assertFalse(c.exists())
        approve = AsyncMock(return_value=True)
        await api.review_sandbox("apply", confirm=approve, **self.scope)
        self.assertEqual(a.read_bytes(), b"new\n")
        self.assertFalse(b.exists())
        self.assertEqual(c.stat().st_mode & 0o777, 0o600)
        self.assertEqual(a.stat().st_mode & 0o777, 0o750)
        self.assertIn("没有待审", await api.review_sandbox("diff", **self.scope))
        await api.review_sandbox("undo", confirm=decline, **self.scope)
        self.assertTrue(c.exists())
        await api.review_sandbox("undo", confirm=approve, **self.scope)
        self.assertEqual(approve.await_count, 2)
        self.assertIn("-new", approve.await_args.args[0])
        self.assertEqual(a.read_bytes(), b"old\r\n")
        self.assertEqual(b.read_text(), "old")
        self.assertEqual(b.stat().st_mode & 0o777, 0o640)
        self.assertFalse(c.exists())
        self.assertIn(
            "没有可撤回",
            await api.review_sandbox("undo", confirm=approve, **self.scope),
        )

    async def test_success_stages_a_scoped_diff_until_local_review(self):
        await self.require_backend()
        (self.root / "a.txt").write_text("old\n")
        (self.root / "b.txt").write_text("obsolete")
        job = ["sh", "-c", "echo new > a.txt; rm b.txt; touch c.txt"]
        result = await api.run_sandbox(job, **self.scope)
        self.assertEqual(result.changes, ("a.txt", "b.txt", "c.txt"))
        preview = await api.review_sandbox("diff", **self.scope)
        self.assertIn("-old\n+new", preview)
        self.assertIn("-obsolete", preview)
        self.assertIn("新增 c.txt", preview)
        other = self.root.parent / "other"
        other.mkdir()
        self.assertNotIn(
            "obsolete",
            await api.review_sandbox("diff", workspace=other, home=self.home),
        )
        self.assertEqual((self.root / "a.txt").read_text(), "old\n")
        self.assertTrue((self.root / "b.txt").exists())
        self.assertFalse((self.root / "c.txt").exists())

    async def test_agent_runs_python_tests_and_reports_failures_without_logging_output(
        self,
    ):
        await self.require_backend()
        (self.root / "test_demo.py").write_text(
            "import unittest\nclass Demo(unittest.TestCase):\n def test_ok(self): self.assertEqual(2+2,4)\n"
        )
        provider = Scenario(
            ("sandbox_run", {"argv": ["python3", "-m", "unittest", "discover"]}),
            ("sandbox_run", {"argv": ["sh", "-c", "echo sample-error >&2; exit 7"]}),
        )
        confirm = AsyncMock(return_value=True)
        policy = api.ToolPolicy(api.tool_grants("auto", workspace=self.root), confirm)
        await api.run_agent(
            "运行测试", provider, **self.scope, tool_policy=policy, record_runs=True
        )
        self.assertEqual(confirm.await_count, 2)
        self.assertIn("Ran 1 test", provider.results[0])
        self.assertIn("退出码 7", provider.results[1])
        self.assertIn("sample-error", provider.results[1])
        spans = api.read_run(**self.scope, number=1)
        self.assertEqual(
            [s.data["outcome"] for s in spans if s.kind == "tool.execute"],
            ["tool.succeeded", "tool.failed"],
        )
        self.assertNotIn("sample-error", repr(spans))

    async def test_agent_requires_each_approval_and_respects_read_denial(self):
        call = ("sandbox_run", {"argv": ["echo", "not-a-real-token"]})
        self.assertEqual(
            api.tool_grants("sandbox"), {"sandbox_run": api.Permission.ASK}
        )
        for read in [api.Permission.ALLOW, api.Permission.DENY]:
            confirm = AsyncMock(return_value=False)
            provider = Scenario(call, call)
            policy = api.ToolPolicy(
                {"sandbox_run": api.Permission.ALLOW, "read_file": read}, confirm
            )
            await api.run_agent(
                "test", provider, **self.scope, tool_policy=policy, record_runs=True
            )
            self.assertEqual(
                "sandbox_run" in provider.names[0], read == api.Permission.ALLOW
            )
            self.assertEqual(
                confirm.await_count, 2 if read == api.Permission.ALLOW else 0
            )
            self.assertTrue(all("权限拒绝" in result for result in provider.results))
            self.assertNotIn(
                "not-a-real-token", repr(api.read_run(**self.scope, number=1))
            )

    async def test_output_limit_applies_even_to_an_unfinished_single_line(self):
        await self.require_backend()
        result = await api.run_sandbox(
            ["python3", "-c", "print('x' * 250000)"], **self.scope
        )
        self.assertTrue(result.truncated)
        self.assertEqual(len(result.output), 65536)

    async def test_explicit_selection_does_not_bypass_credential_protection(self):
        (self.root / "note.txt").write_text(
            "-----BEGIN OPENSSH PRIVATE KEY-----\nexample"
        )
        (self.root / "main.py").write_text("pass")
        for name in [
            "note.txt",
            "../outside",
            ".git/config",
            "main.py/../main.py",
            "/etc/passwd",
        ]:
            with self.subTest(path=name), self.assertRaisesRegex(ValueError, "受保护"):
                await api.run_sandbox(["true"], files=[name], **self.scope)
        await self.require_backend()
        result = await api.run_sandbox(["ls", "-A"], files=[], **self.scope)
        self.assertEqual((result.exit_code, result.output), (0, ""))

    async def test_timeout_and_cancel_reap_descendants(self):
        await self.require_backend()
        uid = os.getuid()
        scopes = Path(f"/sys/fs/cgroup/user.slice/user-{uid}.slice/user@{uid}.service")

        def live(*, draining=False):
            found = set()
            for file in scopes.glob("**/lepus-sandbox-*.scope/cgroup.procs"):
                try:
                    if file.read_text().strip():
                        found.add(file)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    if exc.errno != errno.ENODEV:
                        raise
                    # A retiring cgroup can vanish between glob and open. It
                    # neither proves a launch nor proves that cleanup is done.
                    if draining:
                        found.add(file)
            return found

        before = live()
        argv = ["sh", "-c", "touch marker; setsid sleep 12 & wait"]
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                task = asyncio.create_task(
                    api.run_sandbox(argv, **self.scope, timeout=10 if cancel else 0.6)
                )
                async with asyncio.timeout(4):
                    while not (live() - before) and not task.done():
                        await asyncio.sleep(0.02)
                await asyncio.sleep(0.2)
                self.assertTrue(live() - before)
                if cancel:
                    task.cancel()
                with self.assertRaises(
                    asyncio.CancelledError if cancel else TimeoutError
                ):
                    await task
                async with asyncio.timeout(2):
                    while live(draining=True) - before:
                        await asyncio.sleep(0.03)
                self.assertFalse((self.root / "marker").exists())

    async def test_only_filtered_files_reach_an_offline_guest(self):
        self.home.mkdir()
        (self.home / "state.db").write_text("not public")
        (self.root / ".env").write_text("hidden")
        (self.root / "key.pem").write_text("hidden")
        (self.root / "visible.txt").write_text("only copy")
        (self.root / "linked").symlink_to(self.root / ".env")
        (self.root / "alias").hardlink_to(self.root / ".env")
        (self.root / "bin").write_bytes(b"data\0")
        (self.root / "outside").symlink_to(self.root.parent)
        (self.root / "project").mkdir()
        (self.root / "project/code.py").write_text("pass")
        probe = """
import os, pathlib, resource, socket
assert os.getcwd() == '/work' and os.getuid() != 0
assert 'LEPUS_API_KEY' not in os.environ and 'SSH_AUTH_SOCK' not in os.environ
assert not pathlib.Path('/etc/passwd').exists() and not pathlib.Path('/proc').exists()
assert not set(['.env','key.pem','linked','alias','profile','bin','outside']) & set(os.listdir('.'))
assert pathlib.Path('project/code.py').read_text() == 'pass'
assert pathlib.Path('visible.txt').read_text() == 'only copy'
assert resource.getrlimit(resource.RLIMIT_NOFILE) == (128,128)
for family in [socket.AF_INET, socket.AF_INET6, socket.AF_UNIX]:
    try:
        socket.socket(family)
    except PermissionError:
        continue
    raise AssertionError('socket created')
for path in ['/usr/bin/host-write', '/escape']:
    try:
        pathlib.Path(path).write_text('no')
    except OSError:
        continue
    raise AssertionError('unexpected writable system path')
print('isolated')
"""
        await self.require_backend()
        with patch.dict(os.environ, LEPUS_API_KEY="sentinel"):
            result = await api.run_sandbox(["python3", "-c", probe], **self.scope)
        self.assertEqual((result.exit_code, result.output.strip()), (0, "isolated"))

    async def test_no_host_fallback_if_process_is_unavailable(self):
        with (
            patch("asyncio.create_subprocess_exec", side_effect=FileNotFoundError),
            self.assertRaises(api.SandboxUnavailable),
        ):
            await api.run_sandbox(["sh", "-c", "touch marker"], **self.scope)
        self.assertFalse((self.root / "marker").exists())
