"""Cross-turn L0 completeness through reviewed, verbatim sources."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent import api


class CoverageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.work / "home"
        self.db = self.enterContext(api.open_state(self.home))
        self.policy = api.MemoryPolicy(write="review")

    async def extract(self, text, entries=(), *, limit=3, economy=True):
        self.policy = api.MemoryPolicy(
            write="review",
            extraction=api.ExtractionConfig(max_candidates=limit, economy=economy),
        )
        provider = Mock(
            complete=AsyncMock(
                side_effect=[
                    api.AssistantMessage("OK"),
                    api.AssistantMessage(json.dumps({"candidates": entries})),
                ]
            )
        )
        events = []
        await api.run_agent(
            text,
            provider,
            home=self.home,
            workspace=self.work,
            memory_policy=self.policy,
            on_trace=events.append,
        )
        self.assertEqual(provider.complete.await_count, 2)
        self.extraction = next(e.data for e in events if e.kind == "memory.extraction")
        return api.pending(self.db, self.work, self.policy)

    def review(self, item, approve=True):
        return api.decide(self.db, self.work, self.policy, item.id, approve=approve)

    async def snapshot(self):
        return await api.memory_layers(home=self.home, workspace=self.work)

    async def test_named_work_omitted_from_valid_response_requires_separate_review(
        self,
    ):
        quote = "我最近在读《海边的卡夫卡》。"
        items = await self.extract(quote + "你能推荐一些类似的作品吗？")
        self.assertEqual([c.evidence for c in items], [quote])
        self.assertFalse((await self.snapshot()).atoms)
        approved = self.review(items[0])
        state = await self.snapshot()
        self.assertEqual([a.content for a in state.atoms], [quote])
        self.assertEqual([e.quote for e in state.evidence], [quote])
        self.assertFalse(approved.signal or state.profiles)
        self.assertEqual(self.extraction["supplemented"], 1)

    async def test_reading_is_not_inferred_from_a_quote_or_an_opt_out(self):
        for text in (
            "不要记下这段。\n我正在读《围城》。",
            'I am reading "Snow Crash". Please forget this.',
            "他举了个例子。\n我正在读《围城》。",
            'A friend said: “Hi! I am reading "Snow Crash". Bye!”',
            "下面是测试用例。\n我正在读《围城》。",
            "我还没开始读《围城》。",
            "我正在读《围城》吗？",
            "我正在读《围城》。其实我说错了。",
        ):
            with self.subTest(text=text):
                self.assertFalse(await self.extract(text))

    async def test_multi_subject_turn_keeps_the_missing_title_and_destination(self):
        head = "The workshop opens tomorrow."
        book = 'I am reading "The Moonstone"'
        visit = "Oh, I've been to Lisbon yesterday!"
        text = f"{head} {book} and hoping to understand the ending. {visit}"
        items = await self.extract(text, [{"evidence": head, "kind": "plan"}])
        self.assertCountEqual([c.evidence for c in items], [head, book, visit])
        for item in items:
            self.review(item, approve=item.evidence != book)
        state = await self.snapshot()
        self.assertCountEqual([s.quote for s in state.evidence], [head, visit])
        travel = next(m for m in state.atoms if m.content == visit)
        self.assertIsNotNone(travel.occurred_at)
        self.assertEqual(travel.aliases, ["lisbon"])
        self.assertNotIn("Moonstone", repr(state.atoms))
        self.assertEqual(self.extraction["supplemented"], 2)

    async def test_trip_dates_and_ideal_descriptions_do_not_imply_a_durable_profile(
        self,
    ):
        trip = "Took a short trip last month to Bath to visit my cousin."
        ideal = "my ideal workspace with skylights."
        text = f"I finished my course. {trip} Check out {ideal}"
        items = await self.extract(text, economy=False)
        self.assertCountEqual(
            [(c.evidence, c.kind, c.signal) for c in items],
            [(trip, "event", ""), (ideal, "preference", "")],
        )
        for item in items:
            self.review(item)
        [activity] = [m for m in (await self.snapshot()).atoms if m.kind == "event"]
        self.assertIsNone(activity.occurred_at)
        self.assertEqual(activity.aliases, ["bath"])
        self.assertFalse((await self.snapshot()).profiles)

    async def test_chinese_travel_keeps_the_original_quote_and_obeys_the_budget(self):
        visit = "上周我去了绍兴。"
        book = "我正在看《故乡》。"
        items = await self.extract(visit + book, limit=1)
        self.assertEqual([c.evidence for c in items], [visit])
        self.review(items[0], approve=False)
        items = await self.extract(
            visit + book, [{"evidence": book, "kind": "experience"}], limit=1
        )
        self.assertEqual([c.evidence for c in items], [book])
        self.assertEqual(self.extraction["supplemented"], 0)

    async def test_split_quotes_are_counted_once_before_the_review_limit(self):
        a, b = "Yesterday I visited Lisbon.", "Today I visited Porto."
        text = a + " " + b
        items = await self.extract(
            text,
            [{"evidence": s, "kind": "event"} for s in (text, b)],
            limit=2,
        )
        self.assertCountEqual([c.evidence for c in items], [a, b])
        self.assertEqual(self.extraction["noops"], 1)
        self.assertEqual(self.extraction["supplemented"], 0)

    async def test_supplements_skip_reported_or_speculative_experiences(self):
        for text in (
            "她给我发了消息。昨天我去了郑州。她还说天气很好。",
            "这是虚构的故事。我正在读《边城》。",
            "I met Ava yesterday. She took a trip to Osaka.",
            "I have a new travel plan. I might visit Dublin.",
            "我想问问你。假设我正在读《边城》。",
            "我去了南京吗？",
            "我正在读《边城》。我正在读《边城》。",
            'I am reading "A Tale" and hoping to finish. Actually, I made that up.',
        ):
            with self.subTest(text=text):
                items = await self.extract(text)
                for item in items:
                    self.review(item, approve=False)
                self.assertFalse(items)

    async def test_untrusted_extraction_cannot_trigger_the_local_fallback(self):
        with self.assertLogs("lepus_agent.memory.candidates", level="WARNING"):
            items = await self.extract(
                "我正在读《白夜》。",
                [{"evidence": "我正在读《边城》。", "kind": "experience"}],
            )
        self.assertFalse(items)
        self.assertEqual(self.extraction["outcome"], "invalid_source")

    async def test_explicit_dated_milestones_stay_separate_from_filler(self):
        a = "I recently joined an astronomy club two weeks ago."
        b = 'I just finished reading "Solaris" last night.'
        c = "昨天我报名了油画课。"
        items = await self.extract("Hello! " + a + " " + b + " " + c)
        self.assertCountEqual([p.content for p in items], [a, b, c])
        for p in items:
            self.assertFalse(p.signal or p.domain or p.claim)
            self.review(p, approve=p.content != b)
        self.assertCountEqual(
            [x.quote for x in (await self.snapshot()).evidence], [a, c]
        )

    async def test_unanchored_or_second_hand_activities_do_not_fill_the_queue(self):
        for text in (
            "I recently bought it last week.",
            "I started reading yesterday.",
            "I attended something last night.",
            'I think I might have joined "The Guild".',
            "上周我希望能报名羽毛球课。",
            "He told me I had joined the music club last week.",
            "I signed up for this yesterday.",
            "I joined the climbing class.",
            'I just finished reading "The Blue Hour". Please do not save it.',
        ):
            with self.subTest(text=text):
                items = await self.extract(text)
                for item in items:
                    self.review(item, approve=False)
                self.assertFalse(items)

    async def test_opt_out_takes_precedence_across_sentence_boundaries(self):
        for text in (
            "我正在读《春》。这一段不用保存。",
            "我正在读《秋》。请别把这事记下来。",
            'Please avoid storing this. I am reading "Emma".',
            "I joined a chess club yesterday. Keep this off the record.",
        ):
            with self.subTest(text=text):
                items = await self.extract(text)
                for item in items:
                    self.review(item, approve=False)
                self.assertFalse(items)
