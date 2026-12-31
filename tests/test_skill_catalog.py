"""A local catalogue match can offer a description but never activate a skill."""

import asyncio
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import AsyncMock, Mock, patch

from lepus_agent import api
from lepus_agent.shared.embedding import REVISION
from lepus_agent.skills import SkillRegistry


def unit(axis=0):
    return [float(i == axis) for i in range(384)]


class CatalogTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / ".lepus"
        self.registry = self.enterContext(
            api.open_registry(self.home, workspace=self.root)
        )
        self.model = self.enterContext(
            patch("lepus_agent.shared.embedding.encoder")
        ).return_value
        self.model.encode.side_effect = lambda texts: (
            [unit()] * len(texts),
            list(range(len(texts))),
        )
        self.directory = self.home / "models" / REVISION
        self.directory.mkdir(parents=True)

    def add(
        self,
        name="luggage",
        *,
        registry=None,
        origin="user",
        scope="project",
        enabled=True,
        meta=None,
    ):
        library = registry or self.registry
        root = library.project_dir if scope == "project" else library.global_dir
        file = root / name / "SKILL.md"
        file.parent.mkdir(parents=True, exist_ok=True)
        front = {
            "name": name,
            "description": "打点行装",
            "aliases": ["旅行收纳"],
            "metadata": meta or {},
        }
        file.write_text(
            "---\n"
            + json.dumps(front, ensure_ascii=False)
            + "\n---\n仅在选中后显示的步骤"
        )
        item = library.register(f"{scope}/{name}", origin=origin)
        if enabled:
            item = library.set_enabled(item.ref, True, version=item.version)
        return item

    async def choices(self, prompt="Prepare my suitcase", mode="auto"):
        provider = Mock(complete=AsyncMock(return_value=api.AssistantMessage("跳过")))
        await api.run_agent(
            prompt,
            provider,
            home=self.home,
            workspace=self.root,
            skill_policy=api.SkillPolicy(activation=mode, learning="off"),
        )
        provider.complete.assert_awaited_once()
        args = provider.complete.await_args
        self.assertNotIn("仅在选中后显示", str(args))
        return [t for t in args.kwargs["tools"] if t.name == "skill_view"]

    async def test_only_offers_the_indexed_local_description(self):
        item = self.add()
        self.assertEqual(await self.choices(), [])
        self.model.encode.assert_not_called()
        self.assertEqual(await api.index_skill_descriptions(self.registry), 1)
        self.assertNotIn("仅在选中后显示", str(self.model.encode.call_args))
        [tool] = await self.choices()
        self.assertEqual(tool.parameters["properties"]["ref"]["enum"], [item.ref])
        self.assertIn("打点行装", tool.description)
        self.assertEqual(
            await api.index_skill_descriptions(self.registry, clear=True), 1
        )
        self.assertEqual(await self.choices(), [])

    async def test_scope_excludes_imports_disabled_lessons_other_projects_and_global(
        self,
    ):
        self.add("remote", origin="imported")
        self.add("learned", origin="learned")
        self.add("disabled", enabled=False)
        self.add("shared", scope="global")
        neighbor = SkillRegistry(self.registry.db, self.home, self.root / "other")
        self.add("another", registry=neighbor)
        self.assertEqual(await api.index_skill_descriptions(neighbor), 1)
        self.assertEqual(await api.index_skill_descriptions(self.registry), 0)
        self.assertEqual(
            await api.index_skill_descriptions(self.registry, clear=True), 0
        )
        self.assertEqual(await self.choices(), [])
        self.model.encode.assert_called_once()
        self.assertIn("another", str(self.model.encode.call_args))

    async def test_alias_change_or_revocation_drops_the_entry_until_reindexed(self):
        item = self.add()
        await api.index_skill_descriptions(self.registry)
        await api.index_skill_descriptions(self.registry)
        self.model.encode.assert_called_once()
        self.registry.set_local_aliases(item.ref, ["装箱步骤"], version=1)
        self.assertEqual(await self.choices(), [])
        await api.index_skill_descriptions(self.registry)
        self.assertIn("装箱步骤", str(self.model.encode.call_args))
        self.registry.set_enabled(item.ref, False, version=1)
        self.registry.set_enabled(item.ref, True, version=1)
        self.assertEqual(await self.choices(), [])
        self.assertEqual(self.model.encode.call_count, 2)

    async def test_near_tie_and_low_score_do_not_send_any_description(self):
        self.add("one")
        self.add("two")
        self.model.encode.side_effect = [
            ([unit(0), unit(1)], [1, 0]),
            ([[1, 1] + [0] * 382], [0]),
            ([unit(2)], [0]),
            ([unit(0)], [0]),
        ]
        await api.index_skill_descriptions(self.registry)
        self.assertEqual(await self.choices(), [])
        self.assertEqual(await self.choices(), [])
        [tool] = await self.choices()
        self.assertEqual(tool.parameters["properties"]["ref"]["enum"], ["project/two"])

    async def test_skip_refusal_literal_tasks_explicit_and_unavailable_tools(self):
        self.add(meta={"lepus": {"required-tools": ["missing_tool"]}})
        await api.index_skill_descriptions(self.registry)
        for prompt in (
            "无需使用技能",
            "把「旅行收纳」这四个字排成两行",
            "Explain the skill luggage",
        ):
            self.assertEqual(await self.choices(prompt), [])
        for mode in ("off", "explicit"):
            self.assertEqual(await self.choices(mode=mode), [])
        self.model.encode.assert_called_once()
        self.assertEqual(await self.choices(), [])
        self.assertEqual(self.model.encode.call_count, 2)

    async def test_model_failure_or_nonfinite_result_never_injects_instructions(self):
        self.add()
        self.model.encode.side_effect = [
            RuntimeError("offline"),
            ([unit()], [0]),
            RuntimeError("offline"),
            ([[float("nan")] * 384], [0]),
        ]
        with self.assertRaisesRegex(ValueError, "MiniLM"):
            await api.index_skill_descriptions(self.registry)
        self.assertEqual(await self.choices(), [])
        await api.index_skill_descriptions(self.registry)
        with self.assertLogs("lepus_agent.skills.catalog", level="WARNING"):
            self.assertEqual(await self.choices(), [])
            self.assertEqual(await self.choices(), [])
        self.directory.rmdir()
        self.assertEqual(await self.choices(), [])

    async def test_actual_view_uses_the_registered_version_and_records_the_choice(self):
        item = self.add()
        await api.index_skill_descriptions(self.registry)
        select = api.ToolCall("chosen", "skill_view", json.dumps({"ref": item.ref}))
        provider = Mock(
            complete=AsyncMock(
                side_effect=[
                    api.AssistantMessage(tool_calls=(select,)),
                    api.AssistantMessage("已查看"),
                ]
            )
        )
        events = []
        self.assertEqual(
            await api.run_agent(
                "Pack my suitcase",
                provider,
                home=self.home,
                workspace=self.root,
                skill_policy=api.SkillPolicy(activation="auto", learning="off"),
                on_event=events.append,
            ),
            "已查看",
        )
        first, second = provider.complete.await_args_list
        self.assertNotIn("仅在选中后显示", str(first))
        self.assertIn("仅在选中后显示", str(second))
        [loaded] = [e for e in events if e.kind == "skill.loaded"]
        self.assertEqual(
            (loaded.skill_id, loaded.skill_version, loaded.skill_trigger),
            (item.id, 1, "skill_view"),
        )

    async def test_changes_during_encoding_do_not_revive_old_aliases_or_a_cleared_index(
        self,
    ):
        item = self.add()
        started, done = Event(), Event()

        def encode(_):
            started.set()
            if not done.wait(7):
                raise RuntimeError("inference timeout")
            return [unit()], [0]

        self.model.encode.side_effect = encode
        build = asyncio.create_task(api.index_skill_descriptions(self.registry))
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 5))
            self.assertFalse(self.registry.db.in_transaction)
            self.registry.set_local_aliases(item.ref, ["额外名称"], version=1)
        finally:
            done.set()
        with self.assertRaisesRegex(ValueError, "已变更"):
            await build
        self.assertEqual(await self.choices(), [])
        await api.index_skill_descriptions(self.registry)
        started.clear()
        done.clear()
        ask = asyncio.create_task(self.choices())
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 5))
            self.assertEqual(
                await api.index_skill_descriptions(self.registry, clear=True), 1
            )
        finally:
            done.set()
        self.assertEqual(await ask, [])

    async def test_index_cannot_be_built_inside_a_write_transaction(self):
        self.add()
        with self.registry.db:
            self.registry.db.execute("BEGIN IMMEDIATE")
            with self.assertRaisesRegex(ValueError, "事务"):
                await api.index_skill_descriptions(self.registry)
            self.model.encode.assert_not_called()
