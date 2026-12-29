"""Optional local paraphrase search must never load a procedure automatically."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch

from lepus_agent import api
from lepus_agent.memory.embedding import REVISION
from lepus_agent.skills import SkillRegistry, similarity
from lepus_agent.skills.drafting import build_document

PROMPT = "请按照之前的办法把晚班没完成的事情列一下，留给下一个人。"
TOPIC = "交接日报"
STEPS = ["列出项目文件", "查看移交清单.md", "列出未结事项"]


class VectorCacheTests(TestCase):
    def test_only_the_last_document_matrix_is_reused_and_order_is_significant(self):
        model = Mock()
        model.encode.side_effect = [
            ("first", [1, 0]),
            ("next", [0, 1]),
            ("last", [0, 1]),
        ]
        path = Path(self.enterContext(TemporaryDirectory()))
        source = build_document("demo", "流程", "要求", STEPS, [], []).source
        texts = [(("敏感项目一",), source), (("敏感项目二",), source)]
        self.assertEqual(similarity._vectors(model, path, texts)[0], "first")
        self.assertEqual(similarity._vectors(model, path, texts.copy())[0], "first")
        self.assertNotIn("敏感项目一", repr(similarity._latest))
        self.assertEqual(similarity._vectors(model, path, texts[::-1])[0], "next")
        self.assertEqual(
            similarity._vectors(model, path, [(("未校验",), "无效"), *texts])[0], "last"
        )
        self.assertEqual(similarity._latest[1][1], [1, 2])
        self.assertEqual(model.encode.call_count, 3)


class SimilarityTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.work / ".lepus"
        self.db = self.enterContext(api.open_state(self.home))
        self.registry = SkillRegistry(self.db, self.home, self.work)
        self.directory = self.home / "models" / REVISION
        self.directory.mkdir(parents=True)
        self.rank = self.enterContext(patch("lepus_agent.skills.similarity._cosines"))
        self.rank.return_value = [0.72]

    def lesson(
        self, name="procedure-shift", *, registry=None, origin="learned", enable=True
    ):
        registry = registry or self.registry
        file = registry.project_dir / name / "SKILL.md"
        file.parent.mkdir(parents=True)
        doc = build_document(
            name,
            f"按约定流程完成{TOPIC}。",
            "有交班任务",
            STEPS,
            ["本地私有约束"],
            ["核对回执"],
            topic=TOPIC,
        )
        file.write_text(doc.source)
        item = registry.register(f"project/{name}", origin=origin)
        if enable:
            registry.set_enabled(item.ref, True, version=1)
        return item

    async def offer(self, prompt=PROMPT, *, activation="auto"):
        provider = Mock(complete=AsyncMock(return_value=api.AssistantMessage("完成")))
        await api.run_agent(
            prompt,
            provider,
            home=self.home,
            workspace=self.work,
            skill_policy=api.SkillPolicy(activation=activation),
        )
        provider.complete.assert_awaited_once()
        self.assertNotIn(STEPS[1], provider.complete.await_args.args[0][0].content)
        tools = provider.complete.await_args.kwargs["tools"]
        return next((t for t in tools if t.name == "skill_view"), None)

    async def test_only_confirmed_local_lessons_and_just_the_summary(self):
        self.lesson("disabled", enable=False)
        self.lesson("manual", origin="user")
        self.lesson("external", origin="imported")
        self.lesson(
            "other", registry=SkillRegistry(self.db, self.home, self.work / "other")
        )
        self.assertIsNone(await self.offer())
        self.rank.assert_not_called()
        item = self.lesson()
        selector = await self.offer()
        self.assertEqual(selector.parameters["properties"]["ref"]["enum"], [item.ref])
        self.assertIn(TOPIC, selector.description)
        self.assertNotIn(STEPS[1], selector.description)
        self.rank.assert_called_once()
        self.assertEqual(self.rank.call_args.args[1], PROMPT)
        [lesson] = self.rank.call_args.args[2]
        self.assertEqual(similarity._view(lesson), "\n".join([TOPIC, *STEPS]))

    async def test_local_search_never_overrides_lexical_consent_or_explicit_settings(
        self,
    ):
        self.lesson()
        for mode in ("off", "explicit"):
            self.assertIsNone(await self.offer(activation=mode))
        for prompt in (
            "别用交接日报",
            "什么是交接日报？",
            "Please translate 交接日报",
            "请把「交接日报」这个词加粗",
        ):
            self.assertIsNone(await self.offer(prompt))
        self.assertIsNotNone(await self.offer("请按交接日报来做"))
        self.directory.rmdir()
        self.assertIsNone(await self.offer())
        self.rank.assert_not_called()

    async def test_disable_during_inference_cannot_expose_a_stale_choice(self):
        item = self.lesson()
        start, finish = Event(), Event()

        def pause(*args):
            start.set()
            if not finish.wait(5):
                raise RuntimeError("inference was blocked")
            return [0.82]

        self.rank.side_effect = pause
        task = asyncio.create_task(self.offer())
        try:
            self.assertTrue(await asyncio.to_thread(start.wait, 3))
            self.registry.set_enabled(item.ref, False, version=1)
        finally:
            finish.set()
        self.assertIsNone(await task)

    async def test_low_scores_invalid_values_and_missing_runtime_degrade_locally(self):
        self.lesson()
        self.rank.side_effect = [
            [0.1],
            [float("nan")],
            [float("inf")],
            RuntimeError("no backend"),
        ]
        for _ in range(4):
            self.assertIsNone(await self.offer())
        self.assertEqual(self.rank.call_count, 4)
