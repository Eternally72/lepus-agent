"""Run S34 through S44 with isolated files, SQLite and simulated providers."""

import sqlite3
import subprocess
import sys
import unittest
from dataclasses import replace
from unittest.mock import AsyncMock, Mock, patch

from lepus_agent import api
from lepus_agent.application import migrations
from lepus_agent.core.agent import run_agent
from lepus_agent.memory.store import AtomicStore
from lepus_agent.provider.base import AssistantMessage, ProviderTimeout
from lepus_agent.skills import SkillRegistry, SkillUsageStore
from lepus_agent.skills.admission import mark
from lepus_agent.skills.commands import open_registry
from lepus_agent.skills.decisions import judge_release
from lepus_agent.skills.generation import generate
from lepus_agent.skills.learning import create_draft, from_turns
from lepus_agent.skills.monitoring import (
    check_feedback,
    describe_rollout,
    health,
    rollout_list,
)
from lepus_agent.skills.policy import SkillPolicy
from lepus_agent.skills.releases import preview_release, publish_release
from lepus_agent.skills.reviews import decide, pending
from lepus_agent.skills.rollouts import (
    COOLDOWN,
    get_rollout,
    maintain,
    pause,
    restore,
    rollout,
)
from lepus_agent.tools import Permission
from tests.legacy import schema_at
from tests.test_skill_decisions import REF, SOURCE, CandidateFixture, suite


