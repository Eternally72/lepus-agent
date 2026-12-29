"""Disambiguate people describing the same activity across independent sessions."""

import json

from lepus_agent import api
from tests.session_case import SessionCase


class SubjectScopeTests(SessionCase):
    async def search(self, question: str) -> str:
        self.model.complete.side_effect = [
            api.AssistantMessage(
                tool_calls=(
                    api.ToolCall(
                        "find", "memory_search", json.dumps({"query": question})
                    ),
                )
            ),
            api.AssistantMessage("已核对"),
        ]
        await self.ask("查一下登记的地点")
        self.model.complete.side_effect = None
        (result,) = [
            m.content
            for m in self.model.complete.await_args.args[0]
            if isinstance(m, api.ToolResult)
        ]
        return result

    async def test_unstructured_locations_are_bound_to_their_own_actor(self):
        for person, place in [("沈秋", "蓝桥剧场"), ("苏雅", "闻涛剧场")]:
            await self.record(
                person, f"{person}在{place}排练。", ("person", person), ("place", place)
            )
        direct = await self.ask("沈秋在哪里排练？")
        self.assertIn("蓝桥剧场", direct)
        self.assertNotIn("闻涛剧场", direct)
        searched = await self.search("沈秋在哪里排练？")
        self.assertIn("蓝桥剧场", searched)
        self.assertNotIn("闻涛剧场", searched)
        comparison = await self.ask("沈秋和苏雅分别在哪里排练？")
        self.assertIn("蓝桥剧场", comparison)
        self.assertIn("闻涛剧场", comparison)

    async def test_action_inside_a_question_does_not_become_a_person_name(self):
        await self.record(
            "places",
            ["罗宁的培训地点在柳絮堂。", "贺林的培训地点在月桂堂。"],
            ("person", "罗宁"),
            ("person", "贺林"),
            ("place", "柳絮堂"),
            ("place", "月桂堂"),
        )
        question = "贺林去培训的地点是哪里？"
        for answer in (await self.ask(question), await self.search(question)):
            self.assertIn("贺林的培训地点在月桂堂", answer)
            self.assertNotIn("柳絮堂", answer)
        self.assertNotIn("月桂堂", await self.ask("贺林去演出的地点是哪里？"))

    async def test_named_activity_can_match_without_a_where_keyword(self):
        for person, place in [("Eva", "Harbor Studio"), ("Luke", "Juniper Studio")]:
            await self.record(
                person,
                f"{person} practices piano at {place}.",
                ("person", person),
                ("place", place),
            )
        answer = await self.ask("Which studio does Luke use for piano practice?")
        self.assertIn("Juniper Studio", answer)
        self.assertNotIn("Harbor Studio", answer)

    async def test_a_generic_address_cannot_justify_an_unrelated_activity(self):
        await self.record(
            "address", "季林的地址在桂海楼。", ("person", "季林"), ("place", "桂海楼")
        )
        answer = await self.ask("季林去办理签证的地址在哪里？")
        self.assertNotIn("桂海楼", answer)

    async def test_schedules_without_entity_labels_keep_their_own_day(self):
        await self.record("east", "东塘市集定在2027年6月13日。")
        await self.record("west", "西湾市集定在2027年6月20日。")
        for text in (
            await self.ask("东塘市集是哪天？"),
            await self.search("东塘市集什么时候举办？"),
        ):
            self.assertIn("东塘市集定在2027年6月13日", text)
            self.assertNotIn("西湾市集", text)
        for query in ("东塘市集和西湾市集分别是哪天？", "市集是哪天？"):
            both = await self.ask(query)
            self.assertIn("东塘市集", both)
            self.assertIn("西湾市集", both)

    async def test_untyped_dates_keep_both_titles_in_an_english_comparison(self):
        await self.record("red", "Red Workshop is on 2027-08-15.")
        await self.record("blue", "Blue Workshop is on 2027-08-23.")
        result = await self.ask("When is Blue Workshop?")
        self.assertIn("2027-08-23", result)
        self.assertNotIn("2027-08-15", result)
        combined = await self.search("When are Blue Workshop and Red Workshop?")
        self.assertIn("2027-08-23", combined)
        self.assertIn("2027-08-15", combined)

    async def test_named_date_keeps_joint_ranges_and_repeated_sessions(self):
        await self.record("one", "湖畔展会定于2027年7月5日。")
        await self.record("two", "湖畔展会定于2028年7月7日。")
        await self.record("mixed", "湖畔展会和东区展会定于2029年7月8日。")
        await self.record("period", "湖畔展会定于2030年7月5日至2030年7月8日。")
        result = await self.ask("湖畔展会什么时候举办？")
        for year in range(2027, 2031):
            self.assertIn(f"{year}年", result)

    async def test_parallel_activity_remains_available_to_a_different_question(self):
        await self.record(
            "a",
            "Tara works at Birch House.",
            ("person", "Tara"),
            ("place", "Birch House"),
        )
        await self.record(
            "b",
            "Jean works at Finch Hall.",
            ("person", "Jean"),
            ("place", "Finch Hall"),
        )
        await self.record(
            "c",
            "Birch House is in Boston.",
            ("place", "Birch House"),
            ("place", "Boston"),
        )
        direct = await self.ask("What is the address where Tara works?")
        self.assertIn("Birch House", direct)
        self.assertNotIn("Finch Hall", direct)
        named = await self.ask("Where do Tara and Jean work?")
        self.assertIn("Birch House", named)
        self.assertIn("Finch Hall", named)
        self.assertIn("Boston", await self.ask("Where is Birch House?"))

    async def test_qualifications_and_joint_evidence_stay_with_the_activity(self):
        await self.record(
            "team",
            "乔林和宋雨在临水剧场排练。",
            ("person", "乔林"),
            ("person", "宋雨"),
            ("place", "临水剧场"),
        )
        await self.record(
            "proposal",
            "乔林可能在临江剧场排练，但尚未确定。",
            ("person", "乔林"),
            ("place", "临江剧场"),
        )
        answer = await self.ask("乔林在哪里排练？")
        self.assertIn("乔林和宋雨在临水剧场排练", answer)
        if "临江剧场" in answer:
            self.assertIn("可能在临江剧场排练，但尚未确定", answer)

    async def test_one_named_activity_scopes_both_direct_recall_and_tool_search(self):
        for name, old, new in [
            ("宋嘉", "秋辉楼", "北亭楼"),
            ("王媛", "西棠楼", "云棠楼"),
            ("周闻", "湖宁楼", "西宁楼"),
        ]:
            person = ("person", name)
            await self.record(old, f"{name}的办公室在{old}。", person, ("place", old))
            await self.record(
                new, f"{name}的办公室已经搬到了{new}。", person, ("place", new)
            )
        question = "宋嘉现在在哪栋楼办公？"
        automatic = await self.ask(question)
        result = await self.search(question)
        for channel, text in (("prompt", automatic), ("tool", result)):
            with self.subTest(channel=channel):
                self.assertIn("北亭楼", text)
                for other in ("秋辉楼", "云棠楼", "西宁楼"):
                    self.assertNotIn(other, text)

    async def test_activity_lookup_keeps_the_owners_in_a_comparison(self):
        for name, place in [("苏晴", "蓝湖馆"), ("林海", "绿柳馆")]:
            await self.record(
                name,
                f"{name}的上课地点在{place}。",
                ("person", name),
                ("place", place),
            )
        both = await self.ask("苏晴和林海分别在哪里上课？")
        self.assertIn("蓝湖馆", both)
        self.assertIn("绿柳馆", both)
        one = await self.ask("苏晴在哪里上课？")
        self.assertIn("蓝湖馆", one)
        self.assertNotIn("绿柳馆", one)

    async def test_a_broad_keyword_search_can_still_list_multiple_owners(self):
        for person, place in [("宋嘉", "北亭楼"), ("王媛", "云棠楼")]:
            await self.record(
                person,
                f"{person}的办公室在{place}。",
                ("person", person),
                ("place", place),
            )
        result = await self.search("办公室")
        self.assertIn("北亭楼", result)
        self.assertIn("云棠楼", result)
        self.assertIn("词法排名", result)
