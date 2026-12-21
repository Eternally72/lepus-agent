"""Tool learning from explicitly selected tasks through the public API."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from lepus_agent import api
from tests.test_general_tools import Scenario

READ = ("read_file", {"path": "manual.txt"})
LIST = ("list_files", {})
SEARCH = ("search_text", {"query": "test", "pattern": "*.txt"})
FLOW = (LIST, READ)


class WorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def test_equivalent_ranges_and_default_options_match(self):
        a = await self.example((READ, SEARCH))
        b = await self.example(
            (("read_file", {"path": "manual.txt", "end_line": 80}), SEARCH)
        )
        item = api.propose_workflow("pair", [a, b], authorized=True, **self.scope)
        self.assertEqual(item.tasks, (a, b))

    async def test_foreign_tasks_and_forgotten_sources_cannot_be_used(self):
        item = await self.propose()
        other = {**self.scope, "workspace": self.root / "elsewhere"}
        with self.assertRaises(ValueError):
            api.propose_workflow("inspect", item.tasks, authorized=True, **other)
        with self.assertRaises(ValueError):
            api.review_workflow(item.number, approve=True, **other)
        origin = api.read_task(number=item.tasks[0], **self.scope)
        with api.open_state(self.scope["home"]) as db:
            store = api.AtomicStore(db, self.root, origin.turn_id)
            memory = store.record("学习来源已撤回")
            store.forget(memory.id, memory.version)
        old = api.list_workflows(**self.scope)[0]
        self.assertEqual((old.state, old.steps), ("invalid", ()))
        with self.assertRaises(ValueError):
            api.review_workflow(item.number, approve=True, **self.scope)

    async def test_review_is_explicit_local_replay_safe_and_never_publishes(self):
        item = await self.propose()
        with self.assertRaisesRegex(ValueError, "已有"):
            api.propose_workflow("alias", item.tasks, authorized=True, **self.scope)
        with self.assertRaises(ValueError):
            api.review_workflow(item.number, approve="yes", **self.scope)
        self.assertEqual(
            api.review_workflow(item.number, approve=True, **self.scope).state,
            "approved",
        )
        with self.assertRaises(ValueError):
            api.review_workflow(item.number, approve=False, **self.scope)
        model = Scenario()
        await api.run_agent(
            "query", model, **self.scope, policy=api.ToolPolicy(api.tool_grants("auto"))
        )
        self.assertNotIn("workflow_run", model.names[0])
        withdrawn = api.revoke_workflow(item.number, **self.scope)
        self.assertEqual((withdrawn.state, withdrawn.steps), ("revoked", ()))
        second = await self.propose()
        self.assertEqual(second.version, 2)
        item = api.review_workflow(second.number, approve=False, **self.scope)
        self.assertEqual((item.state, item.steps), ("rejected", ()))
        with self.assertRaises(ValueError):
            api.review_workflow(item.number, approve=True, **self.scope)

    async def test_bad_examples_never_create_candidates(self):
        ok = await self.example()
        different = await self.example((READ, LIST))
        with self.assertRaisesRegex(ValueError, "不一致"):
            api.propose_workflow(
                "inspect", [ok, different], authorized=True, **self.scope
            )
        for invalid in ([ok, ok], [ok, True], [ok, 9999], [ok]):
            with self.assertRaises(ValueError):
                api.propose_workflow("inspect", invalid, authorized=True, **self.scope)
        for calls in (
            (READ, READ),
            (READ,),
            (READ, ("echo", {"text": "x"})),
            (LIST, ("read_file", {"path": "missing"})),
        ):
            with self.assertRaises(ValueError):
                await self.propose(calls)
        self.grants["list_files"] = api.Permission.DENY
        with self.assertRaises(ValueError):
            await self.propose()
        self.assertFalse(api.list_workflows(**self.scope))

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.scope = {"workspace": self.root, "home": self.root / ".lepus"}
        (self.root / "manual.txt").write_text("test private output")
        self.grants = api.tool_grants("workspace")

    async def example(self, calls=FLOW, **kw):
        provider = Scenario(*calls)
        await api.run_agent(
            "private original question",
            provider,
            **self.scope,
            policy=api.ToolPolicy(self.grants),
            max_steps=len(calls) + 1,
            **kw,
        )
        return api.list_tasks(**self.scope)[0].number

    async def propose(self, flow=FLOW, name="inspect"):
        ids = [await self.example(flow), await self.example(flow)]
        return api.propose_workflow(name, ids, authorized=True, **self.scope)

    async def test_consent_only_scoped_selected_steps_without_dialogue(self):
        first = await self.example()
        second = await self.example((("list_files", {"path": ".", "limit": 100}), READ))
        await self.example((READ, SEARCH))
        self.assertEqual(api.list_workflows(**self.scope), [])
        for auth in (False, 1, "yes"):
            with self.assertRaisesRegex(ValueError, "授权"):
                api.propose_workflow(
                    "inspect", [first, second], authorized=auth, **self.scope
                )
        item = api.propose_workflow(
            "inspect", [first, second], authorized=True, **self.scope
        )
        self.assertEqual(item.state, "pending")
        self.assertEqual(item.tasks, (first, second))
        self.assertEqual([op.name for op in item.steps], ["list_files", "read_file"])
        self.assertNotIn("private", repr(item))
        self.assertEqual(api.list_workflows(**self.scope), [item])
        self.assertFalse(
            api.list_workflows(home=self.scope["home"], workspace=self.root / "other")
        )
