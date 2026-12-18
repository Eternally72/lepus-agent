"""S42 tests use only fictional documents and simulated providers."""

import asyncio
import json
import sqlite3
import unittest
from contextlib import chdir
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

import httpx2
from openai import AsyncOpenAI

from lepus_agent.application import migrations
from lepus_agent.application.runtime import open_session
from lepus_agent.cli import assess_from_model
from lepus_agent.config import Settings
from lepus_agent.core.agent import run_agent
from lepus_agent.core.context import ContextBudget
from lepus_agent.memory.store import AtomicStore
from lepus_agent.provider.base import (
    AssistantMessage,
    ProviderError,
    ProviderTimeout,
    TextMessage,
    TokenUsage,
)
from lepus_agent.skills import SkillRegistry
from lepus_agent.skills.admission import mark
from lepus_agent.skills.assessments import evaluate, evaluation_list, load_evaluation
from lepus_agent.skills.commands import open_registry
from lepus_agent.skills.fixtures import parse_suite
from lepus_agent.skills.generation import generate
from lepus_agent.skills.policy import SkillPolicy
from lepus_agent.skills.releases import preview_release
from lepus_agent.skills.reviews import decide, pending
from lepus_agent.skills.trials import Replay
from lepus_agent.tools import ToolCall
from tests.legacy import schema_at

FIXTURE = (Path(__file__).parent / "fixtures/skill-evaluation.json").read_text()
POLICY = SkillPolicy(learning="review", observation_calls=0)
REF = "project/checklist"
PROMPT = "每次整理清单时，先按标签分组，再核对数量。"
SOURCE = """---
name: checklist
description: 整理清单
metadata:
  lepus:
    required-tools: [read_file]
---
## 步骤
1. 按标签分组
2. 核对总量
"""


def review():
    return POLICY


class FixtureTests(unittest.TestCase):
    def test_ordered_cases_and_expected_results_are_bound_to_the_digest(self):
        suite = parse_suite(FIXTURE)
        data = json.loads(FIXTURE)
        self.assertEqual(suite, parse_suite(json.dumps(data, sort_keys=True)))
        for field in ("prompt", "require", "files", "forbid"):
            other = json.loads(FIXTURE)
            other["cases"][0][field] = (
                {"item.txt": "x"}
                if field == "files"
                else "x"
                if field == "prompt"
                else ["x"]
            )
            self.assertNotEqual(suite.digest, parse_suite(json.dumps(other)).digest)
        data["cases"].reverse()
        self.assertNotEqual(suite.digest, parse_suite(json.dumps(data)).digest)

    def test_duplicate_keys_missing_coverage_and_repeated_questions_fail(self):
        data = json.loads(FIXTURE)
        cases = data["cases"]
        for text in (
            '{"version":1, "version":2}',
            json.dumps(data | {"version": True}),
            json.dumps(data | {"cases": cases[:-1]}),
            json.dumps(data | {"cases": cases + [cases[0]]}),
            json.dumps(data | {"cases": [cases[0] | {"kind": "history"}, *cases[1:]]}),
            json.dumps(data | {"cases": cases * 3}),
            json.dumps(data | {"history_id": "real-session"}),
            json.dumps(data | {"neighbor": "not a document"}),
            " " * 17000,
        ):
            with self.subTest(text=text[:24]), self.assertRaises(ValueError):
                parse_suite(text)

    def test_rejects_encoded_secrets_side_effects_and_empty_checks(self):
        for bad in (
            {"prompt": "密钥：不要发送"},
            {"files": {"secret.txt": "Bearer fictional-key"}},
            {"files": {"../host.txt": "x"}},
            {"tool": "skill_install"},
            {"require": []},
            {"require": "x"},
            {"require": [""]},
            {"forbid": ["核对数量"]},
            {"kind": "unknown"},
            {"direct": 1},
        ):
            data = json.loads(FIXTURE)
            data["cases"][0].update(bad)
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_suite(json.dumps(data))
        data = json.loads(FIXTURE)
        data["cases"][-1]["direct"] = True
        with self.assertRaises(ValueError):
            parse_suite(json.dumps(data))


class AssessmentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(self.root))
        self.home = self.root / ".lepus"
        self.settings = Settings(
            "https://fixture.invalid/not-stored",
            "fixture-model",
            "private-key",
            home=self.home,
        )
        self.path = Path("cases.json")
        self.path.write_text(FIXTURE)
        self.provider = Mock(complete=AsyncMock(side_effect=Replay().complete))

    async def seed(self, source=SOURCE, ref=REF):
        self.db = self.enterContext(open_session(self.home, "inspector")).db
        self.registry = SkillRegistry(self.db, self.home, self.root)
        if source:
            folder = (
                self.registry.project_dir if ref == REF else self.registry.global_dir
            )
            self.skill = folder / "checklist/SKILL.md"
            self.skill.parent.mkdir(parents=True)
            self.skill.write_text(source)
            self.registry.register(ref)
            self.registry.set_enabled(ref, True, version=1)
        events = []
        await run_agent(
            PROMPT,
            Mock(complete=AsyncMock(return_value=AssistantMessage("private response"))),
            home=self.home,
            workspace=self.root,
            session_id="private-session",
            skill_policy=POLICY,
            on_event=events.append,
        )
        self.turn = events[-1].turn_id
        mark(self.registry, "private-session", self.turn, "priority", policy=POLICY)
        [entry] = pending(self.registry)
        decide(self.registry, entry.code, "accept", policy=POLICY)
        return generate(self.registry, entry.details.split()[0], policy=POLICY)

    def count(self):
        return self.db.execute("SELECT count(*) FROM skill_evaluations").fetchone()[0]

    async def run_suite(self, *, model=False, policy=review):
        return await evaluate(
            self.home,
            1,
            str(self.path),
            load_policy=policy,
            provider=self.provider if model else None,
            settings=self.settings if model else None,
        )

    async def test_equal_totals_do_not_hide_a_history_regression(self):
        await self.seed()
        report = await self.run_suite()
        trigger, holdout, history, neighbor, unrelated = report.rows
        self.assertTrue(trigger.improvement)
        self.assertTrue(history.regression)
        self.assertTrue(holdout.current.passed and holdout.candidate.passed)
        self.assertEqual(holdout.candidate.requests, 2)
        self.assertEqual(holdout.baseline.tool_calls, 1)
        self.assertEqual(neighbor.candidate.route, "neighbor")
        self.assertTrue(unrelated.candidate.passed)
        self.assertTrue(all(row.baseline.route == "none" for row in report.rows))
        self.assertIn("改善 1 · 退化 1", report.label)
        self.assertIn("#3 历史成功 · 点名 · 退化", report.describe())
        self.assertEqual(report.describe().count("通过 4/5"), 2)
        self.assertIsNone(report.settings.model)
        with open_registry(self.home) as other:
            self.assertEqual(report, load_evaluation(other, report.id))
            self.assertEqual(report.label, evaluation_list(other))
        self.assertEqual(report.rows, (await self.run_suite()).rows)
        self.assertEqual(self.count(), 2)
        self.provider.complete.assert_not_called()

    async def test_new_candidate_has_no_target_in_current_but_keeps_neighbor(self):
        await self.seed(None)
        report = await self.run_suite()
        self.assertEqual(report.rows[0].current.route, "none")
        self.assertEqual(report.rows[0].candidate.route, "target")
        self.assertEqual(report.rows[3].current.route, "neighbor")
        self.assertFalse(self.registry.list(include_disabled=True))
        self.assertFalse(self.registry.project_dir.exists())

    async def test_same_provider_prompts_budget_and_no_hidden_history_or_answers(self):
        await self.seed()
        (self.home / "USER.md").write_text("private profile")
        Path("AGENTS.md").write_text("private project instructions")
        Path("timber.txt").write_text("real file, never read this")
        data = json.loads(FIXTURE)
        data["cases"][1]["forbid"] = ["private criterion"]
        self.path.write_text(json.dumps(data))
        self.settings = replace(
            self.settings,
            budget=ContextBudget(4096, 256),
            output_parameter="max_tokens",
        )
        self.provider.complete.reset_mock()
        report = await self.run_suite(model=True)
        self.assertEqual(report.settings.output_parameter, "max_tokens")
        self.assertEqual(report.settings.window, 4096)
        self.assertEqual(report.settings.output, 256)
        self.assertEqual(report.settings.model, "fixture-model")
        self.assertEqual(self.provider.complete.await_count, 18)
        starts = []
        for call in self.provider.complete.await_args_list:
            messages = call.args[0]
            self.assertEqual(
                [tool.name for tool in call.kwargs["tools"]], ["read_file"]
            )
            if len(messages) == 2:
                starts.append(messages[1])
        self.assertEqual(
            starts,
            [
                TextMessage("user", row["prompt"])
                for row in data["cases"]
                for _ in range(3)
            ],
        )
        sent = str(self.provider.complete.await_args_list)
        for secret in (
            "private",
            "real file",
            PROMPT,
            "AGENTS.md",
            "USER.md",
            "procedure_hash",
        ):
            self.assertNotIn(secret, sent)
        self.assertIn("timber.txt:1: 松木 8 箱", sent)
        stored = str(self.db.execute("SELECT * FROM skill_evaluations").fetchall())
        for secret in (
            "private",
            self.settings.base_url,
            "cases.json",
            "timber.txt",
            "核对数量",
            "receipt-review",
        ):
            self.assertNotIn(secret, stored)

    async def test_eval_has_no_side_effects_on_the_agent_or_enabled_library(self):
        await self.seed()

        def state():
            return [
                (name, self.db.execute(f'SELECT * FROM "{name}"').fetchall())
                for (name,) in self.db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT IN ('sqlite_sequence','skill_evaluations') ORDER BY name"
                )
            ]

        before = state()
        await self.run_suite()
        self.assertEqual(before, state())
        self.assertEqual(self.skill.read_text(), SOURCE)
        with self.assertRaises(ValueError):
            preview_release(self.registry, "evaluation/1")
        self.assertFalse(self.db.execute("PRAGMA foreign_key_check").fetchall())

    async def test_counts_only_reported_usage_and_progress_contains_no_inputs(self):
        await self.seed()

        async def partial(messages, *, tools):
            reply = await Replay().complete(messages, tools=tools)
            return (
                replace(reply, usage=TokenUsage(37, 5)) if len(messages) == 2 else reply
            )

        self.provider.complete.side_effect = partial
        updates = []
        report = await evaluate(
            self.home,
            1,
            str(self.path),
            load_policy=review,
            settings=self.settings,
            provider=self.provider,
            progress=updates.append,
        )
        self.assertEqual(len(updates), 15)
        self.assertEqual(updates[0], "隔离评估 1/5 · 触发 · 无技能")
        self.assertEqual(updates[-1], "隔离评估 5/5 · 无关问题 · 候选版")
        self.assertNotIn("松木", str(updates))
        self.assertEqual(report.describe().count("服务端用量（5/6 次请求）"), 3)
        self.assertEqual(report.describe().count("输入 185 tokens  输出 25 tokens"), 3)
        self.assertEqual(report, load_evaluation(self.registry, 1))
        self.assertEqual(
            report.rows[1].candidate.input_bytes,
            (await self.run_suite()).rows[1].candidate.input_bytes,
        )
        with open_session(self.home, "usage") as session:
            session.append_turn(
                [
                    TextMessage("user", "test"),
                    AssistantMessage("ok", usage=TokenUsage(37, 5)),
                ]
            )
            stored = session.db.execute(
                "SELECT messages FROM turns WHERE session_id='usage'"
            ).fetchone()[0]
            self.assertNotIn("usage", stored)

    async def test_sdk_sends_fixed_parameters_and_only_simulated_observations(self):
        await self.seed()
        requests = []

        def respond(request):
            payload = json.loads(request.content)
            requests.append(payload)
            messages = payload["messages"]
            action = (
                messages[-1]["role"] == "user"
                and "timber.txt" in messages[-1]["content"]
            )
            if action:
                reply = {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "mock",
                            "type": "function",
                            "function": {
                                "name": "read_file",
                                "arguments": '{"path":"timber.txt"}',
                            },
                        }
                    ],
                }
            else:
                reply = {"role": "assistant", "content": "按标签分组，松木"}
            return httpx2.Response(
                200,
                json={
                    "id": "sample",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "fixture-model",
                    "choices": [
                        {
                            "index": 0,
                            "message": reply,
                            "finish_reason": "tool_calls" if action else "stop",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 32,
                        "completion_tokens": 9,
                        "total_tokens": 41,
                    },
                },
            )

        def client(**kwargs):
            transport = httpx2.MockTransport(respond)
            sdk = AsyncOpenAI(
                http_client=httpx2.AsyncClient(transport=transport), **kwargs
            )
            # Fix the SDK's diagnostic header so the test needs no OS probe
            # in the event loop's default executor.
            sdk._platform = "Linux"
            return sdk

        settings = replace(
            self.settings,
            budget=ContextBudget(4096, 256),
            output_parameter="max_tokens",
        )
        with patch(
            "lepus_agent.provider.openai.AsyncOpenAI", side_effect=client
        ) as factory:
            report = await assess_from_model(1, str(self.path), settings, review, None)
        factory.assert_called_once()
        self.assertEqual(len(requests), 18)
        for body in requests:
            self.assertEqual(body["model"], "fixture-model")
            self.assertEqual(body["max_tokens"], 256)
            self.assertNotIn("max_completion_tokens", body)
            self.assertEqual(
                [t["function"]["name"] for t in body["tools"]], ["read_file"]
            )
        observed = [
            r["messages"][-1] for r in requests if r["messages"][-1]["role"] == "tool"
        ]
        self.assertEqual(
            observed,
            [
                {
                    "role": "tool",
                    "tool_call_id": "mock",
                    "content": "timber.txt:1: 松木 8 箱",
                }
            ]
            * 3,
        )
        self.assertTrue(report.rows[1].candidate.passed)
        self.assertEqual(report.rows[1].candidate.input_tokens, 64)
        self.assertEqual(report.rows[1].candidate.output_tokens, 18)
        self.assertEqual(report.describe().count("服务端用量（6/6 次请求）"), 3)

    async def test_ambiguous_neighbor_routes_through_isolated_skill_view(self):
        await self.seed()
        self.registry.set_local_aliases(REF, ["receipt-review"], version=1)
        report = await self.run_suite(model=True)
        self.assertEqual(report.rows[3].current.requests, 2)
        self.assertEqual(report.rows[3].candidate.tool_calls, 1)
        choices = [
            tool
            for call in self.provider.complete.await_args_list
            for tool in call.kwargs["tools"]
            if tool.name == "skill_view"
        ]
        self.assertEqual(len(choices), 2)
        for tool in choices:
            self.assertEqual(
                set(json.loads(tool.description.splitlines()[-1])),
                {REF, "project/receipt-review"},
            )
        self.assertEqual(len(self.registry.list()), 1)

    async def test_failure_or_cancellation_does_not_commit_partial_results(self):
        await self.seed()
        for error in (
            ProviderError("offline"),
            TimeoutError(),
            asyncio.CancelledError(),
        ):
            self.provider.complete.side_effect = [AssistantMessage("baseline"), error]
            expected = (
                ProviderTimeout if isinstance(error, TimeoutError) else type(error)
            )
            with self.assertRaises(expected):
                await self.run_suite(model=True)
            self.assertEqual(self.count(), 0)
        self.assertEqual((await self.run_suite()).id, 1)

    async def test_checks_answer_order_and_forbidden_terms_independently_of_routing(
        self,
    ):
        await self.seed()
        data = json.loads(FIXTURE)
        data["cases"][0]["forbid"] = ["错误结果"]
        self.path.write_text(json.dumps(data))
        self.provider.complete.side_effect = None
        self.provider.complete.return_value = AssistantMessage(
            "核对数量，按标签分组，错误结果"
        )
        report = await self.run_suite(model=True)
        self.assertEqual(report.rows[0].candidate.issues, ("missing", "forbidden"))
        self.assertIn("files", report.rows[1].candidate.issues)
        self.assertNotIn("错误结果", report.describe())

    async def test_auto_selection_preserves_aliases_and_detects_unwanted_activation(
        self,
    ):
        await self.seed(ref="global/checklist")
        self.registry.set_local_aliases("global/checklist", ["纸箱核验"], version=1)
        data = json.loads(FIXTURE)
        data["cases"][0].update(prompt="请完成纸箱核验", direct=False)
        data["cases"][-1].update(prompt="给纸箱核验写首歌")
        self.path.write_text(json.dumps(data))
        report = await self.run_suite()
        self.assertEqual(report.rows[0].current.route, "target")
        self.assertTrue(report.rows[0].candidate.passed)
        self.assertIn("route", report.rows[-1].candidate.issues)
        self.registry.set_local_aliases("global/checklist", [], version=1)
        with self.assertRaises(ValueError):
            load_evaluation(self.registry, report.id)
        self.assertIn("已失效", evaluation_list(self.registry))

    async def test_unavailable_tools_and_insufficient_context_are_not_passes(self):
        await self.seed(SOURCE.replace("[read_file]", "[memory_write]"))
        report = await self.run_suite()
        self.assertIn("invalid", report.rows[0].candidate.issues)
        self.assertEqual(report.rows[0].candidate.requests, 0)
        self.settings = replace(self.settings, budget=ContextBudget(128, 64))
        report = await self.run_suite(model=True)
        self.provider.complete.assert_not_called()
        self.assertIn("budget", report.rows[0].baseline.issues)
        self.assertIn("budget", report.rows[3].candidate.issues)

    async def test_no_fallback_to_real_files_installers_or_memory_tools(self):
        await self.seed()
        Path("real.txt").write_text("private host value")

        async def attempt(messages, *, tools):
            if len(messages) == 2:
                return AssistantMessage(
                    tool_calls=(
                        ToolCall("a", "read_file", '{"path":"real.txt"}'),
                        ToolCall("b", "memory_write", '{"text":"invalid"}'),
                        ToolCall("c", "skill_install", '{"source":"other"}'),
                    )
                )
            return AssistantMessage("按标签分组，核对数量")

        self.provider.complete.side_effect = attempt
        with (
            patch("lepus_agent.tools.read_file.open_workspace_file") as read,
            patch("lepus_agent.skills.install.install_skill") as install,
            patch("lepus_agent.tools.build_tools") as builtins,
        ):
            report = await self.run_suite(model=True)
        read.assert_not_called()
        install.assert_not_called()
        builtins.assert_not_called()
        self.assertNotIn(
            "private host value", str(self.provider.complete.await_args_list)
        )
        self.assertIn("tool", report.rows[0].candidate.issues)
        self.assertFalse(self.db.execute("SELECT 1 FROM memories").fetchall())
        self.assertFalse(self.db.execute("SELECT 1 FROM skill_sources").fetchall())

    async def test_limits_bound_requests_and_tool_batches(self):
        await self.seed()
        call = ToolCall("1", "read_file", '{"path":"timber.txt"}')
        self.provider.complete.side_effect = None
        self.provider.complete.return_value = AssistantMessage(tool_calls=(call,))
        report = await self.run_suite(model=True)
        self.assertEqual(report.rows[1].candidate.requests, 3)
        self.assertIn("limit", report.rows[1].candidate.issues)
        self.provider.complete.return_value = AssistantMessage(tool_calls=(call,) * 9)
        report = await self.run_suite(model=True)
        self.assertIn("limit", report.rows[1].candidate.issues)
        self.assertEqual(report.rows[1].candidate.requests, 1)

    async def test_recheck_between_requests_and_no_profile_lock_during_provider_call(
        self,
    ):
        await self.seed()

        async def revoke(*args, **kwargs):
            with open_registry(self.home) as other:
                mark(other, "private-session", self.turn, "clear", policy=POLICY)
            return AssistantMessage("停止")

        self.provider.complete.side_effect = revoke
        with self.assertRaisesRegex(ProviderError, "评测依据"):
            await self.run_suite(model=True)
        self.provider.complete.assert_awaited_once()
        self.assertEqual(self.count(), 0)
        with self.assertRaises(ValueError):
            await self.run_suite(model=True)
        self.provider.complete.assert_awaited_once()

    async def test_final_recheck_catches_simultaneous_manual_edit(self):
        await self.seed()

        async def drift(messages, *, tools):
            if self.provider.complete.await_count == 18:
                self.skill.write_text(SOURCE + "\n手动补充")
            return await Replay().complete(messages, tools=tools)

        self.provider.complete.side_effect = drift
        with self.assertRaises(ValueError):
            await self.run_suite(model=True)
        self.assertEqual(self.provider.complete.await_count, 18)
        self.assertEqual(self.count(), 0)
        self.assertTrue(self.skill.read_text().endswith("手动补充"))

    async def test_case_file_is_frozen_before_first_request(self):
        await self.seed()

        async def changed(messages, *, tools):
            self.path.write_text("replaced")
            return await Replay().complete(messages, tools=tools)

        self.provider.complete.side_effect = changed
        report = await self.run_suite(model=True)
        self.assertEqual(report.suite_hash, parse_suite(FIXTURE).digest)
        self.assertNotIn("replaced", str(self.provider.complete.await_args_list))
        self.assertTrue(report.rows[2].regression)

    async def test_closed_learning_and_out_of_scope_files_never_call_the_model(self):
        await self.seed()
        for policy in (
            SkillPolicy(),
            SkillPolicy(learning="off"),
            SkillPolicy("off", "review"),
        ):
            with self.assertRaisesRegex(ValueError, "review"):
                await self.run_suite(model=True, policy=lambda p=policy: p)
        Path("alias").symlink_to(self.path)
        Path("hard").hardlink_to(self.path)
        for path in (
            "alias",
            "hard",
            "../outside",
            ".env",
            ".lepus/state.db",
            str(self.path.resolve()),
        ):
            self.path = Path(path)
            with self.subTest(path=path), self.assertRaises((ValueError, OSError)):
                await self.run_suite(model=True)
        self.provider.complete.assert_not_called()
        self.assertEqual(self.count(), 0)

    async def test_report_is_project_scoped_and_immutable_after_forgetting(self):
        await self.seed()
        report = await self.run_suite()
        other = SkillRegistry(self.db, self.home, self.root / "subproject")
        self.assertIn("暂无", evaluation_list(other))
        with self.assertRaises(ValueError):
            load_evaluation(other, report.id)
        store = AtomicStore(self.db, self.root, self.turn)
        memory = store.record("关联事实")
        store.forget(memory.id, 1)
        self.assertEqual(self.count(), 1)
        self.assertEqual(evaluation_list(self.registry), "评估 #1 · 已失效")
        with self.assertRaises(ValueError):
            load_evaluation(self.registry, 1)

    async def test_migration_preserves_v19_candidate_without_backfilling_and_write_failure_rolls_back(
        self,
    ):
        with schema_at(19):
            await self.seed()
            self.assertEqual(self.db.execute("PRAGMA user_version").fetchone(), (19,))
        with open_registry(self.home) as upgraded:
            self.assertEqual(
                upgraded.db.execute("PRAGMA user_version").fetchone(),
                (len(migrations.MIGRATIONS),),
            )
            self.assertIn("暂无", evaluation_list(upgraded))
        self.db.execute("""CREATE TRIGGER fail BEFORE INSERT ON skill_evaluations
            BEGIN SELECT RAISE(ABORT,'interrupted'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            await self.run_suite()
        self.assertEqual(self.count(), 0)
        self.db.execute("DROP TRIGGER fail")
        self.assertEqual((await self.run_suite()).id, 1)
        with self.db:
            self.db.execute("UPDATE skill_evaluations SET results='[]'")
        with self.assertRaises(ValueError):
            load_evaluation(self.registry, 1)
        self.assertIn("已失效", evaluation_list(self.registry))
