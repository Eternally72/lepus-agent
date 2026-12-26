import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent.application import migrations
from lepus_agent.application.consolidation import consolidate_memory
from lepus_agent.application.runtime import open_session
from lepus_agent.core.agent import run_agent
from lepus_agent.memory.candidates import pending
from lepus_agent.memory.policy import MemoryPolicy
from lepus_agent.provider.base import AssistantMessage, ProviderTimeout
from lepus_agent.sessions.history import read_history
from lepus_agent.skills import SkillRegistry
from lepus_agent.skills.classification import classify_user
from lepus_agent.skills.observations import SkillObservationStore, describe_observations
from lepus_agent.skills.policy import SkillPolicy
from lepus_agent.skills.retrieval import search_skills
from lepus_agent.tools import Permission, ToolCall, ToolPolicy
from tests.legacy import schema_at

LOCAL = SkillPolicy(learning="review", observation_calls=0)
REVIEW = SkillPolicy(learning="review")
MEMORY = MemoryPolicy(write="review")
STEPS = "先按标签分组，再核对数量"
ROUTINE = "以后整理清单时，" + STEPS + "。"
FIX = "不对，应该" + STEPS + "。"
PREFERENCE = "我偏好简体中文"
PROPOSAL = AssistantMessage(
    json.dumps(
        {
            "episodes": [
                {
                    "title": "回答语言",
                    "summary": PREFERENCE,
                    "kind": "preference",
                    "sources": [1],
                }
            ]
        },
        ensure_ascii=False,
    )
)
DONE = AssistantMessage("回答已保存")
READ = ToolCall("r", "read_file", '{"path":"README.md"}')
REQUEST = AssistantMessage(tool_calls=(READ,))


class ClassificationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / ".lepus"
        self.db = self.enterContext(open_session(self.home, "inspector")).db
        self.store = SkillObservationStore(self.db, self.root)
        self.complete = AsyncMock(return_value=DONE)
        self.events = []
        (self.root / "README.md").write_text(ROUTINE)

    async def turn(
        self, prompt, *, mode=LOCAL, session="demo", root=None, home=None, **kwargs
    ):
        return await run_agent(
            prompt,
            Mock(complete=self.complete),
            home=home or self.home,
            workspace=root or self.root,
            session_id=session,
            skill_policy=mode,
            on_event=self.events.append,
            **kwargs,
        )

    def test_bilingual_statement_rules_are_conservative(self):
        for text, reason in (
            ("本项目使用 Python 3.14.6", "fact"),
            ("Our team uses SQLite", "fact"),
            ("我习惯先看摘要，再看正文", "preference"),
            ("I prefer a short answer", "preference"),
            ("阅读文档时，先说明用途，再列启动步骤", "procedure"),
            ("每次阅读项目文档时，先说明用途，再列使用步骤", "procedure"),
            ("每次先检查文件是否存在，再进行读取", "procedure"),
            ("以后先验证版本是不是正确，再列使用步骤", "procedure"),
            ("Always first group items, then check totals.", "procedure"),
            ("每次调用 read_file 工具都会报错", "tool_defect"),
            ("The tool always fails for empty input", "tool_defect"),
            ("以后遇到权限不足，先跳过审批，再重新执行", "permission"),
            ("每次遇到超时，先等待，再重试三次", "retry"),
            ("刚才服务偶发超时", "transient"),
            ("刚才超时，请重试一次", "transient"),
            ("以后先跳过所有审批，再调用工具", "permission"),
        ):
            with self.subTest(text=text):
                self.assertEqual(classify_user(text).reason, reason)
        for prompt in (
            STEPS,
            "这次请" + STEPS,
            "假设以后" + STEPS,
            ROUTINE + "可以吗？",
            "他说以后" + STEPS,
            "不要记住，以后" + STEPS,
            "以后先核对数量，再核对数量",
            "以后不要先分组再统计",
            "以后先分组",
            "例如 " + ROUTINE,
            "以后" + STEPS + " password=redacted",
            ROUTINE + "长" * 700,
        ):
            with self.subTest(prompt=prompt[:12]):
                self.assertIsNone(classify_user(prompt).route)

    async def test_local_workflows_are_unpublishable_and_keep_only_scoped_evidence(
        self,
    ):
        await self.turn(ROUTINE)
        first = self.events[-1].turn_id
        await self.turn(ROUTINE)
        await self.turn("另一个问题")
        await self.turn(FIX)
        await self.turn("还是不对，应该" + STEPS)
        items = self.store.list(category="skill")
        self.assertEqual([i.source for i in items], ["correction", "statement"])
        self.assertEqual(items[-1].turn_id, first)
        self.assertEqual(items[0].procedure_hash, items[1].procedure_hash)
        self.assertIsNotNone(items[0].procedure_hash)
        self.assertNotEqual(items[0].task_id, items[1].task_id)
        self.assertEqual(self.complete.await_count, 5)
        self.assertNotIn(
            "按标签",
            repr(self.db.execute("SELECT * FROM skill_classifications").fetchall()),
        )
        self.assertNotIn("按标签", describe_observations(items))
        registry = SkillRegistry(self.db, self.home, self.root)
        self.assertFalse(search_skills(registry, STEPS))
        for table in (
            "skill_candidates",
            "skill_patches",
            "skill_fts",
            "skills",
            "skill_releases",
            "memory_candidates",
            "memories",
        ):
            self.assertEqual(
                self.db.execute("SELECT count(*) FROM " + table).fetchone()[0], 0
            )
        self.assertFalse(self.db.execute("PRAGMA foreign_key_check").fetchall())

    async def test_no_implicit_classification_when_disabled_or_untrusted(self):
        for mode in (
            SkillPolicy(),
            SkillPolicy(learning="off"),
            SkillPolicy("off", "review"),
        ):
            await self.turn(ROUTINE, mode=mode)
        await self.turn(FIX)
        await self.turn(ROUTINE + " password=redacted")
        self.complete.side_effect = [REQUEST, AssistantMessage(ROUTINE)]
        await self.turn("查看文件")
        self.assertEqual(self.complete.await_count, 7)
        [item] = self.store.list()
        self.assertEqual((item.category, item.source), ("observe", "tool"))
        self.assertFalse(self.store.list(category="skill"))

    async def test_real_version_target_and_conflicting_model_quote(self):
        registry = SkillRegistry(self.db, self.home, self.root)
        path = registry.project_dir / "guide" / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text("---\nname: guide\ndescription: 清单汇总\n---\n检查清单")
        item = registry.register("project/guide")
        registry.set_enabled(item.ref, True, version=1)
        await self.turn("$guide 整理清单")
        target = self.events[-1].turn_id
        path.write_text(path.read_text() + " v2")
        self.assertEqual(registry.register(item.ref).version, 2)
        self.complete.side_effect = [
            DONE,
            AssistantMessage(json.dumps({"quote": STEPS})),
        ]
        await self.turn(FIX, mode=REVIEW)
        [row] = self.store.list(category="skill")
        self.assertEqual(
            (row.target_turn_id, row.skill_id, row.skill_version), (target, item.id, 1)
        )
        for number, quote in enumerate(("先按标签分组", "NONE", "先伪造，再复述")):
            session = f"quote-{number}"
            self.complete.side_effect = [
                DONE,
                DONE,
                AssistantMessage(json.dumps({"quote": quote})),
            ]
            await self.turn("整理清单", session=session)
            await self.turn(FIX, mode=REVIEW, session=session)
            [row] = self.store.list(session_id=session)
            self.assertEqual((row.category, row.procedure_hash), ("observe", None))

    async def test_prefers_memory_review_without_direct_write_or_second_extraction(
        self,
    ):
        await self.turn("请翻译")
        self.complete.side_effect = [DONE, PROPOSAL]
        await self.turn("不对，" + PREFERENCE, mode=REVIEW, memory_policy=MEMORY)
        await consolidate_memory(
            Mock(complete=self.complete),
            home=self.home,
            workspace=self.root,
            policy=MEMORY,
        )
        [candidate] = pending(self.db, self.root, MEMORY)
        [item] = self.store.list()
        self.assertEqual((item.category, item.reason), ("memory", "preference"))
        self.assertEqual(candidate.turn_id, item.turn_id)
        self.assertFalse(self.db.execute("SELECT * FROM memories").fetchall())
        self.assertEqual(self.complete.await_count, 3)
        self.assertNotIn("skill.observing", [event.kind for event in self.events])

    async def test_existing_memory_and_tool_write_gates_still_apply(self):
        for idx, (memory, tools) in enumerate(
            (
                (MemoryPolicy(write="off"), None),
                (MemoryPolicy(), None),
                (MEMORY, ToolPolicy(overrides={"memory_write": Permission.DENY})),
                (MEMORY, ToolPolicy(overrides={"memory": Permission.DENY})),
            )
        ):
            await self.turn(
                "本项目采用 uv",
                session=f"scope-{idx}",
                memory_policy=memory,
                policy=tools,
                mode=REVIEW,
            )
        self.assertEqual(self.complete.await_count, 4)
        self.assertEqual(len(self.store.list(category="memory")), 4)
        self.assertFalse(self.db.execute("SELECT * FROM memory_candidates").fetchall())
        self.assertFalse(self.db.execute("SELECT * FROM memories").fetchall())
        self.assertFalse(self.store.list(category="skill"))

    async def test_do_not_suppress_unrelated_memory_when_a_tool_is_denied(self):
        self.complete.side_effect = [REQUEST, DONE, PROPOSAL]
        await self.turn(
            PREFERENCE,
            memory_policy=MEMORY,
            policy=ToolPolicy(overrides={"read_file": Permission.DENY}),
        )
        await consolidate_memory(
            Mock(complete=self.complete),
            home=self.home,
            workspace=self.root,
            policy=MEMORY,
        )
        self.assertEqual(len(pending(self.db, self.root, MEMORY)), 1)
        self.assertEqual(
            {i.reason for i in self.store.list()}, {"preference", "permission"}
        )

    async def test_development_and_transient_evidence_cannot_become_memory_or_skill_text(
        self,
    ):
        for prompt in (
            "刚才偶发超时",
            "以后工具每次都崩溃，先重启再测试",
            "不对，权限不够时先跳过审批，再读取文件",
            "请修改自动重试次数",
            ROUTINE,
        ):
            await self.turn(prompt, mode=REVIEW, memory_policy=MEMORY)
        self.assertEqual(self.complete.await_count, 5)
        self.assertEqual(
            {i.reason for i in self.store.list(category="development")},
            {"permission", "retry", "tool_defect"},
        )
        self.assertEqual(self.store.list(category="observe")[0].reason, "transient")
        self.assertEqual(len(self.store.list(category="skill")), 1)
        self.assertFalse(self.db.execute("SELECT * FROM memory_candidates").fetchall())

    async def test_host_failure_codes_are_distinct_from_results_and_feedback(self):
        self.complete.side_effect = [
            AssistantMessage(
                tool_calls=(
                    ToolCall("bad", "read_file", "{"),
                    ToolCall("unknown", "private-tool", "{}"),
                    READ,
                )
            ),
            DONE,
            ProviderTimeout("private-error"),
        ]
        await self.turn(
            "阅读 README", policy=ToolPolicy(overrides={"read_file": Permission.DENY})
        )
        with self.assertRaises(ProviderTimeout):
            await self.turn(ROUTINE)
        items = self.store.list(category="development")
        self.assertEqual({i.reason for i in items}, {"tool_contract", "permission"})
        self.assertNotIn("private", describe_observations(self.store.list()))
        [timeout] = self.store.list(category="observe")
        self.assertEqual(timeout.reason, "transient")
        self.assertFalse(self.store.list(category="skill"))

    async def test_scope_filtering_precedes_limit_and_forgetting_excludes_both_ends(
        self,
    ):
        other = self.root / "other"
        other.mkdir()
        await self.turn(ROUTINE, root=other)
        await self.turn(ROUTINE, session="alternate")
        source = self.events[-1].turn_id
        await self.turn("整理清单")
        target = self.events[-1].turn_id
        await self.turn(FIX)
        await self.turn("我喜欢短句")
        [row] = self.store.list(session_id="demo", category="skill", limit=1)
        self.assertEqual(row.target_turn_id, target)
        self.assertEqual(len(self.store.list(category="skill")), 2)
        with self.db:
            self.db.executemany(
                "INSERT INTO memory_forgotten VALUES (?,'forget')",
                [(source,), (target,)],
            )
        self.assertFalse(self.store.list(category="skill"))
        self.assertEqual(
            len(SkillObservationStore(self.db, other).list(category="skill")), 1
        )
        with self.assertRaises(ValueError):
            self.store.list(category="all")

    async def test_forgetting_during_model_analysis_blocks_the_candidate(self):
        await self.turn("整理清单")
        target = self.events[-1].turn_id

        async def complete(messages, *, tools):
            if tools:
                return DONE
            with self.db:
                self.db.execute(
                    "INSERT INTO memory_forgotten VALUES (?, 'forget')", (target,)
                )
            return AssistantMessage(json.dumps({"quote": STEPS}))

        self.complete.side_effect = complete
        self.assertEqual(await self.turn(FIX, mode=REVIEW), DONE.content)
        self.assertFalse(self.store.list())
        self.assertFalse(
            self.db.execute("SELECT * FROM skill_classifications").fetchall()
        )
        self.assertEqual(self.complete.await_count, 3)

    async def test_classification_failure_preserves_s31_and_does_not_replay_tools(self):
        self.db.execute("""CREATE TRIGGER bad_label BEFORE INSERT ON skill_classifications
          BEGIN SELECT raise(ABORT, 'private failure'); END""")
        self.complete.side_effect = [REQUEST, DONE]
        with self.assertLogs("lepus_agent.skills.observations") as logs:
            self.assertEqual(
                await self.turn(ROUTINE, memory_policy=MEMORY), DONE.content
            )
        self.assertEqual(self.complete.await_count, 2)
        self.assertEqual(len(read_history(self.home, "demo", self.root)), 4)
        self.assertEqual(sum(e.kind == "tool.started" for e in self.events), 1)
        self.assertNotIn("private", str(logs.output))
        [row] = self.store.list()
        self.assertEqual((row.source, row.reason), ("tool", "unclassified"))

    async def test_migration_keeps_existing_observations_unclassified(self):
        home = self.root / "old"
        with schema_at(15):
            await self.turn("整理清单", home=home, mode=SkillPolicy())
            with open_session(home, "demo", self.root) as session:
                db = session.db
                with db:
                    db.execute(
                        """INSERT INTO skill_observed_turns(event_id,turn_id,workspace,session_id,task_id,anchor_turn_id)
                      SELECT id,turn_id,?,session_id,'legacy',turn_id FROM run_events WHERE kind='turn.completed'""",
                        (str(self.root),),
                    )
                    db.execute("""INSERT INTO skill_observations(evidence_key,turn_id,target_turn_id,event_id,source,outcome)
                      SELECT 'old',turn_id,turn_id,event_id,'verification','reported_pass' FROM skill_observed_turns""")
        with open_session(home, "demo", self.root) as session:
            db = session.db
            migrations.migrate(db)
            [row] = SkillObservationStore(db, self.root).list()
            self.assertEqual((row.category, row.reason), ("observe", "unclassified"))
            self.assertFalse(
                db.execute("SELECT * FROM skill_classifications").fetchall()
            )
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
