"""Public session memory contract. Every test uses an isolated SQLite profile."""

import asyncio
import json
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent import api
from lepus_agent.application.session_memory import maintenance_due
from lepus_agent.provider.base import response_schema
from lepus_agent.tools import ToolCall, ToolPolicy
from tests.legacy import schema_at

AUTO = api.MemoryPolicy(write="auto")
SUMMARY = "用户计划周六去天文台。预约时偏好上午。"


def paragraph(title="天文台预约", summary=SUMMARY, takeaway="预约时偏好上午。"):
    return api.AssistantMessage(
        json.dumps(
            {"title": title, "summary": summary, "takeaway": takeaway},
            ensure_ascii=False,
        )
    )


class SessionIndexTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / "home"
        self.scope = {"home": self.home, "workspace": self.root}
        self.clock = 1_800_000_000.0
        self.db = self.enterContext(api.open_state(self.home))

    def count(self, table):
        return self.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    async def ask(self, text, sid="first", answer="收到", memory=AUTO, **kwargs):
        self.clock += 1
        provider = Mock(complete=AsyncMock(return_value=api.AssistantMessage(answer)))
        await api.run_agent(
            text,
            provider,
            now=lambda: self.clock,
            session_id=sid,
            memory_policy=memory,
            **self.scope,
            **kwargs,
        )
        return provider.complete.await_args.args[0]

    async def organize(self, reply=None, *, policy=AUTO, **kwargs):
        provider = Mock(complete=AsyncMock(return_value=reply or paragraph()))
        count = await api.consolidate_memory(
            provider, policy=policy, now=lambda: self.clock, **self.scope, **kwargs
        )
        return count, provider.complete

    async def test_raw_local_search_is_immediate_and_not_in_agent_or_tool_context(self):
        self.assertEqual(api.MemoryPolicy.from_values({}, terminal=True), AUTO)
        text = "周六去天文台，我预约时一向选上午。纸条暗号 nebula712"
        await self.ask(text, answer="明白，助手的标注 assistant314")
        (hit,) = await api.search_history("nebula712", **self.scope)
        self.assertEqual((hit.match.user, hit.match.number), (text, 1))
        self.assertIn("assistant314", hit.match.assistant)
        self.assertNotIn("nebula712", repr(hit))
        before = await self.ask("天文台在哪里？", "second", memory=api.MemoryPolicy())
        self.assertNotIn("nebula712", str(before))
        self.assertNotIn(SUMMARY, str(before))

        events = []
        count, complete = await self.organize(on_trace=events.append)
        self.assertEqual(count, 1)
        complete.assert_awaited_once()
        self.assertEqual(complete.await_args.kwargs["tools"], ())
        self.assertNotIn("nebula712", str(events))
        view = await api.session_memory(**self.scope)
        self.assertEqual(view.summaries[0].summary, SUMMARY)
        self.assertEqual(view.unprocessed, 0)
        self.assertFalse(hasattr(view, "sessions"))
        self.assertIn("天文台预约", view.index)
        self.assertIn("预约时偏好上午", view.index)
        for name in (
            "memory_entities",
            "memory_cards",
            "memory_candidates",
            "memory_raw",
        ):
            self.assertEqual(self.count(name), 0)
        saved = self.db.execute(
            "SELECT title,summary,takeaway FROM memory_digests"
        ).fetchone()
        self.assertEqual(saved, ("天文台预约", SUMMARY, "预约时偏好上午。"))

        provider = Mock(
            complete=AsyncMock(
                side_effect=[
                    api.AssistantMessage(
                        tool_calls=(
                            ToolCall(
                                "lookup", "memory_search", '{"query":"nebula712"}'
                            ),
                        )
                    ),
                    api.AssistantMessage("没有找到"),
                ]
            )
        )
        await api.run_agent(
            "周六去哪里？", provider, **self.scope, on_trace=events.append
        )
        first, last = provider.complete.await_args_list
        self.assertIn(SUMMARY, first.args[0][0].content)
        self.assertNotIn("nebula712", str(first.args[0]))
        self.assertNotIn("assistant314", str(first.args[0]))
        self.assertNotIn("memory_write", {t.name for t in first.kwargs["tools"]})
        self.assertNotIn(
            "history",
            next(
                t for t in first.kwargs["tools"] if t.name == "memory_search"
            ).parameters["properties"],
        )
        self.assertEqual(last.args[0][-1].content, "没有匹配的会话摘要")
        self.assertNotIn(SUMMARY, str(events))
        phases = [e.data for e in events if e.kind == "memory.references"]
        self.assertTrue(phases)
        self.assertEqual(
            [r["level"] for r in phases[0]["selected"]], ["index", "summary"]
        )
        local = await self.ask("继续", memory=api.MemoryPolicy())
        self.assertIn(text, str(local[1:]))
        self.assertNotIn(SUMMARY, local[0].content)

    async def test_rolling_update_reads_only_the_previous_paragraph_and_new_turns(self):
        await self.ask("周六去天文台。watermark887")
        await self.organize()
        first = (await api.session_memory(**self.scope)).summaries[0]
        await self.ask("改为周日，原计划取消。")
        n, complete = await self.organize(paragraph("改期", "天文台预约已改为周日。"))
        self.assertEqual(n, 1)
        request = json.loads(complete.await_args.args[0][1].content)
        self.assertEqual(request["previous"]["summary"], SUMMARY)
        self.assertEqual(
            [r["user"] for r in request["turns"]], ["改为周日，原计划取消。"]
        )
        self.assertNotIn("watermark887", str(request))
        view = await api.session_memory(**self.scope)
        (second,) = view.summaries
        self.assertNotEqual(first.id, second.id)
        self.assertNotIn("上午", view.index)
        self.assertEqual(self.count("memory_digests_fts"), 1)
        self.assertEqual(self.count("memory_history_fts"), 2)
        after = await self.ask("天文台哪天？", sid="other", memory=api.MemoryPolicy())
        self.assertIn("改为周日", str(after))
        self.assertNotIn("周六", str(after))

    async def test_unrelated_paragraphs_and_other_workspaces_do_not_leak(self):
        await self.ask("周六的事项安排")
        await self.organize()
        await self.ask("种花", "garden")
        await self.organize(paragraph("阳台花园", "试种新品种蓝水晶。", ""))
        messages = await self.ask(
            "天文台周六有事吗", "query", memory=api.MemoryPolicy()
        )
        self.assertIn(SUMMARY, str(messages))
        self.assertIn("阳台花园", str(messages))
        self.assertNotIn("蓝水晶", str(messages))
        other = self.root / "other"
        other.mkdir()
        self.assertFalse(
            await api.search_history("周六", home=self.home, workspace=other)
        )
        self.assertFalse(
            (await api.session_memory(home=self.home, workspace=other)).summaries
        )
        provider = Mock(complete=AsyncMock(return_value=api.AssistantMessage("OK")))
        await api.run_agent("天文台周六安排", provider, home=self.home, workspace=other)
        self.assertNotIn("天文台预约", str(provider.complete.await_args))

    async def test_preference_can_outlast_the_recent_session_window(self):
        await self.ask("预约时我一向选上午。")
        await self.organize()
        for n in range(10):
            await self.ask(f"读书进度 {n}", f"book{n}")
            await self.organize(paragraph(f"读书记录{n}", f"读到第 {n} 章。", ""))
        view = await api.session_memory(**self.scope)
        self.assertEqual(view.index.count("- #"), 8)
        self.assertIn("预约时偏好上午。", view.index)
        self.assertIn("读书记录9", view.index)
        self.assertNotIn("读书记录0", view.index)
        messages = await self.ask("你好", "check", memory=api.MemoryPolicy())
        self.assertIn("预约时偏好上午。", str(messages))
        self.assertNotIn("周六", str(messages))
        hidden = replace(api.MemoryPolicy(), profiles=False)
        messages = await self.ask("你好", "private", memory=hidden)
        self.assertNotIn("预约", str(messages))
        self.assertNotIn(
            "预约", (await api.session_memory(policy=hidden, **self.scope)).index
        )

    async def test_manual_read_keeps_explicit_local_history_and_single_character_search(
        self,
    ):
        manual = replace(AUTO, read="manual")
        await self.ask("我从天文台回家。", answer="我会用 C 举例。", memory=manual)
        for query in ("家", "C", '天文台" OR *'):
            hits = await api.search_history(query, **self.scope, policy=manual)
            self.assertEqual([hit.match.user for hit in hits], ["我从天文台回家。"])
        self.assertEqual(await api.search_history("***", **self.scope), ())
        await self.organize(policy=manual)
        messages = await self.ask("天文台", "private", memory=manual)
        self.assertNotIn(SUMMARY, str(messages))

    async def test_manual_files_are_preserved_and_rechecked_on_each_request(self):
        notes = self.home / "memories"
        notes.mkdir()
        for name, text in (("USER.md", "一般上午联系"), ("MEMORY.md", "约定使用中文")):
            (notes / name).write_text(text, encoding="utf-8")
        await self.ask("周六去天文台")
        await self.organize()
        engine = api.MemoryEngine(self.db, self.home, self.root, "read", AUTO)
        await engine.prepare_turn("天文台")
        refs = "\n".join(engine.references())
        self.assertIn("一般上午联系", refs)
        self.assertIn("约定使用中文", refs)
        self.assertEqual((notes / "USER.md").read_text(), "一般上午联系")
        self.assertEqual((notes / "MEMORY.md").read_text(), "约定使用中文")
        (notes / "MEMORY.md").write_text("")
        api.session_collection(self.db, self.root, "first", "off")
        after = str(engine.references())
        self.assertNotIn("天文台", after)
        self.assertNotIn("约定使用中文", after)
        self.assertIn("一般上午联系", after)
        self.assertEqual(self.count("memory_history_fts"), 0)
        self.assertEqual(self.count("memory_digests_fts"), 0)
        self.assertEqual(self.count("turns"), 1)

    async def test_neighbors_never_cross_an_excluded_turn_or_another_session(self):
        await self.ask("上文是蓝色包装")
        await self.ask("别处的秘密", "other")
        await self.ask("薄荷糖包装", answer="推荐 ocean339")
        await self.ask("包装备注")
        (hit,) = await api.search_history("ocean339", **self.scope)
        self.assertEqual(hit.previous.user, "上文是蓝色包装")
        self.assertEqual(hit.following.user, "包装备注")
        api.session_collection(self.db, self.root, "first", "skip")
        await self.ask("跳过的内容 skip874")
        await self.ask("深秋 autumn12")
        (later,) = await api.search_history("autumn12", **self.scope)
        self.assertIsNone(later.previous)
        self.assertFalse(await api.search_history("skip874", **self.scope))
        self.assertFalse(await api.search_history('" ) * NEAR ( !!!', **self.scope))
        self.assertEqual(self.count("turns"), 6)

    async def test_explicit_policy_disabled_collection_and_denials_are_not_backfilled(
        self,
    ):
        for i, policy in enumerate(
            (api.MemoryPolicy(), replace(AUTO, write="off"), replace(AUTO, read="off"))
        ):
            await self.ask(f"unavailable{i}", memory=policy)
        await self.ask("密码：unavailable3")
        await self.ask("不要记住 unavailable4")
        await self.ask("unavailable5", policy=ToolPolicy(overrides={"memory": "deny"}))
        api.session_collection(self.db, self.root, "first", "off")
        await self.ask("unavailable6")
        api.session_collection(self.db, self.root, "first", "on")
        self.assertEqual(self.count("turns"), 7)
        self.assertEqual(self.count("memory_summary_inputs"), 0)
        self.assertEqual(self.count("memory_inbox"), 0)
        await self.ask("允许整理", answer="密码：privatecontent")
        self.assertFalse(await api.search_history("privatecontent", **self.scope))
        _, complete = await self.organize()
        self.assertNotIn("privatecontent", str(complete.await_args))
        self.assertNotIn("unavailable", str(complete.await_args))
        for q in ("", "  "):
            with self.assertRaises(ValueError):
                await api.search_history(q, **self.scope)
        with self.assertRaises(ValueError):
            await api.search_history(
                "内容", policy=replace(AUTO, read="off"), **self.scope
            )

    async def test_failed_update_preserves_old_revision_and_backoff(self):
        await self.ask("天文台预约")
        await self.organize()
        await self.ask("新的修改")
        with self.assertRaises(ValueError):
            await self.organize(api.AssistantMessage('{"episodes":[]}'))
        self.assertEqual(self.count("memory_inbox"), 1)
        self.assertEqual(
            (await api.session_memory(**self.scope)).summaries[0].summary, SUMMARY
        )
        self.assertFalse(
            maintenance_due(
                **self.scope, policy=AUTO, min_age=0, now=lambda: self.clock
            )
        )
        self.clock += 61
        self.assertTrue(
            maintenance_due(
                **self.scope, policy=AUTO, min_age=0, now=lambda: self.clock
            )
        )
        _, empty = await self.organize(paragraph("", "", ""))
        empty.assert_awaited_once()
        self.assertEqual(self.count("memory_inbox"), 0)
        self.assertEqual(self.count("memory_digests"), 1)

    async def test_revocation_during_model_await_cannot_publish(self):
        await self.ask("虚构的行程记录")
        await self.organize()
        await self.ask("继续补充")
        entered, finish = asyncio.Event(), asyncio.Event()

        async def delayed(*args, **kw):
            entered.set()
            await finish.wait()
            return paragraph()

        task = asyncio.create_task(
            api.consolidate_memory(
                Mock(complete=delayed),
                policy=AUTO,
                now=lambda: self.clock,
                **self.scope,
            )
        )
        await asyncio.wait_for(entered.wait(), timeout=3)
        count, provider = await self.organize()
        self.assertEqual(count, 0)
        provider.assert_not_called()
        api.session_collection(self.db, self.root, "first", "off")
        finish.set()
        with self.assertRaisesRegex(ValueError, "已变化"):
            await task
        for name in ("memory_inbox", "memory_digests", "memory_history_fts"):
            self.assertEqual(self.count(name), 0)

    async def test_revocation_and_source_edits_invalidate_derived_text(self):
        for sid in ("replace", "delete", "forgotten", "withdraw"):
            await self.ask(f"我周六去天文台{sid}", sid)
            await self.organize()
        with self.db:
            self.db.execute("UPDATE turns SET messages='[]' WHERE session_id='replace'")
            self.db.execute("DELETE FROM turns WHERE session_id='delete'")
            self.db.execute(
                "INSERT INTO memory_forgotten SELECT turn_id,'test' FROM turns WHERE session_id='forgotten'"
            )
        self.assertEqual(self.count("memory_digests"), 1)
        await self.ask("请忘掉我周六去天文台withdraw", "other")
        self.assertEqual(self.count("memory_digests"), 0)
        self.assertEqual(self.count("memory_history_fts"), 0)
        self.assertEqual(self.count("memory_summary_inputs"), 0)

    async def test_strict_request_shape_no_tool_calls_or_raw_fallback(self):
        await self.ask("这是从来不应该原样出现在摘要里的很长的一段对话材料。")

        async def answer(messages, *, tools):
            self.assertEqual(tools, ())
            self.assertFalse(self.db.in_transaction)
            self.assertEqual(
                response_schema.get()["required"], ["title", "summary", "takeaway"]
            )
            original = json.loads(messages[-1].content)["turns"][0]["user"]
            return paragraph("原样复制", original, "")

        policy = replace(AUTO, extraction=api.ExtractionConfig(format="json_schema"))
        with self.assertRaisesRegex(ValueError, "照抄"):
            await api.consolidate_memory(
                Mock(complete=answer), **self.scope, policy=policy
            )
        self.assertEqual(self.count("memory_digests"), 0)
        self.assertEqual(self.count("memory_inbox"), 1)

    async def test_upgrade_keeps_unconsented_history_and_old_queues_out_of_new_memory(
        self,
    ):
        old = self.root / "old"
        scope = {**self.scope, "home": old}
        with schema_at(66), api.open_state(old) as db, db:
            db.execute(
                "INSERT INTO turns(session_id,turn_id,workspace,messages) VALUES('first','legacy',?,?)",
                (
                    str(self.root),
                    json.dumps(
                        [
                            {"role": "user", "content": "legacy667"},
                            {"role": "assistant", "content": "收到", "tool_calls": []},
                        ]
                    ),
                ),
            )
            db.execute(
                "INSERT INTO memory_inbox(turn_id,stated_at,automatic) VALUES('legacy',0,1)"
            )
        self.assertFalse(await api.search_history("legacy667", **scope))
        self.assertFalse(maintenance_due(**scope, policy=AUTO, min_age=0))
        with api.open_state(old) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM turns").fetchone()[0], 1)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        provider = Mock(complete=AsyncMock(return_value=api.AssistantMessage("收到")))
        await api.run_agent(
            "newcontent778", provider, memory_policy=AUTO, session_id="first", **scope
        )
        provider.complete.return_value = paragraph()
        await api.consolidate_memory(provider, policy=AUTO, **scope)
        self.assertNotIn("legacy667", str(provider.complete.await_args))
        self.assertFalse(await api.search_history("legacy667", **scope))
        self.assertTrue(await api.search_history("newcontent778", **scope))
        self.assertEqual((await api.session_memory(**scope)).unprocessed, 0)
        self.assertFalse(maintenance_due(**scope, policy=AUTO, min_age=0))
        with api.open_state(old) as db:
            self.assertEqual(
                db.execute("SELECT turn_id FROM memory_inbox").fetchall(), [("legacy",)]
            )

    async def test_a_shared_name_alone_does_not_compete_with_a_specific_match(self):
        await self.ask("在潮白河上周拍了一组白鹭。", "photo")
        await self.organize(paragraph("白鹭", "拍摄白鹭的地点是潮白河。", ""))
        await self.ask("今天在嘉兴开项目会。", "meeting")
        await self.organize(paragraph("白鹭", "白鹭团队的项目会在嘉兴。", ""))
        view = await api.session_memory(**self.scope)
        other = next(d for d in view.summaries if d.session_id == "meeting")
        provider = Mock(
            complete=AsyncMock(
                side_effect=[
                    api.AssistantMessage(
                        tool_calls=(
                            ToolCall(
                                "more",
                                "memory_search",
                                json.dumps({"query": f"#{other.id}"}),
                            ),
                        )
                    ),
                    api.AssistantMessage("地点已核实"),
                ]
            )
        )
        await api.run_agent("拍摄白鹭的地点在哪？", provider, **self.scope)
        first, last = provider.complete.await_args_list
        self.assertIn("潮白河", first.args[0][0].content)
        self.assertNotIn("嘉兴", first.args[0][0].content)
        self.assertIn("嘉兴", last.args[0][-1].content)
        both = await self.ask("白鹭", sid="broad", memory=api.MemoryPolicy())
        self.assertIn("潮白河", both[0].content)
        self.assertIn("嘉兴", both[0].content)

    async def test_lookup_can_follow_two_new_clues_without_access_to_transcripts(self):
        rows = (
            ("项目归档", "结绳项目邀请了归途剧团。"),
            ("节目单", "归途剧团正在复排《鹤声》。"),
            ("首演消息", "《鹤声》的首演地是丹阳。"),
        )
        for sid, (title, text) in enumerate(rows):
            await self.ask("原文编号" + str(sid) + "：" + text, sid=f"source-{sid}")
            await self.organize(paragraph(title, text, ""))

        requests = []

        async def lookup(messages, *, tools):
            body = "\n".join(m.content or "" for m in messages)
            self.assertNotIn("原文编号", body)
            requests.append(body)
            if len(requests) == 1:
                self.assertNotIn("鹤声", body)
                self.assertNotIn("丹阳", body)
                query = body.split("结绳项目邀请了")[1].split("。")[0]
            elif len(requests) == 2:
                self.assertNotIn("丹阳", body)
                query = messages[-1].content.split("复排《")[1].split("》")[0]
            else:
                self.assertFalse(tools)
                return api.AssistantMessage(
                    messages[-1].content.split("首演地是")[1].split("。")[0]
                )
            call = ToolCall(
                str(len(requests)), "memory_search", json.dumps({"query": query})
            )
            return api.AssistantMessage(tool_calls=(call,))

        answer = await api.run_agent(
            "结绳邀请的团队演的那部戏，最初在哪儿上演？",
            Mock(complete=lookup),
            session_id="query",
            memory_policy=api.MemoryPolicy(write="off"),
            max_steps=3,
            **self.scope,
        )
        self.assertEqual(answer, "丹阳")
        self.assertEqual(len(requests), 3)

    async def test_withdrawn_search_result_cannot_reenter_the_next_request(self):
        await self.ask("天文台预约在周六。")
        await self.organize()
        [digest] = (await api.session_memory(**self.scope)).summaries
        call = ToolCall("lookup", "memory_search", '{"query":"天文台"}')
        model = Mock(
            complete=AsyncMock(
                side_effect=[
                    api.AssistantMessage(tool_calls=(call,)),
                    api.AssistantMessage("不应发送"),
                ]
            )
        )

        def revoke(event):
            if event.kind == "tool.succeeded":
                api.forget_summary(digest.id, **self.scope)

        with self.assertRaisesRegex(ValueError, "记忆.*变化"):
            await api.run_agent(
                "查一下记录", model, session_id="check", on_event=revoke, **self.scope
            )
        model.complete.assert_awaited_once()
        self.assertEqual(self.count("memory_digests"), 0)
