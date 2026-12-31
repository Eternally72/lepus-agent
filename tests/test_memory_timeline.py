"""Changes to the same property must not overwrite independent evidence."""

import json
from datetime import date

from lepus_agent import api
from tests.session_case import SessionCase


class TimelineTests(SessionCase):
    async def test_untyped_total_cannot_silently_hide_a_confirmed_value(self):
        await self.record("old", ["我有三张唱片。", "其中一张是朋友送的。"])
        prior = (await self.view()).sessions[0].cards[0].memory
        with api.open_state(self.home) as db:
            store = api.AtomicStore(db, self.root, "confirm", now=self.clock)
            store.rate(prior.id, prior.version, confirm=True)
        await self.record("later", "我现在有八张唱片。")
        context = await self.ask("我有几张唱片？")
        self.assertIn("三张唱片", context)
        self.assertIn("八张唱片", context)

    async def test_an_incomplete_single_turn_cannot_force_an_untyped_change(self):
        await self.record("home", "我的相机放在书柜。")
        await self.record("question", "我的相机移到了置物架。这个说法不对。")
        context = await self.ask("我的相机现在放在哪里？")
        self.assertIn("书柜", context)
        if "置物架" in context:
            self.assertIn("这个说法不对", context)

    async def test_plan_change_uses_literal_owner_without_inventing_a_tag(self):
        club = ("organization", "红松摄影社")
        await self.record(
            "original",
            [
                "我参加了红松摄影社。",
                "红松摄影社的签到地点定在飞霞馆。",
                "我负责发放名牌。",
            ],
            club,
            ("place", "飞霞馆"),
            kind="plan",
        )
        await self.record(
            "other",
            "金色摄影社的签到地点在灯塔公园。",
            ("place", "灯塔公园"),
            kind="plan",
        )
        await self.record(
            "change",
            "红松摄影社的签到地点已改到白帆酒店。",
            ("place", "白帆酒店"),
            kind="plan",
        )
        for limit in (1, 8):
            for question, target, old in (
                ("红松摄影社现在在哪里签到？", "白帆酒店", "飞霞馆"),
                ("红松摄影社改地点之前在哪里签到？", "飞霞馆", "白帆酒店"),
            ):
                with self.subTest(question=question, limit=limit):
                    context = await self.ask(question, recall_limit=limit)
                    self.assertIn(target, context)
                    self.assertIn("计划", context)
                    if target == "飞霞馆":
                        self.assertIn("变更前", context)
                    for noise in (old, "灯塔公园", "名牌"):
                        self.assertNotIn(noise, context)
        state = await self.view()
        [last] = [s.cards[0] for s in state.sessions if s.session_id == "change"]
        self.assertNotIn(club, last.entities)
        self.assertIsNone(last.evidence[0].relation)

    async def test_adjacent_task_in_the_named_plan_beats_a_parallel_activity(self):
        await self.record(
            "first",
            ["我加入了素影剧团。", "这次我负责剪辑，主持人是伊宁。"],
            ("organization", "素影剧团"),
            ("person", "伊宁"),
            kind="plan",
        )
        await self.record(
            "other",
            ["伊宁还主持兰亭剧团的演出。", "兰亭剧团的演出地点在大剧院。"],
            ("person", "伊宁"),
            ("place", "大剧院"),
            kind="plan",
        )
        for limit in (1, 8):
            context = await self.ask("我在素影剧团负责什么工作？", recall_limit=limit)
            self.assertIn("剪辑", context)
            self.assertIn("主持人是伊宁", context)
            self.assertIn("用户原话", context)
            self.assertNotIn("兰亭剧团", context)

    async def test_plan_change_cannot_replace_an_actual_location(self):
        person = ("person", "容玉")
        await self.record(
            "office", "容玉的办公室在云帆楼。", person, ("place", "云帆楼")
        )
        await self.record(
            "proposal",
            "容玉的办公室改到银座大厦。",
            person,
            ("place", "银座大厦"),
            kind="plan",
        )
        self.assertIn("云帆楼", await self.ask("容玉的办公室在哪里？"))

    async def test_former_role_links_to_the_right_person_and_their_current_office(self):
        team = ("project", "羽泉")
        prior, current = ("person", "叶舟"), ("person", "时旭")
        await self.record("old", "羽泉项目的主编是叶舟。", team, prior)
        await self.record("new", "羽泉项目的主编已换成时旭。", team, current)
        await self.record(
            "offices",
            ["叶舟的办公室在西叶楼。", "时旭的办公室在海云楼。"],
            prior,
            current,
            ("place", "西叶楼"),
            ("place", "海云楼"),
        )
        await self.record(
            "change", "叶舟的办公室已搬到光芒楼。", prior, ("place", "光芒楼")
        )
        query = "羽泉项目的上一任主编现在在哪栋楼办公？"
        for limit in (1, 8):
            prompt = await self.ask(query, recall_limit=limit)
            self.assertIn("羽泉项目的主编是叶舟", prompt)
            self.assertIn("光芒楼", prompt)
            for word in ("时旭", "海云楼", "西叶楼"):
                self.assertNotIn(word, prompt)
        limited = await self.ask(query, max_sources=1)
        self.assertNotIn("光芒楼", limited)
        self.assertNotIn("海云楼", limited)
        with api.open_state(self.home) as db:
            engine = api.MemoryEngine(
                db, self.home, self.root, "withdraw", self.policy, now=self.clock
            )
            engine.prepare(query)
            self.assertIn("光芒楼", str(engine.references()))
            db.execute("SAVEPOINT tag")
            db.execute(
                "DELETE FROM memory_mentions WHERE turn_id IN "
                "(SELECT turn_id FROM turns WHERE session_id='new')"
            )
            self.assertNotIn("光芒楼", str(engine.references()))
            db.execute("ROLLBACK TO tag")
            db.execute("RELEASE tag")
            db.execute("DELETE FROM turns WHERE session_id='old'")
            self.assertNotIn("光芒楼", str(engine.references()))

    async def test_grouped_previous_role_can_be_used_but_a_current_role_cannot(self):
        team = ("project", "北林")
        prior, current = ("person", "周莉"), ("person", "郑华")
        await self.record(
            "old",
            ["北林项目的经理是周莉。", "北林项目的会计是郑华。"],
            team,
            prior,
            current,
        )
        await self.record("new", "北林项目的经理已换成郑华。", team, current)
        await self.record("here", "周莉的办公室在桂园楼。", prior, ("place", "桂园楼"))
        await self.record(
            "there", "郑华的办公室在兰陵楼。", current, ("place", "兰陵楼")
        )
        for limit in (1, 8):
            text = await self.ask(
                "北林项目的前任经理现在在哪里办公？", recall_limit=limit
            )
            self.assertIn("桂园楼", text)
            self.assertNotIn("兰陵楼", text)
            self.assertNotIn("郑华", text)
            missing = await self.ask(
                "北林项目的前任会计现在在哪里办公？", recall_limit=limit
            )
            for name in ("周莉", "郑华", "桂园楼", "兰陵楼"):
                self.assertNotIn(name, missing)

    async def test_dated_question_selects_one_subject_and_stops_at_that_date(self):
        owner, peer = ("person", "叶舟"), ("person", "时旭")
        await self.record(
            "group",
            ["叶舟的办公室在风雨楼。", "时旭的办公室在大洋楼。"],
            owner,
            peer,
            ("place", "风雨楼"),
            ("place", "大洋楼"),
        )
        snapshots = [(date.fromtimestamp(self.now), "风雨楼")]
        for place in ("安达楼", "天一楼"):
            self.now += 3 * 86400
            await self.record(
                place, f"叶舟的办公室已搬到{place}。", owner, ("place", place)
            )
            snapshots.append((date.fromtimestamp(self.now), place))
        for limit in (1, 8):
            for day, location in snapshots:
                for name, expected in (("叶舟", location), ("时旭", "大洋楼")):
                    query = (
                        f"{day.year}年{day.month}月{day.day}日{name}的办公室在哪里？"
                    )
                    with self.subTest(query=query, limit=limit):
                        sent = await self.ask(query, recall_limit=limit)
                        places = {"风雨楼", "大洋楼", "安达楼", "天一楼"}
                        self.assertEqual({p for p in places if p in sent}, {expected})

    async def test_count_with_the_unit_after_the_question_and_other_quantities(self):
        await self.record("older", "我有三本图册。")
        await self.record("added", "我现在一共有六本图册。")
        await self.record("different", "我持有的图册有两套。")
        for question in ("我持有的图册有多少本？", "我拥有的图册一共有几本？"):
            context = await self.ask(question)
            self.assertIn("六本图册", context)
            self.assertNotIn("三本图册", context)
            self.assertNotIn("两套", context)

    async def test_parallel_offices_do_not_mix_when_only_one_owner_is_asked_about(self):
        for sid, person, location in [
            ("a", "Mason", "Alder Hall"),
            ("b", "Ava", "Cube Hall"),
        ]:
            await self.record(
                sid,
                f"{person}'s office is in {location}.",
                ("person", person),
                ("place", location),
            )
        await self.record(
            "move",
            "Ava's office has moved to Rose Hall.",
            ("person", "Ava"),
            ("place", "Rose Hall"),
        )
        context = await self.ask("Where is Mason's office?")
        self.assertIn("Alder Hall", context)
        self.assertNotIn("Rose Hall", context)
        comparison = await self.ask("Where are the offices of Mason and Ava?")
        self.assertIn("Alder Hall", comparison)
        self.assertIn("Rose Hall", comparison)

    async def test_removing_a_source_invalidates_the_prepared_grouped_timeline(self):
        await self.record("first", ["我有两台录音机。", "它们都是银色。"])
        await self.record("last", "我现在有五台录音机。")
        with api.open_state(self.home) as db:
            engine = api.MemoryEngine(
                db, self.home, self.root, "check", self.policy, now=self.clock
            )
            engine.prepare("我现在有几台录音机？")
            self.assertIn("五台录音机", str(engine.references()))
            db.execute("DELETE FROM turns WHERE session_id='last'")
            self.assertNotIn("五台录音机", str(engine.references()))

    async def test_same_kind_does_not_turn_a_temporary_stay_into_a_move(self):
        await self.record("old", "我的手表放在书柜。")
        await self.record("new", "我的手表已经移到床头柜。")
        await self.record("plan", "我的手表准备挪到餐桌旁。", kind="plan")
        await self.record("peer", "姐夫的手表已经移到车里。")
        sent = await self.ask("我的手表现在放在哪里？")
        self.assertIn("床头柜", sent)
        for noise in ("书柜", "餐桌", "车里"):
            self.assertNotIn(noise, sent)

    async def test_mixed_correction_is_not_an_intermediate_stop(self):
        owner = ("person", "杭妍")
        await self.record(
            "first",
            ["杭妍的办公室在云桥楼。", "外墙是蓝色。"],
            owner,
            ("place", "云桥楼"),
        )
        await self.record(
            "second", "杭妍的办公室已经搬到青山楼。", owner, ("place", "青山楼")
        )
        await self.record(
            "fix", "更正，杭妍的办公室在南塘楼。", owner, ("place", "南塘楼")
        )
        now = await self.ask("杭妍现在在哪栋楼办公？")
        self.assertIn("南塘楼", now)
        self.assertNotIn("青山楼", now)
        self.assertNotIn("云桥楼", now)
        before = await self.ask("杭妍搬迁前的办公室在哪里？")
        self.assertIn("云桥楼", before)
        self.assertNotIn("南塘楼", before)
        self.assertNotIn("青山楼", before)

    async def test_moved_role_is_a_bridge_when_the_question_asks_for_their_office(self):
        team = ("project", "原山")
        old, new = ("person", "夏楠"), ("person", "宁音")
        await self.record(
            "first",
            ["原山项目的经理是夏楠。", "原山项目的校对员是兰青。"],
            team,
            old,
            ("person", "兰青"),
        )
        await self.record(
            "first-room", "夏楠的办公室在西塘楼。", old, ("place", "西塘楼")
        )
        await self.record("next", "原山项目的经理已换成宁音。", team, new)
        await self.record(
            "next-room", "宁音的办公室在东泽楼。", new, ("place", "东泽楼")
        )
        for limit in (1, 8):
            prompt = await self.ask(
                "原山项目的经理现在在哪栋楼办公？", recall_limit=limit
            )
            self.assertIn("东泽楼", prompt)
            self.assertIn("宁音", prompt)
            for noise in ("西塘楼", "夏楠", "兰青"):
                self.assertNotIn(noise, prompt)

    async def test_a_change_in_totals_needs_both_sources(self):
        await self.record("old", ["我有三支彩笔。", "我哥哥有九支。"])
        await self.record("new", ["我现在有五支彩笔。", "弟弟最近喜欢画画。"])
        question = "我之前和现在分别有几支彩笔？"
        for limit in (1, 8):
            prompt = await self.ask(question, max_sources=limit)
            self.assertEqual("三支彩笔" in prompt, limit > 1)
            self.assertEqual("五支彩笔" in prompt, limit > 1)
            self.assertNotIn("哥哥", prompt)
            self.assertNotIn("弟弟", prompt)

    async def test_natural_language_search_uses_the_same_evidence_as_the_prompt(self):
        person = ("person", "白露")
        await self.record("old", "白露的办公室在蓝楹楼。", person, ("place", "蓝楹楼"))
        await self.record(
            "new", "白露的办公室已搬到松涛楼。", person, ("place", "松涛楼")
        )
        await self.record("a", ["我有三只水杯。", "我还有四只玻璃碗。"])
        await self.record("b", "我现在有五只水杯。")
        args = [
            {"query": "白露搬迁前的办公室在哪里？"},
            {"query": "我现在有几只水杯"},
            {"query": "白露的办公室", "history": True},
        ]
        self.model.complete.side_effect = [
            api.AssistantMessage(
                tool_calls=tuple(
                    api.ToolCall(f"search{i}", "memory_search", json.dumps(arg))
                    for i, arg in enumerate(args)
                )
            ),
            api.AssistantMessage("完成"),
        ]
        await self.ask("帮我查证这几件事")
        old, total, history = [
            m.content
            for m in self.model.complete.await_args.args[0]
            if isinstance(m, api.ToolResult)
        ]
        self.assertIn("蓝楹楼", old)
        self.assertNotIn("松涛楼", old)
        self.assertIn("五只水杯", total)
        self.assertNotIn("三只水杯", total)
        self.assertIn("松涛楼", history)
        self.assertIn("蓝楹楼", history)

    async def test_same_session_search_records_the_provenance_of_the_actual_path(self):
        name = ("person", "卓怡")
        await self.record("team", "南海项目的秘书是卓怡。", ("project", "南海"), name)
        await self.record(
            "team", "卓怡的办公室在琴台楼。", name, ("place", "琴台楼"), sources=[2]
        )
        self.model.complete.side_effect = [
            api.AssistantMessage(
                tool_calls=(
                    api.ToolCall(
                        "via",
                        "memory_search",
                        json.dumps({"query": "南海项目的秘书在哪儿办公？"}),
                    ),
                )
            ),
            api.AssistantMessage("完成"),
        ]
        events = []
        await api.run_agent(
            "帮我核对一下",
            self.model,
            session_id="ask",
            now=self.clock,
            memory_policy=api.MemoryPolicy(strategy="cards", write="off"),
            on_trace=events.append,
            **self.scope,
        )
        [trace] = [e.data for e in events if e.kind == "memory.search"]
        self.assertEqual(len(trace["sources"]), 2)
        self.assertEqual(trace["level"], "L0")
        [result] = [
            m.content
            for m in self.model.complete.await_args.args[0]
            if isinstance(m, api.ToolResult)
        ]
        self.assertIn("琴台楼", result)
        self.assertIn("同会话", result)

    async def test_two_changed_roles_do_not_mix_previous_holders(self):
        project = ("project", "东河")
        for i, (field, verb, person) in enumerate(
            (
                ("经理", "是", "于朵"),
                ("财务", "是", "华珠"),
                ("经理", "已换成", "杜星"),
                ("财务", "已换成", "蒲言"),
            )
        ):
            await self.record(
                f"s{i}",
                f"东河项目的{field}{verb}{person}。",
                project,
                ("person", person),
            )
        prior = await self.ask("东河项目的上一任经理是谁？")
        self.assertIn("于朵", prior)
        for name in ("华珠", "杜星", "蒲言"):
            self.assertNotIn(name, prior)

    async def test_generic_project_pronoun_cannot_become_an_identity(self):
        for i, text in enumerate(
            (
                "这个项目的主管是程亮。",
                "如果本地项目的主管是程亮。",
                "我们项目的主管是程亮。",
            )
        ):
            await self.record(f"s{i}", text, ("person", "程亮"))
        for s in (await self.view()).sessions:
            for c in s.cards:
                self.assertEqual(c.entities, (("person", "程亮"),))

    async def test_grouped_assignments_survive_a_move_and_an_omitted_project_tag(self):
        lead, tester = ("person", "黎方"), ("person", "晏文")
        await self.record(
            "roles",
            ["千泉项目的负责人是黎方。", "千泉项目的测试员是晏文。"],
            lead,
            tester,
        )
        await self.record(
            "rooms",
            ["黎方的办公室在水心楼。", "晏文的办公室在金塘楼。"],
            lead,
            tester,
            ("place", "水心楼"),
            ("place", "金塘楼"),
        )
        await self.record(
            "moved", "黎方的办公室已经搬到了百草楼。", lead, ("place", "百草楼")
        )
        for question, expected, omitted in (
            ("黎方现在在哪栋楼办公？", "百草楼", ["水心楼", "金塘楼"]),
            ("黎方搬迁前的办公室在哪栋楼？", "水心楼", ["百草楼", "金塘楼"]),
            (
                "千泉项目的负责人现在在哪栋楼办公？",
                "百草楼",
                ["水心楼", "金塘楼", "晏文"],
            ),
            ("千泉项目的测试员在哪栋楼办公？", "金塘楼", ["水心楼", "百草楼", "黎方"]),
        ):
            for k in (1, 8):
                with self.subTest(question=question, k=k):
                    text = await self.ask(question, recall_limit=k)
                    self.assertIn(expected, text)
                    for word in omitted:
                        self.assertNotIn(word, text)
        view = await self.view()
        roles = next(s for s in view.sessions if s.session_id == "roles")
        self.assertEqual(
            [s.relation for c in roles.cards for s in c.evidence],
            [("千泉项目", "负责人", "黎方"), ("千泉项目", "测试员", "晏文")],
        )

    async def test_grouped_record_has_no_automatic_winner_without_a_change(self):
        owner = ("person", "袁墨")
        for sid, venue in (("first", "新风楼"), ("second", "环岛楼")):
            await self.record(
                sid,
                [f"袁墨的办公室在{venue}。", "这里离车站很近。"],
                owner,
                ("place", venue),
            )
        both = await self.ask("袁墨的办公室在哪里？")
        self.assertIn("新风楼", both)
        self.assertIn("环岛楼", both)

    async def test_multiple_grouped_assignments_compared_by_subject_and_field(self):
        project = ("project", "白汀")
        await self.record(
            "team",
            ["白汀项目的负责人是青蓝。", "白汀项目的校对员是姜文。"],
            project,
            ("person", "青蓝"),
            ("person", "姜文"),
        )
        await self.record(
            "reassigned",
            ["白汀项目的负责人已换成沈菲。", "白汀项目的校对员已换成侯文。"],
            project,
            ("person", "沈菲"),
            ("person", "侯文"),
        )
        now = await self.ask("白汀项目的负责人是谁？", recall_limit=1)
        self.assertIn("沈菲", now)
        self.assertNotIn("侯文", now)
        self.assertNotIn("青蓝", now)
        before = await self.ask("白汀项目的上一任校对员是谁？", recall_limit=1)
        self.assertIn("姜文", before)
        self.assertNotIn("侯文", before)
        self.assertNotIn("青蓝", before)

    async def test_english_total_is_not_a_future_goal_or_somebody_elses_count(self):
        await self.record("early", "I currently have three fountain pens.")
        await self.record("now", "I now own five fountain pens.")
        await self.record("future", "By May I will have seven fountain pens.")
        await self.record("peer", "My colleague has sixteen fountain pens.")
        current = await self.ask("How many fountain pens do I currently own?")
        self.assertIn("five fountain pens", current)
        for wrong in ("three", "seven", "sixteen"):
            self.assertNotIn(wrong + " fountain pens", current)
        prior = await self.ask("How many fountain pens did I previously own?")
        self.assertIn("three fountain pens", prior)
        self.assertNotIn("five fountain pens", prior)

    async def test_change_of_venue_is_scoped_to_the_right_event_and_project(self):
        project = ("project", "北桐")
        await self.record(
            "start",
            ["北桐项目的冬季市集原定在大礼堂。", "会场需要维修。"],
            project,
            ("place", "大礼堂"),
            kind="event",
        )
        await self.record(
            "spring",
            "北桐项目的春季市集已经改到新月园。",
            project,
            ("place", "新月园"),
            kind="event",
        )
        await self.record(
            "update",
            ["收到正式通知了。", "北桐项目的冬季市集已经改到迎风馆。"],
            project,
            ("place", "迎风馆"),
            kind="event",
        )
        sent = await self.ask("北桐项目的冬季市集改到哪里了？")
        self.assertIn("迎风馆", sent)
        self.assertNotIn("大礼堂", sent)
        self.assertNotIn("新月园", sent)

    async def test_moving_one_item_leaves_others_and_the_old_location_queryable(self):
        await self.record(
            "old",
            ["我的球拍平时放在北阳台。", "我姐姐叶和的球拍放在地下室。"],
            ("person", "叶和"),
            ("place", "北阳台"),
            ("place", "地下室"),
        )
        await self.record(
            "move",
            "我的球拍已经从北阳台挪到了玄关的蓝柜。",
            ("place", "玄关"),
            kind="event",
        )
        await self.record("other", "叶和的球拍还在地下室。", ("person", "叶和"))
        await self.record("plan", "我打算把球拍移到储物间。", kind="plan")
        sent = await self.ask("我的球拍现在放在哪里？")
        self.assertIn("玄关的蓝柜", sent)
        for unrelated in ("平时放在北阳台", "地下室", "储物间"):
            self.assertNotIn(unrelated, sent)
        before = await self.ask("我的球拍原来放在哪儿？")
        self.assertIn("平时放在北阳台", before)
        self.assertNotIn("蓝柜", before)
        self.assertNotIn("地下室", before)
        self.assertIn("地下室", await self.ask("叶和的球拍在哪里？"))

    async def test_totals_in_mixed_cards_do_not_retire_unrelated_details(self):
        await self.record(
            "winter",
            ["我现在有两支钢笔，一黑一蓝。", "蓝色钢笔的笔帽上刻着麦穗。"],
        )
        await self.record(
            "spring", ["我刚买了一支白色的，现在一共有三支钢笔。", "打算周末练字。"]
        )
        await self.record("friend", "我朋友有八支钢笔。")
        for limit in (1, 8):
            current = await self.ask("我现在有几支钢笔？", recall_limit=limit)
            self.assertIn("三支钢笔", current)
            self.assertNotIn("两支钢笔", current)
            self.assertNotIn("八支钢笔", current)
            self.assertNotIn("周末练字", current)
        before = await self.ask("我以前有几支钢笔？")
        self.assertIn("两支钢笔", before)
        self.assertNotIn("三支钢笔", before)
        self.assertIn("麦穗", await self.ask("蓝色钢笔的笔帽上刻了什么？"))
        self.assertEqual(len((await self.view()).sessions), 3)

    async def test_a_placeholder_name_cannot_replace_a_real_person(self):
        await self.record(
            "a", "秋水项目的负责人是风澄。", ("project", "秋水"), ("person", "风澄")
        )
        await self.record(
            "b", "秋水项目的负责人已换成待定。", ("project", "秋水"), ("person", "待定")
        )
        state = await self.view()
        self.assertTrue(
            any("风澄" in c.memory.content for s in state.sessions for c in s.cards)
        )
        [unknown] = [
            c for s in state.sessions for c in s.cards if "待定" in c.memory.content
        ]
        self.assertIsNone(unknown.evidence[0].relation)
        self.assertNotIn(("person", "待定"), unknown.evidence[0].entities)

    async def test_a_current_name_does_not_prove_a_predecessor(self):
        await self.record(
            "a", "秋水项目的负责人是风澄。", ("project", "秋水"), ("person", "风澄")
        )
        sent = await self.ask("秋水项目的上一任负责人是谁？")
        self.assertNotIn("风澄", sent)

    async def test_change_does_not_retire_other_subjects_or_different_roles(self):
        project = ("project", "萤光")
        await self.record(
            "lead", "萤光项目的负责人是江澄。", project, ("person", "江澄")
        )
        await self.record(
            "editor", "萤光项目的校对员是叶和。", project, ("person", "叶和")
        )
        await self.record(
            "other",
            "萤光的负责人是余凌。",
            ("organization", "萤光"),
            ("person", "余凌"),
        )
        await self.record(
            "new", "萤光项目的负责人已变更为曾诺。", project, ("person", "曾诺")
        )
        active = {
            c.memory.content for s in (await self.view()).sessions for c in s.cards
        }
        self.assertEqual(
            active,
            {
                "萤光项目的校对员是叶和。",
                "萤光的负责人是余凌。",
                "萤光项目的负责人已变更为曾诺。",
            },
        )

    async def test_update_comparison_never_returns_half_a_pair_or_a_withdrawn_link(
        self,
    ):
        person = ("person", "舒芒")
        await self.record("old", "舒芒的办公室在花叶楼。", person, ("place", "花叶楼"))
        await self.record(
            "new", "舒芒的办公室已搬到秋阳楼。", person, ("place", "秋阳楼")
        )
        corrected = (await self.view()).sessions[0].cards[0].memory
        await self.record(
            "fix", "更正，舒芒的办公室在金枫楼。", person, ("place", "金枫楼")
        )
        query = "舒芒的办公室从哪儿搬到哪儿？"
        sent = await self.ask(query, max_sources=1)
        self.assertNotIn("花叶楼", sent)
        self.assertNotIn("金枫楼", sent)
        with api.open_state(self.home) as db:
            engine = api.MemoryEngine(
                db, self.home, self.root, "inspect", self.policy, now=self.clock
            )
            engine.prepare(query)
            self.assertIn("花叶楼", str(engine.references()))
            engine.store.archive(corrected.id, corrected.version)
            self.assertNotIn("花叶楼", str(engine.references()))

    async def test_change_is_shared_by_multi_hop_and_time_specific_lookups(self):
        person = ("person", "Mira")
        await self.record(
            "owner", "Project Finch's designer is Mira.", ("project", "Finch"), person
        )
        await self.record(
            "old", "Mira's office is in River Hall.", person, ("place", "River Hall")
        )
        self.now += 86400
        await self.record(
            "new",
            "Mira's office has moved to Glen Hall.",
            person,
            ("place", "Glen Hall"),
        )
        sent = await self.ask(
            "Where is the office of the designer of Project Finch?", recall_limit=1
        )
        self.assertIn("Mira", sent)
        self.assertIn("Glen Hall", sent)
        self.assertNotIn("River Hall", sent)
        sent = await self.ask("Where was Mira's office before the move?")
        self.assertIn("River Hall", sent)
        self.assertNotIn("Glen Hall", sent)

    async def test_conditional_move_stays_out_of_the_office_chain(self):
        person = ("person", "程砚")
        await self.record("lead", "花屿项目的统筹是程砚。", ("project", "花屿"), person)
        await self.record(
            "office", "程砚的办公室在梧桐楼。", person, ("place", "梧桐楼")
        )
        for i, suffix in enumerate(
            ("可能搬到", "未搬到", "打算搬到", "临时搬到", "将于明年搬到")
        ):
            await self.record(
                f"maybe{i}",
                f"程砚的办公室{suffix}松柏楼。",
                person,
                ("place", "松柏楼"),
            )
        sent = await self.ask("花屿项目的统筹现在在哪里办公？", recall_limit=1)
        self.assertIn("梧桐楼", sent)
        self.assertNotIn("松柏楼", sent)

    async def test_confirmed_assignment_is_protected_from_an_automatic_move(self):
        person = ("person", "程砚")
        await self.record(
            "office", "程砚的办公室在梧桐楼。", person, ("place", "梧桐楼")
        )
        prior = (await self.view()).sessions[0].cards[0].memory
        with api.open_state(self.home) as db:
            store = api.AtomicStore(db, self.root, "edit", now=self.clock)
            store.rate(prior.id, prior.version, confirm=True)
        await self.record(
            "move", "程砚的办公室已搬至松柏楼。", person, ("place", "松柏楼")
        )
        [current] = [card for s in (await self.view()).sessions for card in s.cards]
        self.assertEqual(current.memory.id, prior.id)
        self.assertNotIn("松柏楼", await self.ask("程砚的办公室在哪儿？"))

    async def test_correction_of_a_move_is_never_a_historical_stop(self):
        person = ("person", "文舒")
        for sid, text, place in (
            ("one", "文舒的办公室在赤云楼。", "赤云楼"),
            ("two", "文舒的办公室已迁至流霞楼。", "流霞楼"),
            ("check", "更正，文舒的办公室在烟雨楼。", "烟雨楼"),
        ):
            self.now += 86400
            await self.record(
                sid,
                text,
                person,
                ("place", place),
                roles=["correction" if sid == "check" else "fact"],
                subject="办公室",
            )
        state = await self.view()
        [card] = [card for session in state.sessions for card in session.cards]
        self.assertEqual(card.evidence[0].relation, ("文舒", "办公室", "烟雨楼"))
        with api.open_state(self.home) as db:
            store = api.AtomicStore(db, self.root, "check", now=self.clock)
            self.assertIn("更正", api.automatic_changes(store, self.policy))
        sent = await self.ask("文舒的办公室从哪里搬到了哪里？")
        self.assertIn("赤云楼", sent)
        self.assertIn("烟雨楼", sent)
        self.assertNotIn("流霞楼", sent)

    async def test_one_update_supports_previous_current_and_change_questions(self):
        project = ("project", "落霞")
        await self.record("a", "落霞项目的负责人是尹山。", project, ("person", "尹山"))
        self.now += 86400 * 30
        await self.record(
            "b", "落霞项目的负责人已经换成江澄。", project, ("person", "江澄")
        )
        for question, included, excluded in (
            ("落霞项目的负责人是谁？", "江澄", "尹山"),
            ("之前提到的落霞项目现在的负责人是谁？", "江澄", "尹山"),
            ("落霞项目的上一任负责人是谁？", "尹山", "江澄"),
            ("落霞项目换负责人前是谁在负责？", "尹山", "江澄"),
            ("落霞项目的负责人原来是谁？", "尹山", "江澄"),
            ("2027年1月26日落霞项目的负责人是谁？", "尹山", "江澄"),
        ):
            with self.subTest(question):
                sent = await self.ask(question, recall_limit=1)
                self.assertIn(included, sent)
                self.assertNotIn(excluded, sent)
        sent = await self.ask("落霞项目的负责人从谁换成了谁？", recall_limit=1)
        self.assertIn("尹山", sent)
        self.assertIn("江澄", sent)
        self.assertLess(sent.index("尹山"), sent.index("江澄"))

    async def test_explicit_move_has_one_current_value_and_a_reversible_history(self):
        person = ("person", "程砚")
        await self.record(
            "spring", "程砚的办公室在梧桐楼。", person, ("place", "梧桐楼")
        )
        self.now += 86400 * 30
        await self.record(
            "summer", "程砚的办公室现在搬到了松柏楼。", person, ("place", "松柏楼")
        )
        for limit in (1, 8):
            sent = await self.ask("程砚现在在哪栋楼办公？", recall_limit=limit)
            self.assertIn("松柏楼", sent)
            self.assertNotIn("梧桐楼", sent)
        [current] = [card for s in (await self.view()).sessions for card in s.cards]
        self.assertEqual(current.evidence[0].relation, ("程砚", "办公室", "松柏楼"))
        with api.open_state(self.home) as db:
            store = api.AtomicStore(db, self.root, "undo", now=self.clock)
            self.assertIn("更新", api.automatic_changes(store, self.policy))
            api.undo_automatic(store, self.policy)
        sent = await self.ask("程砚现在在哪栋楼办公？")
        self.assertIn("梧桐楼", sent)
        self.assertNotIn("松柏楼", sent)
