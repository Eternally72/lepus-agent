"""The actual model input is the boundary of L0 recall."""

import json
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

from lepus_agent import api


class RawRecallTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.work / "home"
        self.policy = api.MemoryPolicy(
            architecture="session", write="auto", graph="auto"
        )
        self.model = Mock(complete=AsyncMock())
        self.trace = []

    async def ask(
        self,
        text,
        *,
        sid="current",
        policy=None,
        work=None,
        answer="助手举例：雨花台",
        **kw,
    ):
        self.trace.clear()
        self.model.complete.return_value = api.AssistantMessage(answer)
        await api.run_agent(
            text,
            self.model,
            session_id=sid,
            home=self.home,
            workspace=work or self.work,
            memory_policy=policy or self.policy,
            on_trace=self.trace.append,
            **kw,
        )
        return self.model.complete.await_args.args[0][0].content

    async def organize(self, *episodes, policy=None, **kw):
        self.model.complete.return_value = api.AssistantMessage(
            json.dumps({"episodes": episodes}, ensure_ascii=False)
        )
        return await api.consolidate_memory(
            self.model,
            home=self.home,
            workspace=self.work,
            policy=policy or self.policy,
            **kw,
        )

    async def test_omitted_question_can_help_without_becoming_a_preference(self):
        prior = "黑白电影是怎么表现大场面的？"
        await self.ask(prior, sid="earlier")
        self.assertEqual(await self.organize(), 0)
        result = await self.ask(
            "请推荐几部黑白电影", policy=replace(self.policy, write="off")
        )
        self.assertIn(prior, result)
        self.assertIn("不代表偏好", result)
        self.assertNotIn("雨花台", result)
        self.assertEqual(self.model.complete.await_count, 3)
        [context] = [
            e.data
            for e in self.trace
            if e.kind == "context.prepare" and e.status == "ok"
        ]
        [raw] = [r for r in context["injected"] if r["key"] == "raw"]
        self.assertEqual(raw["level"], "L0")
        self.assertTrue(raw["turn_id"])
        self.assertNotIn(prior, str(context))
        state = await api.session_memory(
            home=self.home, workspace=self.work, policy=self.policy
        )
        self.assertFalse(state.sessions)
        self.assertFalse(state.profiles)

    async def test_withdrawal_removes_raw_question_including_across_sessions(self):
        prior = "Can you recommend some handmade pottery classes?"
        query = "Any handmade pottery ideas for this weekend?"
        await self.ask(prior, sid="past")
        await self.organize()
        self.assertIn(prior, await self.ask(query, sid="before"))
        await self.ask("Please forget that I enjoy handmade pottery.", sid="elsewhere")
        result = await self.ask(query, sid="after")
        self.assertNotIn(prior, result)
        self.assertNotIn("Please forget", result)

    async def test_trace_explains_raw_selection_without_copying_text(self):
        prior = "What does a porcelain workshop cost?"
        await self.ask(prior, sid="old")
        await self.organize()
        read = replace(self.policy, write="off")
        question = "Any porcelain workshop suggestions?"
        self.assertIn(prior, await self.ask(question, policy=read))
        data = {e.kind: e.data for e in self.trace}
        [item] = data["memory.references"]["raw"]["candidates"]
        self.assertEqual(data["memory.references"]["raw"]["semantic_floor"], 0.40)
        [sent] = data["context.prepare"]["injected"]
        self.assertEqual(item["turn_id"], sent["turn_id"])
        self.assertEqual(item["lexical_rank"], 1)
        self.assertIsNone(item["filtered"])
        self.assertNotIn(prior, str(data))
        self.assertNotIn(question, str(data))
        await self.ask(question, sid="old", policy=read)
        [item] = next(e.data for e in self.trace if e.kind == "memory.references")[
            "raw"
        ]["candidates"]
        self.assertEqual(item["filtered"], "recent_history")

    async def test_raw_quota_logs_unexamined_candidates_without_disclosing_text(self):
        for topic in ["porcelain bowls", "porcelain cups", "porcelain plates"]:
            await self.ask(f"Where can I buy {topic}?", sid="shop")
        await self.organize()
        policy = replace(
            self.policy,
            write="off",
            retrieval=replace(self.policy.retrieval, semantic=False),
        )
        await self.ask("Where can I buy porcelain in town?", policy=policy)
        refs = next(e.data for e in self.trace if e.kind == "memory.references")
        rows = refs["raw"]["candidates"]
        self.assertEqual([r["filtered"] for r in rows], [None, None, "raw_limit"])
        self.assertIsNone(refs["raw"]["semantic_floor"])
        self.assertNotIn("porcelain", str(refs))
        self.assertEqual(
            [r["turn_id"] for r in refs["selected"] if r["key"] == "raw"],
            [r["turn_id"] for r in rows[:2]],
        )

    async def test_joint_ranking_lets_a_third_question_win_the_only_slot(self):
        from lepus_agent.memory.rerank import REVISION

        (self.home / "models" / REVISION).mkdir(parents=True)
        prior = [
            f"Where can I buy porcelain {name}?" for name in ("bowls", "cups", "plates")
        ]
        for question in prior:
            await self.ask(question, sid="shop")
        await self.organize()
        other_workspace = self.work / "other"
        other_workspace.mkdir()
        await self.ask(
            "Where can I buy porcelain furniture?", sid="shop", work=other_workspace
        )
        self.model.complete.return_value = api.AssistantMessage('{"episodes":[]}')
        await api.consolidate_memory(
            self.model, home=self.home, workspace=other_workspace, policy=self.policy
        )
        with api.open_state(self.home) as db:
            card = api.AtomicStore(db, self.work, "seed").record(
                "I own porcelain figures."
            )
        policy = replace(
            self.policy,
            write="off",
            retrieval=api.RetrievalConfig(semantic=False, rerank=True, max_sources=1),
        )
        query = "Where can I buy porcelain in town?"
        for winner in (prior[0], card.content):

            def score(directory, prompt, texts, winner=winner):
                return [3.0 if t == winner else -2.0 for t in texts]

            with patch("lepus_agent.memory.rerank.score", side_effect=score) as model:
                result = await self.ask(query, sid=winner[:3], policy=policy)
            self.assertCountEqual(model.call_args.args[2], [*prior, card.content])
            self.assertIn(winner, result)
            for other in {*prior, card.content} - {winner}:
                self.assertNotIn(other, result)
            if winner in prior:
                self.assertIn("不代表偏好", result)
                ctx = next(e.data for e in self.trace if e.kind == "context.prepare")
                self.assertEqual([r["key"] for r in ctx["injected"]], ["raw"])
                self.assertTrue(ctx["injected"][0]["turn_id"])

        with patch("lepus_agent.memory.rerank.score") as model:
            await self.ask(query, sid="shop", policy=policy)
            model.assert_not_called()  # recent turns do not enter the scoring pool
        await self.ask("Please forget that I enjoy porcelain.", sid="elsewhere")
        with patch("lepus_agent.memory.rerank.score") as model:
            prompt = await self.ask(query, sid="after", policy=policy)
            model.assert_not_called()
        for text in prior:
            self.assertNotIn(text, prompt)

    async def test_second_question_meets_the_same_evidence_standard_as_the_first(self):
        old = ("Where can I learn pottery?", "What does a pottery wheel cost?")
        for i, question in enumerate(old):
            await self.ask(question, sid=f"past-{i}")
            await self.organize()
        with api.open_state(self.home) as db:
            scores = {k: 0.38 for (k,) in db.execute("SELECT turn_id FROM memory_raw")}
            engine = api.MemoryEngine(db, self.home, self.work, "read", self.policy)
            engine.prepare("Any pottery workshop suggestions?", dense=scores)
            text = "\n".join(engine.references())
            for question in old:
                self.assertIn(question, text)

    async def test_an_adjacent_indirect_question_is_not_a_way_around_withdrawal(self):
        prior = "What weekend activities could I try outdoors at home?"
        await self.ask(prior, sid="past")
        await self.organize()
        await self.ask("Please forget that I enjoy gardening.", sid="past")
        self.assertNotIn(
            prior, await self.ask("Any weekend activities to try outdoors?")
        )

    async def test_withdrawal_also_covers_an_auto_card_derived_from_related_questions(
        self,
    ):
        for sid, questions, withdrawal in (
            (
                "one",
                ["What garden crafts use woodwork?"],
                "Please forget that I enjoy garden woodworking.",
            ),
            (
                "two",
                [
                    "How does a pottery wheel work?",
                    "Which pottery workshops have lessons?",
                ],
                "Please forget that I enjoy pottery workshops.",
            ),
        ):
            for text in questions:
                await self.ask(text, sid=sid)
            self.assertEqual(
                await self.organize(
                    {
                        "title": "Workshop",
                        "kind": "experience",
                        "summary": "Workshop",
                        "sources": list(range(1, len(questions) + 1)),
                    }
                ),
                1,
            )
            await self.ask(withdrawal, sid=sid)
            snapshot = await api.session_memory(
                home=self.home, workspace=self.work, policy=self.policy
            )
            self.assertFalse(snapshot.sessions)

    async def test_indirect_withdrawal_needs_both_user_context_and_continuity(self):
        for sid, first, reply, active in (
            (
                "connected",
                "How do traditional alpine cottages stay warm?",
                "The alpine village has guided tours.",
                False,
            ),
            (
                "new_topic",
                "How do traditional alpine cottages stay warm?",
                "Visit the seaport museum.",
                True,
            ),
            (
                "single_word",
                "How can I make a wind chime?",
                "The alpine village has guided tours.",
                True,
            ),
        ):
            await self.ask(first, sid=sid)
            await self.organize()
            await self.ask("Which buildings should I visit?", sid=sid, answer=reply)
            await self.organize(
                {
                    "title": "Visit",
                    "kind": "experience",
                    "summary": "Visit",
                    "sources": [1],
                }
            )
            await self.ask(
                "Please forget that I enjoy traditional alpine architecture.", sid=sid
            )
            snapshot = await api.session_memory(
                home=self.home, workspace=self.work, policy=self.policy
            )
            self.assertEqual(
                any(s.session_id == sid for s in snapshot.sessions), active
            )

    async def test_not_selected_does_not_enable_arbitrary_history_search(self):
        for sid, text in (
            ("fact", "昨天看到陶艺工坊的海报。"),
            ("refusal", "不要保存这句话，陶艺工坊怎么去？"),
            ("ignored", "陶艺工坊有哪些课程？"),
            ("sensitive", "陶艺工坊的 api_key=sk-123456789012345678901234，要替换吗？"),
        ):
            await self.ask(text, sid=sid)
            episodes = (
                [{"operation": "ignore", "sources": [1]}] if sid == "ignored" else []
            )
            await self.organize(*episodes)
        with api.open_state(self.home) as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM memory_raw").fetchone()[0], 0
            )

    async def test_withdrawal_preserves_a_mixed_card_with_unrelated_evidence(self):
        await self.ask("Where is the florist?", sid="old")
        await self.ask("Which pottery workshops have lessons?", sid="old")
        await self.organize(
            {
                "title": "Day out",
                "kind": "experience",
                "summary": "Day out",
                "sources": [1, 2],
            }
        )
        await self.ask("Please forget that I enjoy pottery workshops.", sid="old")
        view = await api.session_memory(
            home=self.home, workspace=self.work, policy=self.policy
        )
        self.assertEqual(len(view.sessions[0].cards[0].evidence), 2)

    @unittest.skipUnless(Path(".lepus/models").is_dir(), "本地 MiniLM 权重未安装")
    async def test_generic_words_do_not_override_weak_semantic_evidence(self):
        import importlib.util

        if not importlib.util.find_spec("onnxruntime"):
            self.skipTest("需要 semantic 依赖")
        self.home.mkdir()
        (self.home / "models").symlink_to(Path(".lepus/models").resolve())
        prior = "How does making sourdough without a starter work?"
        await self.ask(prior, sid="old")
        await self.organize()
        result = await self.ask(
            "Any ideas for making a bedroom comfortable without new furniture?"
        )
        self.assertNotIn(prior, result)

    async def test_withdrawal_while_pending_and_collection_off_leave_no_searchable_copy(
        self,
    ):
        query = "请推荐几部黑白电影"
        old = "黑白电影的光影怎么拍？"
        await self.ask(old, sid="past")
        await self.ask("请忘记我喜欢黑白电影。", sid="elsewhere")
        await self.organize()
        self.assertNotIn(
            old,
            await self.ask(query, sid="test", policy=replace(self.policy, write="off")),
        )
        new = "黑白电影的叙事有什么特点？"
        await self.ask(new, sid="later")
        await self.organize()
        self.assertIn(
            new,
            await self.ask(
                query, sid="check", policy=replace(self.policy, write="off")
            ),
        )
        with api.open_state(self.home) as db:
            api.session_collection(db, self.work, "later", "off")
            api.session_collection(db, self.work, "later", "on")
            for table in ("memory_raw", "memory_raw_fts"):
                self.assertEqual(
                    db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0
                )
        self.assertNotIn(new, await self.ask(query, sid="again"))

    async def test_source_needs_consent_at_both_ends_and_is_scoped(self):
        no_raw = replace(
            self.policy, retrieval=replace(self.policy.retrieval, raw_recall=False)
        )
        prior = "黑白电影的摄影机有什么讲究？"
        await self.ask(prior, sid="initial")
        await self.organize()
        query = "请推荐几部黑白电影"
        self.assertNotIn(prior, await self.ask(query, sid="initial"))
        self.assertNotIn(prior, await self.ask(query, sid="another", policy=no_raw))
        other = self.work / "other"
        other.mkdir()
        self.assertNotIn(prior, await self.ask(query, work=other))
        with api.open_state(self.home) as db:
            api.session_collection(db, self.work, "skip", "skip")
        for sid, write, consolidate in (
            ("skip", self.policy, self.policy),
            ("disabled", no_raw, self.policy),
            ("disabled_later", self.policy, no_raw),
            ("review", replace(self.policy, write="review"), self.policy),
            ("explicit", replace(self.policy, write="explicit"), self.policy),
        ):
            text = f"{sid} 黑白电影的画面有什么特点？"
            await self.ask(text, sid=sid, policy=write)
            await self.organize(policy=consolidate)
            self.assertNotIn(
                text,
                await self.ask(
                    query, sid="check", policy=replace(self.policy, write="off")
                ),
            )

    async def test_search_denied_at_capture_or_consolidation_cannot_be_upgraded(self):
        prior = "How can I learn handmade pottery?"
        query = "Any handmade pottery classes?"
        grants = {"memory_search": api.Permission.DENY}
        await self.ask(prior, sid="old", tool_policy=api.ToolPolicy(grants))
        await self.organize()
        await self.ask(prior, sid="later")
        await self.organize(permissions=grants)
        self.assertNotIn(prior, await self.ask(query))

    async def test_original_turn_is_rechecked_and_future_sources_are_invisible(self):
        prior = "How can I learn handmade pottery?"
        query = "Any handmade pottery classes?"
        await self.ask(prior, sid="old", now=lambda: 500)
        await self.organize(now=lambda: 600)
        read = replace(self.policy, write="off")
        self.assertNotIn(
            prior, await self.ask(query, sid="before", policy=read, now=lambda: 400)
        )
        self.assertIn(
            prior, await self.ask(query, sid="after", policy=read, now=lambda: 700)
        )
        with api.open_state(self.home) as db, db:
            db.execute("""UPDATE turns SET messages=json_set(messages,'$[0].content','redacted')
                        WHERE session_id='old'""")
            self.assertEqual(
                db.execute("SELECT count(*) FROM memory_raw_fts").fetchone()[0], 0
            )
        self.assertNotIn(
            prior, await self.ask(query, sid="again", policy=read, now=lambda: 800)
        )

    async def test_recommendation_can_replace_a_weak_tail_but_never_the_first_card(
        self,
    ):
        for sid, fact in (
            ("a", "我昨天去了星海电影节。"),
            ("b", "我昨天看了黑白电影《雨巷》。"),
        ):
            await self.ask(fact, sid=sid)
            self.assertEqual(
                await self.organize(
                    {"title": "电影", "kind": "event", "summary": fact, "sources": [1]}
                ),
                1,
            )
        prior = "有哪些用长镜头拍的黑白电影？"
        await self.ask(prior, sid="c")
        await self.organize()
        query = "请推荐几部黑白电影"
        read = replace(
            self.policy,
            write="off",
            retrieval=replace(self.policy.retrieval, max_sources=2),
        )
        old = await self.ask(
            query,
            policy=replace(read, retrieval=replace(read.retrieval, raw_recall=False)),
        )
        self.assertIn("星海", old)
        self.assertIn("雨巷", old)
        refs = next(e.data for e in self.trace if e.kind == "memory.references")
        self.assertEqual(refs["raw"]["skipped"], "disabled")
        result = await self.ask(query, policy=read)
        self.assertIn("雨巷", result)
        self.assertIn(prior, result)
        self.assertNotIn("星海", result)
        refs = next(e.data for e in self.trace if e.kind == "memory.references")
        self.assertIn("raw_context", [r["reason"] for r in refs["dropped"]])
        one = await self.ask(
            query,
            policy=replace(read, retrieval=replace(read.retrieval, max_sources=1)),
        )
        self.assertIn("雨巷", one)
        self.assertNotIn(prior, one)
        refs = next(e.data for e in self.trace if e.kind == "memory.references")
        [blocked] = [r for r in refs["dropped"] if r.get("key") == "raw"]
        self.assertEqual(blocked["reason"], "max_sources")
        self.assertEqual(blocked["turn_id"], refs["raw"]["candidates"][0]["turn_id"])

    async def test_follow_up_needs_its_actual_adjacent_question_and_a_free_slot(self):
        prior = "How does black and white cinema portray movement?"
        follow = "You mentioned shadows. Could you elaborate?"
        await self.ask(prior, sid="old")
        await self.ask(follow, sid="old")
        await self.organize()
        query = "Can you recommend black and white cinema?"
        read = replace(self.policy, write="off")
        result = await self.ask(query, policy=read)
        self.assertIn(prior, result)
        self.assertIn(follow, result)
        refs = next(e.data for e in self.trace if e.kind == "memory.references")
        candidates = {r["turn_id"]: r for r in refs["raw"]["candidates"]}
        anchor, extra = [
            r["turn_id"] for r in refs["selected"] if r.get("key") == "raw"
        ]
        self.assertEqual(candidates[extra]["requires_turn"], anchor)
        self.assertIsNone(candidates[extra]["filtered"])
        one = await self.ask(
            query,
            policy=replace(read, retrieval=replace(read.retrieval, max_sources=1)),
        )
        self.assertIn(prior, one)
        self.assertNotIn(follow, one)
        unrelated = await self.ask("Which light creates shadows?", policy=read)
        self.assertNotIn(follow, unrelated)
        await self.ask("Where can I see handmade puppetry?", sid="other")
        await self.ask(
            "You mentioned string instruments. Can you expand?", sid="different"
        )
        await self.organize()
        await self.organize()
        result = await self.ask("Any handmade puppetry suggestions?", policy=read)
        self.assertNotIn("string instruments", result)

    @unittest.skipUnless(Path(".lepus/models").is_dir(), "本地 MiniLM 权重未安装")
    async def test_implicit_topic_in_long_request_returns_one_intact_source(self):
        import importlib.util

        if not importlib.util.find_spec("onnxruntime"):
            self.skipTest("需要 semantic 依赖")
        self.home.mkdir()
        (self.home / "models").symlink_to(Path(".lepus/models").resolve())
        prior = (
            "Could you help me rewrite these notes so they sound welcoming and clear? "
            "I am putting together the monthly newsletter for our small community. "
            "How can I bake sourdough bread at home? "
            "I still need to confirm the date for the school picnic and the opening hours of the library."
        )
        await self.ask(prior, sid="before")
        await self.organize()
        query = "在家怎样烤酸面包？"
        for sid in ("cold", "warm"):
            prompt = await self.ask(query, sid=sid)
            self.assertEqual(prompt.count(prior), 1)
            raw = next(
                e.data["raw"] for e in self.trace if e.kind == "memory.references"
            )
            [match] = raw["candidates"]
            self.assertEqual(match["semantic_rank"], 1)
            self.assertIsNone(match["lexical_rank"])
        self.assertNotIn(
            prior,
            await self.ask(
                query,
                sid="lexical",
                policy=replace(
                    self.policy,
                    retrieval=replace(self.policy.retrieval, semantic=False),
                ),
            ),
        )

    @unittest.skipUnless(Path(".lepus/models").is_dir(), "本地 MiniLM 权重未安装")
    async def test_paraphrase_uses_local_index_and_respects_both_switches(self):
        import importlib.util

        if not importlib.util.find_spec("onnxruntime"):
            self.skipTest("需要 semantic 依赖")
        self.home.mkdir()
        (self.home / "models").symlink_to(Path(".lepus/models").resolve())
        prior = "How can I bake sourdough bread at home?"
        await self.ask(prior, sid="past")
        await self.organize()
        read = replace(self.policy, write="off")
        query = "在家怎样烤酸面包？"
        self.assertIn(prior, await self.ask(query, policy=read))
        for switch in ("semantic", "raw_recall"):
            disabled = replace(
                read, retrieval=replace(read.retrieval, **{switch: False})
            )
            self.assertNotIn(prior, await self.ask(query, policy=disabled))
        with api.open_state(self.home) as db:
            self.assertEqual(
                db.execute("SELECT length(vectors) FROM memory_raw").fetchone()[0], 1536
            )
