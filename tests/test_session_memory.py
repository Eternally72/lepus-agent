"""Session memory through public APIs and real isolated SQLite profiles."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent import api


class SessionMemoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.work / "home"
        self.db = self.enterContext(api.open_state(self.home))
        self.policy = api.MemoryPolicy(architecture="session", write="review")
        self.model = Mock(complete=AsyncMock(return_value=api.AssistantMessage("好的")))
        self.options = {"home": self.home, "workspace": self.work}
        self.clock = 1800000000.0

    def now(self):
        return self.clock

    async def say(self, text, session="a", policy=None):
        self.model.complete.return_value = api.AssistantMessage("好的")
        await api.run_agent(
            text,
            self.model,
            session_id=session,
            memory_policy=policy or self.policy,
            now=self.now,
            **self.options,
        )

    def pending(self):
        return api.pending(self.db, self.work, self.policy, now=self.now)

    def accept(self, item):
        return api.decide(
            self.db, self.work, self.policy, item.id, approve=True, now=self.now
        )

    async def view(self):
        return await api.session_memory(
            **self.options, policy=self.policy, now=self.now
        )

    async def process(self, *episodes, **options):
        self.model.complete.return_value = api.AssistantMessage(
            json.dumps({"episodes": episodes}, ensure_ascii=False)
        )
        return await api.consolidate_memory(
            self.model, **self.options, policy=self.policy, now=self.now, **options
        )

    async def test_session_episode_binds_multiple_turns_after_review(self):
        await self.say("我家在杭州。")
        await self.say("周六打算坐飞机回去。")
        await self.say("别的会话提到成都。", "b")
        self.assertEqual(self.model.complete.await_count, 3)
        self.assertFalse(self.pending())
        self.assertEqual((await self.view()).unprocessed, 3)
        await self.process(
            {
                "title": "周末回家",
                "summary": "计划周六坐飞机回杭州。",
                "kind": "plan",
                "sources": [1, 2],
                "entities": [{"type": "place", "name": "杭州"}],
            }
        )
        messages = self.model.complete.await_args.args[0]
        self.assertIn("我家在杭州", messages[-1].content)
        self.assertNotIn("成都", messages[-1].content)
        [item] = self.pending()
        self.assertIn("我家在杭州", item.details())
        self.assertIn("周六打算", item.details())
        self.assertFalse((await self.view()).sessions)
        self.accept(item)
        state = await self.view()
        self.assertEqual(state.unprocessed, 1)
        [group] = state.sessions
        self.assertEqual(group.session_id, "a")
        [card] = group.cards
        self.assertEqual(card.title, "周末回家")
        self.assertIn("回杭州", card.memory.content)
        self.assertEqual(
            [entry.quote for entry in card.evidence],
            ["我家在杭州。", "周六打算坐飞机回去。"],
        )

    async def test_invalid_batch_retried_no_unreviewed_facts_or_forgotten_sources(self):
        await self.say("昨天在湖滨看房。")
        await self.say("我打算下周签约。")
        first = {
            "title": "看房",
            "summary": "昨天在湖滨看房。",
            "kind": "event",
            "sources": [1],
        }
        plan = {
            "title": "签约",
            "summary": "计划下周签约。",
            "kind": "plan",
            "sources": [1, 2],
        }
        with self.assertRaises(ValueError):
            await self.process(first, dict(plan, sources=[1, 3]))
        self.assertFalse(self.pending())
        self.assertEqual((await self.view()).unprocessed, 2)
        calls = self.model.complete.await_count
        await self.process()
        self.assertEqual(calls, self.model.complete.await_count)
        self.clock += 180
        self.assertEqual(await self.process(first, plan), 2)
        approved = self.accept(next(x for x in self.pending() if x.kind == "event"))
        api.AtomicStore(self.db, self.work, "forget", now=self.now).forget(
            approved.id, 1
        )
        self.assertFalse(self.pending())
        self.assertFalse((await self.view()).sessions)

    async def test_opt_out_and_parallel_leases(self):
        await self.say(
            "这条未授权",
            policy=api.MemoryPolicy(architecture="session", write="review", read="off"),
        )
        await self.say("手动", policy=api.MemoryPolicy(architecture="session"))
        await self.say("已授权")
        self.assertEqual((await self.view()).unprocessed, 1)

        async def in_progress(*args, **kwargs):
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
            other = Mock(complete=AsyncMock())
            await api.consolidate_memory(
                other, **self.options, policy=self.policy, now=self.now
            )
            other.complete.assert_not_awaited()
            return api.AssistantMessage('```json\n{"episodes":[]}\n```')

        self.model.complete.side_effect = in_progress
        await self.process()
        self.assertEqual((await self.view()).unprocessed, 0)

    async def test_commit_is_durable_before_answer_observers(self):
        seen = []

        def check(_):
            seen.append(
                self.db.execute("SELECT COUNT(*) FROM memory_inbox").fetchone()[0]
            )

        await api.run_agent(
            "回家",
            self.model,
            session_id="s",
            memory_policy=self.policy,
            now=self.now,
            on_answer=check,
            **self.options,
        )
        self.assertEqual(seen, [1])

    async def save_card(
        self, session, text, summary, *, entity="Lepus", tag="project", signal=""
    ):
        count = next(
            (
                len(s.cards)
                for s in (await self.view()).sessions
                if s.session_id == session
            ),
            0,
        )
        await self.say(text, session)
        await self.process(
            {
                "title": "测试",
                "summary": summary,
                "kind": "preference" if signal else "fact",
                "sources": [min(2, count) + 1],
                "entities": [{"type": tag, "name": entity}],
                "signal": signal,
            }
        )
        [item] = self.pending()
        return self.accept(item)

    async def test_explicit_name_types_and_field_roles_share_the_source_boundary(self):
        self.policy = api.MemoryPolicy(
            architecture="session", write="auto", graph="auto"
        )
        text = "我在杭州给青禾项目办了《望海》读书会，使用 AtlasTools。"
        await self.say(text)
        await self.process(
            {
                "title": "读书会",
                "kind": "event",
                "sources": [1],
                "summary": text,
                "entities": [
                    {"type": "person", "name": "望海"},
                    {"type": "place", "name": "青禾"},
                    {"type": "place", "name": "杭州"},
                    {"type": "work", "name": "Atlas"},
                    {"type": "organization", "name": "凭空捏造"},
                ],
                "actor": "杭州",
                "location": "杭州",
            }
        )
        [card] = (await self.view()).sessions[0].cards
        self.assertEqual(
            set(card.entities),
            {("project", "青禾"), ("work", "望海"), ("place", "杭州")},
        )
        self.assertEqual(card.details, {"location": "杭州"})
        self.assertEqual(card.evidence[0].quote, text)

    async def test_explicit_type_scopes_both_individual_sources_and_cross_session_routes(
        self,
    ):
        for sid, text, kind in (
            ("start", "青禾项目启动了内测。", "project"),
            ("ship", "青禾项目上周发布。", "project"),
            ("book", "我读了《青禾》的序言。", "work"),
        ):
            await self.save_card(sid, text, text, entity="青禾", tag=kind)
        graph = api.MemoryPolicy(architecture="session", graph="auto")
        narrow = api.MemoryPolicy(
            architecture="session",
            graph="auto",
            retrieval=api.RetrievalConfig(recall_limit=1),
        )
        await self.say("概括青禾项目的进展", "project-query", narrow)
        sent = self.model.complete.await_args.args[0][0].content
        self.assertIn("跨会话同名线索", sent)
        self.assertIn("内测", sent)
        self.assertIn("上周发布", sent)
        self.assertNotIn("序言", sent)
        await self.say("我读了《青禾》的哪些内容？", "book-query", graph)
        sent = self.model.complete.await_args.args[0][0].content
        self.assertIn("序言", sent)
        self.assertNotIn("内测", sent)
        await self.say("介绍青禾", "ambiguous", graph)
        self.assertNotIn(
            "跨会话同名线索", self.model.complete.await_args.args[0][0].content
        )

    async def test_typed_routes_revalidate_scope_and_current_versions(self):
        a = await self.save_card("a", "Lepus 开始灰度发布。", "开始灰度发布。")
        await self.save_card("a", "Lepus 本周冻结。", "本周冻结。")
        state = await self.view()
        self.assertFalse(state.connections)
        self.assertEqual(len(state.sessions[0].links), 1)
        await self.save_card("b", "我在开发 Lepus，刚完成回归。", "已完成回归。")
        [route] = (await self.view()).connections
        self.assertEqual((route.kind, route.name), ("project", "lepus"))
        self.assertEqual(set(route.sessions), {"a", "b"})
        isolated = await api.session_memory(
            home=self.home, workspace=self.work / "other", now=self.now
        )
        self.assertFalse(isolated.connections)
        graph = api.MemoryPolicy(architecture="session", graph="auto")
        await self.say("总结 Lepus 进度", "review", graph)
        context = str(self.model.complete.await_args.args[0])
        self.assertIn("已完成回归", context)
        self.assertIn("本周冻结", context)
        self.assertIn("跨会话", context)
        await self.say("总结 LepusTools 进度", "other", graph)
        self.assertNotIn("已完成回归", str(self.model.complete.await_args.args[0]))
        store = api.AtomicStore(self.db, self.work, "manual", now=self.now)
        store.revise(a.id, a.version, "已更正", correction=True)
        state = await self.view()
        self.assertFalse(state.sessions[0].links)
        self.assertNotIn("灰度", str(state.connections))
        self.assertFalse(state.sessions[0].cards[-1].evidence)
        await self.save_card("c", "Lepus 是我笔名。", "我在写小说。", tag="person")
        await self.say("总结 Lepus 进度", "ambiguous", graph)
        self.assertNotIn("已完成回归", str(self.model.complete.await_args.args[0]))

    async def test_same_session_repeats_do_not_imply_durable_profile(self):
        text = "我喜欢深色主题"
        signal = "界面=深色主题"
        await self.save_card("a", text, text, signal=signal)
        await self.save_card("a", "我偏好深色主题", "我偏好深色主题", signal=signal)
        self.assertFalse((await self.view()).profiles)
        third = await self.save_card(
            "b", "我一直喜欢深色主题", "我一直喜欢深色主题", signal=signal
        )
        [p] = (await self.view()).profiles
        self.assertFalse(p.active)
        store = api.AtomicStore(self.db, self.work, "manual", now=self.now)
        api.review_profile(store, self.policy, p.id, approve=True)
        self.assertTrue((await self.view()).profiles[0].active)
        await self.say("我的界面偏好是什么", "query")
        self.assertIn("L2 ·", str(self.model.complete.await_args.args[0]))
        store.forget(third.id, 1)
        self.assertFalse((await self.view()).profiles)

    async def test_recent_matches_only_own_unreplayed_turns(self):
        await self.say("你好")
        await self.say("开源周的活动暗号是海星。")
        for _ in range(23):
            await self.say("不相关", policy=api.MemoryPolicy(write="off"))
        await self.say("开源周的预算", session="another")
        self.assertNotIn("暗号是海星", str(self.model.complete.await_args.args[0]))
        await self.say("开源周的活动暗号呢")
        content = self.model.complete.await_args.args[0][0].content
        self.assertIn("近期", content)
        self.assertIn("暗号是海星", content)
        self.assertNotIn("开源周的预算", content)
        self.clock += 7201
        await self.say("开源周的活动暗号呢")
        self.assertNotIn(
            "暗号是海星", self.model.complete.await_args.args[0][0].content
        )

    async def test_approved_antecedent_can_be_cited_in_next_batch_only_in_same_session(
        self,
    ):
        await self.save_card(
            "a", "我家在杭州。", "我家在杭州。", entity="杭州", tag="place"
        )
        await self.say("周六打算回去。")
        await self.process(
            {
                "title": "回家",
                "summary": "计划周六回杭州",
                "kind": "plan",
                "sources": [1, 2],
            }
        )
        self.assertIn("我家在杭州", self.model.complete.await_args.args[0][-1].content)
        [p] = self.pending()
        self.assertIn("回去", p.details())
        self.accept(p)
        self.assertEqual((await self.view()).unprocessed, 0)
        await self.say("周末去那边", "b")
        await self.process()
        self.assertNotIn(
            "我家在杭州", self.model.complete.await_args.args[0][-1].content
        )

    async def test_limits_and_denials_do_not_consume_work(self):
        await self.say("开源周")
        self.model.reset_mock()
        await self.process(permissions={"memory_write": "deny"})
        with self.assertRaises(api.TokenLimitExceeded):
            await self.process(limits=api.TokenLimits(project=0))
        self.model.complete.assert_not_awaited()
        self.assertEqual((await self.view()).unprocessed, 1)

    async def test_explicit_memory_write_is_scoped_and_versioned(self):
        policy = api.MemoryPolicy(architecture="session")
        for sid in ("first", "second"):
            request = api.ToolCall(
                "remember",
                "memory_write",
                json.dumps({"action": "add", "content": "我家在湖滨"}),
            )
            self.model.complete.side_effect = [
                api.AssistantMessage(tool_calls=(request,)),
                api.AssistantMessage("完成"),
            ]
            await api.run_agent(
                "请记住我家在湖滨",
                self.model,
                session_id=sid,
                memory_policy=policy,
                policy=api.ToolPolicy({"memory_write": api.Permission.ALLOW}),
                now=self.now,
                **self.options,
            )
        view = await self.view()
        self.assertEqual([s.session_id for s in view.sessions], ["first", "second"])
        self.assertNotEqual(
            view.sessions[0].cards[0].memory.id, view.sessions[1].cards[0].memory.id
        )
        self.assertEqual(view.unprocessed, 0)

    async def test_withdraw_dependent_card_on_correction_or_forgetting(self):
        for correction in (True, False):
            sid = f"session{correction}"
            old = await self.save_card(
                sid, "我家在杭州。", "我家在杭州。", entity="杭州", tag="place"
            )
            await self.say("周六打算回去。", sid)
            await self.process(
                {
                    "title": "回家",
                    "summary": "计划周六回杭州",
                    "kind": "plan",
                    "sources": [1, 2],
                }
            )
            derived = self.accept(self.pending()[0])
            store = api.AtomicStore(self.db, self.work, "change", now=self.now)
            if correction:
                store.revise(old.id, 1, "我家在广州", correction=True)
            else:
                store.forget(old.id, 1)
            with self.assertRaises(ValueError):
                store.get(derived.id)
            self.assertNotIn("周六回杭州", (await self.view()).describe("episodes"))

    async def test_no_new_draft_from_sensitive_or_withdrawn_turn(self):
        await self.say("我的 API_KEY=testing")
        await self.say("不要记住我周末去哪儿。")
        await self.say("请忘掉我在杭州的住址。")
        self.assertEqual((await self.view()).unprocessed, 0)

    async def test_disconnect_does_not_erase_content_or_cross_ownership(self):
        first = await self.save_card("first", "Lepus 内测", "内测")
        await self.save_card("second", "Lepus 公测", "公测")
        self.assertEqual(len((await self.view()).connections), 1)
        store = api.AtomicStore(self.db, self.work, "unlink", now=self.now)
        with self.assertRaises(ValueError):
            api.disconnect(store, first.id, 2, "project", "Lepus")
        api.disconnect(store, first.id, 1, "project", "Lepus")
        self.assertFalse((await self.view()).connections)
        self.assertEqual(store.get(first.id).content, "内测")

    async def test_review_mode_supports_only_confirmed_corrections(self):
        old = await self.save_card("a", "Lepus 周六发布。", "周六发布。")
        confirm = AsyncMock(return_value=True)
        call = api.ToolCall(
            "fix",
            "memory_write",
            json.dumps(
                {
                    "action": "correct",
                    "memory_id": old.id,
                    "version": 1,
                    "content": "周日发布。",
                }
            ),
        )
        self.model.complete.side_effect = [
            api.AssistantMessage(tool_calls=(call,)),
            api.AssistantMessage("完成"),
        ]
        await api.run_agent(
            "更正，改到周日发布。",
            self.model,
            memory_policy=self.policy,
            session_id="a",
            now=self.now,
            policy=api.ToolPolicy({"memory_write": api.Permission.ALLOW}, confirm),
            **self.options,
        )
        confirm.assert_awaited_once_with(call)
        graph = (await self.view()).sessions[0]
        self.assertEqual(graph.cards[0].memory.content, "周日发布。")
        self.assertEqual((await self.view()).unprocessed, 0)

    async def test_preference_uses_user_file_and_review_does_not_elevate_other_speakers(
        self,
    ):
        await self.save_card("a", "同事喜欢蓝色", "同事偏好蓝色", signal="颜色=蓝色")
        [card] = (await self.view()).sessions[0].cards
        self.assertFalse(card.memory.signal)
        (self.home / "memories").mkdir(exist_ok=True)
        (self.home / "memories" / "USER.md").write_text("颜色=绿色", encoding="utf-8")
        api.declare(
            api.AtomicStore(self.db, self.work, "manual", now=self.now), "颜色=红色"
        )
        state = await self.view()
        self.assertIn("颜色=绿色", state.describe())
        self.assertNotIn("颜色=红色", state.describe())
        self.assertFalse(any(p.active for p in state.profiles))

    async def test_extraction_has_separate_meter_and_revalidates_limits(self):
        from dataclasses import replace

        await self.say("私人来源不要写进日志")
        self.model.complete.return_value = api.AssistantMessage(
            '{"episodes":[]}', usage=api.TokenUsage(21, 6, 3)
        )
        await api.consolidate_memory(
            self.model,
            **self.options,
            policy=self.policy,
            now=self.now,
            record_runs=True,
            limits=api.TokenLimits(project=100000, session=100000),
        )
        [usage] = api.usage_summary(**self.options)
        self.assertEqual(
            (usage.requests, usage.total_tokens, usage.cached_tokens), (1, 27, 3)
        )
        self.assertEqual(api.token_balance(**self.options, session_id="a").session, 27)
        [run] = api.list_runs(**self.options)
        self.assertTrue(run.committed)
        self.assertNotIn("私人来源", str(run))
        await self.say("我在苏州出差，周三回程。")
        self.policy = replace(
            self.policy, extraction=replace(self.policy.extraction, max_candidates=1)
        )
        draft = {"title": "返程", "summary": "周三回程", "sources": [1], "kind": "plan"}
        with self.assertRaises(ValueError):
            await self.process(draft, dict(draft, summary="周三回家"))
        self.assertEqual((await self.view()).unprocessed, 1)

    async def test_model_cannot_use_prior_statement_alone_or_in_manual_mode(self):
        await self.save_card(
            "a", "我家在杭州。", "我家在杭州。", entity="杭州", tag="place"
        )
        await self.say("周末要回去。")
        with self.assertRaises(ValueError):
            await self.process(
                {"title": "重复", "summary": "家在杭州", "kind": "fact", "sources": [1]}
            )
        self.clock += 120
        self.policy = api.MemoryPolicy(
            architecture="session", write="review", read="manual"
        )
        await self.process()
        self.assertNotIn("杭州", self.model.complete.await_args.args[0][-1].content)

    async def test_short_or_cancelled_lease_does_not_consume_the_next_batch(self):
        import asyncio

        await self.say("准备出行")
        self.model.complete.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.process()
        self.model.complete.side_effect = None
        self.clock += 61
        await self.process()
        self.assertEqual((await self.view()).unprocessed, 0)

    async def test_upgrade_keeps_old_records_but_does_not_reprocess_history(self):
        from tests.legacy import schema_at

        home = self.work / "legacy"
        with schema_at(40), api.open_state(home) as db:
            item = api.AtomicStore(db, self.work, "old").record("甲版旧记录")
        before = await api.session_memory(home=home, workspace=self.work)
        self.assertEqual(before.notes, (item,))
        with api.open_state(home):
            pass
        after = await api.session_memory(home=home, workspace=self.work)
        self.assertEqual(before.notes, after.notes)
        self.assertFalse(after.sessions)
        self.assertEqual(after.unprocessed, 0)

    async def test_refusal_never_sent_for_consolidation(self):
        await self.say("我打算买一台打印机。这只是假设，不要替我记下来。")
        await self.say("我的旧地址是月桥，别帮我存进记忆。")
        await self.say("别忘了帮我记住展览日期。")
        await self.process()
        data = json.loads(self.model.complete.await_args.args[0][-1].content)
        self.assertEqual([r["user"] for r in data], ["别忘了帮我记住展览日期。"])

    async def test_revoke_collection_while_extracting(self):
        await self.say("不再授权的旧发言")

        def revoke(*args, **kwargs):
            api.session_collection(self.db, self.work, "a", "off")
            return api.AssistantMessage(
                '{"episodes":[{"title":"旧","summary":"旧发言","kind":"fact","sources":[1]}]}'
            )

        self.model.complete.side_effect = revoke
        with self.assertRaisesRegex(ValueError, "租约|授权"):
            await self.process()
        self.model.complete.side_effect = None
        await self.say("关闭期间")
        self.assertEqual((await self.view()).unprocessed, 0)
        api.session_collection(self.db, self.work, "a", "on")
        api.session_collection(self.db, self.work, "a", "skip")
        await self.say("跳过本条")
        await self.say("可整理")
        await self.process()
        self.assertEqual(
            [
                x["user"]
                for x in json.loads(self.model.complete.await_args.args[0][-1].content)
            ],
            ["可整理"],
        )
        self.assertFalse(self.pending())

    async def test_change_review_survives_rejected_summary(self):
        before = await self.save_card(
            "a",
            "岩松的依赖管理工具我自己最喜欢 uv。",
            "岩松用户个人选择的依赖工具是 uv。",
            entity="岩松",
            signal="工具=uv",
        )
        await self.save_card(
            "b",
            "晴湾的依赖管理工具我自己最喜欢 uv。",
            "晴湾用户个人选择 uv。",
            entity="晴湾",
            signal="工具=uv",
        )
        await self.say("岩松这边我常用 Helix 编辑器。", "c")
        correction = (
            "我得改口，岩松当时是大家统一定了要用 uv，个人喜欢不喜欢跟这事儿没关系。"
        )
        await self.say(correction, "c")
        await self.process(
            {
                "kind": "constraint",
                "title": "岩松编辑器统一为 uv",
                "summary": "岩松团队选择 uv 编辑器",
                "sources": [1, 2],
            }
        )
        combined = next(c for c in self.pending() if "编辑器" in c.content)
        api.decide(
            self.db, self.work, self.policy, combined.id, approve=False, now=self.now
        )
        [change] = self.pending()
        self.assertEqual(
            (change.action, change.content, change.target_memory_id),
            ("correct", correction, before.id),
        )
        with self.assertRaises(ValueError):
            self.accept(change)
        self.assertNotIn(before.id, self.recalled("岩松的依赖管理工具 uv"))

    def recalled(self, query):
        engine = api.MemoryEngine(
            self.db, self.home, self.work, "probe", self.policy, now=self.now
        )
        engine.prepare(query)
        return {
            key: r.content for r in engine.context_references() for key, v in r.sources
        }

    async def test_approve_card_change_keeps_new_evidence_and_scope(self):
        original = await self.save_card(
            "a",
            "岩松是我自己选的 uv。",
            "岩松选用 uv 是用户个人的偏好。",
            entity="岩松",
            signal="工具=uv",
        )
        self.clock += 100
        correction = (
            "我得改口，岩松当时是大家统一定了要用 uv，个人喜欢不喜欢跟这事儿没关系。"
        )
        await self.say(correction, "b")
        await self.process()
        [item] = self.pending()
        with self.assertRaises(ValueError):
            api.decide(
                self.db,
                self.work,
                self.policy,
                item.id,
                approve=True,
                action="correct",
                target_memory_id=original.id,
                target_version=2,
                now=self.now,
            )
        saved = api.decide(
            self.db,
            self.work,
            self.policy,
            item.id,
            approve=True,
            action="correct",
            target_memory_id=original.id,
            target_version=1,
            now=self.now,
        )
        [session] = (await self.view()).sessions
        self.assertEqual(session.session_id, "b")
        [card] = session.cards
        self.assertEqual(card.memory.id, saved.id)
        self.assertEqual(
            (saved.kind, saved.valid_from), ("constraint", original.valid_from)
        )
        self.assertEqual([q.quote for q in card.evidence], [correction])
        self.assertEqual(card.entities, (("project", "岩松"),))
        self.assertNotIn(original.id, self.recalled("岩松 uv"))
        self.assertEqual(
            api.AtomicStore(self.db, self.work, "review", now=self.now)
            .get(original.id, history=True)
            .status(),
            "corrected",
        )

    async def test_cancel_plan_closes_only_matching_event(self):
        await self.say("东屿项目周日有一次线上演示。")
        project = {"type": "project", "name": "东屿项目"}
        await self.process(
            {
                "kind": "plan",
                "title": "线上演示",
                "summary": "周日要给东屿项目做演示。",
                "sources": [1],
                "entities": [project],
            }
        )
        old = self.accept(self.pending()[0])
        self.clock += 20
        await self.say("东屿项目的演示本来约在周日。", "b")
        self.clock += 10
        when = self.clock
        await self.say(
            "我没同意改到周一。刚收到的通知是本次演示取消了，还没定新日期。", "b"
        )
        self.clock += 120
        await self.process(
            {
                "kind": "event",
                "title": "演示取消",
                "summary": "东屿项目的演示取消，未定新日期。",
                "sources": [1, 2],
                "entities": [project],
            }
        )
        [change] = self.pending()
        self.assertEqual((change.action, change.target_memory_id), ("update", old.id))
        new = api.decide(
            self.db,
            self.work,
            self.policy,
            change.id,
            approve=True,
            action="update",
            target_memory_id=old.id,
            target_version=1,
            now=self.now,
        )
        self.assertEqual(new.valid_from, when)
        store = api.AtomicStore(self.db, self.work, "review", now=self.now)
        self.assertEqual(store.get(old.id, at=when - 1).kind, "plan")
        with self.assertRaises(ValueError):
            store.get(old.id)
        self.assertFalse((await self.view()).connections)
        refs = self.recalled("东屿项目的演示现在还要进行吗？")
        self.assertNotIn(old.id, refs)
        self.assertIn("取消", refs[new.id])

    async def test_month_and_day_event_queries_exclude_later_residence(self):
        from datetime import datetime

        self.clock = datetime(2025, 10, 3, 12).timestamp()
        await self.say("昨天我坐飞机回了家，姐姐来接的。")
        await self.process(
            {
                "kind": "experience",
                "title": "回家",
                "summary": "用户昨天坐飞机回家，姐姐接机。",
                "sources": [1],
            }
        )
        trip = self.accept(self.pending()[0])
        self.clock = datetime(2026, 2, 18, 12).timestamp()
        await self.save_card(
            "new", "我家在厦门。", "我家在厦门。", tag="place", entity="厦门"
        )
        for date in ("2025 年十月", "2025年10月2日", "2025年10月", "2025-10"):
            with self.subTest(date=date):
                self.assertEqual(
                    set(self.recalled(date + "那次坐飞机回家，家在哪里？")), {trip.id}
                )

    async def test_event_dates_bound_to_complete_quoted_sentences(self):
        raw = "我在2026年11月3日递交了布展申请。11月5日去河边拍过照。我在2026年11月9日领到了布展许可，领证必须先提交申请。"
        await self.say(raw)
        photo = {
            "kind": "experience",
            "title": "拍照",
            "summary": "我去河边拍照。",
            "sources": [1],
            "quotes": ["11月5日去河边拍过照。"],
        }
        with self.assertRaises(ValueError):
            await self.process(dict(photo, quotes=["11月4日去河边拍过照。"]))
        self.clock += 61
        await self.process(
            photo,
            {
                "kind": "event",
                "title": "布展",
                "summary": "递交布展申请后领到许可。",
                "sources": [1],
            },
        )
        for item in self.pending():
            self.accept(item)
        cards = {c.title: c for c in (await self.view()).sessions[0].cards}
        self.assertEqual(cards["拍照"].evidence[0].quote, "11月5日去河边拍过照。")
        self.assertIsNone(cards["布展"].memory.occurred_at)
        self.assertEqual(
            set(self.recalled("2026年11月5日我做了什么？")), {cards["拍照"].memory.id}
        )

    async def test_review_corrects_one_conflicting_entity_without_rewriting_evidence(
        self,
    ):
        await self.save_card(
            "a", "晴湾项目采用 pytest。", "晴湾采用 pytest。", entity="晴湾"
        )
        await self.say("晴湾这边用 Helix。", "b")
        await self.process(
            {
                "title": "编辑器",
                "summary": "晴湾这边用 Helix。",
                "kind": "fact",
                "sources": [1],
                "entities": [{"type": "place", "name": "晴湾"}],
            }
        )
        [candidate] = self.pending()
        self.assertIn("place → project", candidate.details())
        api.decide(
            self.db,
            self.work,
            self.policy,
            candidate.id,
            approve=True,
            action="align",
            now=self.now,
        )
        state = await self.view()
        [link] = state.connections
        self.assertEqual((link.kind, link.name), ("project", "晴湾"))
        self.assertEqual(
            state.sessions[-1].cards[0].evidence[0].quote, "晴湾这边用 Helix。"
        )

    async def test_scope_limits_preference_normalization(self):
        await self.save_card(
            "ui",
            "我平时偏好深色主题，给我配置开发环境时请记住这个界面偏好。",
            "开发环境通常选择深色。",
            signal="界面主题=深色",
        )
        await self.save_card(
            "system",
            "我平时喜欢深色主题，给操作系统用。",
            "操作系统喜欢深色。",
            signal="主题=深色",
        )
        self.assertFalse((await self.view()).profiles)
        await self.save_card(
            "code",
            "我一直喜欢深色主题，日常写代码看着更舒服。",
            "用户写代码喜欢深色主题。",
            signal="代码主题=深色",
        )
        [profile] = (await self.view()).profiles
        self.assertEqual(profile.signal, "开发主题=深色")
        self.assertFalse(profile.active)
        self.assertNotIn("操作系统", "".join(m.content for m in profile.sources))

    async def test_structured_format_only_for_extraction(self):
        from dataclasses import replace

        from lepus_agent.provider.openai import OpenAIProvider
        from tests.test_provider import completion

        client = Mock()
        call = client.chat.completions.create = AsyncMock(
            return_value=completion({"content": '{"episodes":[]}'})
        )
        provider = OpenAIProvider(client, "fixture")
        for fmt in ["json_schema", "json_object", "text"]:
            await self.say("公开样本" + fmt)
            policy = replace(
                self.policy,
                extraction=api.ExtractionConfig.from_values(
                    {"LEPUS_MEMORY_EXTRACTION_FORMAT": fmt}
                ),
            )
            await api.consolidate_memory(
                provider, **self.options, policy=policy, now=self.now
            )
            request = call.await_args.kwargs
            self.assertEqual(
                request.get("response_format", {"type": "text"})["type"], fmt
            )
            if fmt == "json_schema":
                schema = request["response_format"]["json_schema"]
                self.assertTrue(schema["strict"])
                self.assertFalse(
                    schema["schema"]["properties"]["episodes"]["items"][
                        "additionalProperties"
                    ]
                )
            await provider.complete([api.TextMessage("user", "对话")])
            self.assertNotIn("response_format", call.await_args.kwargs)

    async def test_timeout_retries_smaller_ordered_batches(self):
        for i in range(4):
            await self.say(f"第{i}个任务")
        self.model.complete.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            await self.process()
        self.model.complete.side_effect = None
        self.clock += 61
        for i in (0, 2):
            await self.process()
            data = json.loads(self.model.complete.await_args.args[0][-1].content)
            self.assertEqual(
                [t["user"] for t in data], [f"第{i}个任务", f"第{i + 1}个任务"]
            )
        self.assertEqual((await self.view()).unprocessed, 0)

    async def test_consolidation_prioritizes_complete_user_turns(self):
        self.model.complete.return_value = api.AssistantMessage("长" * 480)
        for i in range(18):
            await api.run_agent(
                f"第{i}处有变动",
                self.model,
                session_id="a",
                memory_policy=self.policy,
                now=self.now,
                **self.options,
            )
        await self.process()
        body = self.model.complete.await_args.args[0][-1].content
        self.assertLessEqual(len(body.encode()), 24000)
        self.assertEqual(
            [r["user"] for r in json.loads(body)], [f"第{i}处有变动" for i in range(18)]
        )

    async def test_only_changed_plan_has_a_predecessor(self):
        project = {"type": "project", "name": "东屿项目"}
        plan = {
            "title": "原计划",
            "kind": "plan",
            "summary": "东屿项目演示原计划周日举行。",
            "sources": [1],
            "entities": [project],
        }
        await self.say(plan["summary"])
        await self.process(plan)
        old = self.accept(self.pending()[0])
        self.clock += 10
        await self.say("东屿项目演示取消了。", "b")
        await self.process(
            dict(plan, kind="event", summary="东屿项目演示已取消。", title="取消")
        )
        [change] = self.pending()
        new = api.decide(
            self.db,
            self.work,
            self.policy,
            change.id,
            approve=True,
            action="update",
            target_memory_id=old.id,
            target_version=1,
            now=self.now,
        )
        self.assertIn(old.id, self.recalled("东屿项目演示取消前的计划"))
        self.assertNotIn(old.id, self.recalled("东屿项目演示的计划"))
        store = api.AtomicStore(self.db, self.work, "next", now=self.now)
        store.forget(old.id, old.version)
        self.assertNotIn(old.id, self.recalled("东屿项目演示取消前的计划"))
        self.assertIn(new.id, self.recalled("东屿项目演示的现状"))

    async def test_late_approval_reconciles_only_related_correction_without_new_call(
        self,
    ):
        await self.say("岩松的依赖工具是我自己选的 uv。", "first")
        await self.process(
            {
                "title": "工具",
                "kind": "decision",
                "summary": "岩松选择 uv 是用户自己的决定。",
                "sources": [1],
                "entities": [{"type": "project", "name": "岩松"}],
            }
        )
        [prior] = self.pending()
        self.clock += 50
        await self.say(
            "我得改口，岩松当时是大家统一定了要用 uv，个人喜欢不喜欢跟这事儿没关系。",
            "later",
        )
        await self.process()
        [waiting] = [c for c in self.pending() if c.id != prior.id]
        self.assertFalse(waiting.targets)
        with self.assertRaises(ValueError):
            self.accept(waiting)
        self.assertEqual(await self.process(), 0)
        calls = self.model.complete.await_count
        old = self.accept(prior)
        [ready] = self.pending()
        self.assertEqual((ready.id, ready.target_memory_id), (waiting.id, old.id))
        self.assertEqual(self.model.complete.await_count, calls)

    async def test_correction_cannot_retain_the_withdrawn_basis(self):
        old = await self.save_card(
            "a", "东屿演示在南楼。", "东屿演示在南楼。", entity="东屿"
        )
        self.clock += 5
        await self.say("我会带投影仪过去。")
        await self.process(
            {
                "kind": "plan",
                "title": "设备",
                "summary": "带投影仪到南楼。",
                "sources": [1, 2],
            }
        )
        self.accept(self.pending()[0])
        self.clock += 5
        await self.say("更正，东屿演示在北楼。")
        await self.process(
            {
                "kind": "fact",
                "title": "场地",
                "summary": "东屿演示在北楼。",
                "sources": [2, 3],
                "entities": [{"type": "project", "name": "东屿"}],
            }
        )
        [change] = self.pending()
        with self.assertRaises(ValueError):
            api.decide(
                self.db,
                self.work,
                self.policy,
                change.id,
                approve=True,
                action="correct",
                target_memory_id=old.id,
                target_version=1,
                now=self.now,
            )
        self.assertEqual(len((await self.view()).sessions[0].cards), 2)
        self.assertTrue(change.stale)

    async def test_negated_cancellation_has_no_update_target(self):
        await self.say("东屿演示安排在周日。")
        project = {"type": "project", "name": "东屿"}
        await self.process(
            {
                "kind": "plan",
                "title": "演示",
                "summary": "东屿周日演示。",
                "sources": [1],
                "entities": [project],
            }
        )
        self.accept(self.pending()[0])
        self.clock += 5
        await self.say("东屿演示尚未取消。", "later")
        await self.process(
            {
                "kind": "fact",
                "title": "演示",
                "summary": "东屿演示尚未取消。",
                "sources": [1],
                "entities": [project],
            }
        )
        [draft] = self.pending()
        self.assertFalse(draft.targets)

    async def test_incomplete_optional_quotes_keep_full_evidence(self):
        home = "我家在厦门。"
        trip = "我周六打算坐飞机回去，票还没买。"
        demo = "另外，周日要做一次线上演示，和回家的事没关系。"
        for text in (home, trip, demo):
            await self.say(text)
        plan = {
            "kind": "plan",
            "title": "回家",
            "summary": "周六计划回厦门，未买票。",
            "sources": [1, 2],
        }
        other = {
            "kind": "plan",
            "title": "演示",
            "summary": "周日线上演示。",
            "sources": [3],
        }
        for bad in ([demo], [trip, home], ["我家在杭州。"], [trip, trip]):
            with self.assertRaises(ValueError):
                await self.process(dict(plan, quotes=bad))
            self.clock += 7201
        await self.process(dict(plan, quotes=[trip]), dict(other, quotes=[demo[3:]]))
        for item in self.pending():
            self.assertIn("已补回", item.details())
            self.accept(item)
        saved = {
            c.title: [q.quote for q in c.evidence]
            for c in (await self.view()).sessions[0].cards
        }
        self.assertEqual(saved, {"回家": [home, trip], "演示": [demo]})

    async def test_mixed_correction_preserves_an_independent_choice(self):
        await self.save_card(
            "a", "岩松用 uv 是我自己的决定。", "岩松使用 uv。", entity="岩松"
        )
        choice = "做岩松时没人限制我用哪款编辑器，我自己最中意的还是 Helix。"
        correction = (
            "我得改口，岩松当时是大家统一定了要用 uv，个人喜欢不喜欢跟这事儿没关系。"
        )
        await self.say(choice, "b")
        await self.say(correction, "b")
        await self.process(
            {
                "kind": "decision",
                "title": "工具",
                "summary": "岩松编辑器统一为 uv。",
                "sources": [1, 2],
            }
        )
        [single] = [c for c in self.pending() if c.action == "add"]
        self.assertEqual(
            (single.evidence, single.content, single.kind, single.signal),
            (choice, choice, "preference", ""),
        )
        self.assertFalse(single.stale)
        self.assertIn("拆出", single.details())
        self.accept(single)
        [change] = self.pending()
        self.assertEqual((change.action, change.content), ("correct", correction))
        self.assertFalse((await self.view()).profiles)

    async def test_noncontiguous_sentences_restore_the_gap_without_inventing_a_quote(
        self,
    ):
        first = "我在2026年11月3日递交了布展申请。"
        photo = "11月5日去河边拍过照。"
        last = "我在2026年11月9日领到了布展许可。"
        original = first + photo + last
        await self.say(original)
        event = {
            "kind": "event",
            "title": "布展",
            "summary": "提交申请并领到许可。",
            "sources": [1],
        }
        for bad in (last + first, first + last[2:], first + last.replace("9日", "8日")):
            with self.assertRaises(ValueError):
                await self.process(dict(event, quotes=[bad]))
            self.clock += 7201
        await self.process(
            dict(event, quotes=[first + last]),
            dict(event, title="拍照", summary="河边拍照。", quotes=[photo]),
        )
        for item in self.pending():
            self.accept(item)
        saved = {c.title: c for c in (await self.view()).sessions[0].cards}
        self.assertEqual(saved["布展"].evidence[0].quote, original)
        self.assertIsNone(saved["布展"].memory.occurred_at)
        self.assertEqual(saved["拍照"].evidence[0].quote, photo)
        self.assertIsNotNone(saved["拍照"].memory.occurred_at)

    async def test_restore_full_sentence_before_deciding_what_the_quote_means(self):
        text = "For this demo only, I like a white background. It is not my regular preference."
        await self.say(text)
        await self.process(
            {
                "kind": "preference",
                "title": "演示",
                "summary": "本次演示用白色背景。",
                "sources": [1],
                "quotes": ["I like a white background."],
                "signal": "background=white",
            }
        )
        [item] = self.pending()
        self.assertIn("已补回", item.details())
        self.assertEqual(
            item.evidence, "For this demo only, I like a white background."
        )
        self.assertFalse(item.signal)
        self.accept(item)
        [card] = (await self.view()).sessions[0].cards
        self.assertEqual(card.evidence[0].quote, item.evidence)

    async def test_automatic_save_is_immediately_retrievable_without_a_candidate(self):
        self.policy = api.MemoryPolicy(architecture="session", write="auto")
        await self.say("周末去星野书店。")
        card = {
            "kind": "plan",
            "title": "逛书店",
            "summary": "计划周末去星野书店。",
            "sources": [1],
            "entities": [{"type": "place", "name": "星野书店"}],
        }
        self.assertEqual(await self.process(card, card), 1)
        [session] = (await self.view()).sessions
        [saved] = session.cards
        self.assertEqual(saved.evidence[0].quote, "周末去星野书店。")
        self.assertEqual(saved.memory.kind, "plan")
        self.assertIn(saved.memory.id, self.recalled("星野书店"))
        self.assertFalse(self.pending())
        self.assertEqual(await self.process(card), 0)
        self.assertEqual(self.model.complete.await_count, 2)

    async def test_independent_auto_preferences_are_supported_and_retractable(self):
        self.policy = api.MemoryPolicy(architecture="session", write="auto")
        for sid, text in (
            ("a", "我偏好深色主题，写代码更舒服。"),
            ("b", "我一直喜欢深色主题，配置开发环境时用它。"),
        ):
            await self.say(text, sid)
            await self.process(
                {
                    "kind": "preference",
                    "title": "主题",
                    "summary": "喜欢深色主题。",
                    "sources": [1],
                    "signal": "主题=深色",
                }
            )
            if sid == "a":
                self.assertFalse((await self.view()).profiles)
        [p] = (await self.view()).profiles
        self.assertEqual(
            (p.status, p.signal, p.active), ("supported", "开发主题=深色", True)
        )
        store = api.AtomicStore(self.db, self.work, "deny", now=self.now)
        api.review_profile(store, self.policy, p.id, approve=False)
        self.assertFalse((await self.view()).profiles[0].active)
        await self.say("我平时喜欢深色主题，日常写代码方便。", "c")
        await self.process(
            {
                "kind": "preference",
                "title": "主题",
                "summary": "常用深色。",
                "sources": [1],
                "signal": "主题=深色",
            }
        )
        self.assertEqual((await self.view()).profiles[0].status, "rejected")

    async def test_new_conflicting_preference_pauses_auto_personalization(self):
        self.policy = api.MemoryPolicy(architecture="session", write="auto")

        async def prefer(sid, text, color):
            await self.say(text, sid)
            await self.process(
                {
                    "kind": "preference",
                    "title": "偏好",
                    "summary": text,
                    "sources": [1],
                    "signal": "主题=" + color,
                }
            )

        await prefer("a", "我偏好深色主题，写代码时用。", "深色")
        await prefer("b", "我一直喜欢深色主题，开发环境也是。", "深色")
        self.assertTrue((await self.view()).profiles[0].active)
        await prefer("c", "我更喜欢浅色主题，写代码时用。", "浅色")
        [previous] = (await self.view()).profiles
        self.assertFalse(previous.active)
        self.assertIn("冲突", previous.conflict)
        self.assertFalse(self.pending())

    async def test_automatic_plan_change_is_scoped_and_historical(self):
        self.policy = api.MemoryPolicy(architecture="session", write="auto")
        project = {"type": "project", "name": "东屿项目"}

        async def event(sid, kind, text):
            await self.say(text, sid)
            return await self.process(
                {
                    "kind": kind,
                    "title": "演示",
                    "summary": text,
                    "sources": [1],
                    "entities": [project],
                    "subject": "演示",
                }
            )

        await event("a", "plan", "我周日要给东屿项目做演示。")
        old = (await self.view()).sessions[0].cards[0].memory
        self.clock += 20
        await event("b", "event", "东屿项目的演示已取消，新日期待定。")
        self.assertFalse(self.pending())
        [group] = (await self.view()).sessions
        self.assertEqual(group.session_id, "b")
        self.assertNotIn(old.id, self.recalled("东屿项目的演示现在还要进行吗？"))
        self.assertIn(old.id, self.recalled("东屿项目演示取消前的计划"))
        store = api.AtomicStore(self.db, self.work, "undo", now=self.now)
        self.assertIn("更新", api.automatic_changes(store, self.policy))
        api.undo_automatic(store, self.policy)
        [restored] = (await self.view()).sessions
        self.assertEqual(restored.cards[0].memory.id, old.id)
        self.assertIsNone(restored.cards[0].memory.valid_until)

    async def test_cancellation_keeps_the_negated_reschedule_separate(self):
        self.policy = api.MemoryPolicy(architecture="session", write="auto")
        tag = {"type": "project", "name": "东屿项目"}
        await self.say("东屿项目周日演示。")
        await self.process(
            {
                "kind": "plan",
                "title": "演示",
                "summary": "东屿项目周日演示。",
                "sources": [1],
                "entities": [tag],
            }
        )
        self.clock += 20
        await self.say("东屿项目的演示本来约在周日。", "b")
        await self.say(
            "我没同意改到周一。刚收到的通知是本次演示取消了，还没定新日期。", "b"
        )
        await self.process(
            {
                "kind": "event",
                "title": "演示取消",
                "summary": "东屿项目演示取消了，未定新日期。",
                "sources": [1, 2],
                "entities": [tag],
            }
        )
        self.assertFalse(self.pending())
        [remaining] = (await self.view()).sessions
        self.assertEqual(remaining.session_id, "b")
        self.assertIn("没同意", remaining.cards[0].memory.content)

    async def test_automatic_correction_is_reversible_and_keeps_other_projects(self):
        self.policy = api.MemoryPolicy(architecture="session", write="auto")
        for s, project in (("a", "青禾"), ("b", "星野")):
            text = f"我在{project}选择 uv 作为依赖管理工具。"
            await self.say(text, s)
            await self.process(
                {
                    "title": "依赖",
                    "summary": text,
                    "kind": "decision",
                    "sources": [1],
                    "entities": [{"type": "project", "name": project}],
                }
            )
            self.clock += 20
        await self.say("更正，青禾使用 uv 是团队规定。", "c")
        await self.process()
        self.assertFalse(self.pending())
        state = await self.view()
        self.assertEqual({s.session_id for s in state.sessions}, {"b", "c"})
        store = api.AtomicStore(self.db, self.work, "local", now=self.now)
        self.assertIn("更正", api.automatic_changes(store, self.policy))
        api.undo_automatic(store, self.policy)
        api.undo_automatic(store, self.policy)
        self.assertEqual(
            {s.session_id for s in (await self.view()).sessions}, {"a", "b"}
        )

    async def test_auto_policy_explains_background_work_and_honors_exclusions(self):
        self.policy = api.MemoryPolicy(architecture="session", write="auto")
        await self.say("不要记录这次出行。")
        await self.say("密码是测试占位内容。")
        api.session_collection(self.db, self.work, "a", "skip")
        await self.say("一次性讨论。")
        api.session_collection(self.db, self.work, "a", "off")
        await self.say("我在星野书店。")
        self.assertEqual((await self.view()).unprocessed, 0)
        api.session_collection(self.db, self.work, "a", "on")
        await self.say("我在云窗书店。")
        [system, *_] = self.model.complete.await_args.args[0]
        self.assertIn("后台整理", system.content)
        self.assertNotIn("仅在用户要求或批准时保存记忆", system.content)
        self.assertEqual((await self.view()).unprocessed, 1)
        await self.process()
        inputs = self.model.complete.await_args.args[0][-1].content
        self.assertIn("云窗书店", inputs)
        self.assertNotIn("星野书店", inputs)
        self.assertNotIn("一次性", inputs)
        self.assertNotIn("密码", inputs)
        self.assertNotIn("这次出行", inputs)

    async def test_auto_card_displays_original_words_only_once(self):
        self.policy = api.MemoryPolicy(architecture="session", write="auto")
        await self.say("公司团建去云窗书店。")
        await self.process(
            {
                "kind": "plan",
                "title": "参观",
                "summary": "我周日去看电影。",
                "sources": [1],
            }
        )
        detail = (await self.view()).describe("episodes")
        self.assertNotIn("看电影", detail)
        self.assertEqual(detail.count("公司团建去云窗书店。"), 1)

    async def test_auto_undo_preserves_the_entire_batch_after_human_intervention(self):
        self.policy = api.MemoryPolicy(architecture="session", write="auto")
        await self.say("上周去影院看电影。")
        await self.say("我养了一只猫。")
        await self.process(
            {"kind": "event", "title": "电影", "summary": "看电影。", "sources": [1]},
            {"kind": "fact", "title": "宠物", "summary": "有猫。", "sources": [2]},
        )
        store = api.AtomicStore(self.db, self.work, "mark", now=self.now)
        [s] = (await self.view()).sessions
        old = min((c.memory for c in s.cards), key=lambda m: m.rowid)
        store.rate(old.id, old.version, confirm=True)
        with self.assertRaisesRegex(ValueError, "修改或引用"):
            api.undo_automatic(store, self.policy)
        self.assertEqual(len((await self.view()).sessions[0].cards), 2)
        with self.assertRaisesRegex(ValueError, "关闭"):
            api.undo_automatic(
                store, api.MemoryPolicy(architecture="session", write="off")
            )

    async def test_automatic_does_not_overwrite_reviewed_or_ambiguous_choices(self):
        text = "我在青禾选择 uv 作为依赖管理工具。"
        await self.say(text)
        await self.process(
            {
                "title": "依赖管理",
                "kind": "decision",
                "summary": text,
                "sources": [1],
                "entities": [{"type": "project", "name": "青禾"}],
            }
        )
        [old] = self.pending()
        self.accept(old)
        self.policy = api.MemoryPolicy(architecture="session", write="auto")
        self.clock += 10
        await self.say("更正，青禾使用 uv 是团队规定。", "b")
        await self.process()
        [change] = self.pending()
        self.assertEqual(change.action, "correct")
        [remaining] = (await self.view()).sessions
        self.assertEqual(remaining.session_id, "a")
        self.assertIn(
            "暂无",
            api.automatic_changes(
                api.AtomicStore(self.db, self.work, "log", now=self.now), self.policy
            ),
        )

    async def test_a_second_project_in_the_same_turn_does_not_cancel_the_first(self):
        self.policy = api.MemoryPolicy(architecture="session", write="auto")
        tag = {"type": "project", "name": "青禾项目"}
        for sid, kind, text in (
            ("a", "plan", "青禾项目周日有演示。"),
            ("b", "event", "青禾项目照常，星野项目的演示已取消。"),
        ):
            await self.say(text, sid)
            await self.process(
                {
                    "kind": kind,
                    "title": "项目演示",
                    "summary": text,
                    "sources": [1],
                    "entities": [tag],
                }
            )
            self.clock += 10
        self.assertIn("a", {s.session_id for s in (await self.view()).sessions})
        self.assertEqual(len(self.pending()), 1)

    async def test_selection_question_is_scoped_to_corrected_or_original_choice(self):
        self.policy = api.MemoryPolicy(
            architecture="session", write="auto", graph="auto"
        )
        for project in ("青禾", "星野", "初夏"):
            text = f"我在{project}选择 uv 作为依赖管理工具。"
            await self.say(text, project)
            await self.process(
                {
                    "kind": "decision",
                    "title": "依赖",
                    "summary": "用 uv。",
                    "sources": [1],
                    "entities": [{"type": "project", "name": project}],
                }
            )
            self.clock += 10
        await self.say("更正，青禾使用 uv 是团队规定。", "后来")
        await self.process()
        for project, phrase in (("青禾", "团队规定"), ("星野", "我在星野选择")):
            results = self.recalled(f"{project}使用 uv 是团队规定还是我自己选的？")
            self.assertEqual(len(results), 1)
            self.assertIn(phrase, next(iter(results.values())))

    async def test_migration_preserves_review_only_inbox_entries(self):
        from tests.legacy import schema_at

        scope = {**self.options, "home": self.work / "older"}
        with schema_at(47):
            await api.run_agent(
                "周末去机场。", self.model, session_id="before", now=self.now, **scope
            )
            with api.open_state(scope["home"]) as db:
                db.execute(
                    "INSERT INTO memory_inbox(turn_id,stated_at) SELECT turn_id,? FROM turns",
                    (self.clock,),
                )
                db.commit()
        automatic = api.MemoryPolicy(architecture="session", write="auto")
        self.model.complete.return_value = api.AssistantMessage(
            json.dumps(
                {
                    "episodes": [
                        {
                            "title": "出行",
                            "kind": "plan",
                            "sources": [1],
                            "summary": "周末去机场。",
                        }
                    ]
                }
            )
        )
        stats = {}
        await api.consolidate_memory(
            self.model, **scope, policy=automatic, now=self.now, stats=stats
        )
        self.assertEqual(stats, {"saved": 0, "pending": 1})
        self.assertFalse(
            (await api.session_memory(**scope, policy=automatic, now=self.now)).sessions
        )
        with api.open_state(scope["home"]) as db:
            self.assertEqual(
                len(api.pending(db, self.work, automatic, now=self.now)), 1
            )
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    async def test_automatic_verbatim_details_keep_explicitly_named_subjects(self):
        self.policy = api.MemoryPolicy(architecture="session", write="auto")
        await self.say("我开了一间叫湖畔的咖啡店。")
        await self.say("昨晚店里的冰箱坏了。")
        await self.process(
            {
                "kind": "event",
                "title": "冰箱",
                "summary": "湖畔咖啡店冰箱坏了。",
                "sources": [1, 2],
                "entities": [{"type": "organization", "name": "湖畔"}],
            }
        )
        self.assertEqual(len(self.recalled("湖畔咖啡店的冰箱是什么情况？")), 1)
        self.assertFalse(self.recalled("湖畔服装店的冰箱是什么情况？"))

    async def test_automatic_verbatim_english_does_not_match_only_auxiliary_or_generic_verbs(
        self,
    ):
        self.policy = api.MemoryPolicy(architecture="session", write="auto")
        await self.say("I've been going hiking. I want to try pottery.")
        await self.process(
            {
                "kind": "experience",
                "title": "Hiking",
                "summary": "Hiking and pottery.",
                "sources": [1],
            }
        )
        for prompt in (
            "Have I been to Edinburgh?",
            "When did I start going to the gym?",
            "What should I try instead of tea?",
        ):
            self.assertFalse(self.recalled(prompt), prompt)
        self.assertTrue(self.recalled("Have I been hiking?"))
