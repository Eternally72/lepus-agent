"""Public, isolated checks for routing, evidence selection and actual injected sources."""

import json
import unittest
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent import api
from lepus_agent.terminal import memory_options, terminal_parser


class PolicyTests(unittest.TestCase):
    def test_graph_mode_precedence_and_strict_options(self):
        values = {
            "LEPUS_MEMORY_GRAPH": "true",
            "LEPUS_MEMORY_GRAPH_MODE": "auto",
            "LEPUS_MEMORY_GRAPH_MAX_SOURCES": "0",
            "LEPUS_MEMORY_DIVERSITY_ENABLED": "false",
            "LEPUS_MEMORY_MAX_PER_SESSION": "3",
            "LEPUS_MEMORY_DIVERSITY_KEEP_TOP": "2",
        }
        policy = api.MemoryPolicy.from_values(values)
        self.assertEqual(policy.graph_mode, "auto")
        self.assertFalse(policy.retrieval.diversity_enabled)
        self.assertEqual(policy.retrieval.graph_max_sources, 0)
        self.assertEqual(policy.retrieval.max_per_session, 3)
        self.assertEqual(policy.retrieval.diversity_keep_top, 2)
        self.assertEqual(api.MemoryPolicy().graph_mode, "auto")
        self.assertEqual(api.MemoryPolicy(graph=True).graph_mode, "on")
        parser = terminal_parser("test", "test")
        for argv, expected in (
            (["--memory-graph-mode", "auto"], "auto"),
            (["--no-memory-graph"], "off"),
            (["--memory-graph"], "on"),
        ):
            overrides = memory_options(parser.parse_args(argv))
            self.assertEqual(
                api.MemoryPolicy.from_values(values | overrides).graph_mode, expected
            )
        for key, value in (
            ("GRAPH_MODE", "sometimes"),
            ("GRAPH_MAX_SOURCES", "-1"),
            ("DIVERSITY_ENABLED", "1"),
            ("MAX_PER_SESSION", "0"),
            ("DIVERSITY_KEEP_TOP", "0"),
        ):
            with self.assertRaisesRegex(ValueError, key):
                api.MemoryPolicy.from_values({"LEPUS_MEMORY_" + key: value})
        with self.assertRaises(ValueError):
            api.MemoryPolicy(graph=1)


class AdaptiveTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / "home"
        self.db = self.enterContext(api.open_state(self.home))
        self.events = []
        self.store = api.AtomicStore(
            self.db, self.root, "unit", now=lambda: 10, on_trace=self.events.append
        )
        self.end = self.store.record("密封检测合格。")
        self.middle = self.store.record(
            "采购单通过审批。", related_id=self.end.id, relation="depends_on"
        )
        self.start = self.store.record(
            "青橘批次 jade27 由田恬签收。",
            related_id=self.middle.id,
            relation="depends_on",
        )
        self.side = self.store.record(
            "茶话会定在周三。", related_id=self.start.id, relation="related_event"
        )

    def search(self, query, **options):
        result = api.recall(self.store, query, graph="auto", **options)
        self.graph = self.events[-1].data["graph"]
        return [h.memory for h in result.hits]

    def test_note_expansion_stays_outside_session_cards(self):
        card = self.store.record(
            "山茶质检单通过", aliases=["同名"], card_session="east"
        )
        note = self.store.record("west77 的采购单", aliases=["同名"])
        self.assertFalse(
            self.db.execute(
                "SELECT 1 FROM memory_edges WHERE src=? OR dst=?",
                (card.rowid, card.rowid),
            ).fetchone()
        )
        # Even a pre-existing edge must not act as a cross-session reference.
        self.store.link(note, card, "depends_on")
        self.store.link(card, self.middle, "depends_on")
        self.assertEqual(self.search("west77 依赖什么？"), [note])
        self.assertEqual(self.search("山茶质检单依赖什么？"), [card])
        self.assertEqual(
            self.search("jade27 依赖什么？"), [self.start, self.middle, self.end]
        )

    def test_exact_lookup_uses_no_graph_and_dependency_follows_only_its_edges(self):
        for question in ("青橘批次谁签收？", "Who received jade27?"):
            self.assertEqual(self.search(question), [self.start])
            self.assertEqual(self.graph["skipped"], "direct")
            self.assertEqual(self.graph["hops"], 0)
        for question in (
            "青橘批次依赖什么？",
            "What does jade27 rely on?",
            "Prerequisites for jade27",
        ):
            self.assertEqual(self.search(question), [self.start, self.middle, self.end])
            self.assertEqual(self.graph["mode"], "auto")
            self.assertEqual(self.graph["relations"], ["depends_on"])
            self.assertEqual(self.graph["added"], 2)
            self.assertNotIn("jade27", json.dumps(asdict(self.events[-1])))
        self.assertEqual(
            self.search("青橘批次有什么关联事件？"), [self.start, self.side]
        )
        self.assertEqual(
            self.search("青橘批次的上游", config=api.RetrievalConfig(graph_hops=1)),
            [self.start, self.middle],
        )
        fixed = api.recall(self.store, "青橘批次", graph="on")
        self.assertEqual(fixed, api.recall(self.store, "青橘批次", graph=True))
        self.assertIn(self.side, [h.memory for h in fixed.hits])
        self.assertEqual(
            api.recall(self.store, "青橘", graph="off"),
            api.recall(self.store, "青橘", graph=False),
        )

    def test_document_fields_and_near_identifiers_do_not_expand(self):
        doc = self.store.record(
            "清泉站的原因报告编号是 76，依据文件在档案室。",
            aliases=["QA-213"],
            related_id=self.end.id,
            relation="caused_by",
        )
        self.store.record("QA-2130 的原因报告在二楼。")
        for query in (
            "qa-213 的原因报告编号是什么？",
            "QA-213 的依据文件放在哪里？",
            "Who signed the cause report for QA-213?",
        ):
            with self.subTest(query=query):
                self.assertEqual(self.search(query), [doc])
                self.assertEqual(self.graph["skipped"], "direct")
        self.assertEqual(self.search("QA-214 的原因报告编号是什么？"), [])
        self.assertEqual(self.graph["skipped"], "identifier_mismatch")
        trace = self.events[-1].data
        self.assertEqual(trace["identifier_filtered"], 2)
        self.assertEqual(
            {c["filtered"] for c in trace["candidates"]}, {"identifier_mismatch"}
        )
        self.assertNotIn("qa-214", json.dumps(trace).lower())
        self.assertEqual(self.search("QA-213 为什么停工？"), [doc, self.end])
        self.assertIn(self.start, self.search("QA-213 和 jade27 对比"))
        self.assertIn(doc, self.search("QA-213 和 jade27 对比"))
        self.assertTrue(
            api.recall(self.store, "QA-214 的原因报告编号是什么？", graph=False).hits
        )

    def test_interleaved_identifiers_anchor_direct_hits_without_pruning_paths(self):
        root = self.store.record(
            "林间项目 93KA74Q 的依赖入口。",
            related_id=self.middle.id,
            relation="depends_on",
        )
        self.store.record("林间项目 93KA74QX 的依赖入口。")
        self.store.record("林间项目 93KA74 的依赖入口。")
        self.assertEqual(
            self.search("林间项目 93ka74q 的依赖是什么？"),
            [root, self.middle, self.end],
        )
        self.assertEqual(self.search("林间项目 93KA75Q 的依赖是什么？"), [])
        self.assertIn(root, self.search("林间项目 2025 年的信息"))
        self.assertIn(root, self.search("林间项目能承受 100kg 吗？"))

    def test_follow_a_document_through_a_dependency_without_widening_plain_lookups(
        self,
    ):
        doc = self.store.record("领用单，签发人林荷。")
        approval = self.store.record(
            "主管已核准。", related_id=doc.id, relation="supports"
        )
        project = self.store.record(
            "星云项目 W5A200K 的预定申请。",
            related_id=approval.id,
            relation="depends_on",
        )
        self.store.record("招聘安排", related_id=approval.id, relation="related_event")
        self.assertEqual(self.search("W5A200K 的依赖是什么？"), [project, approval])
        question = "W5A200K 所依赖的申请关联文件由谁签发？"
        self.assertEqual(self.search(question), [project, approval, doc])
        self.assertEqual(
            self.search(question, config=api.RetrievalConfig(graph_hops=1)),
            [project, approval],
        )
        self.store.archive(doc.id, 1)
        self.assertEqual(self.search(question), [project, approval])

    def test_matching_paths_survive_multiple_properties_of_the_same_entity(self):
        for i in range(4):
            self.store.record(f"jade27 备注第 {i} 行")
        hits = self.search("jade27 的依赖有哪些？", limit=5)
        for item in (self.start, self.middle, self.end):
            self.assertIn(item, hits)
        self.assertNotIn(self.side, hits)
        self.assertNotIn(
            self.end, self.search("jade27 的依赖有哪些？", graph_timeout=0)
        )

    def test_follow_explicit_codes_in_text_when_no_typed_path_exists(self):
        end = self.store.record("合同 EQ-761 的保管人是柳青。")
        middle = self.store.record("单据 J9F40Q 的依据见合同 EQ-761。")
        start = self.store.record("工单 BT-630 需要先提交单据 J9F40Q。")
        self.store.record("单据 J9F40Q2 的负责人是江帆。")
        self.store.record("合同 EQ-761 的全局笔记。", global_scope=True)
        query = "BT-630 依赖的文件由谁保管？"
        result = api.recall(self.store, query, graph="auto", automatic=True)
        self.assertEqual([h.memory for h in result.hits], [start, middle, end])
        self.assertEqual(
            result.hits[2].path,
            (
                start.id,
                "identifier_reference",
                middle.id,
                "identifier_reference",
                end.id,
            ),
        )
        self.assertIsNone(result.hits[2].lexical_rank)
        self.assertIn("编号引用", result.hits[2].reference())
        self.assertNotIn("待核实", result.hits[2].reference())
        self.assertEqual(self.events[-1].data["graph"]["reference_edges"], 2)
        self.assertEqual(self.search("BT-630 的负责人是谁？"), [start])
        self.assertEqual(self.search(query, graph_timeout=0), [start])
        self.assertEqual(
            self.search(query, config=api.RetrievalConfig(graph_hops=1)),
            [start, middle],
        )
        self.assertNotIn(end, self.search("BT-630 的依赖是什么？", history=True))
        self.assertEqual(self.graph["reference_edges"], 0)
        engine = self.engine()
        engine.prepare(query)
        self.store.archive(middle.id, 1)
        self.assertEqual(
            [r.sources[0][0] for r in engine.context_references()], [start.id]
        )
        self.assertEqual(self.search(query), [start])

    def test_response_instructions_do_not_request_an_evidence_edge(self):
        for prefix in (
            "请依据现有资料作答。\n",
            "请只依据我发的记录回答，写出名称即可。\n",
            "仅依据已知消息回复。\n",
            "没有足够依据时请直接说明。\n",
            "依据不足就不要猜测。\n",
        ):
            with self.subTest(prefix=prefix):
                self.assertEqual(
                    self.search(prefix + "jade27 有哪些前置条件？"),
                    [self.start, self.middle, self.end],
                )
                self.assertEqual(self.graph["intent"], "dependency")
                self.search(prefix + "jade27 的依据是什么？")
                self.assertEqual(self.graph["intent"], "evidence")
        self.search("jade27 有什么依据？请直接回答。")
        self.assertEqual(self.graph["intent"], "evidence")

    def test_numeric_reference_requires_explicit_connection_and_preserves_confidence(
        self,
    ):
        end = self.store.record("附件 D035291 的复核人在西楼。", confidence=0.2)
        middle = self.store.record("凭证 T300916 需要附件 D035291。")
        start = self.store.record("出库单 00219186 引用凭证 T300916。")
        self.store.record("出库单 002191860 引用凭证 T3009169。")
        query = "00219186 的依赖文件在哪里？"
        result = api.recall(self.store, query, graph="auto", lifecycle=True)
        self.assertEqual([h.memory for h in result.hits], [start, middle, end])
        self.assertIn("可信度低", result.hits[-1].reference())
        self.assertIn("编号引用", result.hits[-1].reference())
        self.assertEqual(self.search("00219187 的依赖文件在哪里？").count(end), 0)
        self.assertEqual(self.graph["reference_edges"], 0)
        self.assertNotIn(end, self.search("00219186 的签发人是谁？"))
        # Years, quantities and unrelated long numbers are not global ID filters.
        self.assertIn(self.start, self.search("青橘批次的费用是 100000 元吗？"))
        self.assertIn(self.start, self.search("青橘批次在 20260315 的交付情况"))

    def test_link_walk_continues_when_an_intermediate_record_also_matched(self):
        end = self.store.record("文件 G378451 的保管人是西禾。")
        middle = self.store.record("申请 W258941 需要文件 G378451。")
        start = self.store.record("设备 905321 要先办申请 W258941。")
        result = self.search("905321 所依赖的申请对应文件归谁保管？")
        self.assertIn(start, result)
        self.assertEqual(result.count(middle), 1)
        self.assertIn(end, result)
        self.assertEqual(self.graph["reference_edges"], 2)

    def test_code_links_require_a_unique_target_and_yield_to_typed_edges(self):
        self.store.record("工单 KH-725 的记录一。")
        self.store.record("工单 KH-725 的记录二。")
        start = self.store.record("工单 H6B54 依赖工单 KH-725。")
        self.assertEqual(self.search("H6B54 的依赖是什么？"), [start])
        self.store.record("工单 FC-300 已关闭。")
        for i, text in enumerate(
            (
                "不依赖",
                "和",
                "可能需要",
                "。另一项需要",
                "没有引用",
                "doesn't require",
                "会见",
            )
        ):
            with self.subTest(text=text):
                code = f"UT-21{i}"
                self.store.record(f"工单 FC-40{i} 已关闭。")
                item = self.store.record(f"工单 {code} {text} 工单 FC-40{i}。")
                self.assertEqual(self.search(f"{code} 的依赖是什么？"), [item])
        linked = self.store.record(
            "工单 GI-321 需要工单 FC-300。",
            related_id=self.end.id,
            relation="depends_on",
        )
        self.assertEqual(self.search("GI-321 的依赖是什么？"), [linked, self.end])
        self.assertEqual(self.graph["reference_edges"], 0)

    def test_numbered_references_are_local_read_only_and_time_scoped(self):
        seed = self.store.record("Job QA-991 depends on permit WR-562.")
        other = api.AtomicStore(self.db, self.root / "other", "other", now=lambda: 10)
        other.record("Permit WR-562 is ready.")
        self.store.record("WR-562 is private to a later date.", valid_from=20)
        self.store.record("Permit WR_562 is pending.", valid_until=15)
        query = "What does QA-991 depend on?"
        self.assertEqual(self.search(query), [seed])
        before = self.db.total_changes
        hits = self.search(query, at=21)
        self.assertEqual(len(hits), 2)
        self.assertIn("later date", hits[-1].content)
        self.assertEqual(self.db.total_changes, before)
        self.assertNotIn("wr-562", json.dumps(self.events[-1].data).lower())

    def test_unnumbered_lexical_match_can_win_a_tied_edge_but_requires_a_path(self):
        earlier = self.store.record(
            "遇到霜冻，转入冷库。", related_id=self.start.id, relation="related_event"
        )
        later = self.store.record(
            "新品发布会。", related_id=self.start.id, relation="related_event"
        )
        self.store.record("霜冻预警，与其他批次有关。")
        config = api.RetrievalConfig(graph_neighbors=1)
        question = "jade27 有哪些关联事件涉及霜冻？"
        result = api.recall(self.store, question, config=config, graph="auto")
        self.assertEqual([h.memory for h in result.hits], [self.start, earlier])
        self.assertIsNone(result.hits[1].lexical_rank)
        self.assertEqual(
            result.hits[1].path, (self.start.id, "related_event", earlier.id)
        )
        self.assertEqual(self.search(question, graph_timeout=0), [self.start])
        self.store.archive(earlier.id, 1)
        self.assertEqual(self.search(question, config=config), [self.start, later])
        self.assertEqual(self.search("jade28 有哪些关联事件涉及霜冻？"), [])

    def test_implicit_questions_and_compound_routes_have_bounded_paths(self):
        denial = self.store.record("过期了。")
        permit = self.store.record(
            "持有效通行证。", related_id=denial.id, relation="caused_by"
        )
        root = self.store.record(
            "琥珀渠道", related_id=permit.id, relation="depends_on"
        )
        self.assertEqual(self.search("琥珀渠道启用之前要先满足什么？"), [root, permit])
        self.assertEqual(self.search("琥珀渠道开通前要过哪些关卡？"), [root, permit])
        for query in (
            "琥珀渠道依赖哪项许可，为什么没通过？",
            "What are the prerequisites for 琥珀渠道 and why were they denied?",
        ):
            with self.subTest(query=query):
                self.assertEqual(self.search(query), [root, permit, denial])
                self.assertEqual(self.graph["relations"], ["depends_on", "caused_by"])
                self.assertEqual(self.graph["hops"], 2)
                self.assertEqual(
                    self.search(query, config=api.RetrievalConfig(graph_hops=1)),
                    [root, permit],
                )
        self.store.archive(permit.id, 1)
        self.assertEqual(self.search(query), [root])

    def test_parallel_relations_share_the_same_neighbor_and_injection_limits(self):
        query = "jade27 有什么前置条件和关联活动？"
        self.assertEqual(self.search(query), [self.start, self.middle, self.side])
        self.assertEqual(self.graph["hops"], 1)
        self.assertEqual(self.graph["edges"], 2)
        self.assertEqual(
            self.search(query, config=api.RetrievalConfig(graph_neighbors=1)),
            [self.start, self.middle],
        )
        engine = self.engine(graph_max_sources=1)
        engine.prepare(query)
        self.assertEqual(len(engine.context_references()), 2)

    def test_cause_then_support_uses_only_the_missing_relation(self):
        evidence = self.store.record("取样记录")
        cause = self.store.record(
            "滤网破损", related_id=evidence.id, relation="supports"
        )
        root = self.store.record("风铃停产", related_id=cause.id, relation="caused_by")
        self.store.record("无关会议", related_id=cause.id, relation="related_event")
        question = "风铃为什么停产，有什么能证明这一点？"
        result = api.recall(self.store, question, graph="auto")
        self.assertEqual([h.memory for h in result.hits], [root, cause, evidence])
        self.assertEqual(
            result.hits[-1].path,
            (root.id, "caused_by", cause.id, "supports", evidence.id),
        )
        engine = self.engine()
        engine.prepare(question)
        self.store.archive(cause.id, 1)
        self.assertEqual(
            [r.sources[0][0] for r in engine.context_references()], [root.id]
        )

    def test_mixed_lookup_revisits_an_alternative_bridge_for_missing_proof(self):
        root = self.store.record("北港起重机停工。", aliases=["海星"])
        proof = self.store.record("质检单签字留档。")
        bridge = self.store.record(
            "刹车系统检测异常。",
            aliases=["海星"],
            related_id=proof.id,
            relation="supports",
        )
        newer = self.store.record("年度采购记录。", aliases=["海星"])
        question = "北港起重机的相关资料，依据是什么？"
        self.assertEqual(self.search(question, limit=3), [root, bridge, proof])
        self.assertEqual(self.graph["supplemental_probes"], 1)
        for option in ("graph_neighbors", "graph_hops"):
            self.assertEqual(
                self.search(question, config=api.RetrievalConfig(**{option: 1})),
                [root, newer],
            )
        self.assertEqual(self.search(question, graph_timeout=0), [root])
        self.store.archive(proof.id, 1)
        self.assertEqual(self.search(question), [root, newer])

    def test_mixed_ranking_preserves_a_complete_chain_under_competing_seeds(self):
        other = self.store.record("滤网堵塞")
        self.store.record(
            "蓝杉站停产", related_id=other.id, relation="caused_by", aliases=["厂房"]
        )
        proof = self.store.record("检测流水")
        cause = self.store.record("泵体破损", related_id=proof.id, relation="supports")
        root = self.store.record(
            "蓝杉站停产", related_id=cause.id, relation="caused_by", aliases=["泵房"]
        )
        question = "蓝杉站为什么停产，依据是什么？"
        self.assertEqual(self.search(question, limit=3), [root, cause, proof])
        engine = self.engine(max_sources=3)
        engine.prepare(question)
        self.assertEqual(
            [r.sources[0][0] for r in engine.context_references()],
            [root.id, cause.id, proof.id],
        )

    def test_visibility_skip_reasons_and_timeout_fallback(self):
        query = "青橘批次的前置条件"
        self.assertEqual(self.search(query, history=True), [self.start])
        self.assertEqual(self.graph["skipped"], "history")
        self.assertEqual(self.search(query, graph_timeout=0), [self.start])
        self.assertEqual(self.graph["fallback"], "graph_timeout")
        self.assertEqual(
            self.search(query, config=api.RetrievalConfig(graph_weight=0)), [self.start]
        )
        self.assertEqual(self.graph["skipped"], "zero_weight")
        self.store.archive(self.middle.id, 1)
        self.assertEqual(self.search(query), [self.start])
        self.assertEqual(self.graph["fallback"], "no_edges")
        self.assertEqual(self.search("ZZX88 依赖什么"), [])
        self.assertEqual(self.graph["skipped"], "no_seeds")
        self.store.record(
            "另一个系统的依赖", related_id=self.side.id, relation="depends_on"
        )
        self.assertNotIn(self.side, self.search("ZZX88 依赖什么"))
        self.assertEqual(self.graph["skipped"], "weak_seeds")
        with self.assertRaises(ValueError):
            api.recall(self.store, query, graph="invalid")

    def test_unique_topic_is_one_hop_but_fact_lookup_stays_direct(self):
        self.assertEqual(self.search("青橘批次"), [self.start, self.middle])
        self.assertEqual(self.graph["intent"], "topic")
        self.assertEqual(self.graph["planned_hops"], 1)
        self.assertEqual(self.search("青橘批次 jade27 由田恬签收。"), [self.start])
        self.assertEqual(self.graph["skipped"], "direct")
        self.store.record("青橘批次已经售罄")
        self.assertNotIn(self.middle, self.search("青橘批次"))
        self.assertEqual(self.graph["skipped"], "direct")

    def test_incidental_lexical_hits_do_not_displace_path_evidence(self):
        for i in range(4):
            self.store.record(f"Delta{i} is required for upstream dependencies")
        for query in (
            "What is required for jade27?",
            "Which upstream dependencies does jade27 have?",
            "What must happen before jade27 can depart?",
            "jade27 先要满足哪些条件？",
        ):
            with self.subTest(query=query):
                self.assertEqual(
                    self.search(query, limit=3), [self.start, self.middle, self.end]
                )
        self.assertEqual(self.search("Who is the operator of jade27?"), [self.start])
        self.assertEqual(self.events[-1].data["intent_filtered"], 4)
        fixed = api.recall(self.store, "Who is the operator of jade27?", graph=False)
        self.assertEqual(len(fixed.hits), 5)

    def test_relation_filter_precedes_neighbor_limit_and_depth_is_intent_specific(self):
        cause = self.store.record("电缆松动")
        outage = self.store.record("断电", related_id=cause.id, relation="caused_by")
        item = self.store.record("橙花停运", related_id=outage.id, relation="caused_by")
        self.assertEqual(self.search("橙花为什么停运"), [item, outage, cause])
        proof = self.store.record("文献二", related_id=self.end.id, relation="supports")
        statement = self.store.record(
            "承重达标", related_id=proof.id, relation="supports", aliases=["黄铜"]
        )
        other = self.store.record(
            "异地安装",
            aliases=["黄铜"],
            related_id=self.start.id,
            relation="depends_on",
        )
        self.assertEqual(self.search("承重达标的依据"), [statement, proof])
        self.assertEqual(self.graph["planned_hops"], 1)
        # The higher-weight dependency must not displace the weaker entity edge.
        self.assertEqual(
            self.search(
                "异地安装的相关信息", config=api.RetrievalConfig(graph_neighbors=1)
            ),
            [other, statement],
        )
        self.assertEqual(self.graph["relations"], ["same_entity"])

    def engine(self, **kwargs):
        return api.MemoryEngine(
            self.db,
            self.home,
            self.root,
            "probe",
            api.MemoryPolicy(
                strategy="cards", graph="auto", retrieval=api.RetrievalConfig(**kwargs)
            ),
            now=lambda: 10,
            on_trace=self.events.append,
        )

    def test_graph_cap_is_an_injection_budget_separate_from_total_and_recall(self):
        for total, extra, count in ((8, 0, 1), (8, 1, 2), (2, 3, 2), (8, 3, 3)):
            with self.subTest(total=total, extra=extra):
                engine = self.engine(max_sources=total, graph_max_sources=extra)
                engine.prepare("青橘批次的前置条件")
                self.assertEqual(len(engine.snapshot.hits), 3)
                refs = engine.context_references()
                self.assertEqual(
                    [r.sources[0][0] for r in refs],
                    [self.start.id, self.middle.id, self.end.id][:count],
                )
                data = self.events[-1].data
                self.assertEqual(data["graph_selected"], count - 1)
                if extra < 2:
                    self.assertIn(
                        "graph_max_sources", {d["reason"] for d in data["dropped"]}
                    )
                self.assertEqual(refs, engine.context_references())

    def test_session_diversity_precedes_top_k_and_backfills_by_relevance(self):
        by_turn = {}
        # Equal relevance, newest first. Five recent records belong to A.
        for i, source in enumerate("CBAAAAA"):
            turn = f"sample-{i}"
            by_turn[turn] = "private-session-" + source
            api.AtomicStore(self.db, self.root, turn, now=lambda: 10).record(
                f"雷鸟论证 {i}"
            )
        query = "雷鸟论证"
        before = api.recall(self.store, query, graph=False)
        ranked = [hit.memory for hit in before.hits]
        config = api.RetrievalConfig(
            diversity_enabled=True, max_per_session=2, recall_limit=3
        )
        result = api.recall(
            self.store, query, graph=False, config=config, source_sessions=by_turn
        )
        self.assertEqual(
            [hit.memory for hit in result.hits], [ranked[0], ranked[5], ranked[6]]
        )
        event = self.events[-1]
        self.assertEqual(event.data["diversity"]["groups_before"], 1)
        self.assertEqual(event.data["diversity"]["groups_after"], 3)
        self.assertNotIn("private-session-", json.dumps(asdict(event)))
        for keep, indices in ((2, [0, 1, 5, 6]), (4, [0, 1, 2, 3])):
            protected = api.recall(
                self.store,
                query,
                graph=False,
                limit=4,
                config=api.RetrievalConfig(
                    diversity_enabled=True, diversity_keep_top=keep
                ),
                source_sessions=by_turn,
            )
            self.assertEqual(
                [h.memory for h in protected.hits], [ranked[i] for i in indices]
            )
            self.assertEqual(self.events[-1].data["diversity"]["keep_top"], keep)
        self.assertEqual(
            api.recall(
                self.store,
                query,
                graph=False,
                config=config,
                limit=7,
                source_sessions=dict.fromkeys(by_turn, "one"),
            ).hits,
            before.hits,
        )
        self.assertEqual(
            api.recall(
                self.store,
                query,
                graph=False,
                config=config,
                limit=7,
                source_sessions=by_turn,
                history=True,
            ).hits,
            api.recall(self.store, query, graph=False, history=True).hits,
        )

    def test_injection_can_use_external_session_groups_without_persisting_them(self):
        by_turn = {}
        rows = []
        for i, session in enumerate(["secondary", "main", "main"]):
            turn = f"external-{i}"
            by_turn[turn] = session
            rows.append(
                api.AtomicStore(self.db, self.root, turn, now=lambda: 10).record(
                    f"夏夜航行 {i}"
                )
            )
        engine = self.engine(diversity_enabled=True, max_sources=2)
        engine.prepare("夏夜航行", source_sessions=by_turn)
        self.assertEqual(
            [r.sources[0][0] for r in engine.context_references()],
            [rows[2].id, rows[0].id],
        )
        engine.prepare("夏夜航行")
        self.assertEqual(
            [r.sources[0][0] for r in engine.context_references()],
            [rows[2].id, rows[1].id],
        )

    def test_archived_bridge_invalidates_its_descendants_before_injection(self):
        engine = self.engine()
        engine.prepare("青橘批次的前置条件")
        self.assertEqual(len(engine.snapshot.hits), 3)
        self.store.archive(self.middle.id, 1)
        refs = engine.context_references()
        self.assertEqual([r.sources for r in refs], [((self.start.id, 1),)])
        self.assertIn(
            "invalid_path", {item["reason"] for item in self.events[-1].data["dropped"]}
        )

    def test_summary_cannot_reintroduce_a_different_numbered_record(self):
        near = self.store.record(
            "码头 K3R71PX 的接收人是春叶。", aliases=["码头"], domain="船运"
        )
        other = api.AtomicStore(self.db, self.root, "another", now=lambda: 10)
        exact = other.record(
            "码头 K3R71P 需要核对交付单。",
            aliases=["码头"],
            domain="船运",
            related_id=near.id,
            relation="depends_on",
        )
        engine = self.engine()
        for label in ("码头", "船运"):
            with self.subTest(label=label):
                engine.prepare(f"{label} K3R71P 的接收人是谁？")
                refs = engine.context_references()
                self.assertEqual([r.sources for r in refs], [((exact.id, 1),)])
                self.assertNotIn("春叶", "".join(r.content for r in refs))
                self.assertEqual({r.level for r in refs}, {"L0"})
        for question in (
            "码头 K3R71P 和 K3R71PX 的区别",
            "船运 K3R71P 的前置条件",
            "码头的情况",
        ):
            engine.prepare(question)
            ids = {k for r in engine.context_references() for k, _ in r.sources}
            self.assertEqual(ids, {near.id, exact.id})

    def test_explicit_relation_stays_within_graph_budget(self):
        before = self.store.record("检查票据", domain="船运")
        other = api.AtomicStore(self.db, self.root, "another", now=lambda: 10)
        start = other.record(
            "白露站发货", related_id=before.id, relation="depends_on", domain="船运"
        )
        engine = self.engine(graph_max_sources=0)
        engine.prepare("船运 白露站的前置条件")
        self.assertEqual([h.memory for h in engine.snapshot.hits], [start, before])
        self.assertEqual(
            [r.sources for r in engine.context_references()], [((start.id, 1),)]
        )

    def test_multisource_version_does_not_displace_its_only_companion(self):
        sessions = {"one": "A", "two": "B", "three": "C"}

        def record(turn, text):
            return api.AtomicStore(self.db, self.root, turn, now=lambda: 10).record(
                text
            )

        record("three", "清泉分区 1")
        second = record("one", "清泉分区 2")
        first = record("one", "清泉分区 3")
        self.assertEqual(first, record("two", "清泉分区 3"))
        hits = api.recall(
            self.store,
            "清泉分区",
            limit=2,
            source_sessions=sessions,
            config=api.RetrievalConfig(diversity_enabled=True),
        ).hits
        self.assertEqual([h.memory for h in hits], [first, second])


class SessionDiversityTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_conversation_ids_group_separate_approved_turns(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        home = root / "home"
        db = self.enterContext(api.open_state(home))
        policy = api.MemoryPolicy(write="review")
        items = []
        for index, session in enumerate(("alpha", "beta", "beta")):
            text = f"海鸥编号 {index}"
            candidate = {
                "title": "海鸥",
                "summary": text,
                "kind": "fact",
                "sources": [2 if index == 2 else 1],
            }
            model = Mock(
                complete=AsyncMock(
                    side_effect=[
                        api.AssistantMessage("好"),
                        api.AssistantMessage(json.dumps({"episodes": [candidate]})),
                    ]
                )
            )
            await api.run_agent(
                text,
                model,
                home=home,
                workspace=root,
                session_id=session,
                memory_policy=policy,
                now=lambda: 10,
            )
            await api.consolidate_memory(
                model, home=home, workspace=root, policy=policy, now=lambda: 10
            )
            (pending,) = api.pending(db, root, policy, now=lambda: 10)
            items.append(
                api.decide(db, root, policy, pending.id, approve=True, now=lambda: 10)
            )
        engine = api.MemoryEngine(
            db,
            home,
            root,
            "probe",
            api.MemoryPolicy(
                strategy="cards",
                retrieval=api.RetrievalConfig(diversity_enabled=True, max_sources=2),
            ),
            now=lambda: 10,
        )
        engine.prepare("海鸥编号")
        self.assertEqual(
            [r.sources[0][0] for r in engine.context_references()],
            [items[2].id, items[0].id],
        )