class RolloutTests(CandidateFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.policy = replace(
            self.policy, skills=replace(self.policy.skills, learning="auto")
        )

    async def ready(self, *, source=SOURCE):
        await self.seed(source=source)
        await self.report()
        result = self.outcome()
        self.assertEqual(result.verdict, "eligible", result.describe())
        return result.id

    def publish(self, number=1):
        return rollout(self.registry, number, load_policy=lambda: self.policy)

    def info(self):
        return describe_rollout(self.registry, 1)

    def unchanged(self):
        self.assertEqual(self.registry.resolve(REF).version, 1)
        self.assertEqual(self.path.read_text(), SOURCE)
        self.assertEqual(rollout_list(self.registry), "当前项目暂无代批发布记录")
        self.assertFalse(self.db.execute("SELECT * FROM skill_publications").fetchall())
        self.assertFalse(
            self.db.execute("SELECT * FROM skill_rollout_inputs").fetchall()
        )

    async def send(self, text, session="follow", *, error=None):
        events = []
        await run_agent(
            text,
            Mock(
                complete=AsyncMock(
                    return_value=AssistantMessage("模拟答复"), side_effect=error
                )
            ),
            home=self.home,
            workspace=self.root,
            session_id=session,
            skill_policy=self.policy.skills,
            on_event=events.append,
        )
        return events

    def accept_all(self):
        entries = pending(self.registry)
        self.assertTrue(entries)
        for entry in entries:
            decide(self.registry, entry.code, "accept", policy=self.policy.skills)
        self.candidate = generate(self.registry, REF, policy=self.policy.skills)

    async def test_release_is_atomic_enabled_bound_and_idempotent_across_reopen(self):
        decision = await self.ready()
        self.assertIn("已启用", self.publish(decision))
        with open_registry(self.home) as registry:
            current = registry.resolve(REF)
            self.assertEqual(current.document, self.candidate.document)
            self.assertEqual(self.path.read_bytes(), current.document.source.encode())
            self.assertEqual(
                (
                    current.version,
                    current.parent_version,
                    current.author,
                    current.reason,
                ),
                (2, 1, "agent", "learn:rollout"),
            )
            self.assertEqual(
                self.db.execute("SELECT rowid FROM skill_fts").fetchall(),
                [(current.skill_id,)],
            )
            self.assertEqual(
                self.db.execute("SELECT * FROM skill_rollout_inputs").fetchall(),
                [(current.skill_id, 2, self.turn)],
            )
            self.assertIn(
                "未重复", rollout(registry, decision, load_policy=lambda: self.policy)
            )
        self.assertEqual(self.registry.get(REF).version, 2)
        self.assertNotIn("核对数量", self.info())
        self.assertIn("本次冷却", self.info())
        self.assertFalse(self.db.execute("PRAGMA foreign_key_check").fetchall())

    async def test_batch_replaces_multiple_steps_once_and_preserves_rule_identities(
        self,
    ):
        self.policy = replace(
            self.policy, skills=replace(self.policy.skills, approval="auto")
        )
        source = SOURCE.replace("2. 核对总量", "2. 核对总量\n3. 汇总凭证\n4. 校验页号")
        await self.seed(source=source)
        events = await self.send("每次复核清单时，先汇总凭证，再校验行号。")
        mark(
            self.registry,
            "follow",
            events[-1].turn_id,
            "priority",
            policy=self.policy.skills,
        )
        self.accept_all()
        self.assertEqual(len(self.candidate.edits), 2)
        data = suite()
        for case in data["cases"]:
            if case["kind"] == "trigger":
                case["require"] = [*case["require"], "校验行号"]
        await self.report(data)
        self.publish(self.outcome().id)
        after = self.registry.resolve(REF)
        before = self.candidate.base
        self.assertEqual([r.id for r in after.rules], [r.id for r in before.rules])
        self.assertEqual(
            [r.revision for r in after.rules if r.kind == "step"], [1, 2, 1, 2]
        )
        self.assertEqual(get_rollout(self.registry, 1).edits, 2)
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM skill_rollout_inputs").fetchone(),
            (2,),
        )
        restore(self.registry, 1, "regression")
        self.assertEqual(self.path.read_text(), source)
        self.assertEqual(
            [r.id for r in self.registry.snapshot(REF).rules],
            [r.id for r in before.rules],
        )

    async def test_cooldown_survives_rollback_and_expires_exactly_after_seven_days(
        self,
    ):
        await self.ready()
        self.publish()
        first = get_rollout(self.registry, 1)
        restore(self.registry, 1, "manual")
        self.registry.set_enabled(REF, True, version=3)
        self.accept_all()
        await self.report()
        decision = self.outcome().id
        for elapsed in (-60, 0, COOLDOWN - 1):
            with (
                patch(
                    "lepus_agent.skills.rollouts.time",
                    return_value=first.published_at + elapsed,
                ),
                self.assertRaisesRegex(ValueError, "7 天"),
            ):
                self.publish(decision)
            self.assertEqual(self.registry.resolve(REF).version, 3)
            self.assertEqual(self.path.read_text(), SOURCE)
            self.assertFalse(
                self.db.execute("SELECT * FROM skill_publications").fetchall()
            )
        with patch(
            "lepus_agent.skills.rollouts.time",
            return_value=first.published_at + 7 * 86400,
        ):
            self.publish(decision)
        self.assertEqual(self.registry.resolve(REF).version, 4)
        self.assertEqual(get_rollout(self.registry, 2).base_version, 3)
        self.assertEqual(rollout_list(self.registry).count("代批发布"), 2)

    async def test_manual_or_review_mode_and_v21_decisions_cannot_authorize_a_release(
        self,
    ):
        await self.seed()
        await self.report()
        review = replace(
            self.policy, skills=replace(self.policy.skills, learning="review")
        )
        old = self.outcome(review)
        self.assertEqual(old.verdict, "eligible")
        with self.assertRaises(ValueError):
            self.publish(old.id)
        current = self.outcome()
        for change in (
            {"approval": "manual"},
            {"learning": "off"},
            {"learning": "review"},
            {"activation": "off"},
        ):
            with self.assertRaisesRegex(ValueError, "代批发布要求"):
                rollout(
                    self.registry,
                    current.id,
                    load_policy=lambda change=change: replace(
                        self.policy, skills=replace(self.policy.skills, **change)
                    ),
                )
        self.unchanged()

    async def test_recheck_after_lock_rejects_permission_change_or_manual_edit(self):
        await self.ready()
        changed = replace(self.policy, read_file=Permission.DENY)
        with self.assertRaises(ValueError):
            rollout(
                self.registry, 1, load_policy=Mock(side_effect=[self.policy, changed])
            )
        self.unchanged()
        calls = 0

        def load():
            nonlocal calls
            calls += 1
            if calls == 2:
                self.path.write_text("用户并发编辑")
            return self.policy

        with (
            self.assertLogs("lepus_agent.skills.publication", level="WARNING"),
            self.assertRaises(ValueError),
        ):
            rollout(self.registry, 1, load_policy=load)
        self.assertEqual(self.path.read_text(), "用户并发编辑")
        self.assertEqual(self.registry.get(REF).version, 1)
        self.assertIn("暂无", rollout_list(self.registry))

    async def test_negative_pending_stale_or_revoked_decision_cannot_be_consumed(self):
        await self.seed()
        first = self.outcome()
        with self.assertRaisesRegex(ValueError, "待人工审核"):
            self.publish(first.id)
        await self.report()
        ok = self.outcome()
        self.registry.set_enabled(REF, False, version=1)
        self.registry.set_enabled(REF, True, version=1)
        with self.assertRaises(ValueError):
            self.publish(ok.id)
        data = suite()
        data["cases"][2]["require"] = ["核对总量"]
        await self.report(data)
        blocked = self.outcome()
        with self.assertRaisesRegex(ValueError, "阻止发布"):
            self.publish(blocked.id)
        self.unchanged()

    async def test_delegation_changes_invalidate_consent_even_after_returning_to_agent(
        self,
    ):
        await self.ready()
        maintain(self.registry, REF, 1, "user", policy=SkillPolicy(learning="off"))
        with self.assertRaises(ValueError):
            self.publish()
        with self.assertRaises(ValueError):
            maintain(self.registry, REF, 1, "agent", policy=SkillPolicy())
        maintain(self.registry, REF, 1, "agent", policy=self.policy.skills)
        with self.assertRaises(ValueError):
            self.publish()
        self.accept_all()
        await self.report()
        self.assertIn("已启用", self.publish(self.outcome().id))
        self.assertEqual(
            self.db.execute(
                "SELECT owner FROM skill_maintenance ORDER BY id"
            ).fetchall(),
            [("user",), ("agent",)],
        )

    async def test_user_skill_and_foreign_workspace_cannot_be_delegated(self):
        await self.seed(origin="user")
        for ref in (REF, "global/checklist", "checklist"):
            with self.assertRaises(ValueError):
                maintain(self.registry, ref, 1, "agent", policy=self.policy.skills)
        self.assertEqual(self.registry.get(REF).owner, "user")

    async def test_rollback_restores_exact_crlf_bytes_and_never_replays_old_authorization(
        self,
    ):
        source = SOURCE.replace("\n", "\r\n")
        await self.ready(source=source)
        self.publish()
        self.assertIn("已停用", pause(self.registry, 1, "safety"))
        self.assertFalse(self.registry.list())
        self.assertFalse(self.db.execute("SELECT * FROM skill_fts").fetchall())
        self.assertIn("未启用", restore(self.registry, 1, "regression"))
        self.assertEqual(self.path.read_bytes(), source.encode())
        self.assertEqual(
            self.registry.snapshot(REF).document, self.candidate.base.document
        )
        self.assertFalse(self.registry.get(REF).enabled)
        self.assertIn("安全风险", self.info())
        self.assertIn("恢复为 v3", self.info())
        self.assertIn("未重复", self.publish())
        self.assertFalse(self.registry.get(REF).enabled)
        with self.assertRaises(ValueError):
            pause(self.registry, 1, "manual")
        with self.assertRaises(ValueError):
            restore(self.registry, 1, "manual")

    async def test_failed_sql_after_file_replace_restores_disk_index_and_clock(self):
        await self.ready()
        self.db.execute("""CREATE TRIGGER fail_rollout BEFORE DELETE ON skill_publications
                           WHEN (SELECT max(version) FROM skills)>1
                           BEGIN SELECT RAISE(ABORT,'interrupted'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.publish()
        self.unchanged()
        self.db.execute("DROP TRIGGER fail_rollout")
        self.publish()
        self.assertEqual(self.registry.resolve(REF).version, 2)

    async def test_migration_has_no_implicit_delegation_or_rollout(self):
        self.policy = replace(
            self.policy, skills=replace(self.policy.skills, learning="review")
        )
        with schema_at(21):
            await self.ready()
            self.assertEqual(self.db.execute("PRAGMA user_version").fetchone(), (21,))
        with open_registry(self.home) as registry:
            self.assertEqual(
                registry.db.execute("PRAGMA user_version").fetchone(),
                (len(migrations.MIGRATIONS),),
            )
            self.assertEqual(judge_release(registry, 1, policy=self.policy).id, 1)
            self.assertIn("暂无", rollout_list(registry))
            self.assertFalse(
                registry.db.execute("SELECT * FROM skill_maintenance").fetchall()
            )

    async def test_physical_undo_and_emergency_stop_cannot_touch_another_workspace(
        self,
    ):
        await self.ready()
        other = SkillRegistry(self.db, self.home, self.root / "other")
        with self.assertRaises(ValueError):
            rollout(other, 1, load_policy=lambda: self.policy)
        self.publish()
        self.assertIn("暂无", rollout_list(other))
        for command in (restore, pause):
            with self.assertRaises(ValueError):
                command(other, 1, "safety")
        with self.assertRaises(ValueError):
            describe_rollout(other, 1)
        self.path.write_text("手工编辑的内容")
        with self.assertRaisesRegex(ValueError, "文件已变化"):
            restore(self.registry, 1, "manual")
        pause(self.registry, 1, "manual")
        self.assertFalse(self.registry.list())
        self.assertEqual(self.path.read_text(), "手工编辑的内容")

    async def test_failed_restore_commits_neither_action_nor_version(self):
        await self.ready()
        self.publish()
        self.db.execute("""CREATE TRIGGER fail_restore BEFORE INSERT ON skill_rollout_actions
                           BEGIN SELECT RAISE(ABORT,'interrupted'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            restore(self.registry, 1, "manual")
        self.assertEqual(self.registry.resolve(REF).version, 2)
        self.assertEqual(self.path.read_text(), self.candidate.document.source)
        self.assertFalse(
            self.db.execute("SELECT * FROM skill_rollout_actions").fetchall()
        )

    async def test_two_independent_failed_verifications_pause_only_the_published_version(
        self,
    ):
        await self.ready()
        await self.send("$checklist 旧任务")
        await self.send("测试失败")
        self.publish()
        await self.send("$checklist 入库清单一")
        await self.send("验证失败")
        await self.send("再试一次")
        await self.send("验证失败")
        skill = self.registry.get(REF)
        self.assertTrue(skill.enabled)
        self.assertEqual(health(self.registry, skill.id, 1).negative_tasks, 1)
        self.assertEqual(health(self.registry, skill.id, 2).negative_tasks, 1)
        await self.send("$checklist 入库清单二")
        events = await self.send("测试失败")
        self.assertEqual([e.detail for e in events if e.kind == "skill.paused"], ["1"])
        self.assertFalse(self.registry.get(REF).enabled)
        self.assertFalse(self.db.execute("SELECT * FROM skill_fts").fetchall())
        self.assertIn("agent 停用 v2", self.info())
        self.assertIn("明确负面反馈 2 个任务", self.info())
        self.assertEqual(self.path.read_text(), self.candidate.document.source)
        restore(self.registry, 1, "safety")
        self.assertEqual(self.path.read_text(), SOURCE)

    async def test_corrections_and_timeout_are_visible_without_triggering_auto_pause(
        self,
    ):
        await self.ready()
        self.publish()
        for i in range(2):
            await self.send(f"$checklist 任务{i}")
            await self.send("错了，请重新核对数量")
            with self.assertRaises(ProviderTimeout):
                await self.send(
                    f"$checklist 中断任务{i}", error=ProviderTimeout("slow")
                )
        current = self.registry.resolve(REF)
        stats = health(self.registry, current.skill_id, 2)
        self.assertEqual(
            (stats.failures, stats.corrections, stats.negative_tasks), (2, 2, 0)
        )
        self.assertNotIn("slow", self.info())

    async def test_rating_clear_and_later_pass_are_counted_live_not_as_new_failures(
        self,
    ):
        await self.ready()
        self.publish()
        usage = SkillUsageStore(self.db, self.root)
        first = (await self.send("$checklist 首批物料"))[-1].turn_id
        usage.set_feedback(first, "unhelpful")
        await self.send("测试失败")
        await self.send("测试通过")
        usage.set_feedback(first, None)
        self.assertEqual(
            health(self.registry, self.registry.get(REF).id, 2).negative_tasks, 0
        )
        for name in ("货物", "纸箱"):
            last = (await self.send(f"$checklist 整理{name}"))[-1].turn_id
            usage.set_feedback(last, "unhelpful")
        self.assertIsNone(
            check_feedback(self.registry, last, SkillPolicy(learning="review"))
        )
        self.assertTrue(self.registry.get(REF).enabled)
        self.assertEqual(check_feedback(self.registry, last, self.policy.skills), 1)
        self.assertIsNone(check_feedback(self.registry, last, self.policy.skills))
        self.registry.set_enabled(REF, True, version=2)
        self.assertIsNone(check_feedback(self.registry, last, self.policy.skills))
        self.assertTrue(self.registry.get(REF).enabled)

    async def test_task_feedback_follows_loaded_ancestors_but_not_restored_base(self):
        await self.ready()
        self.publish()
        await self.send("$checklist 归档材料", session="report")
        await create_draft(
            self.registry, from_turns(self.registry, "report", "last"), name="handoff"
        )
        proposal = preview_release(self.registry, "draft/1")
        publish_release(self.registry, "draft/1", proposal.confirmation)
        self.registry.set_enabled("project/handoff", True, version=1)
        scope = {"home": self.home, "workspace": self.root}
        api.record_task_feedback(1, "unhelpful", **scope)
        self.assertFalse(self.registry.list())
        with self.assertRaisesRegex(ValueError, "示范"):
            from_turns(self.registry, "report", "last")
        self.registry.rollback(REF, 1, version=2)
        self.registry.set_enabled(REF, True, version=3)
        self.assertEqual(self.registry.resolve(REF).version, 3)
        self.assertTrue(self.registry.get("project/handoff").held)
        with self.assertRaisesRegex(ValueError, "示范"):
            self.registry.rollback(REF, 2, version=3)
        api.record_task_feedback(1, None, **scope)
        self.assertEqual(len(self.registry.list()), 2)

    async def test_feedback_after_manual_rollback_cannot_disable_a_newer_version(self):
        await self.ready()
        self.publish()
        usage = SkillUsageStore(self.db, self.root)
        for name in ("甲", "乙"):
            turn = (await self.send(f"$checklist 清单{name}"))[-1].turn_id
            usage.set_feedback(turn, "unhelpful")
        self.registry.rollback(REF, 1, version=2)
        self.registry.set_enabled(REF, True, version=3)
        self.assertIsNone(check_feedback(self.registry, turn, self.policy.skills))
        self.assertEqual(self.registry.resolve(REF).version, 3)

    async def test_rejected_auto_pause_does_not_lose_the_completed_chat_turn(self):
        await self.ready()
        self.publish()
        await self.send("$checklist 第一次")
        await self.send("验收失败")
        await self.send("$checklist 第二次")
        self.db.execute("""CREATE TRIGGER fail_pause BEFORE INSERT ON skill_rollout_actions
                        BEGIN SELECT RAISE(ABORT,'interrupted'); END""")
        with self.assertLogs("lepus_agent.skills.monitoring", level="WARNING"):
            events = await self.send("验收失败")
        self.assertEqual(events[-1].kind, "turn.completed")
        self.assertEqual(self.registry.resolve(REF).version, 2)
        self.assertFalse(
            self.db.execute("SELECT * FROM skill_rollout_actions").fetchall()
        )

    async def test_correction_then_forgetting_erases_only_affected_versions_and_derived_drafts(
        self,
    ):
        await self.ready()
        store = AtomicStore(self.db, self.root, self.turn)
        memory = store.record("此轮含有测试资料")
        self.publish()
        await self.send("$checklist 派生任务", session="other")
        await create_draft(
            self.registry, from_turns(self.registry, "other", "last"), name="report"
        )
        proposal = preview_release(self.registry, "draft/1")
        publish_release(self.registry, "draft/1", proposal.confirmation)
        self.registry.set_enabled("project/report", True, version=1)
        self.path.write_text(self.candidate.document.source + "\n增加说明\n")
        self.assertFalse(self.registry.scan())
        self.registry.set_enabled(REF, True, version=3)
        store.revise(memory.id, 1, "更正测试资料", correction=True)
        self.assertFalse(self.registry.list())
        self.assertIn("核对数量", self.path.read_text())
        self.assertIn("已撤回", self.info())
        store.forget(memory.id, 2)
        self.assertNotIn("核对数量", self.path.read_text())
        self.assertIn("已清除", self.path.read_text())
        self.assertIn(
            "已清除", (self.registry.project_dir / "report/SKILL.md").read_text()
        )
        self.assertEqual(self.registry.snapshot(REF, version=1).document.source, SOURCE)
        with self.assertRaises(ValueError):
            self.registry.snapshot(REF, version=2)
        with self.assertRaises(ValueError):
            self.registry.set_enabled(REF, True, version=3)
        self.assertFalse(self.db.execute("PRAGMA foreign_key_check").fetchall())

    async def test_forgotten_rollout_cannot_erase_already_restored_independent_base(
        self,
    ):
        await self.ready()
        store = AtomicStore(self.db, self.root, self.turn)
        memory = store.record("一次流程修正")
        self.publish()
        restore(self.registry, 1, "manual")
        self.registry.set_enabled(REF, True, version=3)
        store.revise(memory.id, 1, "已更正", correction=True)
        with self.assertRaisesRegex(ValueError, "失效"):
            self.registry.rollback(REF, 2, version=3)
        store.forget(memory.id, 2)
        self.assertEqual(self.path.read_text(), SOURCE)
        self.assertEqual(self.registry.resolve(REF).version, 3)
        self.assertIn("已撤回", self.info())
        with self.assertRaises(ValueError):
            self.registry.rollback(REF, 2, version=3)

    async def test_forget_preserves_unregistered_user_edits_and_retries_cleanup(self):
        await self.ready()
        store = AtomicStore(self.db, self.root, self.turn)
        memory = store.record("一次流程修正")
        self.publish()
        contents = self.path.read_text()
        self.path.write_text("用户的新文件")
        with self.assertLogs("lepus_agent.skills.publication", level="WARNING"):
            store.forget(memory.id, 1)
        self.assertEqual(self.path.read_text(), "用户的新文件")
        self.path.write_text(contents)
        with open_registry(self.home) as registry:
            self.assertFalse(registry.list())
        self.assertIn("已清除", self.path.read_text())

    def crash(self, operation):
        # Stop a separate process between os.replace and the SQLite commit.
        program = """
import os,sys
from pathlib import Path
from lepus_agent.config import Settings
from lepus_agent.skills.assessments import Configuration
from lepus_agent.skills.commands import open_registry
from lepus_agent.skills.judgment import ReleasePolicy
from lepus_agent.skills.policy import SkillPolicy
from lepus_agent.skills.rollouts import restore,rollout
home = Path.cwd()/".lepus"
policy = ReleasePolicy(SkillPolicy(learning="auto",approval="assisted"),
    Configuration.freeze(Settings("https://fixture.invalid/private-endpoint",
                                 "fixture-model","private-key",home=home)))
replace = os.replace
def interrupt(source, target):
    replace(source, target)
    os._exit(79)
with open_registry(home) as registry:
    os.replace = interrupt
    if sys.argv[1]=="release":
        rollout(registry,1,load_policy=lambda:policy)
    else:
        restore(registry,1,"manual")
"""
        proc = subprocess.run(
            [sys.executable, "-B", "-c", program, operation],
            capture_output=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(proc.returncode, 79, proc.stderr.decode())

    async def test_process_exit_after_replace_recovers_each_side_of_the_rollout(self):
        await self.ready()
        for operation in ("release", "restore"):
            active = self.registry.resolve(REF)
            self.crash(operation)
            self.assertNotEqual(self.path.read_text(), active.document.source)
            with open_registry(self.home) as reopened:
                self.assertEqual(reopened.resolve(REF), active)
                self.assertEqual(self.path.read_text(), active.document.source)
                self.assertFalse(
                    self.db.execute("SELECT * FROM skill_publications").fetchall()
                )
            if operation == "release":
                self.unchanged()
                self.publish()
            else:
                self.assertFalse(
                    self.db.execute("SELECT * FROM skill_rollout_actions").fetchall()
                )
                self.assertIn("判定 #1", self.info())

    async def test_another_skill_has_an_independent_clock(self):
        await self.ready()
        self.publish()
        other = self.registry.project_dir / "receipts/SKILL.md"
        other.parent.mkdir()
        other.write_text(
            SOURCE.replace("checklist", "receipts")
            .replace("按标签分组", "汇总凭证")
            .replace("核对总量", "校验页号")
        )
        self.registry.register("project/receipts", origin="learned")
        self.registry.set_enabled("project/receipts", True, version=1)
        events = await self.send("每次复核清单时，先汇总凭证，再校验行号。")
        mark(
            self.registry,
            "follow",
            events[-1].turn_id,
            "priority",
            policy=self.policy.skills,
        )
        [entry] = pending(self.registry)
        decide(self.registry, entry.code, "accept", policy=self.policy.skills)
        self.candidate = generate(
            self.registry, "project/receipts", policy=self.policy.skills
        )
        data = suite()
        for case in data["cases"]:
            if "require" in case:
                case["require"] = [
                    part.replace("按标签分组", "汇总凭证").replace(
                        "核对数量", "校验行号"
                    )
                    for part in case["require"]
                ]
        await self.report(data)
        decision = self.outcome()
        self.assertEqual(decision.verdict, "eligible", decision.describe())
        self.publish(decision.id)
        self.assertNotEqual(
            get_rollout(self.registry, 1).skill_id,
            get_rollout(self.registry, 2).skill_id,
        )
        self.assertEqual(self.registry.resolve("project/receipts").version, 2)
