"""The actual terminal hosts share one user selection per workspace."""

import asyncio
import io
import json
import os
import sqlite3
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest.mock import AsyncMock, patch

from lepus_agent import api
from lepus_agent.cli import main
from lepus_agent.lepus_tui.app import LepusApp
from lepus_agent.terminal import Conversation

DRAFT = api.AssistantMessage(
    json.dumps(
        {
            "episodes": [
                {
                    "title": "出行",
                    "kind": "plan",
                    "summary": "周末去机场。",
                    "sources": [1],
                }
            ]
        }
    )
)


class TerminalMemoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.work / "profile"
        self.enterContext(chdir(self.work))
        self.enterContext(patch("lepus_agent.config.PROJECT_ROOT", self.work))
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "LEPUS_API_KEY": "fixture",
                    "LEPUS_BASE_URL": "https://offline.invalid",
                    "LEPUS_MODEL": "test",
                    "LEPUS_HOME": "profile",
                    "LEPUS_MEMORY_STRATEGY": "cards",
                },
                clear=True,
            )
        )
        self.complete = AsyncMock(return_value=api.AssistantMessage("好"))
        self.enterContext(
            patch("lepus_agent.cli.openai_provider")
        ).return_value.__aenter__.return_value.complete = self.complete

    def run_cli(self, *args):
        with (
            patch("sys.argv", ["lepus", *args]),
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(main(), 0)
        return out.getvalue()

    def ranked_question(self):
        from lepus_agent.memory.rerank import REVISION

        (self.home / "models" / REVISION).mkdir(parents=True)
        (self.work / ".env").write_text(
            "LEPUS_MEMORY_RERANK=true\nLEPUS_MEMORY_MAX_SOURCES=1\n"
            "LEPUS_MEMORY_WRITE=off\nLEPUS_MEMORY_SEMANTIC=false\n"
        )
        with api.open_state(self.home) as db:
            store = api.AtomicStore(db, self.work, "seed")
            store.record("I make pottery on a wheel.")
            store.record("The pottery shop has a pottery sale.")

        def score(directory, query, texts):
            return [2.0 if "wheel" in t else -1.0 for t in texts]

        self.reranker = self.enterContext(
            patch("lepus_agent.memory.rerank.score", side_effect=score)
        )
        return "Can you suggest pottery projects?"

    def assert_ranked_context(self):
        self.reranker.assert_called_once()
        self.complete.assert_awaited_once()
        system = self.complete.await_args.args[0][0].content
        self.assertIn("pottery on a wheel", system)
        self.assertNotIn("pottery sale", system)

    def test_cli_local_reranking_from_dotenv(self):
        self.run_cli(self.ranked_question())
        self.assert_ranked_context()

    async def test_tui_local_reranking_from_dotenv(self):
        query = self.ranked_question()
        app = LepusApp(Conversation("rank", {}))
        async with app.run_test(size=(80, 24)) as pilot:
            app.editor.load_text(query)
            await pilot.press("enter")
            for _ in range(50):
                if self.complete.await_count:
                    break
                await pilot.pause(0.03)
            self.assert_ranked_context()

    def test_resume_scoped_to_workspace_and_chosen_by_human(self):
        self.run_cli("--session", "personal", "去机场")
        self.assertIn("去机场", self.run_cli("/history"))
        self.run_cli("--new", "新话题")
        current = Conversation(None, {})
        self.assertNotEqual(current.session_id, "personal")
        self.assertEqual(current.history[0][1], "新话题")
        current.select("personal")
        asyncio.run(
            api.run_agent(
                "后台任务",
                AsyncMock(complete=self.complete),
                session_id="bot",
                workspace=self.work,
                home=self.home,
            )
        )
        self.assertEqual(Conversation(None, {}).session_id, "personal")
        sub = self.work / "sub"
        sub.mkdir()
        with chdir(sub):
            self.assertFalse(Conversation(None, {}).history)

    def test_cli_collect_and_display_without_replaying_answer(self):
        os.environ["LEPUS_MEMORY_WRITE"] = "review"
        self.run_cli("周末去机场。")
        self.assertEqual(self.complete.await_count, 1)
        self.assertIn("待整理 1", self.run_cli("/episodes"))
        self.complete.return_value = DRAFT
        self.assertIn("1 条", self.run_cli("/consolidate"))
        self.assertIn("周末去机场", self.run_cli("/review"))
        chat = Conversation(None, {})
        chat.review(chat.candidates()[0].id, approve=True)
        self.assertIn("周末去机场", self.run_cli("/episodes"))
        self.assertIn("暂无", self.run_cli("/connections"))
        self.assertEqual(self.complete.await_count, 2)

    def test_cli_manual_consolidation_reports_the_next_batch_without_running_it(self):
        self.run_cli("--session", "first", "周末去机场。")
        self.run_cli("--session", "second", "我家在南城。")
        self.complete.return_value = DRAFT
        first = self.run_cli("/consolidate")
        self.assertIn("自动保存 1 条", first)
        self.assertIn("/consolidate", first)
        self.assertNotIn("南城", first)
        self.assertNotIn("second", first)
        self.assertEqual(self.complete.await_count, 3)
        self.assertIn("待整理 1", self.run_cli("/episodes"))
        self.complete.return_value = api.AssistantMessage('{"episodes":[]}')
        self.assertNotIn("/consolidate", self.run_cli("/consolidate"))
        self.assertIn("待整理 0", self.run_cli("/episodes"))
        self.assertEqual(self.complete.await_count, 4)

    async def test_tui_an_empty_batch_can_still_leave_more_work(self):
        for session in ("first", "second"):
            await Conversation(session, {}).send(
                "去机场。", AsyncMock(), lambda _: None
            )
        self.complete.return_value = api.AssistantMessage('{"episodes":[]}')
        app = LepusApp(Conversation("second", {}))
        async with app.run_test(size=(82, 25)) as pilot:
            app.editor.load_text("/consolidate")
            await pilot.press("enter")
            await pilot.pause()
            self.assertIn("本批没有新增记忆", app.screen.text)
            self.assertIn("/consolidate", app.screen.text)
            self.assertEqual(self.complete.await_count, 3)

    def test_cli_next_batch_check_is_local_and_cannot_mask_a_commit(self):
        self.run_cli("周末去机场。")
        self.complete.return_value = DRAFT
        with patch(
            "lepus_agent.commands.maintenance.maintenance_due",
            side_effect=[True, sqlite3.OperationalError("busy")],
        ) as check:
            report = self.run_cli("/consolidate")
        self.assertTrue(check.call_args.kwargs["queue_only"])
        self.assertIn("自动保存 1 条", report)
        self.assertNotIn("/consolidate", report)
        self.assertIn("周末去机场", self.run_cli("/episodes"))
        self.assertEqual(self.complete.await_count, 2)

    def test_both_terminals_show_the_cited_relationship_locally(self):
        text = "野泉项目的联系人是殷沐。"
        self.run_cli("--session", "internal-filename", text)
        self.complete.return_value = api.AssistantMessage(
            json.dumps(
                {
                    "episodes": [
                        {
                            "title": "联络",
                            "summary": text,
                            "kind": "fact",
                            "sources": [1],
                            "entities": [{"type": "project", "name": "野泉"}],
                        }
                    ]
                }
            )
        )
        self.run_cli("/consolidate")
        cli = self.run_cli("/episodes")

        async def read_panel():
            app = LepusApp(Conversation(None, {}))
            async with app.run_test(size=(82, 25)) as pilot:
                await pilot.press("ctrl+r", "2")
                return str(app.screen.body.content)

        tui = asyncio.run(read_panel())
        for report in (cli, tui):
            self.assertIn(text, report)
            self.assertIn("项目 野泉", report)
            self.assertIn("野泉项目 → 联系人 → 殷沐", report)
            self.assertNotIn("人物 殷沐", report)
        self.assertNotIn("internal-filename", tui)
        self.assertEqual(self.complete.await_count, 2)

    async def test_tui_startup_check_and_review(self):
        os.environ["LEPUS_MEMORY_WRITE"] = "review"
        chat = Conversation("internal-session", {})
        await chat.send("周末去机场。", AsyncMock(), lambda _: None)
        self.complete.return_value = DRAFT
        app = LepusApp(Conversation(None, {}))
        async with app.run_test(size=(74, 21)) as pilot:
            for _ in range(30):
                if app.chat.candidates():
                    break
                await pilot.pause(0.03)
            self.assertEqual(app.chat.session_id, "internal-session")
            self.assertEqual(self.complete.await_count, 2)
            await pilot.press("ctrl+r")
            self.assertIn("周末去机场", str(app.screen.body.content))
            await pilot.press("y", "2")
            self.assertIn("L0", str(app.screen.caption.content))
            self.assertIn("周末去机场", str(app.screen.body.content))
            self.assertNotIn("internal-session", str(app.screen.body.content))
            await pilot.press("4")
            self.assertIn("L1", str(app.screen.caption.content))
            await pilot.press("5")
            self.assertIn("L2", str(app.screen.caption.content))

    async def test_scheduled_checks_obey_current_policy_and_empty_queue(self):
        os.environ["LEPUS_MEMORY_WRITE"] = "review"
        chat = Conversation(None, {})
        await chat.memory_jobs.check()
        self.complete.assert_not_awaited()
        await chat.send("周末去机场。", AsyncMock(), lambda _: None)
        self.complete.return_value = DRAFT
        os.environ["LEPUS_MEMORY_READ"] = "off"
        await chat.memory_jobs.check()
        self.assertEqual(self.complete.await_count, 1)
        os.environ["LEPUS_MEMORY_READ"] = "auto"
        await chat.memory_jobs.check()
        await chat.memory_jobs.check()
        self.assertEqual(self.complete.await_count, 2)
        self.assertEqual(len(chat.candidates()), 1)

    async def test_collection_command_shared(self):
        app = LepusApp(Conversation("local", {}))
        async with app.run_test(size=(80, 24)) as pilot:
            app.editor.load_text("/collection off")
            await pilot.press("enter")
            await pilot.pause()
            with api.open_state(self.home) as db:
                self.assertEqual(api.session_collection(db, self.work, "local"), "off")

    def test_collection_cli(self):
        self.assertIn("已关闭", self.run_cli("--session", "quiet", "/collection off"))
        self.assertIn("已关闭", self.run_cli("--session", "quiet", "/collection"))
        self.assertIn("下一轮", self.run_cli("--session", "other", "/collection skip"))

    async def test_tui_limits_episode_action_to_reviewed_change(self):
        os.environ["LEPUS_MEMORY_WRITE"] = "review"
        chat = Conversation("old", {})
        for current, kind, text in (
            (chat, "plan", "东屿周日演示。"),
            (Conversation("later", {}), "event", "东屿周日演示已取消。"),
        ):
            self.complete.return_value = api.AssistantMessage("好")
            await current.send(text, AsyncMock(), lambda _: None)
            row = {
                "title": "东屿",
                "kind": kind,
                "summary": text,
                "sources": [1],
                "entities": [{"type": "project", "name": "东屿"}],
            }
            self.complete.return_value = api.AssistantMessage(
                json.dumps({"episodes": [row]})
            )
            await current.memory_jobs.check()
            if kind == "plan":
                current.review(current.candidates()[0].id, approve=True)
        app = LepusApp(current)
        async with app.run_test(size=(82, 25)) as pilot:
            await pilot.press("ctrl+r")
            self.assertIn("U 更新", str(app.screen.body.content))
            self.assertNotIn("C 纠错", str(app.screen.body.content))
            await pilot.press("c", "y")
            self.assertTrue(current.candidates())
            await pilot.press("u", "y")
            self.assertFalse(current.candidates())

    def test_automatic_default_processes_only_new_opted_in_turns(self):
        self.run_cli("--memory-write", "review", "以前计划周末去机场。")
        self.run_cli("周末去机场。")
        self.complete.return_value = DRAFT
        self.assertIn("待审核", self.run_cli("/consolidate"))
        self.assertNotIn("周末去机场", self.run_cli("/episodes"))
        self.assertIn("自动保存 1 条", self.run_cli("/consolidate"))
        self.assertIn("周末去机场", self.run_cli("/episodes"))
        self.assertEqual(len(Conversation(None, {}).candidates()), 1)
        self.assertEqual(self.complete.await_count, 4)

    def test_cli_verbatim_note_survives_an_empty_organizer_response(self):
        self.run_cli("请原样保存这条笔记：\n青屿灯塔\n位于北港。")
        self.complete.return_value = api.AssistantMessage('{"episodes":[]}')
        self.assertIn("自动保存 1 条", self.run_cli("/consolidate"))
        self.assertIn("位于北港", self.run_cli("/episodes"))
        self.assertNotIn("位于北港", self.run_cli("/profile"))

    def test_cli_can_disable_raw_context_and_does_not_show_it_as_a_card(self):
        prior = "黑白电影是怎么表现大场面的？"
        self.run_cli("--session", "films", prior)
        self.complete.return_value = api.AssistantMessage('{"episodes":[]}')
        self.assertIn("索引 1 条提问", self.run_cli("/consolidate"))
        self.assertNotIn(prior, self.run_cli("/episodes"))
        self.complete.return_value = api.AssistantMessage("好")
        with patch.dict(os.environ, {"LEPUS_MEMORY_RAW_RECALL": "false"}):
            self.run_cli("--new", "请推荐几部黑白电影")
            self.assertNotIn(prior, self.complete.await_args.args[0][0].content)
        self.run_cli("--new", "请推荐几部黑白电影")
        self.assertIn(prior, self.complete.await_args.args[0][0].content)

    async def test_tui_raw_context_is_not_a_profile(self):
        prior = "黑白电影是怎么表现大场面的？"
        chat = Conversation("films", {})
        await chat.send(prior, AsyncMock(), lambda _: None)
        self.complete.return_value = api.AssistantMessage('{"episodes":[]}')
        self.assertIn("索引 1 条提问", await chat.memory_jobs.run())
        self.complete.return_value = api.AssistantMessage("好")
        app = LepusApp(Conversation("new", {}))
        async with app.run_test(size=(82, 25)) as pilot:
            await app.chat.send("请推荐几部黑白电影", AsyncMock(), lambda _: None)
            self.assertIn(prior, self.complete.await_args.args[0][0].content)
            await pilot.press("ctrl+r", "5")
            self.assertNotIn(prior, str(app.screen.body.content))

    async def test_tui_withdrawal_removes_automatic_source_from_active_cards(self):
        chat = Conversation("test", {})
        await chat.send("我喜欢喝绿茶。", AsyncMock(), lambda _: None)
        self.complete.return_value = api.AssistantMessage(
            '{"episodes":[{"title":"饮品","summary":"绿茶","kind":"preference","sources":[1]}]}'
        )
        await chat.memory_jobs.run()
        self.complete.return_value = api.AssistantMessage("好")
        app = LepusApp(chat)
        async with app.run_test(size=(82, 25)) as pilot:
            await pilot.press("ctrl+r", "2")
            self.assertIn("绿茶", str(app.screen.body.content))
            await pilot.press("escape")
            await chat.send("请忘记我喜欢喝绿茶。", AsyncMock(), lambda _: None)
            await pilot.press("ctrl+r", "2")
            self.assertNotIn("绿茶", str(app.screen.body.content))

    async def test_automatic_check_skips_recent_turns_but_manual_run_can_collect(self):
        chat = Conversation("today", {})
        await chat.send("周末去机场。", AsyncMock(), lambda _: None)
        self.complete.return_value = DRAFT
        await chat.memory_jobs.check()
        self.assertEqual(self.complete.await_count, 1)
        self.assertIn("自动保存 1 条", await chat.memory_jobs.run())
        self.assertFalse(chat.candidates())
        self.assertIn("周末去机场", chat.session_details("episodes"))
        self.assertEqual(self.complete.await_count, 2)

    @staticmethod
    def choice_draft(text):
        return api.AssistantMessage(
            json.dumps(
                {
                    "episodes": [
                        {
                            "title": "点单",
                            "summary": text,
                            "kind": "decision",
                            "sources": [1],
                            "behavior": {"topic": "饮品", "cue": "无糖"},
                        }
                    ]
                },
                ensure_ascii=False,
            )
        )

    def test_cli_undo_retracts_cross_session_suggestion_without_replaying_either_chat(
        self,
    ):
        for sid, text in (("a", "我在车站买了无糖绿茶。"), ("b", "我点了无糖果茶。")):
            self.complete.return_value = api.AssistantMessage("好")
            self.run_cli("--session", sid, text)
            self.complete.return_value = self.choice_draft(text)
            self.assertIn("自动保存 1 条", self.run_cli("/consolidate"))
        self.complete.return_value = api.AssistantMessage("好")

        def advice():
            self.run_cli("--new", "推荐一种饮品？")
            return self.complete.await_args.args[0][0].content

        self.assertIn("跨会话选择", advice())
        self.assertIn("已撤销", self.run_cli("/memory undo"))
        self.assertNotIn("跨会话选择", advice())

    def test_cli_can_dismiss_and_restore_a_prediction_without_a_model_call(self):
        for sid, text in (("a", "我在车站买了无糖绿茶。"), ("b", "我点了无糖果茶。")):
            self.complete.return_value = api.AssistantMessage("好")
            self.run_cli("--session", sid, text)
            self.complete.return_value = self.choice_draft(text)
            self.run_cli("/consolidate")
        self.complete.return_value = api.AssistantMessage("好")
        self.run_cli("--session", "advice", "推荐一种饮品？")
        before = self.complete.await_count
        self.assertIn("已停用", self.run_cli("/memory dismiss"))
        self.assertEqual(self.complete.await_count, before)
        self.run_cli("--new", "推荐一种饮品？")
        self.assertNotIn("跨会话选择", self.complete.await_args.args[0][0].content)
        self.assertIn("已恢复", self.run_cli("--session", "advice", "/memory restore"))
        self.run_cli("--new", "推荐一种饮品？")
        self.assertIn("跨会话选择", self.complete.await_args.args[0][0].content)

    async def test_tui_suggestions_leave_long_term_profile_empty(self):
        for sid, text in (("a", "我在车站买了无糖绿茶。"), ("b", "我点了无糖果茶。")):
            chat = Conversation(sid, {})
            self.complete.return_value = api.AssistantMessage("好")
            await chat.send(text, AsyncMock(), lambda _: None)
            self.complete.return_value = self.choice_draft(text)
            await chat.memory_jobs.run()
        app = LepusApp(Conversation("advice", {}))
        self.complete.return_value = api.AssistantMessage("好")
        async with app.run_test(size=(82, 25)) as pilot:
            await app.chat.send("推荐一种饮品？", AsyncMock(), lambda _: None)
            self.assertIn("跨会话选择", self.complete.await_args.args[0][0].content)
            await pilot.press("ctrl+r", "5")
            self.assertIn("L2", str(app.screen.caption.content))
            self.assertNotIn("无糖", str(app.screen.body.content))
            await pilot.press("escape")
            for command, reply in (("dismiss", "已停用"), ("restore", "已恢复")):
                app.editor.load_text("/memory " + command)
                await pilot.press("enter")
                await pilot.pause()
                self.assertIn(reply, app.screen.text)
                await pilot.press("escape")

    def test_change_log_and_undo_are_local_and_workspace_scoped(self):
        self.run_cli("周末去机场。")
        self.complete.return_value = DRAFT
        self.run_cli("/consolidate")
        self.assertIn("周末去机场", self.run_cli("/memory changes"))
        other = self.work / "other"
        other.mkdir()
        with chdir(other):
            os.environ["LEPUS_HOME"] = str(self.home)
            self.assertNotIn("周末去机场", self.run_cli("/memory changes"))
            self.assertIn("暂无", self.run_cli("/memory undo"))
        self.assertIn("已撤销", self.run_cli("/memory undo"))
        self.assertNotIn("周末去机场", self.run_cli("/episodes"))
        self.assertIn("周末去机场", self.run_cli("/history"))
        self.assertEqual(self.complete.await_count, 2)

    async def test_tui_shows_saved_memory_without_approval(self):
        chat = Conversation("today", {})
        await chat.send("周末去机场。", AsyncMock(), lambda _: None)
        self.complete.return_value = DRAFT
        await chat.memory_jobs.run()
        app = LepusApp(chat)
        async with app.run_test(size=(82, 25)) as pilot:
            await pilot.press("ctrl+r")
            self.assertIn("周末去机场", str(app.screen.body.content))
            self.assertFalse(app.screen.actions.display)
            await pilot.press("escape")
            app.editor.load_text("/memory changes")
            await pilot.press("enter")
            await pilot.pause()
            self.assertIn("周末去机场", app.screen.text)
            await pilot.press("escape")
            app.editor.load_text("/memory undo")
            await pilot.press("enter")
            await pilot.pause()
            self.assertIn("已撤销", app.screen.text)
        self.assertFalse(chat.candidates())
        self.assertEqual(self.complete.await_count, 2)

    async def test_idle_check_requires_the_whole_session_to_be_ready(self):
        chat = Conversation("waiting", {})
        at = time()
        for offset in (-600, 0):
            await api.run_agent(
                "周末去机场。",
                AsyncMock(complete=self.complete),
                home=self.home,
                workspace=self.work,
                session_id="waiting",
                memory_policy=api.MemoryPolicy(strategy="cards", write="auto"),
                now=lambda offset=offset: at + offset,
            )
        with patch("lepus_agent.cli.openai_provider", side_effect=AssertionError):
            self.assertEqual(
                await chat.memory_jobs.run(min_age=300), "暂无可整理的对话"
            )
        self.assertIn("待整理 2", chat.session_details("episodes"))

    async def test_backoff_blocks_only_the_failed_session_even_after_new_input(self):
        chat = Conversation("waiting", {})
        await chat.send("我家在南城。", AsyncMock(), lambda _: None)
        self.complete.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            await chat.memory_jobs.run()
        self.complete.side_effect = None
        await chat.send("下周打算搬家。", AsyncMock(), lambda _: None)
        with patch("lepus_agent.cli.openai_provider", side_effect=AssertionError):
            self.assertEqual(await chat.memory_jobs.run(), "暂无可整理的对话")

        await Conversation("ready", {}).send(
            "周末去机场。", AsyncMock(), lambda _: None
        )
        self.complete.return_value = DRAFT
        report = await chat.memory_jobs.run()
        self.assertIn("自动保存 1 条", report)
        self.assertNotIn("/consolidate", report)
        self.assertIn("待整理 2", chat.session_details("episodes"))
        self.assertIn("周末去机场", chat.session_details("episodes"))

    async def test_background_catch_up_is_bounded_and_manual_remains_single_batch(self):
        os.environ["LEPUS_MEMORY_WRITE"] = "auto"
        for i in range(5):
            await Conversation(f"job-{i}", {}).send(
                "我家在南城。", AsyncMock(), lambda _: None
            )
        chat = Conversation("start", {})
        self.complete.return_value = api.AssistantMessage('{"episodes":[]}')
        with patch("lepus_agent.commands.maintenance.IDLE_SECONDS", 0):
            await chat.memory_jobs.check()
        self.assertIn("待整理 2", chat.session_details("episodes"))
        await chat.memory_jobs.run()
        self.assertIn("待整理 1", chat.session_details("episodes"))
