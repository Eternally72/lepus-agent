"""Independent records retain their scope, date and source during retrieval."""

import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent import api


def instant(day):
    return datetime.fromisoformat(day).timestamp()


class MemoryFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.work / "state"
        self.db = self.enterContext(api.open_state(self.home))
        self.day = "2026-11-09T10:00"
        self.store = api.AtomicStore(self.db, self.work, "manual", now=self.now)

    def now(self):
        return instant(self.day)

    async def ask(self, query, **policy):
        provider = Mock(complete=AsyncMock(return_value=api.AssistantMessage("收到")))
        await api.run_agent(
            query,
            provider,
            home=self.home,
            workspace=self.work,
            now=self.now,
            memory_policy=api.MemoryPolicy(strategy="cards", write="off", **policy),
        )
        self.assertEqual(provider.complete.await_count, 1)
        return "\n".join(
            m.content
            for m in provider.complete.await_args.args[0]
            if m.role == "system"
        )

    def record(self, session, text, **attrs):
        return api.AtomicStore(self.db, self.work, session, now=self.now).record(
            text, **attrs
        )

    async def test_untagged_and_clipped_choices_are_discovered_from_l0(self):
        for name in ("天山", "山海"):
            self.record(
                name,
                f"我在{name}选择 uv 作为依赖管理工具。",
                kind="decision",
                aliases=[name],
            )
        self.assertFalse(api.profiles(self.store, discover=False))
        [p] = api.profiles(self.store)
        self.assertEqual((p.status, p.hint), ("inferred", "不同场景"))
        self.assertFalse(p.active)
        for name in ("金橙", "平原"):
            self.record(
                name,
                f"我在{name}选择 Ruff 作为代码检查工具。",
                kind="decision",
                aliases=[name, "检查"],
            )
        for i in range(10):
            self.record(str(i), f"新版本 {i}", aliases=["检查"])
        profiles = api.profiles(self.store)
        self.assertEqual(
            {x.signal for x in profiles}, {"依赖管理工具=uv", "代码检查工具=Ruff"}
        )
        self.assertIn(p, profiles)

    async def test_signal_cannot_turn_rewordings_of_one_choice_into_a_profile(self):
        for verb in ("选择", "首选"):
            self.record(
                verb,
                f"我在银杏{verb} uv 作为构建工具。",
                kind="decision",
                aliases=["银杏"],
                signal="构建工具=uv",
            )
        self.assertFalse(api.profiles(self.store))
        self.record(
            "second",
            "我在虹桥选择 uv 作为构建工具。",
            kind="decision",
            aliases=["虹桥"],
            signal="构建工具=uv",
        )
        [profile] = api.profiles(self.store)
        self.assertFalse(profile.active)
        self.assertEqual(len({m.aliases[0] for m in profile.sources}), 2)

    async def test_event_question_binds_the_day_on_all_paths_and_recovers_by_date(self):
        self.day = "2026-12-23"
        for event, date in (("打网球", "2026-11-06"), ("去远足", "2026-12-18")):
            self.record(
                event,
                f"上周五我和朋友{event}。",
                kind="event",
                occurred_at=instant(date),
                aliases=["朋友"],
                domain="运动",
            )
        self.record(
            "plan",
            "上周五我和朋友计划打篮球。",
            kind="plan",
            occurred_at=instant("2026-12-18"),
            aliases=["朋友"],
            domain="运动",
        )
        api.declare(self.store, "甜点=提拉米苏")
        for opts in (
            {},
            {"profiles": False, "graph": False},
        ):
            for query in (
                "我上周五和朋友做了什么？",
                "我在 2026 年 12 月 18 日和朋友做了什么？",
                "2026-12-18 发生了什么？",
            ):
                prompt = await self.ask(query, **opts)
                self.assertIn("远足", prompt)
                self.assertIn("2026-12-18", prompt)
                for wrong in ("网球", "篮球", "提拉米苏"):
                    self.assertNotIn(wrong, prompt)
        self.assertNotIn("远足", await self.ask("我昨天和朋友做了什么？"))

    async def test_project_motivation_is_not_another_projects_choice_or_general_profile(
        self,
    ):
        for name in ("银河", "晨曦"):
            self.record(
                name,
                f"我在{name}选择 uv 作为依赖管理工具。",
                kind="decision",
                aliases=[name, "uv"],
            )
        [p] = api.profiles(self.store)
        api.review_profile(self.store, api.MemoryPolicy(), p.id, approve=True)
        self.record(
            "team",
            "更正，我在棠梨使用 uv 是团队要求，不代表我的个人偏好。",
            kind="decision",
            aliases=["棠梨", "uv"],
        )
        self.record("owner", "棠梨的负责人是林工。", aliases=["棠梨"])
        text = await self.ask("棠梨项目用 uv 是我的个人偏好吗？")
        self.assertIn("团队要求", text)
        for stray in ("银河", "晨曦", "林工", "依赖管理工具=uv"):
            self.assertNotIn(stray, text)
        self.assertIn("依赖管理工具=uv", await self.ask("依赖管理工具有什么个人偏好？"))

    async def test_only_matching_companion_on_the_same_day_survives(self):
        self.day = "2026-12-23"
        for i, (text, kind) in enumerate(
            [
                ("我和朋友去爬山。", "event"),
                ("我和家人去看电影。", "event"),
                ("我和朋友去游泳。", "plan"),
            ]
        ):
            self.record(str(i), text, kind=kind, occurred_at=instant("2026-12-18"))
        full = await self.ask(
            "我上周五和朋友做了什么？", retrieval=api.RetrievalConfig(candidate_limit=1)
        )
        self.assertIn("爬山", full)
        self.assertNotIn("电影", full)
        self.assertNotIn("游泳", full)
        with_plan = await self.ask("我上周五和朋友有什么计划？")
        self.assertIn("游泳", with_plan)
        self.assertNotIn("电影", with_plan)
        self.assertNotIn("爬山", with_plan)
        by_subject = await self.ask("上周五我和朋友做了什么？")
        self.assertNotIn("电影", by_subject)

    async def test_upgrade_from_v38_does_not_grant_retroactive_access_to_transcripts(
        self,
    ):
        from tests.legacy import schema_at

        old = self.work / "legacy"
        with schema_at(38), api.open_state(old) as db:
            stored = api.AtomicStore(db, self.work, "manual").record(
                "云杉的展位是七号。", aliases=["云杉"]
            )
        before = await api.session_memory(
            policy=api.MemoryPolicy(strategy="cards"), home=old, workspace=self.work
        )
        with api.open_state(old) as db:
            upgraded = api.AtomicStore(db, self.work, "manual")
            self.assertEqual(upgraded.get(stored.id), stored)
        state = await api.session_memory(
            policy=api.MemoryPolicy(strategy="cards"), home=old, workspace=self.work
        )
        self.assertFalse(before.sessions)
        self.assertEqual(state.notes, (stored,))
        self.assertFalse(state.sessions or state.connections)
