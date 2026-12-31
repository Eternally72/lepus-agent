"""Session memory construction through the public API."""

import json
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent import api


class ConstructionTests(unittest.IsolatedAsyncioTestCase):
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

    async def test_explicit_note_keeps_its_source_when_organizer_omits_it(self):
        note = "灯塔档案\n青屿灯塔由南湾信托管理，建于 1932 年。"
        await self.say("请原样保存这条笔记：\n" + note)
        await self.say("今天推荐读什么？")
        self.assertEqual(await self.organize(), 1)
        [card] = (await self.view()).sessions[0].cards
        self.assertEqual(card.memory.content, note)
        self.assertEqual(card.evidence[0].quote, note)
        self.assertEqual(card.memory.aliases, ["灯塔档案"])
        self.assertFalse(card.memory.signal)

    async def test_technical_compound_does_not_cancel_a_note_or_mask_a_refusal(self):
        note = "Queue policy\nThe notifier uses fire-and-forget delivery."
        save = "Save this note verbatim:\n"
        await self.say(save + note)
        await self.say(save + note + " Please forget these settings.")
        await self.say(save + note + " Do not save this address.")
        await self.say(save + note + " 请不要保存。")
        count = await self.organize()
        self.assertEqual(count, 1)
        [card] = (await self.view()).sessions[0].cards
        self.assertEqual(card.memory.content, note)
        self.assertEqual(card.evidence[0].quote, note)

    async def test_importer_marks_only_its_authorized_note_in_a_shared_batch(self):
        events = []
        original = "Northport\nThe coastal ferry runs every two hours."
        await self.say(original, on_event=events.append)
        await self.say("Westport\nHow much does a ticket cost?")
        await self.organize(note_turn_ids={events[0].turn_id})
        [card] = (await self.view()).sessions[0].cards
        self.assertEqual(card.memory.content, original)
        self.assertEqual(card.evidence[0].turn_id, events[0].turn_id)

    async def test_omitted_completed_trip_keeps_only_its_verbatim_sentence(self):
        await self.say("昨天我去了杭州。请推荐一些读物。")
        await self.say("假设我去了上海。")
        await self.say("昨天我去了南京。")
        await self.organize({"operation": "ignore", "sources": [3]})
        [card] = (await self.view()).sessions[0].cards
        self.assertEqual(card.memory.content, "昨天我去了杭州。")
        self.assertEqual(card.evidence[0].quote, "昨天我去了杭州。")
        self.assertFalse(card.memory.signal)

    async def test_titled_note_can_supply_a_missing_hop_only_in_its_library(self):
        for note in (
            "Seabird lighthouse\nSeabird lighthouse belongs to Oaklight Trust.",
            "Oaklight Trust\nRegistered office: Northport.",
        ):
            await self.say("Save this note verbatim:\n" + note)
        await self.organize()
        await self.say(
            "Save this note verbatim:\nOaklight Trust\nPrivate: Riverton.", sid="other"
        )
        await self.organize()
        self.policy = replace(self.policy, graph="auto")
        question = "Where does Seabird lighthouse's owner work?"
        await self.say(question, sid="lookup")
        prompt = self.model.complete.call_args.args[0][0].content
        self.assertIn("Northport", prompt)
        self.assertNotIn("Riverton", prompt)
        self.policy = replace(self.policy, graph=False)
        await self.say(question, sid="direct")
        self.assertNotIn("Northport", self.model.complete.call_args.args[0][0].content)

    async def test_a_named_note_and_its_unanswered_field_fit_in_two_slots(self):
        for title, body in (
            ("Hillcrest", "Local partners include Elmwood and Daystar."),
            ("Elmwood", "The head office is in Willows."),
            ("Daystar", "The sponsor is based on Fir Street."),
            ("Other partners", "The local sponsor is based in a town called Lennox."),
        ):
            await self.say(f"Save this note verbatim:\n{title}\n{body}")
        await self.organize()
        self.policy = replace(
            self.policy,
            graph="auto",
            retrieval=api.RetrievalConfig(
                recall_limit=1, max_sources=2, graph_max_sources=1
            ),
        )
        question = "Where is the local sponsor of Hillcrest based?"
        await self.say(question, sid="lookup")
        context = self.model.complete.call_args.args[0][0].content
        self.assertIn("Local partners include Elmwood", context)
        self.assertIn("Fir Street", context)
        self.assertNotIn("Willows", context)
        self.assertNotIn("Lennox", context)

    async def test_an_uncommon_name_can_connect_two_notes_without_persisting_a_link(
        self,
    ):
        for text in (
            "Orchard Quartet\nOur violinist is Joana.",
            "Workshop\nJoana teaches viola in Lakeview.",
            "Guest Reader\nThe reader appears in Pinewood.",
        ):
            await self.say(f"Save this note verbatim:\n{text}")
        await self.organize()
        self.policy = replace(
            self.policy,
            graph="auto",
            retrieval=api.RetrievalConfig(recall_limit=1, max_sources=2),
        )
        await self.say(
            "Where can I study with the violinist of the Orchard Quartet?", sid="query"
        )
        context = self.model.complete.call_args.args[0][0].content
        self.assertIn("Lakeview", context)
        self.assertNotIn("Pinewood", context)
        self.assertFalse((await self.view()).sessions[0].links)

    async def test_lower_ranked_note_can_bridge_within_the_shared_graph_budget(self):
        for title, fact in (
            ("Seabird", "The Seabird lighthouse belongs to Oaklight Trust."),
            ("Oaklight Trust", "Registered office: Northport."),
            ("Northport", "Town motto: Coral Horizon."),
        ):
            await self.say(f"Save this note verbatim:\n{title}\n{fact}")
        await self.organize()
        await self.say(
            "Save this note verbatim:\nSeabird lighthouse owner\n"
            "The Seabird lighthouse owner maintains the Seabird lighthouse.",
            sid="other",
        )
        await self.organize()
        for seeds, budget, expect in ((1, 1, False), (2, 0, False), (2, 1, True)):
            with self.subTest(seeds=seeds, budget=budget):
                self.policy = replace(
                    self.policy,
                    graph="auto",
                    retrieval=api.RetrievalConfig(
                        graph_seeds=seeds, graph_max_sources=budget
                    ),
                )
                await self.say(
                    "Where does the Seabird lighthouse owner work?",
                    sid=f"lookup-{seeds}-{budget}",
                )
                prompt = self.model.complete.call_args.args[0][0].content
                self.assertIn("Oaklight Trust", prompt)
                self.assertEqual("Northport" in prompt, expect)
                self.assertNotIn("Coral Horizon", prompt)

    async def test_two_note_libraries_share_one_supplement_budget(self):
        for sid, owner, place in (
            ("Seabird", "Oaklight Trust", "Northport"),
            ("Kingfisher", "Silverglass Fund", "Westbay"),
        ):
            for note in (
                f"{sid} beacon\nThe beacon belongs to {owner}.",
                f"{owner}\nRegistered office: {place}.",
            ):
                await self.say("Save this note verbatim:\n" + note, sid=sid)
            await self.organize()
        for budget in (1, 2):
            self.policy = replace(
                self.policy,
                graph="auto",
                retrieval=api.RetrievalConfig(graph_max_sources=budget),
            )
            await self.say(
                "Seabird and Kingfisher beacon owners?", sid=f"read-{budget}"
            )
            prompt = self.model.complete.call_args.args[0][0].content
            self.assertIn("Oaklight Trust", prompt)
            self.assertIn("Silverglass Fund", prompt)
            self.assertEqual(sum(s in prompt for s in ("Northport", "Westbay")), budget)

    async def test_second_hop_requires_two_explicit_links_in_one_library(self):
        for note in (
            "Seabird lighthouse\nThe Seabird lighthouse belongs to Oaklight Trust.",
            "Oaklight Trust\nRegistered office: Northport.",
            "Northport\nTown motto: Coral Horizon.",
            "Coral Horizon\nPainted in Westbay.",
        ):
            await self.say("Save this note verbatim:\n" + note)
        await self.organize()
        await self.say(
            "Save this note verbatim:\nNorthport\nUnrelated: Riverton.", sid="other"
        )
        await self.organize()
        for hops, budget, expect in (
            (1, 3, False),
            (2, 1, False),
            (2, 2, True),
            (4, 3, True),
        ):
            self.policy = replace(
                self.policy,
                graph="auto",
                retrieval=api.RetrievalConfig(
                    graph_hops=hops, graph_max_sources=budget
                ),
            )
            events = []
            await self.say(
                "Which slogan represents the city of the Seabird lighthouse's owner?",
                sid=f"check-{hops}-{budget}",
                on_trace=events.append,
            )
            prompt = self.model.complete.call_args.args[0][0].content
            self.assertIn("Northport", prompt)
            self.assertEqual("Coral Horizon" in prompt, expect)
            self.assertNotIn("Westbay", prompt)
            self.assertNotIn("Riverton", prompt)
            ctx = next(e.data for e in events if e.kind == "context.prepare")
            links = [r for r in ctx["injected"] if r["key"] == "note_reference"]
            self.assertEqual(len(links), 2 if expect else 1)
            if expect:
                self.assertEqual(len(links[-1]["requires_all"]), 2)

    async def test_second_hop_cannot_choose_between_two_unmatched_towns(self):
        for note in (
            "Seabird lighthouse\nThe Seabird lighthouse belongs to Oaklight Trust.",
            "Oaklight Trust\nOffices: Northport and Westbay.",
            "Northport\nTown motto: Coral Horizon.",
            "Westbay\nTown motto: Silver Tides.",
        ):
            await self.say("Save this note verbatim:\n" + note)
        await self.organize()
        self.policy = replace(self.policy, graph="auto")
        await self.say(
            "Which slogan represents the city of the Seabird lighthouse's owner?",
            sid="check",
        )
        prompt = self.model.complete.call_args.args[0][0].content
        self.assertIn("Offices: Northport and Westbay", prompt)
        self.assertNotIn("Town motto", prompt)

    async def test_compound_field_can_use_a_unique_title_chain_without_relaxing_quotes(
        self,
    ):
        for note in (
            "青鸟号\n停靠在明湾港。",
            "明湾港\n归属绿洲市。",
            "绿洲市\n市树是红杉。",
        ):
            await self.say("Save this note verbatim:\n" + note)
        await self.organize()
        self.policy = replace(self.policy, graph="auto")
        for sid, question, expect in (
            ("compound", "青鸟号停靠城市的代表树木是什么？", True),
            ("direct", "青鸟号的停靠城市有什么代表树木？", True),
            ("quote", "青鸟号的原文是什么？", False),
        ):
            await self.say(question, sid=sid)
            prompt = self.model.complete.call_args.args[0][0].content
            self.assertEqual("红杉" in prompt, expect)
            if expect:
                self.assertIn("停靠在明湾港", prompt)
                self.assertIn("归属绿洲市", prompt)
        self.policy = replace(self.policy, graph=False)
        await self.say("青鸟号停靠城市的代表树木是什么？", sid="off")
        self.assertNotIn("红杉", self.model.complete.call_args.args[0][0].content)

    async def test_a_missing_note_cannot_supply_a_bridge_after_ranking(self):
        for note in (
            "钟山号\n停靠在白水港。",
            "白水港\n归属清和市。",
            "清和市\n市树是柳树。",
        ):
            await self.say("请原样保存这条笔记：\n" + note)
        self.assertEqual(await self.organize(), 3)
        with api.open_state(self.home) as db:
            engine = api.MemoryEngine(
                db,
                self.home,
                self.workspace,
                "query",
                self.policy,
                now=lambda: self.now,
            )
            engine.prepare("钟山号停靠城市的代表树木是什么？")
            self.assertIn("柳树", str(engine.references()))
            with db:
                db.execute(
                    "DELETE FROM turns WHERE instr(json_extract(messages, '$[0].content'), '归属清和市')"
                )
            self.assertNotIn("柳树", str(engine.references()))

    async def test_retracted_preference_is_not_injected_into_another_session(self):
        await self.say("I prefer silver wristwatches.")
        await self.organize(
            {
                "title": "Watch",
                "kind": "preference",
                "summary": "Silver",
                "sources": [1],
            }
        )
        before = (await self.view()).sessions[0].cards[0].memory
        await self.say("Please forget that I prefer silver wristwatches.")
        state = await self.view()
        self.assertEqual(state.unprocessed, 0)
        self.assertFalse(state.sessions)
        await self.say("What wristwatches should I buy?", sid="b")
        self.assertNotIn("silver", str(self.model.complete.call_args.args[0]).lower())
        with api.open_state(self.home) as db:
            store = api.AtomicStore(db, self.workspace, "audit", now=lambda: self.now)
            self.assertTrue(store.get(before.id, history=True).archived)

    async def test_withdraw_an_implicit_suggestion_before_the_next_batch(self):
        await self.say(
            "What should I try this weekend?",
            api.AssistantMessage("Try a local pottery workshop near you."),
        )
        await self.say("Please forget that I enjoy pottery workshops.")
        self.assertEqual((await self.view()).unprocessed, 0)

    async def test_withdraw_a_stated_value_without_removing_the_other_choice(self):
        await self.say("I prefer silver wristwatches.")
        await self.say("I prefer gold wristwatches.")
        await self.say("Please forget my preference for silver wristwatches.")
        self.assertEqual((await self.view()).unprocessed, 1)
        await self.organize()
        sent = self.model.complete.call_args.args[0][-1].content
        self.assertIn("gold wristwatches", sent)
        self.assertNotIn("silver", sent)

    async def test_note_import_cannot_upgrade_review_or_override_a_refusal(self):
        events = []
        self.policy = replace(self.policy, write="review")
        await self.say("Book\nThe detective lives in Brighton.", on_event=events.append)
        self.policy = replace(self.policy, write="auto")
        await self.say("请原样保存这条笔记：\n日志\n请不要保存我的个人资料。")
        self.assertEqual(await self.organize(note_turn_ids={events[0].turn_id}), 0)
        view = await self.view()
        self.assertEqual(view.unprocessed, 0)
        self.assertFalse(view.sessions)

    async def test_withdrawal_cannot_target_an_unrelated_or_different_session(self):
        await self.say("我喜欢喝绿茶。")
        await self.say("请忘记我喜欢喝绿茶。", sid="b")
        await self.say("Please forget that I enjoy pottery workshops.")
        await self.say("不要忘记我喜欢喝绿茶。")
        await self.say(
            "请忘记我喜欢喝绿茶。",
            policy=api.ToolPolicy({"memory_write": api.Permission.DENY}),
        )
        self.assertEqual((await self.view()).unprocessed, 1)

    async def test_rejected_tool_does_not_archive_and_approved_tool_really_deletes(
        self,
    ):
        await self.say("我喜欢喝绿茶。")
        await self.organize(
            {"title": "饮品", "summary": "绿茶", "kind": "preference", "sources": [1]}
        )
        item = (await self.view()).sessions[0].cards[0].memory
        for allowed in [False, True]:
            confirm = AsyncMock(return_value=allowed)
            call = api.ToolCall(
                "del",
                "memory_write",
                json.dumps(
                    {"action": "forget", "memory_id": item.id, "version": item.version}
                ),
            )
            await self.say(
                "请忘记我喜欢喝绿茶。",
                api.AssistantMessage(tool_calls=(call,)),
                api.AssistantMessage("收到"),
                policy=api.ToolPolicy(confirm=confirm),
            )
            confirm.assert_awaited_once()
            with api.open_state(self.home) as db:
                store = api.AtomicStore(
                    db, self.workspace, "audit", now=lambda: self.now
                )
                if allowed:
                    with self.assertRaises(ValueError):
                        store.get(item.id, history=True)
                else:
                    self.assertEqual(store.get(item.id), item)

    async def test_long_note_keeps_repeated_passages_and_ignores_profile_suggestions(
        self,
    ):
        body = "Catalog\n" + "a" * 1992 + "b" * 4000 + "Coda."
        await self.say("Save this note verbatim:\n" + body)
        await self.organize(
            {
                "title": "Reading",
                "summary": "Personal preferences",
                "kind": "preference",
                "sources": [1],
                "signal": "reading=fiction",
            }
        )
        cards = (await self.view()).sessions[0].cards
        self.assertEqual("".join(c.memory.content for c in cards), body)
        self.assertTrue(
            all(c.memory.kind == "fact" and not c.memory.signal for c in cards)
        )

    async def test_trace_explains_write_filter_and_omission_without_private_text(self):
        for text in ["我在晴海镇出差。", "如果下雨我可能去爬山。", "嗯。"]:
            await self.say(text)
        traces = []
        await self.organize(
            {"title": "晴海镇", "kind": "event", "summary": "出差", "sources": [1]},
            {"title": "假设", "kind": "plan", "summary": "计划", "sources": [2]},
            on_trace=traces.append,
        )
        [data] = [t.data for t in traces if t.kind == "memory.extraction"]
        rows = data["decisions"]
        self.assertEqual(
            {(tuple(r["sources"]), r["reason"]) for r in rows},
            {((1,), "add"), ((2,), "hypothesis"), ((3,), "not_selected")},
        )
        self.assertNotIn("晴海镇", str(data))

    async def test_mixed_sources_retain_facts_and_mark_conditional_without_asserting_it(
        self,
    ):
        for text in (
            "附件单独存放。",
            "我用 Linux。",
            "如果改成多人使用，我可能换数据库。",
        ):
            await self.say(text)
        await self.organize(
            {
                "kind": "experience",
                "title": "开发环境",
                "summary": "笔记",
                "sources": [1, 2, 3],
                "roles": ["fact", "fact", "fact"],
                "result": "换数据库",
            }
        )
        [card] = (await self.view()).sessions[0].cards
        self.assertEqual(
            [e.role for e in card.evidence], ["fact", "fact", "hypothesis"]
        )
        self.assertNotIn("result", card.details)
        self.assertIn("我用 Linux。", card.memory.content)
        self.assertIn("假设", (await self.view()).describe("episodes"))

    async def test_organizer_sees_related_open_event_without_loading_another_session(
        self,
    ):
        for sid, text in (
            ("b", "山竹项目的秋展在私密场馆举行。"),
            ("a", "山竹项目的秋展在南楼筹备。"),
            ("a", "路上看到小鸟。"),
            ("a", "新鞋到了。"),
        ):
            state = await self.view()
            n = sum(len(s.cards) for s in state.sessions if s.session_id == sid)
            await self.say(text, sid=sid)
            await self.organize(
                {
                    "title": text,
                    "summary": text,
                    "kind": "event",
                    "sources": [min(2, n) + 1],
                    "state": "ongoing",
                }
            )
            self.now += 600
        await self.say("山竹项目的秋展已经完成。")
        await self.organize()
        messages = self.model.complete.call_args.args[0]
        rows = json.loads(messages[1].content)
        self.assertNotIn("私密场馆", str(rows))
        [candidate] = rows[-1]["events"]
        self.assertIn("南楼", candidate["user"])
        self.assertEqual(candidate["state"], "ongoing")
        self.assertLess(candidate["id"], 0)

    async def test_explicit_ignore_does_not_publish_a_model_proposal(self):
        await self.say("谢谢，就先到这里。")
        trace = []
        n = await self.organize(
            {
                "operation": "ignore",
                "sources": [1],
                "summary": "问候",
                "title": "问候",
                "kind": "fact",
            },
            on_trace=trace.append,
        )
        [data] = [t.data for t in trace if t.kind == "memory.extraction"]
        self.assertEqual(data["decisions"], [{"sources": [1], "reason": "ignore"}])
        self.assertEqual(n, 0)
        self.assertEqual((await self.view()).unprocessed, 0)

    async def test_late_repair_is_resolved_by_evidence_even_if_last_quote_is_a_note(
        self,
    ):
        entity = [{"type": "project", "name": "墨松项目"}]
        await self.say("墨松项目的音响维修正在进行，编号为R17。")
        await self.organize(
            {
                "title": "设备排查",
                "kind": "event",
                "entities": entity,
                "summary": "任务",
                "state": "ongoing",
                "sources": [1],
            }
        )
        self.now += 9 * 86400
        await self.say("墨松项目的音响维修已经完成，R17恢复正常。")
        await self.say("坏线贴了标签。")
        await self.organize(
            {
                "title": "维修",
                "kind": "event",
                "summary": "完成",
                "entities": entity,
                "operation": "update",
                "subject": "音响维修",
                "state": "completed",
                "continues": 1,
                "sources": [1, 2, 3],
            }
        )
        [card] = (await self.view()).sessions[0].cards
        self.assertEqual(
            (card.revision, card.state, len(card.evidence)), (2, "completed", 3)
        )

    async def test_unique_continuation_with_missing_model_link_preserves_three_stages(
        self,
    ):
        rows = [
            ("白川项目的春季书展设在北馆，目前正在筹备。", "ongoing"),
            ("继续之前的白川项目春季书展，今天票根印好了。", "ongoing"),
            ("白川项目的春季书展已经完成，来了七十人。", "completed"),
        ]
        for i, (text, state) in enumerate(rows):
            await self.say(text)
            await self.organize(
                {
                    "kind": "event",
                    "summary": text,
                    "title": "春季书展",
                    "sources": [i + 1],
                    "entities": [{"type": "project", "name": "白川项目"}],
                    "state": state,
                }
            )
            self.now += 86400
        [card] = (await self.view()).sessions[0].cards
        self.assertEqual(
            (card.revision, card.state, len(card.evidence)), (3, "completed", 3)
        )

    async def test_different_dated_event_cannot_hide_behind_an_undated_note(self):
        entity = [{"type": "project", "name": "海风项目"}]
        for i, day in enumerate((12, 18)):
            text = f"2026年5月{day}日海风项目的讲座正在筹备。"
            await self.say(text)
            if i:
                await self.say("物料还没到。")
            await self.organize(
                {
                    "kind": "event",
                    "title": "待办",
                    "summary": text,
                    "subject": "讲座",
                    "entities": entity,
                    "sources": [1, 2, 3] if i else [1],
                    "continues": 1 if i else 0,
                    "state": "ongoing",
                }
            )
            self.now += 3600
        self.assertEqual(len((await self.view()).sessions[0].cards), 2)

    async def test_explicit_change_replaces_only_the_auto_profile_and_keeps_history(
        self,
    ):
        async def prefer(sid, text, color):
            await self.say(text, sid=sid)
            await self.organize(
                {
                    "title": "界面",
                    "kind": "preference",
                    "summary": text,
                    "sources": [1],
                    "signal": "主题=" + color,
                    "scope": "写代码",
                }
            )
            self.now += 60

        await prefer("a", "我平时写代码喜欢深色主题。", "深色")
        await prefer("b", "写代码时我喜欢深色主题。", "深色")
        await prefer(
            "c", "我现在写代码改成喜欢浅色主题了，以前的深色主题不再用了。", "浅色"
        )
        state = await self.view()
        self.assertEqual(
            [p.signal for p in state.profiles if p.active], ["开发主题=浅色"]
        )
        old = next(p for p in state.profiles if "深色" in p.signal)
        self.assertEqual(old.valid_until, self.now - 60)
        await prefer("d", "现在写代码时我喜欢浅色主题。", "浅色")
        await prefer("e", "现在写代码时我同事喜欢深色主题。", "深色")
        await prefer("f", "我今天写代码临时改用深色主题。", "深色")
        state = await self.view()
        [current] = [p for p in state.profiles if p.active]
        self.assertEqual((current.signal, len(current.sources)), ("开发主题=浅色", 2))
        self.assertEqual(
            next(p for p in state.profiles if not p.active).valid_until, old.valid_until
        )

    async def test_date_range_uses_its_own_quote_in_a_multi_turn_card(self):
        for s in [
            "培训在枫桥镇。",
            "2026年6月7日至2026年6月10日我参加木工课。",
            "我做了小椅子。",
        ]:
            await self.say(s)
        await self.organize(
            {
                "title": "培训",
                "summary": "经过",
                "kind": "experience",
                "sources": [1, 2, 3],
            }
        )
        [card] = (await self.view()).sessions[0].cards
        self.assertEqual(card.details["end"], "2026年6月10日")
        for day in [7, 9, 10, 11]:
            await self.say(f"2026年6月{day}日我参加了什么活动？", sid=f"q{day}")
            self.assertEqual(
                "木工课" in str(self.model.complete.call_args.args[0]), day <= 10
            )

    async def test_specific_result_question_finds_only_auto_archived_related_event(
        self,
    ):
        for sid, text in [
            ("spring", "云帆项目的春季展览已经完成，来了四十人。"),
            ("summer", "云帆项目的夏季展览已经完成，来了十人。"),
        ]:
            await self.say(text, sid=sid)
            await self.organize(
                {
                    "kind": "event",
                    "title": "展览",
                    "summary": text,
                    "sources": [1],
                    "entities": [{"type": "project", "name": "云帆项目"}],
                    "state": "completed",
                }
            )
        self.now += 182 * 86400
        await self.organize()
        self.assertFalse((await self.view()).sessions)
        await self.say("云帆项目春季展览最后结果如何？", sid="q")
        sent = str(self.model.complete.call_args.args[0])
        self.assertIn("四十人", sent)
        self.assertNotIn("夏季展览", sent)
        self.assertFalse((await self.view()).sessions)

    async def test_dated_action_question_is_not_an_asof_property_lookup(self):
        text = "2026年4月8日我坐高铁回家。"
        await self.say(text)
        await self.organize(
            {"kind": "event", "summary": text, "sources": [1], "title": "交通"}
        )
        self.now += 184 * 86400
        await self.organize()
        await self.say("2026年4月8日我怎么回家的？", sid="q")
        self.assertIn("坐高铁", str(self.model.complete.call_args.args[0]))

    async def test_past_event_question_about_an_object_uses_subject_and_action(self):
        text = "阿禾在海湾公园丢了一顶紫色帽子。"
        await self.say(text)
        await self.organize(
            {"kind": "event", "summary": text, "title": "丢失物品", "sources": [1]}
        )
        self.now += 190 * 86400
        await self.organize()
        await self.say("阿禾在海湾公园丢失的帽子是什么颜色？", sid="q")
        self.assertIn("紫色帽子", str(self.model.complete.call_args.args[0]))

    async def test_cross_sentence_excerpt_expands_only_to_the_complete_original_sentences(
        self,
    ):
        await self.say("独立事项。那块硬盘还没交付。等待采购确认。票已经买好。")
        await self.organize(
            {
                "kind": "event",
                "title": "交付",
                "summary": "采购",
                "sources": [1],
                "quotes": ["硬盘还没交付。等待采购"],
                "state": "completed",
            }
        )
        [card] = (await self.view()).sessions[0].cards
        self.assertEqual(card.memory.content, "那块硬盘还没交付。等待采购确认。")
        self.assertEqual(card.state, "unknown")

    async def test_mismatched_quotes_shrink_batch_without_skipping_earlier_turns(self):
        for i in range(4):
            await self.say(f"样本{i}。")
        with self.assertRaises(ValueError):
            await self.organize(
                {
                    "kind": "event",
                    "title": "假",
                    "summary": "假",
                    "sources": [1],
                    "quotes": ["不存在的发言。"],
                }
            )
        self.now += 5
        await self.say("后来的纠正。")
        await self.organize()
        self.assertEqual((await self.view()).unprocessed, 5)
        self.now += 61
        await self.organize()
        self.assertEqual(
            [
                r["user"]
                for r in json.loads(self.model.complete.call_args.args[0][1].content)
            ],
            ["样本0。", "样本1。"],
        )
        self.assertEqual((await self.view()).unprocessed, 3)

    async def test_archived_result_can_follow_more_literal_active_progress(self):
        for name, text, state in (
            ("early", "正在筹办北湾项目春季花卉展，传单印好了。", "ongoing"),
            ("late", "北湾项目的春季花卉展已经完成，到场七十人。", "completed"),
            ("other", "北湾项目的夏季花卉展已经完成，到场三十人。", "completed"),
        ):
            await self.say(text, sid=name)
            await self.organize(
                {
                    "kind": "event",
                    "summary": text,
                    "sources": [1],
                    "title": "花卉展",
                    "state": state,
                }
            )
        self.now += 183 * 86400
        await self.organize()
        await self.say("北湾项目春季花卉展最后的结果如何？", sid="q")
        sent = str(self.model.complete.call_args.args[0])
        self.assertIn("到场七十人", sent)
        self.assertNotIn("到场三十人", sent)

    async def test_repair_query_checks_device_number_in_archived_results(self):
        for name, text, state in (
            ("fixed", "打印机J32维修已经完成，滚轮恢复正常。", "completed"),
            ("waiting", "另一台J33仍然等待检修。", "planned"),
        ):
            await self.say(text, sid=name)
            await self.organize(
                {
                    "kind": "event",
                    "summary": text,
                    "sources": [1],
                    "title": "打印机维修",
                    "state": state,
                }
            )
        self.now += 188 * 86400
        await self.organize()
        await self.say("打印机J33已经修好了吗？", sid="q")
        sent = str(self.model.complete.call_args.args[0])
        self.assertIn("仍然等待", sent)
        self.assertNotIn("滚轮恢复正常", sent)
        await self.say("比较打印机J32和J33的维修进展如何？", sid="compare")
        sent = str(self.model.complete.call_args.args[0])
        self.assertIn("滚轮恢复正常", sent)
        self.assertIn("仍然等待", sent)

    async def test_structured_auto_write_cannot_convert_a_hypothesis_to_a_fact(self):
        self.policy = replace(
            self.policy,
            extraction=replace(self.policy.extraction, format="json_object"),
        )
        await self.say("如果以后搬家，我可能去温州。")
        n = await self.organize(
            {
                "title": "搬家",
                "kind": "event",
                "summary": "搬家",
                "roles": ["fact"],
                "sources": [1],
            }
        )
        self.assertEqual(n, 0)
        self.assertEqual((await self.view()).unprocessed, 0)
