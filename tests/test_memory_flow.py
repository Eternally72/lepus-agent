"""Offline contracts from user statements through review to the next request."""

import json
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent import api


def instant(day):
    return datetime.fromisoformat(day).timestamp()


REVIEW = api.MemoryPolicy(
    write="review", extraction=api.ExtractionConfig(max_retries=0)
)


class MemoryFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.work / "state"
        self.db = self.enterContext(api.open_state(self.home))
        self.day = "2026-11-09T10:00"
        self.store = api.AtomicStore(self.db, self.work, "manual", now=self.now)

    def now(self):
        return instant(self.day)

    async def suggest(self, prompt, *, session=None, entries=None, **fields):
        if entries is None:
            entries = [
                dict({"content": prompt, "kind": "fact", "evidence": prompt}, **fields)
            ]
        provider = Mock(
            complete=AsyncMock(
                side_effect=[
                    api.AssistantMessage("收到"),
                    api.AssistantMessage(
                        json.dumps({"candidates": entries}, ensure_ascii=False)
                    ),
                ]
            )
        )
        before = {p.id for p in api.pending(self.db, self.work, REVIEW, now=self.now)}
        await api.run_agent(
            prompt,
            provider,
            home=self.home,
            workspace=self.work,
            session_id=session,
            memory_policy=REVIEW,
            now=self.now,
        )
        self.assertEqual(provider.complete.await_count, 2)
        pending = [
            p
            for p in api.pending(self.db, self.work, REVIEW, now=self.now)
            if p.id not in before
        ]
        if len(entries) == 1:
            [item] = pending
            return item
        return pending

    def review(self, item, action=None, approve=True):
        target = (
            {
                "action": action,
                "target_memory_id": item.target_memory_id,
                "target_version": item.target_version,
            }
            if action
            else {}
        )
        return api.decide(
            self.db, self.work, REVIEW, item.id, approve=approve, now=self.now, **target
        )

    async def snapshot(self):
        return await api.memory_layers(
            home=self.home, workspace=self.work, now=self.now
        )

    async def ask(self, query, **policy):
        provider = Mock(complete=AsyncMock(return_value=api.AssistantMessage("收到")))
        await api.run_agent(
            query,
            provider,
            home=self.home,
            workspace=self.work,
            now=self.now,
            memory_policy=api.MemoryPolicy(write="off", **policy),
        )
        self.assertEqual(provider.complete.await_count, 1)
        return "\n".join(
            m.content
            for m in provider.complete.await_args.args[0]
            if m.role == "system"
        )

    async def test_rejected_statement_never_supplies_a_source(self):
        text = "桦木项目的交付地点是北馆。"
        item = await self.suggest(text)
        self.assertEqual(item.evidence, text)
        self.review(item, approve=False)
        self.assertFalse(self.store.recent())
        self.assertNotIn("北馆", await self.ask("桦木项目的交付地点在哪里？"))

    async def test_only_the_approved_span_is_exposed_and_follows_its_version(self):
        raw = "桦木首场展会安排在北馆。"
        item = await self.suggest(
            raw + "晚餐准备寿司。",
            content="桦木展会在北馆。",
            evidence=raw,
            session="expo",
        )
        self.day = "2026-11-15"
        atom = self.review(item)
        [source] = (await self.snapshot()).evidence
        self.assertEqual((source.memory_id, source.version), (atom.id, 1))
        self.assertEqual((source.turn_id, source.session_id), (item.turn_id, "expo"))
        self.assertEqual(source.quote, raw)
        self.assertEqual(source.stated_at, instant("2026-11-09T10:00"))
        self.assertNotIn("寿司", repr(source))
        self.store.revise(atom.id, 1, "会场为西馆。", correction=True)
        self.assertFalse((await self.snapshot()).evidence)

    async def test_reviewed_structured_fields_survive_without_reparsing_the_summary(
        self,
    ):
        item = await self.suggest(
            "银杏把交接点设在云台。", entity="银杏", attribute="交接点", value="云台"
        )
        atom = self.review(item)
        [source] = (await self.snapshot()).evidence
        self.assertEqual(source.claim, api.Claim("银杏", "交接点", "云台"))
        self.store.forget(atom.id, atom.version)
        self.assertFalse((await self.snapshot()).evidence)

    async def test_repeated_event_uses_statement_date_even_when_reviewed_later(self):
        text = "我上周五和朋友去远足。"
        first = await self.suggest(text, kind="event", topics=["远足"])
        self.day = "2026-11-18"
        old = self.review(first)
        self.assertEqual(old.occurred_at, instant("2026-11-06"))
        self.day = "2026-12-21"
        again = await self.suggest(text, kind="event", topics=["远足"])
        self.assertEqual(again.action, "add")
        current = self.review(again)
        self.assertNotEqual(current.id, old.id)
        self.assertEqual(current.occurred_at, instant("2026-12-18"))
        repeated = await self.suggest(text, kind="event", topics=["远足"])
        self.assertEqual(repeated.action, "merge")
        self.assertEqual(self.review(repeated), current)

    async def test_future_switch_is_bound_to_the_effective_day_not_approval(self):
        first = self.review(
            await self.suggest(
                "海棠展会的交付地点是北馆。",
                entity="海棠展会",
                attribute="交付地点",
                value="北馆",
            )
        )
        self.day = "2026-12-21"
        item = await self.suggest(
            "从2027年1月1日起，海棠展会的交付地点调整至南馆。",
            entity="海棠展会",
            attribute="交付地点",
            value="南馆",
        )
        self.assertIn("2027-01-01", item.details())
        updated = self.review(item, "update")
        self.assertEqual(updated.valid_from, instant("2027-01-01"))
        self.assertEqual(updated.status(), "pending")
        self.assertEqual(self.store.get(first.id).version, 1)
        self.assertNotIn("南馆", await self.ask("海棠展会的交付地点在哪？"))
        self.day = "2027-01-01"
        self.assertEqual(self.store.get(first.id).version, 2)
        self.assertEqual(
            self.store.get(first.id, at=instant("2026-12-31T23:59:59")).version, 1
        )
        self.assertIn("南馆", await self.ask("海棠展会的交付地点在哪？"))

    async def test_cropped_future_prefix_and_pending_switch_cannot_create_a_second_timeline(
        self,
    ):
        initial = self.review(await self.suggest("晚樱的交接点是林园。"))
        self.day = "2026-12-21"
        change = "晚樱的交接点调整至溪谷。"
        item = await self.suggest(
            "从2027年1月1日起，" + change, content=change, evidence=change
        )
        self.assertEqual(item.effective_at, instant("2027-01-01"))
        self.assertEqual(item.action, "update")
        self.review(item, "update")
        duplicate = await self.suggest("晚樱的交接点调整至溪谷。")
        self.assertEqual(duplicate.action, "conflict")
        with self.assertRaises(ValueError):
            self.review(duplicate)
        self.assertEqual(self.store.get(initial.id).version, 1)
        self.assertEqual(len(self.store.recent(history=True)), 2)

    async def test_reason_corrections_target_the_choice_across_phrasings(self):
        for phrase in (
            "更正，云雀项目用 uv 是团队要求，不代表我的个人偏好。",
            "我得纠正一下，云雀那边用 uv 是团队定的，并不是我个人选的。",
            "云雀统一要求用 uv。之前我说这是自己的选择，说错了。",
            "更正，我在云雀使用 uv 是公司规定，不是我的选择。",
        ):
            with self.subTest(phrase):
                old = self.store.record(
                    "我在云雀选择 uv 作为依赖管理工具。",
                    kind="decision",
                    aliases=["云雀"],
                )
                item = await self.suggest(phrase, topics=["云雀", "uv"])
                self.assertEqual((item.action, item.targets), ("correct", (old,)))
                self.review(item, "correct")
                self.store.forget(old.id, 2)

    async def test_episodes_join_related_turns_and_split_at_subject_or_session(self):
        for session, project, attr, value in [
            ("first", "海棠", "展馆", "南馆"),
            ("first", "海棠", "负责人", "谢工"),
            ("first", "青松", "展馆", "东馆"),
            ("second", "青松", "负责人", "马工"),
        ]:
            quote = f"{project}的{attr}是{value}。"
            self.review(
                await self.suggest(
                    quote + "未授权旁白。",
                    session=session,
                    evidence=quote,
                    content=quote,
                    topics=[project, "嘉年华"],
                    entity=project,
                    attribute=attr,
                    value=value,
                )
            )
        state = await self.snapshot()
        self.assertEqual(len(state.episodes), 3)
        lengths = sorted(len(x.members) for x in state.episodes)
        self.assertEqual(lengths, [1, 1, 2])
        paired = next(x for x in state.episodes if len(x.members) == 2)
        self.assertEqual(paired.session_id, "first")
        self.assertEqual(
            [m.content for m in paired.members],
            ["海棠的展馆是南馆。", "海棠的负责人是谢工。"],
        )
        self.assertNotIn("未授权", paired.describe())
        self.store.forget(paired.members[0].id, 1)
        self.assertNotIn("南馆", str((await self.snapshot()).episodes))

    async def test_episode_breaks_after_rejection_or_new_day(self):
        for i in range(5):
            if i == 4:
                self.day = "2026-11-10T09:00"
            self.review(
                await self.suggest(
                    f"长桥备忘第{i}项。", topics=["长桥"], session="week"
                ),
                approve=i != 1,
            )
        self.assertEqual(
            sorted(len(e.members) for e in api.episodes(self.store)), [1, 1, 2]
        )

    def record(self, session, text, **attrs):
        return api.AtomicStore(self.db, self.work, session, now=self.now).record(
            text, **attrs
        )

    async def test_domain_keeps_exceptions_outside_the_excerpt_and_marks_real_changes(
        self,
    ):
        _a, b, c = [
            self.record(
                name, f"{name}的测试框架是 {value}。", aliases=[name], domain="开发"
            )
            for name, value in (
                ("青山", "pytest"),
                ("松湖", "pytest"),
                ("桂池", "unittest"),
            )
        ]
        [area] = api.domains(self.store)
        [p] = area.findings
        self.assertEqual([o.source for o in p.exceptions], [c])
        self.assertIn("例外", area.describe())
        self.assertNotIn("共同记录", area.describe(exclude=(c.id,)))
        self.day = "2026-12-02"
        new = self.store.revise(c.id, 1, "桂池的测试框架是 nose。")
        api.AtomicStore(self.db, self.work, "edit", now=self.now).revise(
            b.id, 1, "松湖的测试框架是 pytest！", correction=True
        )
        [changed] = api.domains(self.store)
        self.assertEqual(changed.changes, (new,))
        self.assertIn("2026-12-02", changed.describe())
        self.assertNotIn("unittest", changed.describe())
        for i in range(10):
            self.record(str(i), f"发布第{i}版", domain="开发")
        [clipped] = api.domains(self.store)
        self.assertFalse(clipped.patterns)
        self.assertEqual(clipped.findings[0].exceptions[0].source, new)
        self.assertNotIn("pytest", clipped.describe())

    async def test_same_activity_on_distinct_days_is_independent_domain_evidence(self):
        for day in ["2026-10-01", "2026-11-01"]:
            self.record(
                day, "我去骑行。", kind="event", occurred_at=instant(day), domain="运动"
            )
        [area] = api.domains(self.store)
        self.assertEqual(area.count, 2)
        self.assertIn("2026-10-01", area.describe())
        self.assertIn("2026-11-01", area.describe())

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
        self.assertEqual((p.status, p.hint), ("inferred", "L0"))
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

    async def test_pending_retraction_pauses_only_its_choice_and_rejection_restores_it(
        self,
    ):
        first, second = [
            self.record(
                name,
                f"我在{name}选择 uv 作为依赖管理工具。",
                kind="decision",
                aliases=[name],
            )
            for name in ("云雀", "山雀")
        ]
        [p] = api.profiles(self.store)
        api.review_profile(self.store, REVIEW, p.id, approve=True)
        self.assertTrue(api.profiles(self.store)[0].active)
        text = "云雀项目用 uv 是团队要求，不代表我的个人偏好。"
        correction = await self.suggest(text, topics=["云雀"])
        self.assertEqual(correction.action, "correct")
        [paused] = api.profiles(self.store, discover=False)
        self.assertFalse(paused.active)
        prompt = await self.ask("云雀和山雀的依赖管理工具怎么选？")
        self.assertNotIn(first.content, prompt)
        self.assertNotIn(text, prompt)
        self.assertNotIn("依赖管理工具=uv", prompt)
        self.assertIn(second.content, prompt)
        self.review(correction, approve=False)
        self.assertTrue(api.profiles(self.store)[0].active)
        self.review(await self.suggest(text, topics=["云雀"]), "correct")
        self.assertFalse(api.profiles(self.store))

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
            {"topics": False, "domains": False, "profiles": False, "graph": False},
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

    async def test_asking_about_a_state_uses_the_effective_date_and_explicit_subject(
        self,
    ):
        original = self.review(
            await self.suggest("海棠的交付地点是北馆。", topics=["海棠"])
        )
        self.day = "2026-12-21"
        self.review(
            await self.suggest(
                "从2027年1月1日起，海棠的交付地点调整至南馆。", topics=["海棠"]
            ),
            "update",
        )
        self.record("other", "青松的交付地点是东馆。", aliases=["青松"])
        api.declare(self.store, "甜点=提拉米苏")
        for question, location, wrong in (
            ("2027年1月1日海棠的交付地点在哪里？", "南馆", "北馆"),
            ("在2026-12-31，海棠的交付地点在哪里？", "北馆", "南馆"),
        ):
            for today in ["2026-12-22", "2027-02-04"]:
                self.day = today
                prompt = await self.ask(question)
                self.assertIn(location, prompt)
                for value in (wrong, "东馆", "提拉米苏"):
                    self.assertNotIn(value, prompt)
        self.store.archive(original.id, 2)
        self.assertNotIn("北馆", await self.ask("2026年12月21日海棠的交付地点在哪里？"))

    async def test_quoted_detail_uses_one_approved_span_without_borrowing_the_turn(
        self,
    ):
        raw = "桦木展会在北馆，入口暗号是棉花糖。"
        atom = self.review(
            await self.suggest(
                raw + "隔壁商店卖糖葫芦。",
                content="桦木展会在北馆。",
                evidence=raw,
                topics=["桦木展会"],
            )
        )
        other = self.review(
            await self.suggest(
                "青松展会在南馆，入口暗号是绿豆糕。", topics=["青松展会"]
            )
        )
        api.declare(self.store, "花卉=丁香")
        self.assertNotIn("棉花糖", await self.ask("桦木展会在哪里？"))
        for q in ("桦木展会当时的原话是什么？", "桦木展会的入口暗号是什么？"):
            prompt = await self.ask(q)
            self.assertEqual(prompt.count(raw), 1)
            for denied in ("糖葫芦", "绿豆糕", "丁香"):
                self.assertNotIn(denied, prompt)
        engine = api.MemoryEngine(
            self.db, self.home, self.work, "quote", api.MemoryPolicy(), now=self.now
        )
        engine.prepare("桦木展会当时的原话是什么？")
        self.assertEqual(
            [x.sources for x in engine.context_references() if x.sources],
            [((atom.id, 1),)],
        )
        self.store.forget(atom.id, 1)
        self.assertNotIn("棉花糖", str(engine.references()))
        self.assertEqual(self.store.get(other.id), other)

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
        api.review_profile(self.store, REVIEW, p.id, approve=True)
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
        before = await api.memory_layers(home=old, workspace=self.work)
        with api.open_state(old) as db:
            upgraded = api.AtomicStore(db, self.work, "manual")
            self.assertEqual(upgraded.get(stored.id), stored)
            self.assertFalse(api.episodes(upgraded))
        state = await api.memory_layers(home=old, workspace=self.work)
        self.assertEqual(before.atoms, state.atoms)
        self.assertFalse(state.evidence)
        self.assertFalse(state.episodes)

    async def test_a_snapshot_cannot_publish_a_second_version_after_erasure(self):
        quote = "星月的交接地点是南门。"
        original = self.review(await self.suggest(quote, topics=["星月"]))
        first = await self.snapshot()
        item = await self.suggest("更正，星月的交接地点是西门。", topics=["星月"])
        second = self.review(item, "correct")
        current = await self.snapshot()
        self.assertEqual(current.episodes[0].members, (second,))
        self.assertEqual(current.evidence[0].version, 2)
        self.assertNotIn("南门", current.evidence[0].quote)
        self.assertEqual(first.evidence[0].version, 1)
        self.store.forget(original.id, 2)
        after = await self.snapshot()
        self.assertFalse(after.atoms or after.evidence or after.episodes)
        self.assertFalse(api.episodes(self.store))

    async def test_approved_fields_survive_domain_rebuild_without_inferring_a_profile(
        self,
    ):
        for name in ("菖蒲", "银杏"):
            self.review(
                await self.suggest(
                    f"{name}把交接点设在云台。",
                    entity=name,
                    attribute="交接点",
                    value="云台",
                    topics=[name],
                    domain="交通",
                )
            )
        state = await self.snapshot()
        [area] = state.domains
        self.assertIn("交接点=云台", area.describe())
        self.assertEqual(len(area.findings), 1)
        self.assertEqual(
            {s.memory_id for s in state.evidence},
            {m.id for m in area.findings[0].sources},
        )
        self.assertFalse(state.profiles)
        self.store.revise(
            state.atoms[0].id, 1, "更正，原定交接点已撤销。", correction=True
        )
        self.assertFalse((await self.snapshot()).domains[0].findings)

    async def test_same_turn_same_summary_does_not_collapse_two_occurrences(self):
        quotes = ["我在2026年11月1日骑行。", "我在2026年11月8日骑行。"]
        entries = [
            {
                "content": "我去骑行。",
                "evidence": q,
                "kind": "event",
                "topics": ["骑行"],
            }
            for q in quotes
        ]
        queue = await self.suggest("".join(quotes), entries=[*entries, entries[0]])
        self.assertEqual(len(queue), 2)
        for item in queue:
            self.review(item)
        layers = await self.snapshot()
        self.assertEqual({s.quote for s in layers.evidence}, set(quotes))
        self.assertEqual(
            sorted(str(e.occurred_on) for e in layers.episodes),
            ["2026-11-01", "2026-11-08"],
        )

    async def test_event_date_and_statement_date_survive_late_review(self):
        item = await self.suggest(
            "Yesterday I joined a rowing race.", kind="event", topics=["rowing"]
        )
        self.day = "2026-11-18"
        self.review(item)
        text = await self.ask("When was my rowing race?")
        self.assertIn("发生于 2026-11-08", text)
        self.assertIn("发言于 2026-11-09", text)
        self.assertNotIn("发言于 2026-11-18", text)

    async def test_clear_personal_record_change_requires_review_and_keeps_history(self):
        async def score(text, points):
            return await self.suggest(
                text,
                kind="experience",
                topics=["Railway"],
                entity="Railway",
                attribute="highest score",
                value=points,
            )

        old = self.review(
            await score("My highest score in Railway is 81 points.", "81 points")
        )
        self.day = "2026-11-12"
        change = await score(
            "I just got my highest score in Railway - 94 points!", "94 points"
        )
        self.assertEqual(change.action, "update")
        self.assertEqual(change.targets, (old,))
        with self.assertRaises(ValueError):
            self.review(change)
        self.assertEqual(self.store.get(old.id), old)
        current = self.review(change, "update")
        self.assertEqual((current.id, current.version), (old.id, 2))
        self.assertIn(
            "81 points", self.store.get(old.id, version=1, history=True).content
        )
        self.assertNotIn(
            "81 points", await self.ask("What's my highest score in Railway?")
        )
        disputed = await score("My highest score in Railway is 76 points.", "76 points")
        self.assertEqual(disputed.action, "conflict")
        context = await self.ask("What's my highest score in Railway?")
        self.assertIn("尚未核实", context)
        self.assertNotIn("94 points", context)
        self.assertNotIn("76 points", context)
        self.review(disputed, approve=False)
        self.assertIn(
            "94 points", await self.ask("What's my highest score in Railway?")
        )

    async def test_colloquial_denial_revises_only_the_matching_choice(self):
        for name, original, denial in (
            (
                "银杉",
                "我在银杉选择 pixi 作为包管理器。",
                "我得改口，银杉当时是大家统一定了要用 pixi，个人喜欢不喜欢跟这事儿没关系。",
            ),
            (
                "Pine",
                "I chose yarn as my package manager for Pine.",
                "I was wrong about Pine. The team made me use yarn, it wasn't my personal decision.",
            ),
        ):
            old = self.review(
                await self.suggest(original, kind="decision", topics=[name])
            )
            quoted = await self.suggest(
                "同事说：" + denial,
                kind="constraint",
                evidence=denial,
                content=denial,
                topics=[name],
            )
            self.assertFalse(quoted.targets)
            self.review(quoted, approve=False)
            item = await self.suggest(denial, kind="constraint", topics=[name])
            self.assertEqual((item.action, item.targets), ("correct", (old,)))
            latest = self.review(item, "correct")
            self.assertEqual((latest.id, latest.version), (old.id, 2))
            self.assertNotIn(original, await self.ask(name))

    async def test_personal_picks_with_different_phrasing_need_two_projects(self):
        for project, text in (
            ("晨星", "晨星这边的编辑器是我自己挑的，我更喜欢 Zed。"),
            ("晚霞", "做晚霞时没人限制我用哪款编辑器，我自己最中意的还是 Zed。"),
            ("Brook", "For Brook I picked Lua myself for the scripting language."),
            (
                "Lake",
                "Nobody chose for me on Lake. My personal pick for the scripting language was Lua.",
            ),
        ):
            self.review(await self.suggest(text, kind="preference", topics=[project]))
        self.assertEqual(
            {p.signal for p in (await self.snapshot()).profiles},
            {"编辑器=Zed", "scripting language=Lua"},
        )
        for p in api.profiles(self.store):
            self.assertFalse(p.active)
            api.review_profile(self.store, REVIEW, p.id, approve=True)
        pending = await self.suggest(
            "I was wrong about Lake. My team mandated Lua.",
            kind="constraint",
            topics=["Lake"],
        )
        self.assertEqual(pending.action, "correct")
        self.assertNotIn(
            "scripting language=Lua",
            await self.ask("What scripting language do I prefer?"),
        )
        self.review(pending, "correct")
        self.assertEqual(
            [p.signal for p in (await self.snapshot()).profiles], ["编辑器=Zed"]
        )

    async def test_interest_needs_a_first_person_utterance_and_literal_value(self):
        for text in (
            "My colleague's passion is pottery.",
            "Pottery used to be my passion.",
            "I found a passion for baking.",
        ):
            self.assertFalse(
                (
                    await self.suggest(
                        text, kind="preference", signal="interest=pottery"
                    )
                ).signal
            )
        for text in ("I'm following my passion for pottery.", "Pottery is my passion."):
            self.review(
                await self.suggest(text, kind="preference", signal="interest=pottery")
            )
        [candidate] = (await self.snapshot()).profiles
        self.assertEqual(candidate.signal, "interest=pottery")
        self.assertFalse(candidate.active)
        self.assertNotIn("L3 · 项目 · 已确认", await self.ask("What are my interests?"))
        api.review_profile(self.store, REVIEW, candidate.id, approve=True)
        self.assertIn(
            "L3 · 项目 · 已确认 · interest=pottery",
            await self.ask("What are my interests?"),
        )

    async def test_scoped_pick_requires_review_of_the_missing_subject(self):
        short = "My personal pick for the database was DuckDB."
        intro = "No one chose for me on Redwood."
        text = intro + " " + short
        candidate = await self.suggest(
            text,
            kind="preference",
            topics=["database", "DuckDB"],
            content=short,
            evidence=short,
        )
        self.assertEqual((candidate.evidence, candidate.content), (text, text))
        self.assertIn("redwood", {name.lower() for name in candidate.topics})
        self.review(candidate)
        [evidence] = (await self.snapshot()).evidence
        self.assertEqual(evidence.quote, text)
        rest = await self.suggest(
            "Ann mentioned Redwood. " + short,
            kind="preference",
            topics=["database"],
            content=short,
            evidence=short,
        )
        self.assertEqual(rest.evidence, short)
        self.assertNotIn("redwood", rest.topics)

    async def test_distinct_first_person_events_keep_their_own_date_and_approval(self):
        a = "Yesterday I visited Seville."
        b = "Today I attended a concert in Cadiz."
        items = await self.suggest(
            a + " " + b,
            entries=[
                {
                    "evidence": a + " " + b,
                    "content": a + " " + b,
                    "topics": ["Seville", "Cadiz"],
                    "kind": "event",
                },
                {"evidence": b, "content": b, "kind": "event", "topics": ["Cadiz"]},
            ],
        )
        self.assertEqual({x.evidence for x in items}, {a, b})
        for item in items:
            self.review(item, approve=item.evidence == a)
        [m] = (await self.snapshot()).atoms
        self.assertEqual(
            (m.content, m.occurred_at, m.aliases),
            (a, instant("2026-11-08"), ["seville"]),
        )
        self.assertNotIn("Cadiz", await self.ask("Seville"))

    async def test_episode_may_bridge_missing_fields_but_not_a_shared_broad_topic(self):
        for text, name in [
            ("石榴的负责人是贺工。", "石榴"),
            ("我还帮石榴准备了验收清单。", "石榴"),
            ("我为金桂整理了验收清单。", "金桂"),
            ("金桂的负责人是郑工。", "金桂"),
        ]:
            self.review(
                await self.suggest(text, topics=[name, "验收"], session="delivery")
            )
        state = await self.snapshot()
        self.assertCountEqual(
            [tuple(a.content for a in ep.members) for ep in state.episodes],
            [
                ("石榴的负责人是贺工。", "我还帮石榴准备了验收清单。"),
                ("我为金桂整理了验收清单。", "金桂的负责人是郑工。"),
            ],
        )

    async def test_decision_authority_follows_project_even_when_tag_keeps_suffix(self):
        first = self.review(
            await self.suggest(
                "换到红枫项目后，我试过几种方案，最后自己选了 Ninja 来做本地构建。",
                kind="decision",
                topics=["红枫项目", "Ninja"],
            )
        )
        for text in (
            "红枫项目用 Ninja 是组长要求的。",
            "之前我说得不对，紫杉项目用 Ninja 是组长要求的，我没有决定权。",
            "之前我说得不对，红枫项目用 Make 是组长要求的，我没有决定权。",
        ):
            pending = await self.suggest(text, kind="constraint")
            self.assertFalse(pending.targets)
            self.review(pending, approve=False)
        text = "之前我说得不对，红枫项目用 Ninja 是组长要求的，我没有决定权。"
        correction = await self.suggest(text, kind="constraint")
        self.assertEqual((correction.action, correction.targets), ("correct", (first,)))
        self.assertNotIn(first.content, await self.ask("红枫项目的构建工具怎么选？"))
        replacement = self.review(correction, "correct")
        self.assertEqual((replacement.id, replacement.version), (first.id, 2))
        self.assertEqual([m.content for m in (await self.snapshot()).atoms], [text])

    async def test_subject_variants_do_not_create_new_independent_choices(self):
        for name in ("水杉项目", "水杉"):
            self.review(
                await self.suggest(
                    f"我在{name}选择 uv 作为依赖管理工具。",
                    topics=[name, "uv"],
                    kind="decision",
                )
            )
        self.assertFalse((await self.snapshot()).profiles)
        correction = await self.suggest(
            "水杉项目用 uv 是公司规定，我没有决定权。", kind="constraint"
        )
        self.assertEqual(correction.action, "conflict")
        self.assertEqual(len(correction.targets), 2)

    async def test_english_determiner_preserves_grounded_subject_and_review(self):
        for text, name in (
            ("In Alder, I personally opted for wool for the lining.", "Alder"),
            (
                "For the Hazel studio, my colleague picked wool for the lining.",
                "Hazel studio",
            ),
        ):
            self.review(
                await self.suggest(
                    text, kind="preference", topics=[name, "wool", "lining"]
                )
            )
        self.assertFalse((await self.snapshot()).profiles)
        self.review(
            await self.suggest(
                "For the Linden studio, after trying both I chose wool as the lining myself.",
                kind="preference",
                topics=["Linden studio", "wool", "lining"],
            )
        )
        [p] = (await self.snapshot()).profiles
        self.assertEqual(
            (p.signal, p.status, p.active), ("lining=wool", "inferred", False)
        )
        self.assertTrue(all("colleague" not in m.content for m in p.sources))
