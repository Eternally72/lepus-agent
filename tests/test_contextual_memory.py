"""Run contextual retrieval through the same API as interactive terminals."""

import json
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent import api


class ContextualTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.scope = {"workspace": self.work, "home": self.work / "home"}
        self.policy = api.MemoryPolicy(
            architecture="session", write="auto", graph="auto"
        )
        self.provider = Mock(
            complete=AsyncMock(return_value=api.AssistantMessage("收到。"))
        )

    async def seed(self, session, *facts, behavior=None):
        episodes = []
        for i, text in enumerate(facts, 1):
            await api.run_agent(
                text,
                self.provider,
                **self.scope,
                memory_policy=self.policy,
                session_id=session,
            )
            if text:
                episodes.append(
                    {"title": text[:8], "kind": "fact", "summary": text, "sources": [i]}
                )
        if behavior:
            for episode in episodes:
                episode["behavior"] = behavior
        provider = Mock(
            complete=AsyncMock(
                return_value=api.AssistantMessage(
                    json.dumps({"episodes": episodes}, ensure_ascii=False)
                )
            )
        )
        await api.consolidate_memory(provider, **self.scope, policy=self.policy)

    async def ask(self, q, *, policy=None, **kw):
        self.events = []
        await api.run_agent(
            q,
            self.provider,
            **self.scope,
            memory_policy=replace(policy or self.policy, write="off"),
            on_trace=self.events.append,
            **kw,
        )
        [messages] = self.provider.complete.await_args.args
        return messages[0].content

    async def test_named_field_needs_the_adjacent_turn_in_the_same_session(self):
        await self.seed(
            "travel",
            "我参加了木雕实训。",
            "讲师方雨住在宁波。",
            "另一个讲师李宁住在嘉兴。",
        )
        await self.seed("elsewhere", "讲师胡杉住在扬州。")
        text = await self.ask("木雕实训的讲师住在哪里？")
        self.assertIn("木雕实训", text)
        self.assertIn("讲师方雨住在宁波", text)
        self.assertIn("相邻", text)
        self.assertNotIn("嘉兴", text)
        self.assertNotIn("扬州", text)

    async def test_action_question_does_not_turn_a_clause_into_an_entity(self):
        await self.seed("trip", "我在松林湖度假时自己选了带厨房的木屋。")
        await self.seed("office", "我去溪口出差，在几家公寓中选了带厨房的那一间。")
        await self.seed("class", "阿禾在西湖拍过傍晚的荷花。")
        for question, expected in (
            ("我在松林湖选了什么样的木屋？", "带厨房的木屋"),
            ("阿禾在西湖拍过什么颜色的花？", "傍晚的荷花"),
            ("在松林湖度假时我选了哪种类型的住所？", "带厨房的木屋"),
        ):
            with self.subTest(question=question):
                self.assertIn(expected, await self.ask(question))

    async def test_topic_match_does_not_require_a_recognized_sentence_structure(self):
        await self.seed("trip", "我去过的地方中，京都的旧书铺最让我怀念。")
        await self.seed(
            "book",
            "The novel on my nightstand is Beloved. I read a chapter every night.",
        )
        await self.seed(
            "group", "The reason I signed up for ceramics club was to make my own cups."
        )
        for question, expected in (
            ("我去过哪些城市？", "京都"),
            ("Which novel am I reading?", "Beloved"),
            ("Why did I join the ceramics club?", "make my own cups"),
        ):
            with self.subTest(question=question):
                self.assertIn(expected, await self.ask(question))

    async def test_ambiguous_or_non_adjacent_field_stays_out(self):
        await self.seed(
            "class", "讲师方雨住在宁波。", "我参加了木雕实训。", "讲师李宁住在嘉兴。"
        )
        text = await self.ask("木雕实训的讲师住在哪里？")
        self.assertNotIn("嘉兴", text)
        self.assertNotIn("宁波", text)
        await self.seed(
            "book", "我参加了摄影实训。", "我去买了西瓜。", "讲师方雨住在绍兴。"
        )
        self.assertNotIn("绍兴", await self.ask("摄影实训的讲师住在哪里？"))

    async def test_session_support_can_break_a_close_tie_but_not_replace_top_hit(self):
        await self.seed("field", "东湾观鸟要登记限额。", "东湾码头有接驳车。")
        await self.seed("apart", "东湾广场有自行车。")
        policy = replace(
            self.policy, retrieval=replace(self.policy.retrieval, max_sources=2)
        )
        text = await self.ask("东湾观鸟限额和交通", policy=policy)
        self.assertIn("登记限额", text)
        self.assertIn("接驳车", text)
        self.assertNotIn("自行车", text)

    async def test_protect_direct_sources_and_spend_only_spare_room_on_adjacent_quotes(
        self,
    ):
        await self.seed(
            "visit",
            "I studied landscape painting in the valley.",
            "I loved the mural called Sunrise.",
        )
        await self.seed("aside", "I loved the new scanner.", "I loved the new camera.")
        q = "What work had I loved when I studied landscape painting in the valley?"

        def policy(n):
            return replace(
                self.policy,
                retrieval=replace(self.policy.retrieval, max_sources=n, recall_limit=2),
            )

        direct = await self.ask(q, policy=policy(1))
        self.assertIn("landscape painting", direct)
        self.assertNotIn("Sunrise", direct)
        text = await self.ask(q, policy=policy(2))
        self.assertIn("landscape painting", text)
        self.assertIn("Sunrise", text)
        self.assertNotIn("camera", text)
        self.assertNotIn("scanner", text)

    async def test_cover_a_second_topic_before_repeating_the_first(self):
        await self.seed(
            "quiet", "江堤边散步最好穿雨靴。", "走江堤带雨靴。", "去江堤穿雨靴。"
        )
        await self.seed("night", "海岛夜拍先关闪光灯。", "海岛夜拍先架好三脚架。")
        policy = replace(
            self.policy, retrieval=replace(self.policy.retrieval, max_sources=2)
        )
        text = await self.ask("海岛夜拍和江堤，注意什么？", policy=policy)
        self.assertIn("海岛夜拍", text)
        self.assertIn("雨靴", text)

    async def test_one_comparison_lookup_checks_a_later_independent_source(self):
        await self.seed(
            "early",
            "For the winter showcase I had two amber violins and a cedar cello. I practiced with the amber violins every day.",
        )
        await self.seed("other", "My sister owns two amber violins.")
        await self.seed(
            "late", "I now have four amber violins, a cedar cello and a flute."
        )
        q = "How has my instrument collection changed since the winter showcase?"
        text = await self.ask(q)
        self.assertIn("four amber violins", text)
        self.assertIn("winter showcase", text)
        self.assertNotIn("sister", text)
        self.assertNotIn(
            "four amber violins",
            await self.ask(q, policy=replace(self.policy, graph=False)),
        )
        self.assertNotIn(
            "four amber violins",
            await self.ask("What did I play for the winter showcase?"),
        )

    async def test_an_unspoken_need_requires_two_independent_choices_in_this_subject(
        self,
    ):
        hint = {"topic": "住宿", "cue": "带厨房"}
        await self.seed("a", "我在松林湖选了带厨房的酒店。", behavior=hint)
        q = "能推荐一家周末入住的酒店吗？"
        self.assertNotIn("本轮可能需要", await self.ask(q))
        await self.seed("b", "我上次出差又订了一间带厨房的酒店。", behavior=hint)
        text = await self.ask(q)
        self.assertIn("本轮可能需要「带厨房」", text)
        self.assertEqual(text.count("松林湖"), 1)
        self.assertEqual(text.count("上次出差"), 1)
        info = next(e.data for e in self.events if e.kind == "memory.references")
        self.assertEqual(info["prediction"]["basis"], "shared_subject")
        self.assertNotIn("带厨房", str(info["prediction"]))
        ctx = next(e.data for e in self.events if e.kind == "context.prepare")
        sources = {p for r in ctx["injected"] for p in r["sources"]}
        self.assertEqual(len(sources), 2)
        self.assertEqual(set(info["prediction"]["sources"]), sources)
        self.assertFalse(
            (await api.session_memory(**self.scope, policy=self.policy)).profiles
        )
        for ask in (
            "替同事推荐一家酒店",
            "推荐一家酒店，这次不要带厨房。",
            "推荐一些摄影技巧",
            "哪家酒店有停车场？",
        ):
            self.assertNotIn("本轮可能需要", await self.ask(ask))
        one = replace(
            self.policy, retrieval=replace(self.policy.retrieval, max_sources=1)
        )
        self.assertNotIn("本轮可能需要", await self.ask(q, policy=one))

    async def test_feedback_only_changes_the_injected_pair_within_its_workspace(self):
        hint = {"topic": "饮品", "cue": "无糖"}
        await self.seed("a", "我点了无糖果茶。", behavior=hint)
        await self.seed("b", "我买了无糖绿茶。", behavior=hint)
        q = "推荐一种饮品？"
        await api.run_agent(
            q, self.provider, **self.scope, memory_policy=self.policy, session_id="chat"
        )
        self.assertIn(
            "跨会话选择", self.provider.complete.await_args.args[0][0].content
        )

        def feedback(session="chat", *, workspace=None, restore=False, policy=None):
            with api.open_state(self.scope["home"]) as db:
                store = api.AtomicStore(db, workspace or self.work, "feedback")
                return api.prediction_feedback(
                    store, policy or self.policy, session, restore=restore
                )

        self.assertIn("没有", feedback("a"))
        self.assertIn("没有", feedback(workspace=self.work / "other"))
        with self.assertRaises(ValueError):
            feedback(policy=replace(self.policy, write="off"))
        self.assertIn("已停用", feedback())
        self.assertNotIn("跨会话选择", await self.ask(q))
        self.assertIn("无糖绿茶", await self.ask("我买过哪款绿茶？"))
        self.assertIn("没有", feedback("b", restore=True))
        self.assertIn("已恢复", feedback(restore=True))
        self.assertIn("跨会话选择", await self.ask(q))
        self.assertIn("已停用", feedback())
        await self.seed("chat")  # The pending question itself supplies no new choice.
        await self.seed("c", "我又选了无糖咖啡。", behavior=hint)
        self.assertIn("跨会话选择", await self.ask(q))

    async def test_feedback_also_stops_the_same_pair_returning_as_ordinary_advice(self):
        hint = {"topic": "住宿", "cue": "带厨房"}
        await self.seed("a", "我在松林湖选了带厨房的酒店。", behavior=hint)
        await self.seed("b", "我上次出差又订了一间带厨房的酒店。", behavior=hint)
        q = "能推荐一家周末入住的酒店吗？"
        await api.run_agent(
            q, self.provider, **self.scope, memory_policy=self.policy, session_id="chat"
        )
        with api.open_state(self.scope["home"]) as db:
            store = api.AtomicStore(db, self.work, "feedback")
            self.assertIn("已停用", api.prediction_feedback(store, self.policy, "chat"))
        self.assertNotIn("带厨房", await self.ask(q))
        info = next(e.data for e in self.events if e.kind == "memory.references")
        self.assertIn("user_feedback", {r["reason"] for r in info["dropped"]})
        self.assertIn("带厨房", await self.ask("我在松林湖选的酒店有什么设施？"))
        self.assertIn("松林湖", await self.ask("推荐带厨房的酒店。"))

    async def test_unseen_or_uncollected_suggestions_cannot_be_dismissed(self):
        hint = {"topic": "饮品", "cue": "无糖"}
        await self.seed("a", "我点了无糖果茶。", behavior=hint)
        await self.seed("b", "我买了无糖绿茶。", behavior=hint)
        q = "推荐一种饮品？"
        await self.ask(q, session_id="readonly")
        self.assertIn(
            "跨会话选择", self.provider.complete.await_args.args[0][0].content
        )
        with api.open_state(self.scope["home"]) as db:
            api.session_collection(db, self.work, "skip", "skip")
        events = []
        for sid, question in (("skip", q), ("moved", q), ("moved", "你好")):
            await api.run_agent(
                question,
                self.provider,
                **self.scope,
                memory_policy=self.policy,
                session_id=sid,
                on_trace=events.append,
            )
        ctx = next(e.data for e in events if e.kind == "context.prepare")
        fixed = sum(ctx["estimated_bytes"].values()) - ctx["estimated_bytes"]["memory"]
        events.clear()
        await api.run_agent(
            q,
            self.provider,
            **self.scope,
            memory_policy=self.policy,
            session_id="tiny",
            budget=api.ContextBudget(fixed + 129, 128),
            on_trace=events.append,
        )
        ctx = next(e.data for e in events if e.kind == "context.prepare")
        self.assertIn("behavior_pair", {r["key"] for r in ctx["dropped"]})
        with api.open_state(self.scope["home"]) as db:
            store = api.AtomicStore(db, self.work, "feedback")
            for sid in ("readonly", "skip", "moved", "tiny"):
                self.assertIn("没有", api.prediction_feedback(store, self.policy, sid))
            self.assertEqual(
                db.execute("SELECT count(*) FROM memory_feedback").fetchone()[0], 1
            )
        self.assertIn("跨会话选择", await self.ask(q))

    async def test_implicit_pair_only_supports_related_suggestions_while_both_sources_survive(
        self,
    ):
        hint = {"topic": "饮品", "cue": "无糖"}
        q = "出门野餐，推荐一款饮品？"
        await self.seed(
            "cafe", "我在书店点了无糖拿铁。", "我又选了无糖冷萃。", behavior=hint
        )
        self.assertNotIn("跨会话选择", await self.ask(q))
        await self.seed("station", "我在车站买了无糖绿茶。", behavior=hint)
        text = await self.ask(q)
        self.assertIn("跨会话选择", text)
        self.assertIn("无糖绿茶", text)
        self.assertIn("无糖冷萃", text)
        self.assertNotIn("无糖", await self.ask("推荐一款野餐垫？"))
        self.assertNotIn("跨会话选择", await self.ask("店里的饮品价格是多少？"))
        self.assertNotIn(
            "跨会话选择", await self.ask(q, policy=replace(self.policy, profiles=False))
        )
        view = await api.session_memory(**self.scope, policy=self.policy)
        self.assertFalse(view.profiles)
        card = next(s.cards[0] for s in view.sessions if s.session_id == "station")
        with api.open_state(self.scope["home"]) as db:
            api.AtomicStore(db, self.work, "remove").forget(
                card.memory.id, card.memory.version
            )
        self.assertNotIn("跨会话选择", await self.ask(q))

    async def test_model_behavior_hints_cannot_turn_other_people_or_exceptions_into_preferences(
        self,
    ):
        hint = {"topic": "餐点", "cue": "低盐"}
        q = "能推荐几种餐点吗？"
        await self.seed("good", "我点了低盐意面。", behavior=hint)
        for i, text in enumerate(
            (
                "我上次看他买了低盐菜。",
                "小秋点了低盐面包。",
                "我在餐馆帮朋友选了低盐套餐。",
                "我按公司要求买了低盐饭团。",
                "如果有折扣我可能会买低盐豆腐。",
                "我买了胡椒牛排。",
                "我暂时选了低盐豆浆。",
                "我在店里看到有人点了低盐薄饼。",
                "我在想明天要不要试试低盐烤鱼。",
            )
        ):
            with self.subTest(text=text):
                await self.seed(f"noise{i}", text, behavior=hint)
                self.assertNotIn("跨会话选择", await self.ask(q))

    async def test_new_denial_and_manual_preference_stop_a_suggestion(self):
        hint = {"topic": "餐点", "cue": "低盐"}
        q = "能推荐几种餐点吗？"
        await self.seed("a", "我买了低盐意面。", behavior=hint)
        await self.seed("b", "我选了低盐面包。", behavior=hint)
        self.assertIn("跨会话选择", await self.ask(q))
        folder = self.scope["home"] / "memories"
        folder.mkdir(exist_ok=True)
        (folder / "USER.md").write_text("餐点=酸辣")
        self.assertNotIn("跨会话选择", await self.ask(q))
        (folder / "USER.md").write_text("")
        await self.seed("c", "我现在不再选择低盐食品了。")
        self.assertNotIn("跨会话选择", await self.ask(q))

    async def test_direct_quote_is_not_counted_or_rendered_twice_when_a_pair_completes_it(
        self,
    ):
        hint = {"topic": "住宿", "cue": "带厨房"}
        await self.seed("a", "我在松林湖度假时自己选了带厨房的木屋。", behavior=hint)
        await self.seed(
            "b", "我去溪口出差，在几家公寓中选了带厨房的那一间。", behavior=hint
        )
        q = "周末去溪口，给我一些住宿建议？"
        text = await self.ask(q)
        self.assertIn("跨会话选择", text)
        self.assertEqual(text.count("溪口出差"), 1)
        self.assertEqual(text.count("松林湖"), 1)
        single = replace(
            self.policy, retrieval=replace(self.policy.retrieval, max_sources=1)
        )
        direct = await self.ask(q, policy=single)
        self.assertIn("溪口出差", direct)
        self.assertNotIn("松林湖", direct)
        self.assertNotIn("跨会话选择", direct)
