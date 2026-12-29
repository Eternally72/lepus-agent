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
