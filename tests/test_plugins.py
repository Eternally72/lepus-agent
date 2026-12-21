"""Test the public plugin lifecycle and its isolated stdio transport."""

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from lepus_agent import api
from tests.test_general_tools import Scenario

SERVER = r"""
import json,os,socket,sys
def read():
    return json.loads(sys.stdin.readline())
def send(req,result):
    print(json.dumps({"jsonrpc":"2.0","id":req["id"],"result":result}),flush=True)
init=read()
assert init["method"]=="initialize"
send(init,{"protocolVersion":init["params"]["protocolVersion"],"serverInfo":{"name":"fixture","version":"1"},"capabilities":{"tools":{}}})
assert read()["method"]=="notifications/initialized"
listing=read()
assert listing["method"]=="tools/list"
send(listing,{"tools":[{"name":"double","description":"计算两倍","inputSchema":{"type":"object","properties":{"n":{"type":"integer"}},"required":["n"]}}]})
line=sys.stdin.readline()
if line:
    request=json.loads(line)
    assert request["method"]=="tools/call" and request["params"]["name"]=="double"
    assert not os.environ.get("LEPUS_API_KEY") and not os.path.exists("secret.txt")
    try:
        socket.socket()
        raise AssertionError()
    except PermissionError:
        pass
    value=request["params"]["arguments"]["n"]*2
    send(request,{"content":[{"type":"text","text":str(value)}]})
"""


