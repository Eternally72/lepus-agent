"""Offline public-boundary checks for serial, single-level delegation."""

import asyncio
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

from lepus_agent import api


def call(name="delegate_task", **args):
    return api.AssistantMessage(
        tool_calls=(
            api.ToolCall("step", name, json.dumps(args or {"task": "检查说明文件"})),
        ),
        usage=api.TokenUsage(10, 3),
    )


class SubagentTests(unittest.IsolatedAsyncioTestCase):
    async def test_budget_covers_child_before_dispatch_even_after_child_tools(self):
        provider = AsyncMock()
        expensive = api.AssistantMessage(
            tool_calls=call("current_time", timezone="UTC").tool_calls,
            usage=api.TokenUsage(99998, 2),
        )
        provider.complete.side_effect = [call(), expensive]
        with self.assertRaises(api.TokenLimitExceeded):
            await api.run_agent(
                "核对",
                provider,
                **self.scope,
                limits=api.TokenLimits(run=100000),
                policy=self.policy,
                record_runs=True,
            )
        self.assertEqual(provider.complete.await_count, 2)
        self.assertEqual(sum(u.requests for u in api.usage_summary(**self.scope)), 2)

    async def test_cancel_while_child_waits_pauses_parent_without_automatic_reissue(
        self,
    ):
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def wait(messages, *, tools):
            if not started.is_set() and messages[-1].content == "分派":
                return call()
            started.set()
            try:
                await asyncio.sleep(15)
            finally:
                cancelled.set()

        provider = AsyncMock()
        provider.complete.side_effect = wait
        parent = asyncio.create_task(
            api.run_agent(
                "分派", provider, **self.scope, policy=self.policy, resumable=True
            )
        )
        await asyncio.wait_for(started.wait(), 2)
        parent.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await parent
        self.assertTrue(cancelled.is_set())
        task = api.read_task(number=1, **self.scope)
        self.assertEqual(task.action, "review")
        self.assertEqual(task.receipts[0].outcome, "cancelled")
        with self.assertRaises(ValueError):
            await api.resume_task(1, provider, policy=self.policy, **self.scope)
        self.assertEqual(provider.complete.await_count, 2)

    async def test_denied_and_manual_parent_capabilities_are_never_delegated(self):
        policy = api.ToolPolicy(
            api.tool_grants(
                "auto",
                {
                    "read_file": api.Permission.ASK,
                    "current_time": api.Permission.DENY,
                    "delegate_task": api.Permission.ALLOW,
                },
            ),
            self.approve,
        )
        provider = AsyncMock()
        forbidden = (
            "delegate_task",
            "plugin_call",
            "memory",
            "memory_write",
            "web_fetch",
            "sandbox_run",
            "read_file",
            "current_time",
            "search_text",
            "git_diff",
            "skill_install",
        )
        attacks = tuple(
            api.ToolCall(str(n), name, "{}") for n, name in enumerate(forbidden)
        )
        provider.complete.side_effect = [
            call(),
            api.AssistantMessage(tool_calls=attacks),
            api.AssistantMessage("受限"),
            api.AssistantMessage("已核对"),
        ]
        await api.run_agent("核对", provider, **self.scope, policy=policy)
        child, reply = provider.complete.await_args_list[1:3]
        self.assertFalse(set(forbidden) & {d.name for d in child.kwargs["tools"]})
        results = [m for m in reply.args[0] if isinstance(m, api.ToolResult)]
        self.assertEqual(len(results), len(forbidden))
        self.assertTrue(
            all("拒绝" in m.content or "未知工具" in m.content for m in results)
        )
        self.approve.assert_awaited_once()

    async def test_default_api_and_unattended_agents_cannot_delegate(self):
        for policy in (
            None,
            api.ToolPolicy(api.tool_grants("agents")),
            api.ToolPolicy(api.tool_grants("agents"), AsyncMock(return_value=False)),
        ):
            provider = AsyncMock()
            provider.complete.side_effect = [call(), api.AssistantMessage("未授权")]
            await api.run_agent("核对", provider, **self.scope, policy=policy)
            if policy is None:
                self.assertNotIn(
                    "delegate_task",
                    [
                        d.name
                        for d in provider.complete.await_args_list[0].kwargs["tools"]
                    ],
                )
            self.assertIn("拒绝", provider.complete.await_args.args[0][-1].content)
            self.assertEqual(provider.complete.await_count, 2)

    async def test_finished_subagent_is_reused_after_parent_failure(self):
        provider = AsyncMock()
        provider.complete.side_effect = [
            call(),
            api.AssistantMessage("复用结论"),
            api.ProviderError("offline"),
        ]
        with self.assertRaises(api.ProviderError):
            await api.run_agent(
                "核对", provider, **self.scope, policy=self.policy, resumable=True
            )
        provider.complete.side_effect = [api.AssistantMessage("回答")]
        await api.resume_task(1, provider, policy=self.policy, **self.scope)
        self.assertIn("复用结论", provider.complete.await_args.args[0][-1].content)
        self.assertEqual(provider.complete.await_count, 4)
        self.approve.assert_awaited_once()

    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.scope = {"workspace": self.work, "home": self.work / "home"}
        self.approve = AsyncMock(return_value=True)
        self.policy = api.ToolPolicy(api.tool_grants("auto"), self.approve)

    async def test_delegate_shares_ledger_without_sharing_parent_context_or_session(
        self,
    ):
        (self.work / "AGENTS.md").write_text("project-private-instruction")
        (self.work / "note.txt").write_text("only child tool result")
        provider = AsyncMock()
        provider.complete.side_effect = [
            call(),
            call("read_file", path="note.txt"),
            api.AssistantMessage("子任务结论", usage=api.TokenUsage(20, 4)),
            api.AssistantMessage("父任务回答", usage=api.TokenUsage(30, 5)),
        ]
        result = await api.run_agent(
            "private-original-prompt",
            provider,
            **self.scope,
            session_id="parent",
            record_runs=True,
            limits=api.TokenLimits(project=100000),
            policy=self.policy,
        )
        self.assertEqual(result, "父任务回答")
        parent, child, after, final = provider.complete.await_args_list
        self.assertIn("delegate_task", [d.name for d in parent.kwargs["tools"]])
        self.assertEqual(child.args[0][-1].content, "检查说明文件")
        self.assertNotIn("private-original-prompt", repr(child))
        self.assertNotIn("project-private-instruction", repr(child))
        self.assertIn("only child tool result", after.args[0][-1].content)
        self.assertIn("子任务结论", final.args[0][-1].content)
        self.assertNotIn("only child tool result", repr(final))
        self.approve.assert_awaited_once()
        self.assertEqual(len(api.list_tasks(**self.scope)), 1)
        receipts = api.read_task(number=1, **self.scope).receipts
        self.assertEqual([r.tool for r in receipts], ["delegate_task"])
        summary = api.usage_summary(**self.scope)
        self.assertEqual(
            {u.purpose: u.requests for u in summary}, {"main": 2, "subagent": 2}
        )
        self.assertNotIn("子任务结论", repr(api.read_run(number=1, **self.scope)))
        self.assertEqual(api.token_balance(**self.scope).project, 85)
