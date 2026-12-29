"""Attribute a choice to its speaker and a correction to its original project."""

from tests.session_case import SessionCase


class AttributionTests(SessionCase):
    async def test_explicit_rationale_corrects_one_clause_without_erasing_the_rest(
        self,
    ):
        project = ("project", "萤川")
        await self.record(
            "first",
            ["萤川项目用 Helix 改稿，这是我自己选的。", "校对前会生成一份电子校样。"],
            project,
            kind="experience",
        )
        await self.record(
            "next",
            [
                "上次说的原因错了。",
                "萤川项目用 Helix 不是我自己选的，是团队统一要求的。",
            ],
            project,
            roles=["context", "correction"],
        )
        await self.record(
            "other", "栖鹭项目用 Helix 是因为价格合适。", ("project", "栖鹭")
        )
        for question in (
            "萤川项目为什么用了 Helix？",
            "萤川项目用 Helix 是我的个人偏好吗？",
        ):
            for limit in (1, 8):
                with self.subTest(question=question, limit=limit):
                    result = await self.ask(question, recall_limit=limit)
                    self.assertIn("团队统一要求", result)
                    self.assertNotIn("这是我自己选的", result)
                    self.assertNotIn("价格合适", result)
                    self.assertNotIn("校样", result)
        self.assertIn("校样", await self.ask("校对前会生成什么？"))
        self.assertIn("价格合适", await self.ask("栖鹭项目为什么用了 Helix？"))

    async def test_first_person_question_is_bound_to_the_action_in_the_same_sentence(
        self,
    ):
        await self.record(
            "hobby",
            [
                "我姐姐最喜欢画风景。",
                "我本人不画静物，我一直喜欢画猫咪。",
                "我喜欢听室内乐。",
            ],
            kind="preference",
            roles=["context", "preference", "preference"],
        )
        await self.record("friend", "朋友以为我喜欢画火车。")
        await self.record("other", "小李一直喜欢画大象。")
        own = await self.ask("我平时喜欢画什么？")
        self.assertIn("喜欢画猫咪", own)
        for wrong in ("风景", "室内乐", "火车", "大象"):
            self.assertNotIn(wrong, own)
        self.assertIn("大象", await self.ask("小李平时喜欢画什么？"))

    async def test_a_later_reason_is_not_replaced_by_an_old_correction(self):
        await self.record("a", "青杉项目用 Piper 不是我自己选的，是公司要求的。")
        await self.record("b", "青杉项目用 Piper 是因为兼容性好。")
        await self.record("c", "青杉项目用 PiperX 不是我自己选的，是部门要求的。")
        self.assertIn("兼容性好", await self.ask("青杉项目为什么用 Piper？"))

    async def test_new_denial_and_other_preferences_are_not_silenced(self):
        await self.record("a", "我喜欢吃草莓。", kind="preference")
        await self.record("b", "我喜欢吃香蕉。", kind="preference")
        both = await self.ask("我喜欢吃什么？")
        self.assertIn("草莓", both)
        self.assertIn("香蕉", both)
        await self.record("c", "我现在不再喜欢吃香蕉了。", kind="preference")
        self.assertIn("不再喜欢吃香蕉", await self.ask("我喜欢吃什么？"))