class PluginTests(unittest.IsolatedAsyncioTestCase):
    async def test_documented_plugin_commands_and_example(self):
        from contextlib import chdir

        from lepus_agent.terminal import Conversation

        self.script.write_bytes(
            (
                Path(__file__).resolve().parents[1] / "docs/examples/double.py"
            ).read_bytes()
        )
        with (
            chdir(self.work),
            patch("lepus_agent.config.PROJECT_ROOT", self.work),
            patch.dict(os.environ, {"LEPUS_HOME": str(self.scope["home"])}),
        ):
            chat = Conversation("plugin", {"read_file": api.Permission.DENY})
            with self.assertRaisesRegex(ValueError, "read_file"):
                await chat.plugin_command("/plugin add double.py")
            if not (await api.sandbox_status()).available:
                self.skipTest("缺少隔离组件")
            chat = Conversation("plugin", api.tool_grants("plugins"))
            self.assertIn("停用", await chat.plugin_command("/plugin add double.py"))
            self.assertIn(
                "double(n: integer)", await chat.plugin_command("/plugin show 1")
            )
            self.assertIn("启用", await chat.plugin_command("/plugin enable 1"))
            model = Scenario(
                (
                    "plugin_call",
                    {"plugin": 1, "tool": "double", "arguments": {"n": 21}},
                )
            )
            await api.run_agent(
                "demo",
                model,
                **self.scope,
                policy=api.ToolPolicy(chat.overrides, AsyncMock(return_value=True)),
            )
            self.assertIn("42", model.results[0])
            self.assertIn("停用", await chat.plugin_command("/plugin disable 1"))
            self.assertIn("移除", await chat.plugin_command("/plugin remove 1"))
            self.assertTrue(self.script.exists())
            self.assertEqual(api.list_plugins(**self.scope), [])

    async def test_revoke_during_approval_is_immediate_and_stale_approval_cannot_survive_reenable(
        self,
    ):
        item = await self.install()
        api.set_plugin_enabled(item.number, True, **self.scope)

        async def revoke(call):
            for state in (False, True):
                api.set_plugin_enabled(item.number, state, **self.scope)
            return True

        model = Scenario(
            ("plugin_call", {"plugin": 1, "tool": "double", "arguments": {"n": 29}})
        )
        await api.run_agent(
            "demo",
            model,
            **self.scope,
            policy=api.ToolPolicy(api.tool_grants("plugins"), revoke),
        )
        self.assertIn("撤销", model.results[0])
        self.assertNotIn("58", model.results[0])

    async def test_raw_input_type_extra_parameters_and_server_failure_are_rejected(
        self,
    ):
        await self.install()
        api.set_plugin_enabled(1, True, **self.scope)
        model = Scenario(
            *[
                ("plugin_call", {"plugin": 1, "tool": "double", "arguments": args})
                for args in ({"n": True}, {"n": 1, "extra": 1}, {})
            ]
        )
        await api.run_agent(
            "demo",
            model,
            **self.scope,
            max_steps=5,
            policy=api.ToolPolicy(
                api.tool_grants("plugins"), AsyncMock(return_value=True)
            ),
        )
        self.assertTrue(all("失败" in result for result in model.results))

    async def test_invalid_protocol_timeout_and_protected_paths_never_publish_tools(
        self,
    ):
        await self.install()
        for code in [
            SERVER.replace('init["params"]["protocolVersion"]', '"unsupported"'),
            SERVER.replace('req["id"]', "99"),
            SERVER.replace('"type":"integer"', '"type":"object"'),
            'print("not-json")',
        ]:
            self.script.write_text(code)
            with self.assertRaises(ValueError):
                await api.install_plugin("double.py", **self.scope)
        self.script.write_text("import time\ntime.sleep(20)")
        with self.assertRaises(TimeoutError):
            await api.install_plugin("double.py", timeout=0.25, **self.scope)
        for path in ("../double.py", "home/double.py", "/etc/issue"):
            with self.assertRaises(ValueError):
                await api.install_plugin(path, **self.scope)
        self.assertEqual(len(api.list_plugins(**self.scope)), 1)

    async def test_tool_catalog_has_an_active_limit(self):
        await self.install()
        for n in range(2, 6):
            self.script.write_text(SERVER + f"\n# version {n}")
            await api.install_plugin("double.py", **self.scope)
        for n in range(1, 5):
            api.set_plugin_enabled(n, True, **self.scope)
        with self.assertRaisesRegex(ValueError, "上限"):
            api.set_plugin_enabled(5, True, **self.scope)
        api.set_plugin_enabled(2, False, **self.scope)
        api.set_plugin_enabled(5, True, **self.scope)

    async def test_tool_uses_immutable_isolated_source_and_requires_each_approval(self):
        plugin = await self.install()
        api.set_plugin_enabled(plugin.number, True, **self.scope)
        self.script.write_text("raise AssertionError")
        call = ("plugin_call", {"plugin": 1, "tool": "double", "arguments": {"n": 21}})
        scenario = Scenario(call, call)
        confirm = AsyncMock(side_effect=[True, False])
        policy = api.ToolPolicy(
            api.tool_grants("plugins", {"plugin_call": api.Permission.ALLOW}), confirm
        )
        await api.run_agent(
            "计算", scenario, **self.scope, policy=policy, record_runs=True
        )
        self.assertIn("42", scenario.results[0])
        self.assertIn("拒绝", scenario.results[1])
        self.assertEqual(confirm.await_count, 2)
        self.assertNotIn("double.py", repr(api.read_run(**self.scope, number=1)))

    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.scope = {"home": self.work / "home", "workspace": self.work}
        self.script = self.work / "double.py"
        self.script.write_text(SERVER)
        (self.work / "secret.txt").write_text("secret")

    async def install(self):
        status = await api.sandbox_status()
        if not status.available:
            if os.getenv("LEPUS_REQUIRE_SANDBOX") == "1":
                self.fail(status.detail)
            self.skipTest(status.detail)
        return await api.install_plugin("double.py", **self.scope)

    async def test_install_is_inactive_scoped_and_removable(self):
        self.assertEqual(api.list_plugins(**self.scope), [])
        plugin = await self.install()
        self.assertFalse(plugin.enabled)
        self.assertNotIn("import json", repr(plugin))
        self.assertEqual(plugin.tools[0].name, "double")
        api.set_plugin_enabled(plugin.number, True, **self.scope)
        self.assertTrue(api.list_plugins(**self.scope)[0].enabled)
        other = dict(self.scope, workspace=self.work.parent)
        self.assertEqual(api.list_plugins(**other), [])
        with self.assertRaises(ValueError):
            api.remove_plugin(plugin.number, **other)
        api.remove_plugin(plugin.number, **self.scope)
        self.assertEqual(api.list_plugins(**self.scope), [])
