"""Public session memory lifecycle and execution receipts."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent import api

WEEKEND = (
    "We spent Saturday at an exhibition of archival photographs, bus tickets, "
    "and neighborhood maps at the local history museum. In the afternoon we "
    "stopped by a friend's shop to talk about renovations, then followed the "
    "river to the old station because the main street was closed. "
)


class EventMemoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.workspace = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.workspace / "profile"
        self.scope = {"home": self.home, "workspace": self.workspace}
        self.now = 1800000000.0
        self.policy = api.MemoryPolicy(strategy="cards", write="auto")
        self.model = Mock(complete=AsyncMock())

    async def say(self, text, *replies, sid="a", **opts):
        self.model.complete.side_effect = list(replies) or [
            api.AssistantMessage("收到")
        ]
        return await api.run_agent(
            text,
            self.model,
            **self.scope,
            session_id=sid,
            now=lambda: self.now,
            memory_policy=self.policy,
            **opts,
        )

    async def organize(self, *episodes, **opts):
        self.model.complete.side_effect = [
            api.AssistantMessage(json.dumps({"episodes": episodes}, ensure_ascii=False))
        ]
        return await api.consolidate_memory(
            self.model, **self.scope, policy=self.policy, now=lambda: self.now, **opts
        )

    async def view(self):
        return await api.session_memory(
            **self.scope, policy=self.policy, now=lambda: self.now
        )

    async def test_long_input_keeps_last_fact_across_retry(self):
        tail = "本次行程定在金湖码头集合。"
        text = "这是一段无关的背景介绍。" * 740 + tail
        await self.say(text)
        await self.organize()
        self.assertEqual((await self.view()).unprocessed, 1)
        self.model.complete.side_effect = [api.ProviderTimeout()]
        with self.assertRaises(api.ProviderTimeout):
            await api.consolidate_memory(
                self.model, **self.scope, policy=self.policy, now=lambda: self.now
            )
        self.now += 180
        self.assertEqual(
            await self.organize(
                {
                    "title": "集合地点",
                    "kind": "fact",
                    "summary": tail,
                    "quotes": [tail],
                    "sources": [1],
                }
            ),
            1,
        )
        state = await self.view()
        self.assertEqual(state.unprocessed, 0)
        self.assertEqual(state.sessions[0].cards[0].evidence[0].quote, tail)

    async def test_failed_answer_preserves_successful_receipt_only_in_scope(self):
        events = []
        raw = json.dumps({"text": "取回" + "a" * 1400})
        with self.assertRaises(api.ProviderError):
            await self.say(
                "读取演示",
                api.AssistantMessage(
                    "开始", (api.ToolCall("a", "echo", raw),), "不可公开"
                ),
                api.ProviderError(),
                on_event=events.append,
            )
        key = events[0].turn_id
        rows = api.read_execution(key, **self.scope)
        self.assertEqual(
            [x.content for x in rows if x.role == "tool"], ["取回" + "a" * 1400]
        )
        self.assertEqual([x.arguments for x in rows if x.role == "call"], [raw])
        self.assertIn("tool.succeeded", [x.status for x in rows])
        self.assertEqual(rows[-1].status, "turn.failed")
        self.assertNotIn("不可公开", str(rows))
        self.assertFalse(api.read_execution(key, home=self.home, workspace=self.home))

    async def test_receipt_keeps_full_requested_excerpt_and_respects_collection(self):
        events = []
        (self.workspace / "fixture.txt").write_text("x" * 16000 + "授权范围结尾")
        reply = api.AssistantMessage(
            tool_calls=(api.ToolCall("rf", "read_file", '{"path":"fixture.txt"}'),)
        )
        await self.say(
            "核对资料", reply, api.AssistantMessage("已核对"), on_event=events.append
        )
        parts = api.read_execution(events[0].turn_id, **self.scope)
        self.assertTrue(
            any(x.role == "tool" and x.content.endswith("授权范围结尾") for x in parts)
        )
        events.clear()
        with api.open_state(self.home) as db:
            api.session_collection(db, self.workspace, "a", "off")
        await self.say("关闭后不留新记录", on_event=events.append)
        self.assertFalse(api.read_execution(events[0].turn_id, **self.scope))

    async def test_draft_survives_weekend_closes_and_keeps_original_evidence(self):
        await self.say("星桥项目的演示正在准备。")
        entity = {"type": "project", "name": "星桥"}
        await self.organize(
            {
                "title": "星桥演示",
                "kind": "plan",
                "summary": "准备中",
                "sources": [1],
                "entities": [entity],
                "state": "ongoing",
                "goal": "演示",
            }
        )
        card = (await self.view()).sessions[0].cards[0]
        self.assertTrue(card.draft)
        self.now += 63 * 3600
        await self.say("星桥项目的演示材料已送到会场。")
        await self.organize(
            {
                "title": "星桥演示",
                "kind": "plan",
                "summary": "材料送达",
                "sources": [1, 2],
                "entities": [entity],
                "continues": 1,
                "state": "ongoing",
                "location": "会场",
            }
        )
        [latest] = (await self.view()).sessions[0].cards
        self.assertEqual(latest.event_id, card.event_id)
        self.assertEqual(latest.revision, 2)
        self.assertEqual(len(latest.evidence), 2)
        self.assertEqual(latest.details["location"], "会场")
        self.now += 71 * 3600
        self.assertTrue((await self.view()).sessions[0].cards[0].draft)
        self.now += 3600
        final = (await self.view()).sessions[0].cards[0]
        self.assertFalse(final.draft)
        self.assertEqual(final.state, "ongoing")

    async def test_three_revisions_preserve_early_facts_after_finalization(self):
        for i, (hours, line) in enumerate(
            [
                (0, "织云项目的展览设在南馆。"),
                (8, "织云项目的展览使用纸票。"),
                (90, "织云项目的展览已经完成。"),
            ]
        ):
            self.now += hours * 3600
            await self.say(line)
            await self.organize(
                {
                    "title": "织云展览",
                    "kind": "event",
                    "summary": line,
                    "subject": "展览",
                    "entities": [{"type": "project", "name": "织云"}],
                    "sources": [i, i + 1] if i else [1],
                    "continues": i,
                    "state": "completed" if i == 2 else "ongoing",
                }
            )
        [current] = (await self.view()).sessions[0].cards
        self.assertEqual(current.revision, 3)
        self.assertFalse(current.draft)
        self.assertEqual(current.state, "completed")
        self.assertEqual(len(current.evidence), 3)
        self.assertIn("南馆", current.memory.content)

    async def test_continuation_keeps_earlier_names_without_restoring_detached_ones(
        self,
    ):
        project = {"type": "project", "name": "织云"}
        hall = {"type": "place", "name": "南馆"}
        speaker = {"type": "person", "name": "林舟"}
        first = "织云项目的展览设在南馆，由林舟主持。"
        await self.say(first)
        event = {"title": "织云展览", "kind": "event", "subject": "展览"}
        await self.organize(
            dict(event, summary=first, sources=[1], entities=[project, hall, speaker])
        )
        [old] = (await self.view()).sessions[0].cards
        with api.open_state(self.home) as db:
            store = api.AtomicStore(db, self.workspace, "edit", now=lambda: self.now)
            api.disconnect(store, old.memory.id, 1, "person", "林舟")
        self.now += 3600
        update = "织云项目的展览开始发放纸票。"
        await self.say(update)
        await self.organize(
            dict(
                event,
                summary=update,
                sources=[1, 2],
                continues=1,
                entities=[project, speaker],
            )
        )
        [card] = (await self.view()).sessions[0].cards
        self.assertEqual(card.revision, 2)
        self.assertEqual([s.quote for s in card.evidence], [first, update])
        self.assertEqual(set(card.entities), {("project", "织云"), ("place", "南馆")})

    async def test_project_marker_in_subject_keeps_one_event_across_updates(self):
        texts = [
            "帆桥项目的展览设在南馆，目前正在筹备。",
            "继续上次的帆桥项目展览，纸票已印好。",
            "帆桥项目的这次展览已经完成。",
        ]
        for i, subject in enumerate(["展览", "帆桥项目展览", "帆桥项目的这次展览"]):
            await self.say(texts[i])
            await self.organize(
                {
                    "title": "帆桥展览",
                    "kind": "event",
                    "summary": texts[i],
                    "sources": list(range(1, i + 2)),
                    "continues": list(range(1, i + 1)),
                    "state": "completed" if i == 2 else "ongoing",
                    "subject": subject,
                    "entities": [{"type": "project", "name": "帆桥项目"}],
                }
            )
            self.now += 3600
        [card] = (await self.view()).sessions[0].cards
        self.assertEqual((card.revision, card.state), (3, "completed"))
        self.assertEqual([s.quote for s in card.evidence], texts)
        self.assertEqual(card.entities, (("project", "帆桥"),))

    async def test_a_completed_step_is_not_the_end_of_the_parent_event(self):
        base = {
            "title": "鹿港展览",
            "kind": "event",
            "entities": [{"type": "project", "name": "鹿港"}],
            "subject": "展览",
        }
        first = "鹿港项目的展览正在筹备，会场设在白鹭馆。"
        await self.say(first)
        await self.organize(
            dict(base, summary=first, sources=[1], state="ongoing", location="白鹭馆")
        )
        self.now += 3600
        step = "鹿港项目的展览已于2026年12月20日完成了布展。"
        await self.say(step)
        await self.organize(
            dict(
                base,
                summary=step,
                sources=[1, 2],
                continues=1,
                roles=["plan", "result"],
                state="completed",
                end="2026年12月20日",
                result="完成了布展",
            )
        )
        [event] = (await self.view()).sessions[0].cards
        self.assertEqual(event.revision, 2)
        self.assertEqual(event.state, "ongoing")
        self.assertTrue(event.draft)
        self.assertNotIn("end", event.details)
        self.assertNotIn("result", event.details)
        self.assertIsNone(event.memory.occurred_at)
        self.assertEqual(event.details["location"], "白鹭馆")
        self.assertIn("完成了布展", event.details["process"])
        self.assertEqual(event.evidence[-1].quote, step)

        self.now += 3600
        final = "鹿港项目的展览已经结束。"
        await self.say(final)
        await self.organize(
            dict(
                base,
                summary=final,
                sources=[2, 3],
                continues=2,
                state="completed",
                result="已经结束",
            )
        )
        [event] = (await self.view()).sessions[0].cards
        self.assertEqual(event.revision, 3)
        self.assertEqual(event.state, "completed")
        self.assertFalse(event.draft)

    async def test_an_administrative_note_cannot_turn_a_finished_step_into_an_outcome(
        self,
    ):
        step = "冬林项目的音乐会完成了彩排。"
        for i, (lines, state) in enumerate(
            (
                ([step + "场地仍在南厅。"], "ongoing"),
                ([step, "节目单用蓝色纸张。"], "ongoing"),
                (["冬林项目的音乐会完成了彩排，音乐会已经结束。"], "completed"),
                ([step, "音乐会已经结束。"], "completed"),
            )
        ):
            sid = f"concert{i}"
            for line in lines:
                await self.say(line, sid=sid)
            await self.organize(
                {
                    "title": "音乐会",
                    "kind": "event",
                    "subject": "音乐会",
                    "summary": lines[0],
                    "sources": list(range(1, len(lines) + 1)),
                    "state": "completed",
                    "result": "完成了彩排" if state == "ongoing" else "已经结束",
                }
            )
            [card] = next(
                s.cards for s in (await self.view()).sessions if s.session_id == sid
            )
            with self.subTest(lines=lines):
                self.assertEqual(card.state, state)
                if state == "ongoing":
                    self.assertNotIn("result", card.details)
                    self.assertEqual(card.details["process"], "完成了彩排")
                else:
                    self.assertEqual(card.details["result"], "已经结束")

    async def test_a_step_date_does_not_reschedule_the_main_event(self):
        base = {
            "title": "青禾发布会",
            "kind": "event",
            "entities": [{"type": "project", "name": "青禾"}],
            "subject": "发布会",
        }
        for i, update in enumerate(
            [
                "青禾项目的发布会已经在2026年12月25日启动。",
                "青禾项目的发布会于2026年12月28日完成了设备验收。",
            ]
        ):
            await self.say(update)
            await self.organize(
                dict(
                    base,
                    summary=update,
                    sources=[1, 2] if i else [1],
                    continues=i,
                    state="completed" if i else "ongoing",
                )
            )
            if not i:
                [first] = (await self.view()).sessions[0].cards
                self.assertIsNotNone(first.memory.occurred_at)
            self.now += 3600
        [latest] = (await self.view()).sessions[0].cards
        self.assertEqual(latest.event_id, first.event_id)
        self.assertEqual(latest.state, "ongoing")
        self.assertEqual(latest.memory.occurred_at, first.memory.occurred_at)
        self.assertIn("完成了设备验收", latest.details["process"])

    async def test_a_qualified_step_never_records_an_asserted_result(self):
        for i, text in enumerate(
            (
                "晚会还没完成彩排。",
                "晚会计划周五完成彩排。",
                "晚会完成彩排了吗？",
            )
        ):
            sid = f"case{i}"
            await self.say(text, sid=sid)
            await self.organize(
                {
                    "kind": "event",
                    "title": "晚会",
                    "summary": text,
                    "subject": "晚会",
                    "sources": [1],
                    "state": "completed",
                    "result": "完成彩排",
                }
            )
            [card] = next(
                s.cards for s in (await self.view()).sessions if s.session_id == sid
            )
            self.assertNotIn(card.state, {"completed", "ongoing"})
            self.assertNotIn("result", card.details)
            self.assertNotIn("process", card.details)

    async def test_memory_agent_uses_only_assigned_receipts_and_does_not_infer_success(
        self,
    ):
        await self.say(
            "青鸟项目需要核对构建编号。",
            api.AssistantMessage(
                tool_calls=(api.ToolCall("x", "echo", '{"text":"build-361"}'),)
            ),
            api.AssistantMessage("完成了"),
        )
        self.model.complete.side_effect = [
            api.AssistantMessage(
                tool_calls=(
                    api.ToolCall(
                        "check", "read_execution", '{"source":1,"index":1,"offset":0}'
                    ),
                )
            ),
            api.AssistantMessage(
                json.dumps(
                    {
                        "episodes": [
                            {
                                "title": "青鸟构建",
                                "summary": "核对构建",
                                "kind": "experience",
                                "sources": [1],
                                "state": "completed",
                                "result": "成功发布",
                            }
                        ]
                    }
                )
            ),
        ]
        await api.consolidate_memory(
            self.model, **self.scope, policy=self.policy, now=lambda: self.now
        )
        req = self.model.complete.call_args
        self.assertEqual(
            {t.name for t in req.kwargs["tools"]},
            {"read_execution", "read_evidence", "search_memory"},
        )
        self.assertIn("build-361", req.args[0][-1].content)
        [card] = (await self.view()).sessions[0].cards
        self.assertEqual(card.state, "unknown")
        self.assertNotIn("result", card.details)
        self.assertIn("echo", card.details["execution"])
        self.assertNotIn("成功发布", card.memory.content)

    async def test_agent_can_find_earlier_event_but_not_other_sessions(self):
        entity = {"type": "project", "name": "星门"}
        for sid, line in [
            ("b", "星门项目的演示应保密。"),
            ("a", "星门项目的演示安排在大厅。"),
            ("a", "我刚去了西园。"),
            ("a", "本周我在东园值班。"),
        ]:
            await self.say(line, sid=sid)
            await self.organize(
                {
                    "title": "安排",
                    "kind": "event",
                    "summary": line,
                    "sources": [
                        1
                        if sid == "b"
                        else min(
                            3,
                            1
                            + sum(
                                len(s.cards)
                                for s in (await self.view()).sessions
                                if s.session_id == "a"
                            ),
                        )
                    ],
                    "entities": [entity],
                }
            )
            self.now += 1
        await self.say("星门项目的演示增加了海报。")
        self.model.complete.side_effect = [
            api.AssistantMessage(
                tool_calls=(
                    api.ToolCall("lookup", "search_memory", '{"query":"星门"}'),
                )
            ),
            api.AssistantMessage(
                json.dumps(
                    {
                        "episodes": [
                            {
                                "title": "星门演示",
                                "summary": "演示",
                                "kind": "event",
                                "entities": [entity],
                                "subject": "演示",
                                "sources": [-1, 3],
                                "continues": -1,
                            }
                        ]
                    }
                )
            ),
        ]
        await api.consolidate_memory(
            self.model, **self.scope, policy=self.policy, now=lambda: self.now
        )
        text = self.model.complete.call_args.args[0][-1].content
        self.assertNotIn("保密", text)
        self.assertIn("大厅", text)
        merged = [
            c for s in (await self.view()).sessions for c in s.cards if c.revision == 2
        ]
        self.assertEqual(len(merged), 1)
        self.assertIn("海报", merged[0].memory.content)

    async def test_event_title_participates_in_search_but_is_not_a_fact(self):
        await self.say("十一月五日我去河边拍过照。")
        await self.organize(
            {
                "title": "河边拍照",
                "kind": "event",
                "summary": "我拍照了。",
                "sources": [1],
            }
        )
        await self.say("我哪天去拍照？", sid="query")
        outbound = str(self.model.complete.call_args.args[0])
        self.assertIn("十一月五日", outbound)
        self.assertNotIn("我拍照了。", outbound)

    @unittest.skipUnless(Path(".lepus/models").is_dir(), "本地 MiniLM 权重未安装")
    async def test_minilm_paraphrase_with_cached_versions(self):
        import importlib.util

        if not importlib.util.find_spec("onnxruntime"):
            self.skipTest("需要 semantic 依赖")
        self.home.mkdir(exist_ok=True)
        (self.home / "models").symlink_to(Path(".lepus/models").resolve())
        await self.say("我上星期在码头拍过照。")
        await self.organize(
            {"title": "码头拍照", "kind": "event", "summary": "拍照", "sources": [1]}
        )
        for sid in ["query1", "query2"]:
            await self.say("我在哪儿摄影？", sid=sid)
            self.assertIn("码头拍过照", str(self.model.complete.call_args.args[0]))
        with api.open_state(self.home) as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM memory_embeddings").fetchone()[0], 1
            )

    async def chain(self, ambiguous=False):
        self.policy = api.MemoryPolicy(strategy="cards", write="auto", graph="auto")
        steps = [
            (
                "星桥项目请了飞鱼剧团演出。",
                {"project": "星桥", "organization": "飞鱼剧团"},
            ),
            (
                "飞鱼剧团新排的剧目叫山海集。",
                {"organization": "飞鱼剧团", "work": "山海集"},
            ),
            ("山海集首演安排在温州。", {"work": "山海集", "place": "温州"}),
            ("无关剧目首演安排在江海城。", {"work": "无关剧目", "place": "江海城"}),
        ]
        if ambiguous:
            steps.append(
                ("山海集首演安排在青岩城。", {"work": "山海集", "place": "青岩城"})
            )
        for i, (text, tags) in enumerate(steps):
            await self.say(text, sid=str(i))
            await self.organize(
                {
                    "title": text,
                    "kind": "fact",
                    "summary": text,
                    "sources": [1],
                    "entities": [{"type": k, "name": v} for k, v in tags.items()],
                }
            )
        return "星桥项目邀请的剧团新剧在哪座城市上演？"

    async def test_dynamic_chain_requires_all_named_bridges(self):
        q = await self.chain()
        await self.say(q, sid="q")
        outbound = str(self.model.complete.call_args.args[0])
        for name in ["飞鱼剧团", "山海集", "温州", "跨会话"]:
            self.assertIn(name, outbound)
        self.assertNotIn("江海城", outbound)

    async def test_ambiguous_chain_fails_closed_and_review_is_read_only(self):
        q = await self.chain(ambiguous=True)
        await self.say(q, sid="deny")
        for city in ["温州", "青岩城"]:
            self.assertNotIn(city, str(self.model.complete.call_args.args[0]))
        grant = AsyncMock(return_value=True)
        await self.say(
            q,
            api.AssistantMessage('{"select":0}'),
            api.AssistantMessage("未知"),
            sid="ok",
            tool_policy=api.ToolPolicy(
                {"delegate_task": api.Permission.ASK}, confirm=grant
            ),
        )
        grant.assert_awaited_once()
        request = self.model.complete.call_args_list[-2]
        self.assertFalse(request.kwargs["tools"])
        self.assertIn("温州", str(request.args[0]))
        for city in ["温州", "青岩城"]:
            self.assertNotIn(city, str(self.model.complete.call_args.args[0]))

    async def test_path_selection_does_not_survive_a_new_question(self):
        question = await self.chain()
        with api.open_state(self.home) as db:
            engine = api.MemoryEngine(
                db, self.home, self.workspace, "q", self.policy, now=lambda: self.now
            )
            engine.prepare(question)
            [first] = engine.paths
            engine.prepare("下个项目什么时候开工？")
            with self.assertRaisesRegex(ValueError, "本轮"):
                engine.select_path(first)
            self.assertNotIn("温州", str(engine.references()))

    async def test_revising_path_selection_reports_only_the_final_chain(self):
        question = await self.chain(ambiguous=True)
        with api.open_state(self.home) as db:
            engine = api.MemoryEngine(
                db,
                self.home,
                self.workspace,
                "q",
                self.policy,
                now=lambda: self.now,
                on_trace=lambda _: None,
            )
            engine.prepare(question)
            first, second = engine.paths
            engine.select_path(first)
            engine.select_path(second)
            expected = [
                r.metadata() for r in engine.context_references() if r.level == "L1"
            ]
            self.assertEqual([r["key"] for r in expected], [second.revision])
            self.assertEqual(
                [r for r in engine.planned if r["level"] == "L1"], expected
            )
            planned = engine.planned  # Held by the loop throughout tool calls.
            cited = engine.source_versions()
            self.assertTrue(cited)
            engine.invalidate()
            self.assertFalse(planned)
            self.assertEqual(engine.source_versions(), cited)

    async def test_chain_rechecked_before_injection_and_after_archive(self):
        q = await self.chain()
        cards = [c for s in (await self.view()).sessions for c in s.cards]
        link = next(c.memory for c in cards if "新排" in c.memory.content)
        with api.open_state(self.home) as db:
            engine = api.MemoryEngine(
                db, self.home, self.workspace, "q", self.policy, now=lambda: self.now
            )
            engine.prepare(q)
            self.assertIn("温州", str(engine.references()))
            engine.store.archive(link.id, link.version)
            self.assertNotIn("温州", str(engine.references()))
            engine.prepare(q)
            self.assertNotIn("温州", str(engine.references()))

    async def test_cold_storage_only_wakes_on_verified_usage(self):
        text = "我去过山苗植物园参观夜花展。"
        await self.say(text)
        await self.organize(
            {
                "title": "夜花展",
                "kind": "event",
                "summary": text,
                "entities": [{"type": "place", "name": "山苗植物园"}],
                "sources": [1],
            }
        )
        [card] = (await self.view()).sessions[0].cards
        self.now += 181 * 86400
        self.assertEqual(await self.organize(), 0)
        self.assertFalse((await self.view()).sessions)
        await self.say("山苗植物园", sid="easy")
        self.assertNotIn(text, str(self.model.complete.call_args.args[0]))
        query = "还记得之前去过山苗植物园的经历吗？"
        await self.say(query, sid="past")
        self.assertIn(text, str(self.model.complete.call_args.args[0]))
        self.assertFalse((await self.view()).sessions)
        await self.say(query, api.AssistantMessage(text), sid="past2")
        self.assertEqual(
            (await self.view()).sessions[0].cards[0].event_id, card.event_id
        )
        self.now += 5 * 86400
        await self.organize()
        self.assertTrue((await self.view()).sessions)
        with api.open_state(self.home) as db:
            store = api.AtomicStore(db, self.workspace, "hide", now=lambda: self.now)
            store.archive(card.memory.id, 1)
        await self.say(query, sid="after")
        self.assertNotIn(text, str(self.model.complete.call_args.args[0]))

    async def test_long_term_profile_survives_age_but_not_handwritten_override(self):
        for sid, line in [("a", "我喜欢深色主题。"), ("b", "我一直喜欢深色主题。")]:
            await self.say(line, sid=sid)
            await self.organize(
                {
                    "title": "主题",
                    "kind": "preference",
                    "summary": line,
                    "sources": [1],
                    "signal": "主题=深色",
                }
            )
        self.now += 365 * 86400
        await self.organize()
        [p] = (await self.view()).profiles
        self.assertTrue(p.active)
        evidence = (await self.view()).supporting_cards(p)
        self.assertEqual({c.evidence[0].session_id for c in evidence}, {"a", "b"})
        (self.home / "memories").mkdir(exist_ok=True)
        (self.home / "memories" / "USER.md").write_text("主题=浅色\n")
        self.assertFalse((await self.view()).profiles[0].active)

    async def test_a_trip_has_one_card_across_the_inclusive_date_range(self):
        text = "2026年5月1日至2026年5月4日我在青崖镇参加培训。"
        await self.say(text)
        await self.organize(
            {"kind": "event", "title": "青崖镇培训", "sources": [1], "summary": text}
        )
        [card] = (await self.view()).sessions[0].cards
        self.assertEqual(card.details["end"], "2026年5月4日")
        for day in (1, 2, 4, 5):
            await self.say(f"2026年5月{day}日我参加了什么活动？", sid="day" + str(day))
            self.assertEqual(
                text in str(self.model.complete.call_args.args[0]), day <= 4
            )

    async def test_scope_order_does_not_hide_two_personal_signals(self):
        for i, text in enumerate(
            [
                "我平时写代码喜欢深色主题。",
                "写代码时我喜欢深色主题。",
                "我同事写代码喜欢浅色主题。",
            ]
        ):
            await self.say(text, sid=str(i))
            await self.organize(
                {
                    "kind": "preference",
                    "title": "偏好",
                    "sources": [1],
                    "summary": text,
                    "scope": "写代码",
                    "signal": "主题=深色" if i < 2 else "主题=浅色",
                }
            )
        state = await self.view()
        [profile] = state.profiles
        self.assertTrue(profile.active)
        self.assertEqual(profile.signal, "开发主题=深色")
        self.assertEqual(
            {c.evidence[0].session_id for c in state.supporting_cards(profile)},
            {"0", "1"},
        )

    async def test_list_continuation_must_resolve_to_exactly_one_prior_event(self):
        for i, text in enumerate(
            [
                "晴桥项目的培训正在准备。",
                "继续晴桥项目的培训，地点在北馆。",
                "晴桥项目的培训已经完成。",
            ]
        ):
            await self.say(text)
            await self.organize(
                {
                    "kind": "event",
                    "title": "培训",
                    "sources": list(range(1, i + 2)),
                    "summary": text,
                    "subject": "培训",
                    "entities": [{"type": "project", "name": "晴桥"}],
                    "continues": list(range(1, i + 1)),
                    "state": "completed" if i == 2 else "ongoing",
                }
            )
            self.now += 3600
        [card] = (await self.view()).sessions[0].cards
        self.assertEqual((card.revision, len(card.evidence)), (3, 3))

    async def test_unclaimed_execution_and_pure_hypotheses(self):
        await self.say(
            "请核对昨日的测试构建编号。",
            api.AssistantMessage(
                tool_calls=(api.ToolCall("x", "echo", '{"text":"build-361"}'),)
            ),
            api.AssistantMessage("发布成功。"),
        )
        await self.organize()
        [task] = (await self.view()).sessions[0].cards
        self.assertEqual(task.state, "unknown")
        self.assertIn("echo", task.details["execution"])
        await self.say("如果天气好我可能会去青城。", sid="other")
        await self.organize(
            {"kind": "plan", "title": "青城", "summary": "去青城", "sources": [1]}
        )
        self.assertEqual(len((await self.view()).sessions), 1)

    def local_models(self):
        import importlib.util

        if not Path(".lepus/models").is_dir() or not importlib.util.find_spec(
            "onnxruntime"
        ):
            self.skipTest("需要本地 MiniLM 和 semantic 依赖")
        self.home.mkdir(exist_ok=True)
        (self.home / "models").symlink_to(Path(".lepus/models").resolve())

    async def index_weekend(self, title, ending):
        self.local_models()
        source = WEEKEND + ending
        with api.open_state(self.home) as db:
            engine = api.MemoryEngine(
                db, self.home, self.workspace, "seed", self.policy, now=lambda: self.now
            )
            engine.store.record(source, card_session="weekend", card_title=title)
            self.assertEqual(await engine.build_index(), 1)
        return source

    async def test_advice_can_find_a_long_card_by_topic_and_cites_the_whole_source(
        self,
    ):
        source = await self.index_weekend(
            "室内植物养护建议",
            "That evening my neighbor suggested waiting until the soil in my pothos "
            "pot dries before watering it again.",
        )
        await self.say("What are some good ways to care for houseplants?", sid="tips")
        prompt = self.model.complete.call_args.args[0][0].content
        self.assertEqual(prompt.count(source), 1)

    async def test_a_strong_passage_can_surface_a_long_card_for_advice(self):
        source = await self.index_weekend(
            "城市历史展览",
            "When my eyes are tired I take off my glasses and have a rest.",
        )
        await self.say("怎样缓解眼睛疲劳，有什么建议？", sid="tips")
        prompt = self.model.complete.call_args.args[0][0].content
        self.assertEqual(prompt.count(source), 1)

    async def test_background_upgrade_preserves_fact_scores_and_old_index_reads(self):
        import hashlib
        from array import array

        from lepus_agent.memory.embedding import REVISION

        self.local_models()
        title = "城市历史展览"
        fact = "When my eyes are tired I take off my glasses and have a rest."
        advice = "怎样缓解眼睛疲劳，有什么建议？"
        with api.open_state(self.home) as db:
            engine = api.MemoryEngine(
                db, self.home, self.workspace, "seed", self.policy, now=lambda: self.now
            )
            item = engine.store.record(
                WEEKEND + fact, card_session="a", card_title=title
            )
            # M42 fixture with a single known window. A full re-encode would
            # change its score, even if the quoted text stayed the same.
            digest = hashlib.sha256(f"{title}\n{item.content}".encode()).hexdigest()
            with db:
                db.execute(
                    "INSERT INTO memory_embeddings VALUES (?,?,?,?)",
                    (
                        item.rowid,
                        REVISION,
                        digest,
                        array("f", [1.0] + [0.0] * 383).tobytes(),
                    ),
                )
            before = await engine.semantic_scores(fact)
            self.assertIn(item.rowid, before)
            self.assertLess((await engine.semantic_scores(advice))[item.rowid], 0.30)
            self.assertEqual(await engine.build_index(limit=1), 1)
            self.assertEqual(await engine.build_index(limit=1), 0)
            self.assertGreater((await engine.semantic_scores(advice))[item.rowid], 0.45)
            self.assertEqual(await engine.semantic_scores(fact), before)

    @unittest.skipUnless(Path(".lepus/models").is_dir(), "本地 MiniLM 权重未安装")
    async def test_short_fact_card_keeps_one_window_across_several_sentences(self):
        import importlib.util

        if not importlib.util.find_spec("onnxruntime"):
            self.skipTest("需要 semantic 依赖")
        self.home.mkdir(exist_ok=True)
        (self.home / "models").symlink_to(Path(".lepus/models").resolve())
        with api.open_state(self.home) as db:
            engine = api.MemoryEngine(
                db, self.home, self.workspace, "seed", self.policy, now=lambda: self.now
            )
            engine.store.record(
                "Ria lives in the old town. Her sister Mei moved to Brighton. "
                "The sisters met in London last April.",
                card_session="family",
            )
            self.assertEqual(await engine.build_index(), 1)
            self.assertEqual(
                len(await engine.semantic_scores("Where does Mei live?")), 1
            )
            self.assertEqual(
                db.execute("SELECT length(vectors) FROM memory_embeddings").fetchone()[
                    0
                ],
                384 * 4,
            )

    @unittest.skipUnless(Path(".lepus/models").is_dir(), "本地 MiniLM 权重未安装")
    async def test_interactive_read_caps_unindexed_vectors_and_maintenance_catches_up(
        self,
    ):
        import importlib.util

        if not importlib.util.find_spec("onnxruntime"):
            self.skipTest("需要 semantic 依赖")
        self.home.mkdir(exist_ok=True)
        (self.home / "models").symlink_to(Path(".lepus/models").resolve())
        with api.open_state(self.home) as db:
            engine = api.MemoryEngine(
                db, self.home, self.workspace, "seed", self.policy, now=lambda: self.now
            )
            for i in range(13):
                engine.store.record(f"柜号是 {i}。", card_session="a")
            candidates = await engine.semantic_scores("哪个储物柜？")
            self.assertLess(len(candidates), 13)
            self.assertEqual(await engine.build_index(), 13 - len(candidates))
            self.assertEqual(len(await engine.semantic_scores("哪个储物柜？")), 13)
            self.assertEqual(await engine.build_index(), 0)

    async def test_same_project_different_subjects_and_dates_never_replace_an_event(
        self,
    ):
        for sid, second, subject in [
            ("scope", "云塔项目的发布会正在筹备。", "发布会"),
            ("full-name", "云塔项目的本次展览正在筹备。", "云塔项目的本次展览"),
            ("time", "2026年4月8日云塔项目的培训正在筹备。", "培训"),
        ]:
            first = "2026年4月1日云塔项目的培训正在筹备。"
            for i, text in enumerate([first, second]):
                await self.say(text, sid=sid)
                await self.organize(
                    {
                        "kind": "event",
                        "title": "活动",
                        "sources": [1, 2] if i else [1],
                        "summary": text,
                        "entities": [{"type": "project", "name": "云塔项目"}],
                        "subject": subject if i else "培训",
                        "continues": i,
                    }
                )
                self.now += 3600
            [s] = [g for g in (await self.view()).sessions if g.session_id == sid]
            self.assertEqual({c.memory.content for c in s.cards}, {first, second})

    async def test_pre_m09_pending_cards_survive_migrations_and_reopen(self):
        from tests.legacy import schema_at

        with schema_at(48), api.open_state(self.home) as db:
            store = api.AtomicStore(db, self.workspace, "old", now=lambda: self.now)
            old = store.record(
                "车站旁的工作室。", card_title="星树", card_session="old"
            )
            with db:
                db.execute(
                    "UPDATE memory_fts SET aliases='' WHERE rowid=?", (old.rowid,)
                )
        for _ in range(2):
            with api.open_state(self.home) as db:
                engine = api.MemoryEngine(
                    db,
                    self.home,
                    self.workspace,
                    "q",
                    self.policy,
                    now=lambda: self.now,
                )
                engine.prepare("星树")
                self.assertIn("车站旁", str(engine.references()))
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
                self.assertEqual(
                    db.execute("PRAGMA integrity_check").fetchone(), ("ok",)
                )

    async def test_revoking_collection_stops_organizer_receipt_reads(self):
        await self.say(
            "核对回执。",
            api.AssistantMessage(
                tool_calls=(api.ToolCall("x", "echo", '{"text":"ticket-490"}'),)
            ),
            api.AssistantMessage("已核对"),
        )

        async def revoke(messages, *, tools=()):
            with api.open_state(self.home) as db:
                api.session_collection(db, self.workspace, "a", "off")
            if len(messages) == 2:
                return api.AssistantMessage(
                    tool_calls=(
                        api.ToolCall(
                            "r", "read_execution", '{"source":1,"index":1,"offset":0}'
                        ),
                    )
                )
            self.assertNotIn("ticket-490", messages[-1].content)
            return api.AssistantMessage('{"episodes":[]}')

        self.model.complete.side_effect = revoke
        with self.assertRaises(ValueError):
            await api.consolidate_memory(
                self.model, **self.scope, policy=self.policy, now=lambda: self.now
            )
