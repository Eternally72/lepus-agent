"""Semantic L0 extraction and separately reviewed links through public interfaces."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent import api


class SemanticTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.work / "state"
        self.db = self.enterContext(api.open_state(self.home))
        self.store = api.AtomicStore(self.db, self.work, "inspect")
        self.policy = api.MemoryPolicy(write="review", graph="auto")
        self.events = []

    async def extract(self, text, response, *, economy=False, limit=3):
        self.policy = api.MemoryPolicy(
            write="review",
            graph="auto",
            extraction=api.ExtractionConfig(economy=economy, max_candidates=limit),
        )
        provider = Mock(
            complete=AsyncMock(
                side_effect=[
                    api.AssistantMessage("了解。"),
                    api.AssistantMessage(json.dumps(response, ensure_ascii=False)),
                ]
            )
        )
        await api.run_agent(
            text,
            provider,
            home=self.home,
            workspace=self.work,
            memory_policy=self.policy,
            on_trace=self.events.append,
        )
        self.request = provider.complete.await_args.args[0]
        self.assertEqual(provider.complete.await_count, 2)
        self.extraction = next(
            e.data for e in reversed(self.events) if e.kind == "memory.extraction"
        )
        return api.pending(self.db, self.work, self.policy)

    def review(self, item, *, approve=True):
        return api.decide(self.db, self.work, self.policy, item.id, approve=approve)

    async def test_speaker_defined_spans_keep_an_unfamiliar_activity_and_its_qualifier(
        self,
    ):
        first = "只有枯水期，我才在南塘给水鸟套环。"
        second = "我还负责给观察站校准时钟。"
        items = await self.extract(
            first + second,
            {
                "atoms": [
                    {
                        "evidence": first,
                        "kind": "experience",
                        "topics": ["南塘"],
                        "content": "我全年都在南塘。",
                    },
                    {"evidence": second, "kind": "fact"},
                ]
            },
        )
        self.assertCountEqual([i.content for i in items], [first, second])
        self.assertIn('"atoms"', self.request[0].content)
        self.assertFalse(self.store.recent())
        for i in items:
            self.review(i, approve=i.content == first)
        layers = await api.memory_layers(home=self.home, workspace=self.work)
        self.assertEqual([m.content for m in layers.atoms], [first])
        self.assertEqual([m.quote for m in layers.evidence], [first])
        self.assertFalse(layers.profiles)

    async def test_semantic_boundaries_and_abstentions_survive_the_old_splitter(self):
        text = "我去了银沙湾。我参加了放归仪式。"
        items = await self.extract(
            text, {"atoms": [{"evidence": text, "kind": "event"}]}, economy=True
        )
        self.assertEqual([x.evidence for x in items], [text])
        self.review(items[0], approve=False)
        self.assertFalse(await self.extract("我正在读《边城》。", {"atoms": []}))
        self.assertEqual(self.extraction["supplemented"], 0)

    async def test_ambiguous_overlapping_or_truncated_quotes_never_reach_review(self):
        def atom(s):
            return {"evidence": s, "kind": "fact"}

        a, b = "我标记了白鸥。", "我负责记录潮位。"
        for prompt, reply in (
            (a + a, {"atoms": [atom(a)]}),
            (a + b, {"atoms": [atom(a + b), atom(b)]}),
            (a + b, {"atoms": [atom(b), atom(a)]}),
            ("我从没说过" + a, {"atoms": [atom(a)]}),
            ("我标记了白鸥吗？", {"atoms": [atom(a[:-1])]}),
            (a, {"atoms": [atom(a)], "candidates": []}),
        ):
            with (
                self.subTest(reply=reply),
                self.assertLogs("lepus_agent.memory.candidates", level="WARNING"),
            ):
                items = await self.extract(prompt, reply)
                for item in items:
                    self.review(item, approve=False)
                self.assertFalse(items)

    async def linked(self, *, reverse=False):
        cause = "通往站点的渡船停航了。"
        effect = "我因此把观测点迁到了西岸。"
        items = await self.extract(
            cause + effect,
            {
                "atoms": [
                    {"evidence": cause, "kind": "event"},
                    {"evidence": effect, "kind": "decision"},
                ],
                "links": [{"from": 2, "type": "caused_by", "to": 1}],
            },
            economy=True,
        )
        pair = sorted(items, key=lambda c: c.content == effect, reverse=reverse)
        return pair

    def links(self, **kwargs):
        return api.pending_links(self.db, self.work, self.policy, **kwargs)

    def decide_link(self, link, approve=True):
        return api.decide_link(
            self.db, self.work, self.policy, link.id, approve=approve
        )

    async def test_relation_needs_two_approved_quotes_and_an_independent_decision(self):
        effect, cause = await self.linked(reverse=True)
        self.assertFalse(self.links())
        moved = self.review(effect)
        self.assertFalse(self.links())
        ferry = self.review(cause)
        [proposal] = self.links()
        self.assertEqual(
            (proposal.source, proposal.relation, proposal.target),
            (moved, "caused_by", ferry),
        )
        self.assertIn("渡船", proposal.details())
        self.assertEqual(self.extraction["link_suggestions"], 1)
        self.assertTrue(
            all(
                h.memory != ferry
                for h in api.recall(self.store, "观测点", graph=True).hits
            )
        )
        self.decide_link(proposal)
        self.assertFalse(self.links())
        hits = api.recall(self.store, "观测点迁到西岸的原因是什么？", graph="auto").hits
        self.assertIn((moved.id, "caused_by", ferry.id), [h.path for h in hits])
        with self.assertRaises(ValueError):
            self.decide_link(proposal)

    async def test_rejected_fragment_cannot_leak_as_a_sibling_alias(self):
        a, b = "潮间带观测改到西岸。", "我的营地在白鹭湾。"
        items = await self.extract(
            a + b,
            {
                "atoms": [
                    {
                        "kind": "fact",
                        "evidence": a,
                        "topics": ["潮间带", "白鹭湾", "虚构地点"],
                    },
                    {"kind": "fact", "evidence": b},
                ],
                "links": [{"from": 1, "type": "caused_by", "to": 2}],
            },
        )
        for item in items:
            self.review(item, approve=item.evidence == a)
        self.assertFalse(self.links())
        [accepted] = self.store.recent()
        self.assertEqual(accepted.aliases, ["潮间带"])
        self.assertFalse(api.recall(self.store, "白鹭湾", graph=True).hits)

    async def test_untrusted_relations_cannot_alias_positions_or_reverse_the_cause(
        self,
    ):
        a, b = (
            "Two ferries were decommissioned.",
            "That is why I relocated the tide gauge.",
        )
        good = {"from": 2, "type": "caused_by", "to": 1}
        for invalid in [
            [good, dict(good, to=2, **{"from": 1})],
            [dict(good, to=True)],
            [dict(good, to="1")],
            [dict(good, to=2)],
            [dict(good, to=19)],
            [dict(good, type="rewrite")],
            [dict(good, to=1, target_id="17")],
        ]:
            with self.subTest(links=invalid):
                items = await self.extract(
                    a + " " + b,
                    {
                        "atoms": [
                            {"kind": "event", "evidence": a},
                            {"kind": "decision", "evidence": b},
                        ],
                        "links": invalid,
                    },
                )
                self.assertEqual(len(items), 2)
                for item in items:
                    self.review(item, approve=False)
                self.assertEqual(self.extraction["link_suggestions"], 0)

    async def test_bad_boundary_does_not_drop_or_renumber_independent_evidence(self):
        a, b, c = (
            "I booked the room.",
            "The lock was broken.",
            "So I replaced the door.",
        )
        records = await self.extract(
            "She never said " + a + " " + b + " " + c,
            {
                "atoms": [{"evidence": q, "kind": "event"} for q in (a, b, c)],
                "links": [
                    {"from": 3, "type": "caused_by", "to": 2},
                    {"from": 2, "type": "caused_by", "to": 1},
                ],
            },
        )
        self.assertCountEqual([i.content for i in records], [b, c])
        self.assertEqual(self.extraction["boundary_skipped"], 1)
        for i in records:
            self.review(i)
        [proposal] = self.links()
        self.assertEqual((proposal.source_quote, proposal.target_quote), (c, b))

    async def test_layer_inspection_shows_only_current_visible_version_pairs(self):
        async def edges():
            return (
                await api.memory_layers(
                    home=self.home, workspace=self.work, include_links=True
                )
            ).links

        a, b = await self.linked()
        cause = self.review(a)
        effect = self.review(b)
        [proposal] = self.links()
        self.assertFalse(await edges())
        self.decide_link(proposal)
        foreign = api.AtomicStore(self.db, self.work / "elsewhere", "other")
        end = foreign.record("河面结冰")
        foreign.record("轮渡停航", related_id=end.id, relation="caused_by")
        [edge] = await edges()
        self.assertEqual(
            (edge.source, edge.relation, edge.target),
            (f"{effect.id}/1", "caused_by", f"{cause.id}/1"),
        )
        self.store.revise(cause.id, 1, "渡船一直正常通航。", correction=True)
        self.assertFalse(await edges())
        self.assertFalse(
            [
                h
                for h in api.recall(self.store, "观测点", graph=True).hits
                if len(h.path) > 1
            ]
        )

    async def test_link_review_is_project_bound_and_cannot_follow_a_replacement(self):
        a, b = await self.linked()
        cause = self.review(a)
        self.review(b)
        [link] = self.links()
        self.assertFalse(api.pending_links(self.db, self.work / "other", self.policy))
        with self.assertRaises(ValueError):
            api.decide_link(
                self.db, self.work, api.MemoryPolicy(write="off"), link.id, approve=True
            )
        self.store.revise(cause.id, 1, "渡船早已复航。", correction=True)
        with self.assertRaises(ValueError):
            self.decide_link(link)
        self.assertFalse(self.links())

    async def test_rejection_trace_discloses_no_source_text_and_leaves_both_facts(self):
        for item in await self.linked():
            self.review(item)
        [link] = self.links()
        logs = []
        api.decide_link(
            self.db,
            self.work,
            self.policy,
            link.id,
            approve=False,
            on_trace=logs.append,
        )
        self.assertEqual(logs[-1].kind, "memory.link_review")
        self.assertEqual(logs[-1].data["outcome"], "rejected")
        self.assertNotIn("渡船", repr(logs))
        self.assertNotIn("观测点", repr(logs))
        self.assertFalse(self.links())
        self.assertEqual(len(self.store.recent()), 2)

    async def test_restore_a_missing_connective_between_neighboring_clauses(self):
        first = "We lost the lease"
        second = "we relocated our workshop"
        text = f"{first}, so {second}."
        items = await self.extract(
            text,
            {
                "atoms": [
                    {"evidence": part, "kind": "event"} for part in (first, second)
                ],
                "links": [{"from": 2, "type": "caused_by", "to": 1}],
            },
        )
        self.assertCountEqual([x.evidence for x in items], [first, "so " + second])
        self.assertEqual(self.extraction["boundary_restored"], 1)
        for item in items:
            self.review(item)
        [link] = self.links()
        self.assertEqual(link.source_quote, "so " + second)
        self.assertEqual(link.target_quote, first)

    async def test_model_names_the_evidence_role_in_the_same_direction_as_retrieval(
        self,
    ):
        claim = "古陶出自北窑。"
        basis = "检测报告确认器底的窑印属于北窑。"
        items = await self.extract(
            claim + basis,
            {
                "atoms": [{"evidence": s, "kind": "fact"} for s in (claim, basis)],
                "links": [{"from": 1, "type": "supported_by", "to": 2}],
            },
            economy=True,
        )
        for i in items:
            self.review(i)
        [p] = self.links()
        self.assertEqual(
            (p.source_quote, p.relation, p.target_quote), (claim, "supports", basis)
        )
        self.assertIn("supported_by", self.request[0].content)
        self.decide_link(p)
        paths = [
            h.path for h in api.recall(self.store, "古陶的依据？", graph="auto").hits
        ]
        self.assertIn((p.source.id, "supports", p.target.id), paths)

    async def test_model_can_split_two_grounded_clauses_without_a_comma(self):
        done = "I catalogued 47 specimens"
        plan = "I will inspect the next collection"
        items = await self.extract(
            f"{done} and {plan}.",
            {
                "atoms": [
                    {"evidence": done, "kind": "experience"},
                    {"evidence": plan, "kind": "plan"},
                ],
            },
        )
        self.assertCountEqual([i.evidence for i in items], [done, "and " + plan])
        for item in items:
            self.review(item, approve=item.kind == "experience")
        snapshot = await api.memory_layers(home=self.home, workspace=self.work)
        self.assertEqual([m.content for m in snapshot.atoms], [done])
        self.assertFalse(self.links())

    async def test_partial_reply_can_recover_an_independent_quote_but_never_link_it(
        self,
    ):
        kept = "我的画室在榆林路。"
        omitted = "我正在读《秦腔》。"
        items = await self.extract(
            kept + omitted,
            {
                "atoms": [{"kind": "fact", "evidence": kept}],
                "links": [{"from": 1, "type": "depends_on", "to": 2}],
            },
        )
        self.assertCountEqual([item.content for item in items], [kept, omitted])
        for item in items:
            self.review(item)
        self.assertEqual(self.extraction["supplemented"], 1)
        self.assertEqual(self.extraction["link_suggestions"], 0)
        self.assertFalse(self.links())

    async def test_supplement_is_labeled_for_review_without_disclosing_another_span(
        self,
    ):
        a, b = "西塘的白鹭在河心休息。", "昨天我去了南昌。"
        items = await self.extract(a + b, {"atoms": [{"kind": "fact", "evidence": a}]})
        by_quote = {i.evidence: i for i in items}
        self.assertFalse(by_quote[a].supplemented)
        extra = by_quote[b]
        self.assertTrue(extra.supplemented)
        self.assertIn("本地补提", extra.details(show_ids=False))
        self.assertNotIn(a, extra.details(show_ids=False))

    async def test_episode_follows_approved_versions_in_speaking_order(self):
        effect, cause = await self.linked(reverse=True)
        moved = self.review(effect)
        ferry = self.review(cause)
        self.assertEqual(len(api.episodes(self.store)), 2)
        [link] = self.links()
        self.decide_link(link)
        layers = await api.memory_layers(home=self.home, workspace=self.work)
        self.assertFalse(layers.links)
        [episode] = layers.episodes
        self.assertEqual(episode.members, (ferry, moved))
        self.assertEqual(
            [s.quote for s in episode.evidence], [cause.content, effect.content]
        )
        self.assertEqual(api.episodes(self.store), [episode])
        self.store.revise(ferry.id, 1, "渡船一直正常通航。", correction=True)
        self.assertEqual(
            [e.members for e in api.episodes(self.store) if moved in e.members],
            [(moved,)],
        )

    async def test_episode_preserves_a_reviewed_pair_around_an_unrelated_aside(self):
        cause = "荷塘旁的栈桥断了。"
        aside = "我上个月还在荷塘参加了写生课。"
        effect = "因此我将放流场地改到了南湖。"
        items = await self.extract(
            cause + aside + effect,
            {
                "atoms": [
                    {"kind": "event", "evidence": cause, "topics": ["荷塘"]},
                    {"kind": "event", "evidence": aside, "topics": ["荷塘"]},
                    {"kind": "decision", "evidence": effect, "topics": ["南湖"]},
                ],
                "links": [{"from": 3, "type": "caused_by", "to": 1}],
            },
        )
        for i in items:
            self.review(i)
        [proposal] = self.links()
        self.decide_link(proposal)
        self.assertCountEqual(
            [[s.quote for s in ep.evidence] for ep in api.episodes(self.store)],
            [[cause, effect], [aside]],
        )

    async def test_one_situation_does_not_assign_the_cause_date_to_an_undated_plan(
        self,
    ):
        cause = "我在2026年4月12日遗失了通行卡。"
        effect = "我因此准备补办一张新卡。"
        items = await self.extract(
            cause + effect,
            {
                "atoms": [
                    {"evidence": cause, "kind": "event"},
                    {"evidence": effect, "kind": "plan"},
                ],
                "links": [{"from": 2, "type": "caused_by", "to": 1}],
            },
        )
        for i in items:
            self.review(i)
        [link] = self.links()
        self.decide_link(link)
        [episode] = api.episodes(self.store)
        lost, replacement = episode.members
        self.assertIsNotNone(lost.occurred_at)
        self.assertIsNone(replacement.occurred_at)
        self.assertIsNone(episode.occurred_on)
        self.assertNotIn("发生于", episode.describe().splitlines()[0])

    async def test_undated_bridge_cannot_fuse_two_event_days(self):
        quotes = [
            "我在2026年3月1日申请了通行证。",
            "取得许可是进站的前提。",
            "我在2026年3月4日进入了观测站。",
        ]
        items = await self.extract(
            "".join(quotes),
            {
                "atoms": [{"evidence": t, "kind": "event"} for t in quotes],
                "links": [
                    {"from": 2, "type": "depends_on", "to": 1},
                    {"from": 3, "type": "depends_on", "to": 2},
                ],
            },
        )
        for i in items:
            self.review(i)
        self.assertEqual(len(self.links()), 2)
        for link in self.links():
            self.decide_link(link)
        self.assertCountEqual(
            [e.members[0].content for e in api.episodes(self.store)], quotes
        )

    async def test_qualified_clause_is_reviewed_whole_without_creating_a_profile(self):
        first = "我换了一把提琴。"
        second = "礼堂恰好同时整修，两件事没有因果关系。"
        last = "我为外婆买了一束花。"
        items = await self.extract(
            first + second + last,
            {
                "atoms": [
                    {"kind": "event", "evidence": first},
                    {"kind": "event", "evidence": "礼堂恰好同时整修，"},
                ]
            },
        )
        self.assertCountEqual([x.content for x in items], [first, second])
        item = next(i for i in items if i.content == second)
        self.assertIn("补齐原句", item.details())
        for i in items:
            self.review(i, approve=i == item)
        layers = await api.memory_layers(home=self.home, workspace=self.work)
        self.assertEqual([s.quote for s in layers.evidence], [second])
        self.assertFalse(layers.profiles)
        self.assertEqual(self.extraction["context_completed"], 1)

    async def test_complete_only_a_bounded_qualifier_or_dependent_tail(self):
        lead = "只在临时展出期间，"
        core = "我偏好使用纸质票。"
        hunt = "I'm looking for a site for my workshop"
        detail = hunt + " and it's been quite a journey!"
        other = "The preview list is private."
        items = await self.extract(
            lead + core + detail + " " + other,
            {
                "atoms": [
                    {"kind": "preference", "signal": "票=纸质票", "evidence": core},
                    {"kind": "fact", "evidence": hunt},
                ]
            },
            economy=True,
        )
        self.assertCountEqual([x.content for x in items], [lead + core, detail])
        self.assertTrue(all(not x.signal and not x.claim for x in items))
        for x in items:
            self.review(x)
        state = await api.memory_layers(home=self.home, workspace=self.work)
        self.assertCountEqual([s.quote for s in state.evidence], [lead + core, detail])
        self.assertFalse(state.profiles)

    async def test_a_dependent_observation_cannot_outlive_its_antecedent(self):
        activity = "I signed up for a glassblowing class yesterday."
        feeling = "It's therapeutic for me and gives me a creative outlet."
        unrelated = "My studio is in Nantes."
        pair = activity + " " + feeling
        items = await self.extract(
            pair + " " + unrelated,
            {
                "atoms": [
                    {"evidence": activity, "kind": "event", "topics": ["glassblowing"]},
                    {"evidence": feeling, "kind": "experience", "topics": ["creative"]},
                    {"evidence": unrelated, "kind": "fact"},
                ]
            },
        )
        self.assertCountEqual([x.content for x in items], [pair, unrelated])
        joined = next(x for x in items if x.content == pair)
        self.assertIn("合并相邻引文", joined.details())
        self.assertIsNotNone(joined.occurred_at)
        self.assertEqual(self.extraction["context_joined"], 1)
        for i in items:
            self.review(i, approve=i == joined)
        layers = await api.memory_layers(home=self.home, workspace=self.work)
        self.assertEqual([x.quote for x in layers.evidence], [pair])
        self.assertEqual([m.content for m in layers.episodes[0].members], [pair])
        self.assertNotIn("Nantes", layers.episodes[0].describe())
        self.assertFalse(layers.links)

    async def test_model_can_mark_a_dependent_continuation_without_renumbering_links(
        self,
    ):
        first = "我们第一次办了露天音乐会。"
        detail = "音响效果比预计好。"
        cause = "消防水池渗漏。"
        effect = "下周的预演因此取消了。"
        items = await self.extract(
            first + detail + cause + effect,
            {
                "atoms": [
                    {"evidence": first, "kind": "event"},
                    {"evidence": detail, "kind": "fact", "continues": 1},
                    {"evidence": cause, "kind": "event"},
                    {"evidence": effect, "kind": "decision"},
                ],
                "links": [
                    {"from": 4, "type": "caused_by", "to": 3},
                    {"from": 2, "type": "depends_on", "to": 3},
                ],
            },
            limit=4,
        )
        self.assertCountEqual(
            [x.content for x in items], [first + detail, cause, effect]
        )
        for i in items:
            self.review(i)
        [link] = self.links()
        self.assertEqual((link.source_quote, link.target_quote), (effect, cause))
        self.assertIn("continues", self.request[0].content)
        self.assertEqual(self.extraction["boundary_skipped"], 0)

    async def test_hidden_condition_and_neighboring_statement_never_become_new_facts(
        self,
    ):
        first = "我参加了培训"
        last = "我在附近散步。"
        conditional = "我会接手这个项目。"
        items = await self.extract(
            first + "，今天还买了块表。如果预算获批，" + conditional + last,
            {
                "atoms": [
                    {"kind": "event", "evidence": first},
                    {"kind": "plan", "evidence": conditional},
                    {"kind": "event", "evidence": last},
                ]
            },
        )
        self.assertCountEqual([x.content for x in items], [first, last])
        self.assertEqual(self.extraction["boundary_skipped"], 1)
        for item in items:
            self.review(item)
        self.assertFalse(api.recall(self.store, "预算获批", graph=True).hits)

    async def test_a_continuation_cannot_cross_a_gap_or_implicitly_move_the_event_day(
        self,
    ):
        head = "我在2026年3月1日完成了初赛。"
        for pointer, gap, tail in [
            (1, "我去西街接朋友。", "当时很激动。"),
            (True, "", "结果比预想好。"),
            (2, "", "天气很不错。"),
            (1, "", "我在2026年3月5日参加了复赛。"),
            (1, "", "这个想法请不要记录。"),
            (1, "", "我的感受是" + "很" * 390 + "棒。"),
        ]:
            with self.subTest(ref=pointer, tail=tail):
                items = await self.extract(
                    head + gap + tail,
                    {
                        "atoms": [
                            {"kind": "event", "evidence": head},
                            {"kind": "event", "evidence": tail, "continues": pointer},
                        ]
                    },
                )
                self.assertEqual([x.content for x in items], [head])
                for i in items:
                    self.review(i, approve=False)

    async def test_negated_relation_keeps_the_same_qualifier_on_either_side_of_a_comma(
        self,
    ):
        first = "我搬到了北街。"
        subject = "街角的面包店同时停业"
        full = subject + "，两件事没有关联。"
        items = await self.extract(
            first + full,
            {
                "atoms": [
                    {"kind": "event", "evidence": first},
                    {"kind": "event", "evidence": subject},
                ],
                "links": [{"from": 2, "type": "caused_by", "to": 1}],
            },
        )
        self.assertCountEqual([item.evidence for item in items], [first, full])
        self.assertEqual(self.extraction["link_suggestions"], 0)
        for item in items:
            self.review(item)
        self.assertFalse(self.links())
        self.assertEqual(len(api.episodes(self.store)), 2)

    async def test_prefix_completion_cannot_legitimize_a_cut_word_or_question(self):
        valid = "我还买了一幅画。"
        cut = "我偏好手"
        question = "我喜欢拼装工具吗？"
        items = await self.extract(
            "只在周末，" + cut + "写笔记。" + question + valid,
            {
                "atoms": [
                    {"kind": "preference", "evidence": cut},
                    {"kind": "preference", "evidence": question},
                    {"kind": "event", "evidence": valid},
                ]
            },
        )
        self.assertEqual([i.content for i in items], [valid])

    async def test_an_independent_activity_survives_a_followup_question(self):
        first = "I have started brewing tea at home"
        observation = "It's rewarding to teach new swimmers."
        text = first + ", and I was wondering if you have any tips? " + observation
        items = await self.extract(
            text,
            {
                "atoms": [
                    {"kind": "experience", "evidence": first},
                    {"kind": "experience", "evidence": observation},
                ]
            },
        )
        self.assertCountEqual([i.content for i in items], [first, observation])

    async def test_a_request_for_privacy_is_not_a_followup_to_ignore(self):
        private = "我的小名是阿松"
        other = "我喜欢看云。"
        items = await self.extract(
            private + "，请不要记录可以吗？" + other,
            {
                "atoms": [
                    {"kind": "fact", "evidence": private},
                    {"kind": "preference", "evidence": other},
                ]
            },
        )
        self.assertEqual([i.content for i in items], [other])
