import io
import json
import os
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from lepus_agent.application.runtime import open_session
from lepus_agent.cli import main
from lepus_agent.lepus_cli.skills import main as skill_main
from lepus_agent.lepus_tui.app import LepusApp
from lepus_agent.lepus_tui.dialogs import (
    Approval,
    ProposalPanel,
    SkillDetails,
    SkillPanel,
    SkillReview,
)
from lepus_agent.lepus_tui.main import main as tui_main
from lepus_agent.provider.base import AssistantMessage, TextMessage
from lepus_agent.sessions.history import list_sessions, read_history
from lepus_agent.skills import InstallRequest, SkillRegistry, install_skill, load_skill
from lepus_agent.skills.evaluation import evaluate
from lepus_agent.skills.learn_commands import parse_learn
from lepus_agent.skills.patches import patch_list, propose_edit
from lepus_agent.skills.trials import Replay
from lepus_agent.terminal import Conversation
from lepus_agent.tools import ToolCall, ToolResult

GUIDE = load_skill(Path(__file__).parent / "fixtures/skills/project-guide/SKILL.md")
EXAMPLES = (Path(__file__).parent / "fixtures/skill-evaluation.json").read_text()
TASK = "请阅读 README.md"
PROMPT = "$project/project-guide " + TASK


class SkillTerminalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / ".lepus"
        self.enterContext(chdir(self.root))
        self.enterContext(patch("lepus_agent.config.PROJECT_ROOT", self.root))
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "LEPUS_API_KEY": "offline",
                    "LEPUS_BASE_URL": "https://offline.invalid",
                    "LEPUS_MODEL": "test",
                },
                clear=True,
            )
        )
        self.connect = self.enterContext(patch("lepus_agent.cli.openai_provider"))
        self.complete = AsyncMock(return_value=AssistantMessage("完成"))
        self.connect.return_value.__aenter__.return_value.complete = self.complete
        db = self.enterContext(open_session(self.home, "setup")).db
        self.registry = SkillRegistry(db, self.home, self.root)

    def install(self, scope="project", source=GUIDE.source, enabled=True):
        directory = (
            self.registry.project_dir
            if scope == "project"
            else self.registry.global_dir
        )
        path = directory / GUIDE.name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
        item = self.registry.register(f"{scope}/{GUIDE.name}")
        self.registry.set_enabled(item.ref, enabled, version=item.version)
        return path

    def cli(self, *args, stdin="", code=0):
        with (
            patch("sys.argv", ["lepus", *args]),
            patch("sys.stdin", io.StringIO(stdin)),
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()) as err,
        ):
            self.assertEqual(main(), code, err.getvalue())
        return out.getvalue()

    def test_cli_description_index_is_explicit_and_does_not_contact_the_provider(self):
        os.environ.clear()
        self.install()
        with patch("lepus_agent.shared.embedding.encoder") as model:
            model.return_value.encode.return_value = ([[1.0] + [0.0] * 383], [0])
            self.assertIn("已索引 1 项", self.cli("/skills index"))
            self.cli(stdin="/skills index --clear\n/exit\n")
            self.assertIn("已清除 1 项", self.cli("/skills index --clear"))
            self.assertIn("已清除 0 项", self.cli("/skills index --clear"))
            model.return_value.encode.assert_called_once()
        self.assertTrue(self.registry.get(GUIDE.name).enabled)
        self.connect.assert_not_called()

    def test_cli_maintenance_respects_denied_tools_and_blocks_piped_changes(self):
        os.environ.clear()
        self.install(
            source=GUIDE.source.replace(
                "name:",
                "metadata:\n  lepus:\n    required-tools: [read_file]\nname:",
                1,
            )
        )
        self.assertIn(
            "read_file",
            self.cli("--tool-permission", "read_file=deny", "/skills check"),
        )
        self.cli(stdin="/skills archive project/project-guide v1\n/exit\n")
        self.assertTrue(self.registry.get(GUIDE.name).enabled)
        self.assertIn("已归档", self.cli("/skills archive project/project-guide v1"))
        self.assertIn("未启用", self.cli("/skill restore project/project-guide 1"))
        self.assertFalse(self.registry.get(GUIDE.name).enabled)
        self.assertIn("必需工具不可用", self.cli("/skills audit 1"))
        self.assertIn("/skills archive", self.cli("/skills audit 3"))
        self.connect.assert_not_called()

    async def test_tui_maintenance_stays_local(self):
        os.environ.clear()
        self.install()
        app = LepusApp(Conversation(None, {}))
        async with app.run_test() as pilot:
            await pilot.press("escape")  # 跳过首次模型配置
            for prompt, expected in (
                ("/learn inbox", "暂无可见的待审项"),
                ("/skills check", "已检查 1 项"),
                ("/skills index --clear", "已清除 0 项"),
                ("/skills pin project/project-guide v1", "已固定"),
                ("/skills unpin project/project-guide v1", "已启用"),
                ("/skills archive project/project-guide v1", "已归档"),
                ("/skills archived", "project/project-guide"),
                ("/skills audit 4", "/skills restore project/project-guide v1"),
                ("/skills restore project/project-guide v1", "未启用"),
            ):
                app.editor.load_text(prompt)
                await pilot.press("enter")
                self.assertIsInstance(app.screen, SkillDetails)
                self.assertIn(expected, app.screen.text)
                await pilot.press("escape")
                await pilot.pause()
            self.assertEqual(app.chat.history, [])
            self.assertEqual(list_sessions(self.home), [])
        self.connect.assert_not_called()

    def test_offline_learn_strict_input_selection_and_management(self):
        os.environ.clear()
        self.assertIn("暂无可见的待审项", self.cli("/learn inbox"))
        self.assertIn("只读", self.cli(stdin="/learn inbox\n/exit\n"))
        self.cli("/learn inbox approve", code=1)
        self.assertIn("--turns", self.cli("/learn"))
        self.assertIn("暂无", self.cli("/learn list"))
        note = Path("my steps.md")
        note.write_text(
            "适用条件：准备周报\n步骤：核对事项\n约束：保留原文\n验收：数量一致"
        )
        prompt = '/learn --name weekly --file "my steps.md"'
        self.cli(stdin=prompt + "\n/exit\n")
        self.assertIn("暂无", self.cli("/learn list"))
        self.cli("--tool-permission", "read_file=deny", prompt, code=1)
        result = self.cli(prompt)
        self.assertIn("草稿 #1", result)
        self.assertIn("## 约束\n- 保留原文", result)
        self.assertIn("## 验收\n- 数量一致", result)
        self.assertIn("weekly", self.cli("/learn list"))
        self.assertEqual(result, self.cli("/learn show 1"))
        self.assertIn("本次未新建", self.cli(prompt))
        self.assertIn("暂无", self.cli("/skills list"))
        self.cli(stdin="/learn discard 1\n/exit\n")
        self.assertEqual(result, self.cli("/learn show 1"))
        self.assertIn("已删除", self.cli("/learn discard 1"))
        for raw in (
            "/learn show 1",
            "/learn discard 0",
            "/learn --name missing",
            "/learn --file x --turns 1",
            "/learn --file .env",
            "/learn --name Wrong test",
            "/learn --model 需要凭据",
            "/learn --unknown",
        ):
            self.cli(raw, code=1)
        self.assertIn("暂无", self.cli("/learn list"))
        self.assertFalse(list_sessions(self.home))
        self.connect.assert_not_called()

    def test_learn_preserves_multiline_quotes_and_literal_flags(self):
        os.environ.clear()
        result = self.cli(
            """/learn --name examples 步骤：保留 "hello"\n2. Don't expand --model\n验收：核对原文"""
        )
        self.assertIn('1. 保留 "hello"', result)
        self.assertIn("2. Don't expand --model", result)
        self.assertIn("## 验收\n- 核对原文", result)
        self.connect.assert_not_called()

    def test_model_learn_uses_only_selected_turn_preserves_session_and_deduplicates(
        self,
    ):
        with open_session(self.home, "work", self.root) as session:
            session.append_turn(
                [TextMessage("user", "HIDDEN"), AssistantMessage("HIDDEN")]
            )
            session.append_turn(
                [
                    TextMessage("user", "准备会议记录"),
                    AssistantMessage("提取参会人员名单"),
                ]
            )
        self.complete.return_value = AssistantMessage(
            '```json\n{"name":"meeting","description":"整理会议笔记","when":"需要整理","steps":["核对名单"],"constraints":["按原文"],"checks":["人数一致"]}\n```'
        )
        prompt = "/learn --model --turns last"
        self.cli(prompt, code=1)
        self.assertIn("2  准备会议记录", self.cli("--session", "work", "/learn turns"))
        result = self.cli("--session", "work", prompt)
        self.assertIn("草稿 #1", result)
        self.assertIn("核对名单", result)
        self.assertIn("本次未新建", self.cli("--session", "work", prompt))
        self.complete.assert_awaited_once()
        request = self.complete.await_args
        self.assertEqual(request.kwargs["tools"], ())
        self.assertIn("提取参会人员名单", str(request.args))
        self.assertNotIn("HIDDEN", str(request.args))
        self.assertEqual(len(read_history(self.home, "work", self.root)), 4)
        self.assertEqual(self.registry.list(include_disabled=True), [])

    def test_disabled_learning_and_piped_inputs_do_not_reach_the_model(self):
        self.cli("--skills", "off", "/learn --model example", code=1)
        self.cli(stdin="/learn --model example\n/exit\n")
        for mode in ("off", "invalid"):
            os.environ["LEPUS_SKILL_LEARNING"] = mode
            self.cli("/learn --model example", code=1)
        self.assertIn("暂无", self.cli("/learn list"))
        os.environ["LEPUS_SKILL_LEARNING"] = "explicit"
        self.install(enabled=False)
        self.assertIn("复用", self.cli("/learn --model --name project-guide 编写指南"))
        self.connect.assert_not_called()

    def test_local_observations_and_feedback_commands_use_current_project_turns(self):
        self.install()
        os.environ.update(
            LEPUS_SKILL_LEARNING="review", LEPUS_SKILL_OBSERVATION_CALLS="0"
        )
        session = ("--session", "demo")
        self.cli(*session, PROMPT)
        self.assertIn("helpful", self.cli(*session, "/learn feedback last helpful"))
        self.cli(*session, "不对，请先核对行号")
        self.assertEqual(self.complete.await_count, 2)
        self.connect.reset_mock()
        os.environ.clear()
        self.cli(*session, "/learn feedback last unhelpful", code=1)
        self.cli(*session, stdin="/learn feedback 1 unhelpful\n/exit\n")
        self.cli(*session, "--skills", "off", "/learn feedback 1 clear", code=1)
        content = self.cli("/learn observations")
        self.assertIn("用户评价有帮助", content)
        self.assertIn("用户纠正 · local", content)
        self.assertNotIn("行号", content)
        self.assertIn("用户纠正", self.cli("/learn observations here"))
        self.assertIn("暂无", self.cli("--new", "/learn observations here"))
        self.assertIn("已清除", self.cli(*session, "/learn feedback 1 clear"))
        self.assertNotIn("用户评价", self.cli(*session, "/learn observations here"))
        for command in (
            "observations all",
            "feedback 0 helpful",
            "feedback last yes",
            "feedback 2",
        ):
            self.cli(*session, f"/learn {command}", code=1)
        self.assertIn("暂无", self.cli("/learn list"))
        self.connect.assert_not_called()

    def test_classification_filters_are_local_and_cannot_publish_a_workflow(self):
        os.environ.update(
            LEPUS_SKILL_LEARNING="review", LEPUS_SKILL_OBSERVATION_CALLS="0"
        )
        session = ("--session", "demo")
        self.cli(*session, "每次整理清单时先分组，再核对数量")
        self.cli(*session, "我偏好中文")
        self.cli(*session, "请检查工具的重试策略")
        self.cli(*session, "刚才偶发超时")
        self.connect.reset_mock()
        os.environ.clear()
        labels = {
            "skill": "技能候选",
            "memory": "记忆线索",
            "development": "开发建议",
            "observe": "保留观察",
        }
        for category, label in labels.items():
            result = self.cli(*session, f"/learn observations here {category}")
            self.assertIn(label, result)
            self.assertFalse(
                any(other in result for other in labels.values() if other != label)
            )
        self.assertIn("技能候选", self.cli(stdin="/learn observations skill\n/exit\n"))
        self.assertIn("技能候选", self.cli("/learn observations here skill"))
        self.assertIn("暂无", self.cli("--new", "/learn observations here skill"))
        for invalid in ("here draft", "skill memory", "here here", "here skill extra"):
            self.cli(*session, f"/learn observations {invalid}", code=1)
        self.cli("/learn publish draft/1", code=1)
        self.assertIn("暂无", self.cli("/learn list"))
        self.assertIn("暂无", self.cli("/skills list"))
        self.connect.assert_not_called()

    def test_proposal_commands_are_scoped_read_only_until_explicit_mark(self):
        os.environ.update(
            LEPUS_SKILL_LEARNING="review", LEPUS_SKILL_OBSERVATION_CALLS="0"
        )
        session = ("--session", "demo")
        self.cli(*session, "每次统计清单时，先按标签分组，再核对数量")
        self.connect.reset_mock()
        self.assertIn("暂无", self.cli("/learn proposals"))
        waiting = self.cli("/learn proposals all")
        self.assertIn("待积累", waiting)
        self.assertNotIn("按标签", waiting)
        key = waiting.split()[0]
        self.cli("--new", "/learn mark last priority", code=1)
        self.cli(*session, "--skills", "off", "/learn mark 1 priority", code=1)
        self.cli(*session, stdin="/learn mark last priority\n/exit\n")
        self.assertIn("暂无", self.cli("/learn proposals"))
        self.assertIn("人工核验", self.cli(*session, "/learn mark last verified"))
        self.assertIn("暂无", self.cli("/learn proposals"))
        self.assertIn(key, self.cli(*session, "/learn mark 1 priority"))
        self.assertIn("新建项目技能", self.cli(stdin="/learn proposals\n/exit\n"))
        os.environ.clear()
        details = self.cli(f"/learn proposal {key}")
        self.assertIn("按标签分组", details)
        self.assertIn("demo · 第 1 轮", details)
        self.assertIn("低频高价值", details)
        self.assertIn("已撤销", self.cli(*session, "/learn mark last clear"))
        self.assertEqual(waiting, self.cli("/learn proposals all"))
        for bad in (
            "mark",
            "mark 0 priority",
            "mark last auto",
            "proposal",
            "proposal 1",
            "proposals unknown",
        ):
            self.cli(*session, "/learn " + bad, code=1)
        self.assertIn("暂无", self.cli("/learn list"))
        self.assertIn("暂无", self.cli("/skills list"))
        self.assertEqual(len(read_history(self.home, "demo", self.root)), 2)
        self.connect.assert_not_called()

    async def test_tui_proposals_and_manual_priority_share_the_offline_workflow(self):
        os.environ.update(
            LEPUS_SKILL_LEARNING="review", LEPUS_SKILL_OBSERVATION_CALLS="0"
        )
        chat = Conversation("demo", {})
        await chat.send("以后先核对文件名，再记录行号", AsyncMock(), lambda event: None)
        self.connect.reset_mock()
        app = LepusApp(chat)
        async with app.run_test(size=(62, 19)) as pilot:
            for command, expected in (
                ("proposals all", "待积累"),
                ("mark last priority", "低频高价值"),
                ("proposals", "新建项目技能"),
            ):
                app.editor.load_text("/learn " + command)
                await pilot.press("enter")
                self.assertIsInstance(app.screen, SkillDetails)
                self.assertIn(expected, app.screen.text)
                key = app.screen.text.split()[0]
                await pilot.press("escape")
                await pilot.pause()
            app.editor.load_text(f"/learn proposal {key}")
            await pilot.press("enter")
            self.assertIn("记录行号", app.screen.text)
            self.assertIn("来源依据", app.screen.text)
            self.assertNotIn(chat.session_id, app.screen.text)
        self.assertEqual(len(chat.history), 2)
        self.connect.assert_not_called()

    def test_review_cli_is_local_revalidates_and_never_accepts_piped_decisions(self):
        os.environ.update(
            LEPUS_SKILL_LEARNING="review", LEPUS_SKILL_OBSERVATION_CALLS="0"
        )
        session = ("--session", "demo")
        self.cli(*session, "每次统计清单时，先按标签分组，再核对数量")
        self.cli(*session, "/learn mark last priority")
        self.connect.reset_mock()
        review = self.cli(stdin="/learn review\n/exit\n")
        self.assertIn("1 个任务", review)
        self.assertIn("按标签分组", review)
        code = review.split("审核码 ")[1].split()[0]
        command = f"/learn review accept {code}"
        self.cli(stdin=command + "\n/exit\n")
        self.cli("--skills", "off", command, code=1)
        for invalid in (
            "accept",
            "unknown " + code,
            "reject 1",
            "accept " + code + " extra",
        ):
            self.cli("/learn review " + invalid, code=1)
        self.assertIn("已采纳", self.cli(command))
        self.cli(command, code=1)
        self.assertIn("暂无", self.cli("/learn review"))
        self.assertIn("已采纳", self.cli("/learn proposals all"))
        self.assertIn("暂无", self.cli("/learn list"))
        self.assertEqual(len(read_history(self.home, "demo", self.root)), 2)
        self.connect.assert_not_called()

    async def test_tui_review_count_paging_cancel_and_decisions_without_dialog_on_turn(
        self,
    ):
        os.environ.update(
            LEPUS_SKILL_LEARNING="review", LEPUS_SKILL_OBSERVATION_CALLS="0"
        )
        chat = Conversation("demo", {})
        app = LepusApp(chat)
        async with app.run_test(size=(62, 19)) as pilot:
            self.assertIn("待审 0", str(app.review_label.content))
            self.assertFalse(app.review_label.display)
            for prompt in (
                "以后先核对文件名，再记录行号",
                "以后先按标签分组，再核对数量",
            ):
                app.editor.load_text(prompt)
                await pilot.press("enter")
                await pilot.pause()
                self.assertEqual(len(app.screen_stack), 1)
                app.editor.load_text("/learn mark last priority")
                await pilot.press("enter", "escape")
                await pilot.pause()
            self.assertIn("待审 2", str(app.review_label.content))
            self.assertTrue(app.review_label.display)
            await pilot.resize_terminal(28, 12)
            await pilot.pause()
            self.assertFalse(app.session_label.display)
            self.assertLessEqual(app.theme_button.region.right, app.size.width)
            await pilot.resize_terminal(62, 19)
            await pilot.pause()
            self.assertTrue(app.session_label.display)
            app.editor.load_text("/learn inbox")
            await pilot.press("enter")
            self.assertIn("技能提案  2 项", app.screen.text)
            self.assertNotIn(chat.session_id, app.screen.text)
            await pilot.press("escape")
            await pilot.pause()
            app.editor.load_text("保留未发送的问题")
            await pilot.press("ctrl+p")
            self.assertIsInstance(app.screen, ProposalPanel)
            panel = app.screen
            self.assertIn("按标签分组", str(panel.details.content))
            self.assertIn("1 个任务", str(panel.details.content))
            self.assertNotIn(chat.session_id, str(panel.details.content))
            self.assertNotIn(panel.items[0].code, str(panel.details.content))
            await pilot.press("right")
            self.assertIn("核对文件名", str(panel.details.content))
            await pilot.press("r", "n")
            self.assertEqual(len(panel.items), 2)
            await pilot.press("r", "y")
            await pilot.pause()
            self.assertEqual(len(panel.items), 1)
            self.assertIn("按标签分组", str(panel.details.content))
            await pilot.press("a", "y")
            await pilot.pause()
            self.assertIn("暂无", str(panel.details.content))
            await pilot.press("escape")
            self.assertIn("待审 0", str(app.review_label.content))
            self.assertEqual(app.editor.text, "保留未发送的问题")
            app.editor.load_text("/learn review")
            await pilot.press("enter")
            self.assertIsInstance(app.screen, ProposalPanel)
            self.assertFalse(app.screen.items)
        self.assertEqual(self.complete.await_count, 2)
        self.assertEqual(len(chat.history), 4)
        self.assertFalse(self.registry.list(include_disabled=True))

    async def test_offline_review_discards_a_confirmation_when_evidence_changes(self):
        os.environ.update(
            LEPUS_SKILL_LEARNING="review", LEPUS_SKILL_OBSERVATION_CALLS="0"
        )
        chat = Conversation("demo", {})
        await chat.send("以后先核对文件名，再记录行号", AsyncMock(), lambda event: None)
        await chat.learn(parse_learn("/learn mark last priority"))
        self.connect.reset_mock()
        del os.environ["LEPUS_API_KEY"]
        app = LepusApp(Conversation("demo", {}))
        async with app.run_test(size=(48, 16)) as pilot:
            await pilot.press("escape")  # 跳过首次模型配置
            self.assertIn("待审 1", str(app.review_label.content))
            await pilot.press("ctrl+p", "a")
            self.assertIsInstance(app.screen, SkillDetails)
            await chat.learn(parse_learn("/learn mark last clear"))
            await pilot.press("y")
            await pilot.pause()
            self.assertFalse(app.screen.items)
            self.assertFalse(
                self.registry.db.execute("SELECT 1 FROM skill_reviews").fetchone()
            )
            await pilot.press("escape")
            self.assertIn("待审 0", str(app.review_label.content))
        self.connect.assert_not_called()

    def test_generation_cli_is_explicit_local_and_separate_from_publication(self):
        os.environ.update(
            LEPUS_SKILL_LEARNING="review", LEPUS_SKILL_OBSERVATION_CALLS="0"
        )
        args = ("--session", "demo")
        self.cli(*args, "每次统计清单时，先按标签分组，再核对数量")
        self.cli(*args, "/learn mark last priority")
        self.connect.reset_mock()
        del os.environ["LEPUS_API_KEY"]
        review = self.cli("/learn review")
        code = review.split("审核码 ")[1].split()[0]
        key = self.cli("/learn proposals").split()[0]
        cmd = f"/learn generate {key}"
        self.cli(cmd, code=1)
        self.cli("/learn review accept " + code)
        self.cli(stdin=cmd + "\n/exit\n")
        self.cli("--skills", "off", cmd, code=1)
        self.assertIn("暂无", self.cli("/learn candidates"))
        for invalid in (
            "generate",
            "generate " + code,
            "generate 1",
            "generate project/../guide",
            "generate project/guide " + key,
            "generate --model",
            "candidate -1",
            "candidate",
            "candidate 1 now",
            "candidates extra",
        ):
            self.cli("/learn " + invalid, code=1)
        doc = self.cli(cmd)
        self.assertIn("候选 #1", doc)
        self.assertIn("待评测", doc)
        self.assertIn("1. 按标签分组", doc)
        self.assertEqual(self.cli("/learn candidate 1"), doc)
        self.assertIn("候选 #1", self.cli(stdin="/learn candidates\n/exit\n"))
        self.cli("/learn publish candidate/1", code=1)
        self.assertIn("暂无", self.cli("/learn list"))
        self.assertIn("暂无", self.cli("/learn patches"))
        self.assertEqual(len(read_history(self.home, "demo", self.root)), 2)
        self.connect.assert_not_called()

    def test_judged_new_skill_cli_confirmation_is_bound_to_evidence(self):
        os.environ.update(
            LEPUS_SKILL_LEARNING="review", LEPUS_SKILL_OBSERVATION_CALLS="0"
        )
        self.cli("--session", "prep", "每次统计清单时，先按标签分组，再核对数量")
        self.cli("--session", "prep", "/learn mark last priority")
        self.connect.reset_mock()
        del os.environ["LEPUS_API_KEY"]
        code = self.cli("/learn review").split("审核码 ")[1].split()[0]
        key = self.cli("/learn proposals").split()[0]
        self.cli("/learn review accept " + code)
        self.cli("/learn generate " + key)
        publish = "/learn publish decision/1"
        self.cli(publish, code=1)
        self.assertIn(publish, self.cli("/learn judge 1"))
        before = self.cli(publish)
        self.assertIn("按标签分组", before)
        confirm = before.split("--confirm ")[1].split()[0]
        self.cli(stdin=f"{publish} --confirm {confirm}\n/exit\n")
        self.assertFalse(self.registry.list(include_disabled=True))
        Path("checks.json").write_text(EXAMPLES)
        self.cli("/learn evaluate 1 --file checks.json")
        self.cli(publish + " --confirm " + confirm, code=1)
        self.assertIn("decision/2", self.cli("/learn judge 1"))
        publish = "/learn publish decision/2"
        after = self.cli(publish)
        confirm = after.split("--confirm ")[1].split()[0]
        self.assertIn("未启用", self.cli(publish + " --confirm " + confirm))
        self.assertIn("decision/2 → project/", self.cli("/learn releases"))
        self.assertFalse(self.registry.list())
        self.connect.assert_not_called()

    async def test_tui_new_learned_skill_release_keeps_user_in_control(self):
        os.environ.update(
            LEPUS_SKILL_LEARNING="auto", LEPUS_SKILL_OBSERVATION_CALLS="0"
        )
        chat = Conversation("demo", {})
        await chat.send(
            "每次统计清单时，先按标签分组，再核对数量", AsyncMock(), lambda event: None
        )

        async def learn(cmd):
            return await chat.learn(parse_learn("/learn " + cmd))

        await learn("mark last priority")
        code = (await learn("review")).split("审核码 ")[1].split()[0]
        key = (await learn("proposals")).split()[0]
        await learn("review accept " + code)
        await learn("generate " + key)
        await learn("judge 1")
        self.connect.reset_mock()
        app = LepusApp(chat)
        async with app.run_test(size=(72, 23)) as pilot:
            for answer in ("n", "y"):
                app.editor.load_text("/learn publish decision/1")
                await pilot.press("enter")
                self.assertIsInstance(app.screen, SkillDetails)
                self.assertIn("按标签分组", app.screen.text)
                self.assertIn("未发布", app.screen.text)
                await pilot.press(answer)
                await pilot.pause()
                self.assertIn("已取消" if answer == "n" else "未启用", app.screen.text)
                await pilot.press("escape")
                await pilot.pause()
                self.assertEqual(
                    len(self.registry.list(include_disabled=True)), int(answer == "y")
                )
        self.connect.assert_not_called()

    async def test_tui_generation_requires_accepted_page_and_preserves_conversation(
        self,
    ):
        os.environ.update(
            LEPUS_SKILL_LEARNING="review", LEPUS_SKILL_OBSERVATION_CALLS="0"
        )
        chat = Conversation("demo", {})
        await chat.send("以后先核对文件名，再记录行号", AsyncMock(), lambda event: None)
        await chat.learn(parse_learn("/learn mark last priority"))
        self.connect.reset_mock()
        app = LepusApp(chat)
        async with app.run_test(size=(60, 19)) as pilot:
            app.editor.load_text("保留输入")
            await pilot.press("ctrl+p", "g")
            self.assertIsInstance(app.screen, ProposalPanel)
            self.assertIn("暂无", await chat.learn(parse_learn("/learn candidates")))
            await pilot.press("a", "y", "tab")
            await pilot.pause()
            self.assertIsInstance(app.screen, ProposalPanel)
            self.assertIn("已采纳", str(app.screen.heading.content))
            await pilot.press("g")
            self.assertIsInstance(app.screen, SkillDetails)
            preview = app.screen.text
            self.assertIn("完整候选 SKILL.md", preview)
            self.assertIn("记录行号", preview)
            await pilot.press("escape", "g")
            self.assertEqual(preview, app.screen.text)
            await pilot.press("escape", "tab", "escape")
            self.assertEqual(app.editor.text, "保留输入")
            app.editor.load_text("/learn candidate 1")
            await pilot.press("enter")
            self.assertEqual(preview, app.screen.text)
        self.assertFalse(self.registry.list(include_disabled=True))
        self.assertEqual(len(chat.history), 2)
        self.connect.assert_not_called()

    def test_cli_assessment_is_offline_by_default_and_model_is_explicit(self):
        os.environ.update(
            LEPUS_SKILL_LEARNING="review", LEPUS_SKILL_OBSERVATION_CALLS="0"
        )
        self.cli("--session", "demo", "每次整理清单时，先按标签分组，再核对数量。")
        self.cli("--session", "demo", "/learn mark last priority")
        key = self.cli("/learn proposals").split()[0]
        code = self.cli("/learn review").split("审核码 ")[1].split()[0]
        self.cli("/learn review accept " + code)
        self.cli("/learn generate " + key)
        self.connect.reset_mock()
        del os.environ["LEPUS_API_KEY"]
        Path("cases example.json").write_text(EXAMPLES)
        cmd = '/learn evaluate 1 --file "cases example.json"'
        for bad in (
            "evaluate",
            "evaluate 0 --file x",
            "evaluate 1 --file",
            "evaluate 1 --turns last",
            "evaluate 1 --file x --other",
            "evaluation foo",
            "evaluation -2",
            "evaluations extra",
            "judge",
            "judge 0",
            "judge 1 --model",
            "judge 9223372036854775808",
            "decisions extra",
            "decision -1",
            "publish decision/1",
        ):
            self.cli("/learn " + bad, code=1)
        self.cli("--tool-permission", "read_file=deny", cmd, code=1)
        self.cli("--skills", "off", cmd, code=1)
        self.cli(stdin=cmd + "\n/exit\n")
        self.assertIn("暂无", self.cli("/learn evaluations"))
        report = self.cli(cmd)
        self.assertIn("离线回放", report)
        self.assertIn("候选 #1", report)
        self.assertIn("相邻技能", report)
        self.assertEqual(report, self.cli("/learn evaluation 1"))
        self.assertIn("评估 #1", self.cli(stdin="/learn evaluations\n/exit\n"))
        self.cli(stdin="/learn judge 1\n/exit\n")
        self.cli("--skills", "off", "/learn judge 1", code=1)
        self.assertIn("暂无", self.cli("/learn decisions"))
        verdict = self.cli("/learn judge 1")
        self.assertIn("待人工审核", verdict)
        self.assertIn("manual", verdict)
        self.assertEqual(verdict, self.cli("/learn decision 1"))
        self.assertIn("判定 #1", self.cli(stdin="/learn decisions\n/exit\n"))
        self.cli(cmd + " --model", code=1)
        self.connect.assert_not_called()
        os.environ["LEPUS_API_KEY"] = "offline"
        self.complete.reset_mock()
        second = self.cli(cmd + " --model")
        self.assertIn("评估 #2", second)
        self.assertIn("模型 test", second)
        self.assertIn("已失效", self.cli("/learn decisions"))
        self.cli("/learn decision 1", code=1)
        self.assertIn(
            "最近评估记录 #2 · 最近判定记录 #1", self.cli("/learn candidates")
        )
        self.assertIn("判定 #2", self.cli("/learn judge 1"))
        candidate = self.cli("/learn candidate 1")
        self.assertIn("最近判定记录 #2", candidate)
        self.assertNotIn("待评测", candidate)
        self.connect.assert_called_once()
        self.assertEqual(self.complete.await_count, 15)
        self.assertEqual(len(read_history(self.home, "demo", self.root)), 2)
        self.assertFalse(self.registry.list(include_disabled=True))

    async def test_tui_assessment_report_is_not_a_chat_turn(self):
        os.environ.update(
            LEPUS_SKILL_LEARNING="review", LEPUS_SKILL_OBSERVATION_CALLS="0"
        )
        chat = Conversation("demo", {})
        await chat.send(
            "每次整理清单时，先按标签分组，再核对数量。",
            AsyncMock(),
            lambda event: None,
        )
        await chat.learn(parse_learn("/learn mark last priority"))
        key = (await chat.learn(parse_learn("/learn proposals"))).split()[0]
        code = (
            (await chat.learn(parse_learn("/learn review")))
            .split("审核码 ")[1]
            .split()[0]
        )
        await chat.learn(parse_learn("/learn review accept " + code))
        await chat.learn(parse_learn("/learn generate " + key))
        self.connect.reset_mock()
        Path("cases.json").write_text(EXAMPLES)
        app = LepusApp(chat)
        async with app.run_test(size=(64, 20)) as pilot:
            for command in [
                "/learn evaluate 1 --file cases.json",
                "/learn evaluation 1",
            ]:
                app.editor.load_text(command)
                await pilot.press("enter")
                await pilot.pause()
                self.assertIsInstance(app.screen, SkillDetails)
                self.assertIn("评估 #1", app.screen.text)
                self.assertIn("离线回放", app.screen.text)
                await pilot.press("escape")
            for command in ["/learn judge 1", "/learn decisions", "/learn decision 1"]:
                app.editor.load_text(command)
                await pilot.press("enter")
                await pilot.pause()
                self.assertIsInstance(app.screen, SkillDetails)
                self.assertIn("判定 #1", app.screen.text)
                self.assertIn("待人工审核", app.screen.text)
                await pilot.press("escape")
            os.environ["LEPUS_SKILL_APPROVAL"] = "assisted"
            self.assertIn("已失效", await chat.learn(parse_learn("/learn decisions")))
            self.assertIn("assisted", await chat.learn(parse_learn("/learn judge 1")))
        self.assertEqual(len(chat.history), 2)
        self.connect.assert_not_called()

    async def prepare_rollout(self):
        os.environ.update(
            LEPUS_SKILL_LEARNING="auto",
            LEPUS_SKILL_APPROVAL="assisted",
            LEPUS_SKILL_OBSERVATION_CALLS="0",
        )
        chat = Conversation("batch", {})

        async def learn(command):
            return await chat.learn(parse_learn("/learn " + command))

        await learn("--name checklist 整理清单时，先按标签分组，再核对总量")
        preview = await learn("publish draft/1")
        await learn("publish draft/1 --confirm " + preview.split()[-1])
        self.registry.set_enabled("project/checklist", True, version=1)
        self.assertEqual(self.registry.get("project/checklist").owner, "user")
        await learn("maintain project/checklist v1 agent")
        await chat.send(
            "每次整理清单时，先按标签分组，再核对数量。",
            AsyncMock(),
            lambda event: None,
        )
        await learn("mark last priority")
        code = (await learn("review")).split("审核码 ")[1].split()[0]
        await learn("review accept " + code)
        await learn("generate project/checklist")
        data = json.loads(EXAMPLES)
        cases = data["cases"]
        cases[2].update(prompt="请说明标记分组方法", require=["按标签分组"])
        cases.extend([item | {"prompt": "新样本 " + item["prompt"]} for item in cases])
        Path("suite.json").write_text(json.dumps(data, ensure_ascii=False))
        self.complete.side_effect = Replay().complete
        await learn("evaluate 1 --file suite.json --model")
        self.assertIn("具备代批资格", await learn("judge 1"))
        self.connect.reset_mock()
        return chat

    def test_cli_rollout_is_local_reversible_and_requires_an_explicit_command(self):
        import asyncio

        asyncio.run(self.prepare_rollout())
        for bad in (
            "rollout 0",
            "rollout 1 --confirm",
            "rollout-info -2",
            "rollouts now",
            "maintain global/checklist 1 agent",
            "maintain project/checklist 2 agent",
            "restore 1",
            "pause 1 negative_tasks",
            "pause 1 user text",
        ):
            self.cli("/learn " + bad, code=1)
        self.cli(stdin="/learn rollout 1\n/exit\n")
        self.cli("--skills", "off", "/learn rollout 1", code=1)
        self.assertIn("暂无", self.cli("/learn rollouts"))
        self.assertEqual(self.registry.get("project/checklist").version, 1)
        self.assertIn("已启用", self.cli("/learn rollout 1"))
        self.assertIn("代批发布 #1", self.cli("/learn releases"))
        self.assertIn("draft/1", self.cli("/learn releases"))
        self.assertIn("冷却", self.cli(stdin="/learn rollout-info 1\n/exit\n"))
        self.cli(stdin="/learn pause 1 safety\n/exit\n")
        self.assertTrue(self.registry.get("project/checklist").enabled)
        self.connect.assert_not_called()
        for prompt in ["第一批清单", "第二批清单"]:
            self.cli("--session", "rating", "$checklist " + prompt)
            result = self.cli("--session", "rating", "/learn feedback last unhelpful")
        self.assertIn("已停用", result)
        self.connect.reset_mock()
        os.environ["LEPUS_SKILL_LEARNING"] = "off"
        self.assertIn(
            "维护者 user", self.cli("/learn maintain project/checklist 2 user")
        )
        self.assertIn("恢复", self.cli("/learn restore 1 regression"))
        self.assertIn("恢复为 v3", self.cli("/learn rollout-info 1"))
        self.assertFalse(self.registry.get("project/checklist").enabled)
        self.connect.assert_not_called()

    async def test_tui_rollout_monitor_pause_restore_are_not_chat_turns(self):
        chat = await self.prepare_rollout()
        app = LepusApp(chat)
        async with app.run_test(size=(64, 20)) as pilot:
            for command, expected in [
                ("rollout 1", "已启用"),
                ("rollouts", "代批发布 #1"),
                ("rollout-info 1", "冷却"),
                ("pause 1 cost", "已停用"),
                ("restore 1 manual", "未启用"),
                ("rollout-info 1", "恢复为 v3"),
            ]:
                app.editor.load_text("/learn " + command)
                await pilot.press("enter")
                await pilot.pause()
                self.assertIsInstance(app.screen, SkillDetails)
                self.assertIn(expected, app.screen.text)
                await pilot.press("escape")
        self.assertEqual(len(chat.history), 2)
        self.assertFalse(self.registry.get("project/checklist").enabled)
        self.connect.assert_not_called()

    async def test_tui_observation_is_local_and_renders_no_private_material(self):
        self.install()
        os.environ.update(
            LEPUS_SKILL_LEARNING="review", LEPUS_SKILL_OBSERVATION_CALLS="0"
        )
        chat = Conversation("demo", {})
        for prompt in (
            PROMPT,
            "验证通过，核对了行号",
            "每次读文档先说明用途，再引用行号",
        ):
            await chat.send(prompt, AsyncMock(), lambda event: None)
        self.assertEqual(self.complete.await_count, 3)
        self.connect.reset_mock()
        app = LepusApp(chat)
        async with app.run_test(size=(62, 19)) as pilot:
            app.editor.load_text("/learn observations here")
            await pilot.press("enter")
            self.assertIsInstance(app.screen, SkillDetails)
            self.assertIn("用户报告验证通过", app.screen.text)
            self.assertIn("v1", app.screen.text)
            self.assertNotIn(chat.session_id, app.screen.text)
            self.assertNotIn("行号", app.screen.text)
            await pilot.press("escape")
            await pilot.pause()
            app.editor.load_text("/learn observations here skill")
            await pilot.press("enter")
            self.assertIsInstance(app.screen, SkillDetails)
            self.assertIn("技能候选", app.screen.text)
            self.assertNotIn("验证通过", app.screen.text)
            self.assertNotIn("行号", app.screen.text)
        self.connect.assert_not_called()

    async def test_tui_learn_shows_local_draft_and_confirms_discard(self):
        os.environ.clear()
        app = LepusApp(Conversation(None, {}))
        async with app.run_test(size=(50, 18)) as pilot:
            await pilot.press("escape")  # 跳过首次模型配置
            app.editor.load_text(
                "/learn --name invoice 处理发票，先核对金额，再检查日期"
            )
            await pilot.press("enter")
            self.assertIsInstance(app.screen, SkillDetails)
            self.assertIn("草稿 #1", app.screen.text)
            self.assertIn("检查日期", app.screen.text)
            await pilot.press("escape")
            await pilot.pause()
            for choice in ("n", "y"):
                app.editor.load_text("/learn discard 1")
                await pilot.press("enter")
                self.assertIn("删除草稿", app.screen.question)
                await pilot.press(choice)
                await pilot.pause()
                if choice == "y":
                    self.assertIn("已删除", app.screen.text)
                    await pilot.press("escape")
                    await pilot.pause()
            failing = "/learn --file missing.txt"
            app.editor.load_text(failing)
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(app.editor.text, failing)
            self.assertFalse(app.chat.history)
            self.assertFalse(
                self.registry.db.execute("SELECT * FROM skill_candidates").fetchall()
            )
        self.connect.assert_not_called()

    def test_patch_commands_are_local_and_revisions_require_a_fresh_approval(self):
        os.environ.clear()
        path = self.install()
        self.assertIn("步骤 #2", self.cli("/learn rules project/project-guide"))
        request = "/learn edit project/project-guide 第 2 步改为核对每一条命令。"
        self.cli(stdin=request + "\n/exit\n")
        self.assertIn("暂无", self.cli("/learn patches"))
        preview = self.cli(request)
        self.assertIn("补丁 #1", preview)
        self.assertEqual(preview, self.cli("/learn patch 1"))
        self.assertIn("补丁 #2", self.cli('/learn revise 1 保留 "README.md" 行号。'))
        self.cli("/learn approve 1", code=1)
        self.cli(stdin="/learn approve 2\n/exit\n")
        self.assertIn("待审核", self.cli("/learn patches"))
        self.assertIn("已批准", self.cli("/learn approve 2"))
        self.assertIn(
            "待审核",
            self.cli("/learn edit project/project-guide 第 1 步改为阅读原文。"),
        )
        self.assertIn("已拒绝", self.cli("--skills", "off", "/learn reject 3"))
        self.assertEqual(path.read_text(), GUIDE.source)
        self.assertEqual(self.registry.resolve("project/project-guide").version, 1)
        self.assertFalse(list_sessions(self.home))
        self.connect.assert_not_called()

    def test_patch_cli_invalid_or_unauthorized_requests_do_not_fall_through(self):
        self.install()
        for raw in (
            "/learn rules",
            "/learn edit",
            "/learn edit --model",
            "/learn edit --model project-guide 第2步",
            "/learn edit project/project-guide 帮我优化第 2 步",
            "/learn edit --model project/project-guide 优化第1步和第2步",
            "/learn patch 0",
            "/learn approve 1 extra",
            "/learn patches extra",
            "/learn revise 1",
            "/learn reject 1",
        ):
            with self.subTest(raw=raw):
                self.cli(raw, code=1)
        request = "/learn edit --model project/project-guide 帮我优化第 2 步"
        self.cli("--skills", "off", request, code=1)
        self.cli(stdin=request + "\n/exit\n")
        self.assertIn("暂无", self.cli("/learn patches"))
        self.assertIn("暂无", self.cli("/learn list"))
        self.assertFalse(list_sessions(self.home))
        self.connect.assert_not_called()

    def test_model_edit_of_draft_is_explicit_and_does_not_publish(self):
        original = self.cli("/learn --name first 记录时，先列出姓名，再核对人数")
        self.complete.return_value = AssistantMessage(
            '{"text":"检查重复姓名并核对总人数。","reason":"防止重复计算","verification":"总人数等于去重后的人数"}'
        )
        request = "/learn edit --model draft/1 帮我优化这个技能的第 2 步"
        result = self.cli(request)
        self.assertIn("检查重复姓名", result)
        self.assertEqual(self.cli(request), result)
        self.complete.assert_awaited_once()
        self.assertNotIn("先列出姓名", str(self.complete.await_args.args))
        self.assertIn("已批准", self.cli("/learn approve 1"))
        self.assertEqual(original, self.cli("/learn show 1"))
        self.assertFalse(self.registry.list(include_disabled=True))
        self.assertFalse(list_sessions(self.home))

    async def test_tui_patch_preview_cancel_confirm_and_file_change(self):
        path = self.install()
        app = LepusApp(Conversation(None, {}))
        async with app.run_test(size=(52, 19)) as pilot:
            app.editor.load_text(
                "/learn edit project/project-guide 第2步改为标记行号。"
            )
            await pilot.press("enter")
            self.assertIsInstance(app.screen, SkillDetails)
            self.assertIn("+2. 标记行号。", app.screen.text)
            await pilot.press("escape")
            await pilot.pause()
            for choice in ("n", "y"):
                app.editor.load_text("/learn approve 1")
                await pilot.press("enter")
                self.assertIn("批准", app.screen.question)
                self.assertIn("验证条件", app.screen.text)
                await pilot.press(choice)
                await pilot.pause()
                if choice == "y":
                    self.assertIn("已批准", app.screen.text)
                    await pilot.press("escape")
                    await pilot.pause()
            await propose_edit(
                self.registry, "project/project-guide", "第1步改为核对文件名。"
            )
            app.editor.load_text("/learn approve 2")
            await pilot.press("enter")
            path.write_text(GUIDE.source + "\n")
            await pilot.press("y")
            await pilot.pause()
            self.assertEqual(app.editor.text, "/learn approve 2")
            self.assertIn("待审核", patch_list(self.registry))
            app.editor.load_text("/learn reject 2")
            await pilot.press("enter")
            self.assertIn("拒绝", app.screen.question)
            await pilot.press("y")
            await pilot.pause()
            self.assertIn("已拒绝", app.screen.text)
            self.assertFalse(app.chat.history)
        self.assertEqual(path.read_text(), GUIDE.source + "\n")
        self.connect.assert_not_called()

    def test_release_cli_preview_confirmation_idempotence_and_outdated_inputs(self):
        os.environ.clear()
        self.cli("/learn --name guide 阅读文档时，先列出依赖，再核对行号")
        preview = self.cli("/learn publish draft/1")
        self.assertIn("完整 SKILL.md", preview)
        self.assertIn("project/guide v1", preview)
        command = "/learn publish draft/1 --confirm " + preview.split()[-1]
        self.cli(stdin=command + "\n/exit\n")
        self.cli("--skills", "off", command, code=1)
        for bad in (
            "/learn publish",
            "/learn publish draft/0",
            "/learn publish 1",
            "/learn publish patch/1",
            command + " extra",
            "/learn releases 1",
        ):
            self.cli(bad, code=1)
        self.assertIn("暂无", self.cli("/learn releases"))
        self.assertFalse(self.registry.list(include_disabled=True))
        self.assertIn("未启用", self.cli(command))
        self.assertIn("未重复", self.cli(command))
        self.assertIn("draft/1 → project/guide v1", self.cli("/learn releases"))
        self.assertIn("已启用", self.cli("/skills enable project/guide 1"))
        self.assertEqual(self.registry.resolve("project/guide").version, 1)
        self.assertFalse(list_sessions(self.home))
        self.connect.assert_not_called()

    def test_release_in_interactive_cli_requires_explicit_confirmation(self):
        os.environ.clear()
        self.install()
        self.cli("/learn edit project/project-guide 第 2 步改为按行汇总。")
        self.cli("/learn approve 1")
        for answer, expected in (("", "已取消"), ("y", "已发布")):
            stdin = io.StringIO("/learn publish patch/1\n" + answer + "\n/exit\n")
            output = io.StringIO()
            with (
                patch("sys.argv", ["lepus"]),
                patch("sys.stdin", stdin),
                patch.object(stdin, "isatty", return_value=True),
                patch.object(output, "isatty", return_value=True),
                redirect_stdout(output),
                redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(main(), 0)
            self.assertIn(expected, output.getvalue())
            self.assertIn("+2. 按行汇总。", output.getvalue())
        self.assertIn(
            "按行汇总。",
            self.registry.snapshot("project/project-guide").document.source,
        )
        self.assertFalse(self.registry.get("project/project-guide").enabled)
        self.connect.assert_not_called()

    async def test_tui_release_requires_confirmation_and_rechecks_policy(self):
        os.environ.clear()
        path = self.install()
        await propose_edit(
            self.registry, "project/project-guide", "第2步改为核对启动顺序。"
        )
        app = LepusApp(Conversation(None, {}))
        async with app.run_test(size=(56, 20)) as pilot:
            await pilot.press("escape")  # 跳过首次模型配置
            app.editor.load_text("/learn approve 1")
            await pilot.press("enter", "y")
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()
            command = "/learn publish patch/1"
            for action in ("cancel", "off", "publish"):
                app.editor.load_text(command)
                await pilot.press("enter")
                self.assertIsInstance(app.screen, SkillDetails)
                self.assertIn("project/project-guide v2", app.screen.question)
                self.assertIn("+2. 核对启动顺序。", app.screen.text)
                if action == "off":
                    os.environ["LEPUS_SKILL_LEARNING"] = "off"
                await pilot.press("n" if action == "cancel" else "y")
                await pilot.pause()
                if action == "off":
                    self.assertEqual(app.editor.text, command)
                    os.environ.clear()
                else:
                    self.assertIn(
                        "已取消" if action == "cancel" else "已发布", app.screen.text
                    )
                    await pilot.press("escape")
                    await pilot.pause()
                if action != "publish":
                    self.assertEqual(path.read_text(), GUIDE.source)
                    self.assertEqual(
                        self.registry.resolve("project/project-guide").version, 1
                    )
            self.assertFalse(app.chat.history)
            self.assertIn("核对启动顺序", path.read_text())
            self.assertFalse(self.registry.get("project/project-guide").enabled)
        self.connect.assert_not_called()

    def test_offline_list_and_versioned_disable_do_not_create_turns(self):
        os.environ.clear()
        self.assertIn("暂无", self.cli("/skills"))
        self.install()
        self.install("global")
        listing = self.cli(stdin="/skills\n/exit\n")
        for scope in ("project", "global"):
            self.assertIn(f"${scope}/project-guide  v1", listing)
        self.assertIn(GUIDE.description, listing)
        self.assertNotIn(GUIDE.body, listing)
        self.cli("/skills disable project-guide 1", code=1)
        self.cli("/skills disable global/project-guide 2", code=1)
        self.cli(stdin="/skills disable global/project-guide 1\n/exit\n")
        self.assertTrue(self.registry.get("global/project-guide").enabled)
        self.assertIn("已停用", self.cli("/skills disable global/project-guide v1"))
        self.assertFalse(self.registry.get("global/project-guide").enabled)
        self.assertTrue(self.registry.get("project/project-guide").enabled)
        self.assertNotIn("global/project-guide", self.cli("/skills"))
        self.assertEqual(list_sessions(self.home), [])
        self.connect.assert_not_called()

    def test_local_manager_and_slash_commands_share_versions_without_credentials(self):
        os.environ.clear()
        ref = "project/project-guide"
        folder = Path("guide source")
        folder.mkdir()
        (folder / "SKILL.md").write_text(GUIDE.source)

        def manager(*args, code=0):
            with (
                patch("sys.argv", ["lepus-skill", *args]),
                patch("sys.stdin", io.StringIO()),
                redirect_stdout(io.StringIO()) as out,
                redirect_stderr(io.StringIO()) as err,
            ):
                self.assertEqual(skill_main(), code, err.getvalue())
            return out.getvalue()

        self.assertIn(GUIDE.content_hash, manager("preview", str(folder)))
        self.assertIn("未启用", manager("install", str(folder)))
        self.assertIn("保留原版本", self.cli('/skill install "guide source/SKILL.md"'))
        self.assertIn(ref, self.cli("/skills list imported"))
        self.assertIn("暂无", manager("list", "unrelated"))
        self.assertIn("directory · guide source", manager("show", ref))
        self.assertIn(GUIDE.source, self.cli("/skill project-guide"))
        self.assertNotIn(ref, self.cli("/skills"))
        manager("enable", GUIDE.name, "1", code=1)
        self.cli(stdin=f"/skill enable {ref} 1\n/exit\n")
        self.assertFalse(self.registry.get(ref).enabled)
        self.assertIn("已启用", manager("enable", ref, "v1"))
        self.assertIn("已停用", manager("disable", ref, "1"))
        path = self.registry.project_dir / GUIDE.name / "SKILL.md"
        path.write_text(GUIDE.source + "\n新增约束")
        self.assertNotIn("新增约束", manager("show", ref))
        manager("enable", ref, "1", code=1)
        self.cli(stdin="/skills scan\n/exit\n")
        self.assertEqual(self.registry.get(ref).version, 1)
        self.assertIn("0 个问题", manager("scan"))
        self.assertIn("v2 当前", self.cli(f"/skill history {ref}"))
        self.assertIn("+新增约束", manager("diff", ref, "1"))
        self.assertIn("-新增约束", self.cli(f"/skill diff {ref} 2 1"))
        self.assertNotIn("新增约束", self.cli(f"/skill {ref} --version v1"))
        self.cli(f"/skill rollback {ref} 1", code=1)
        self.cli(f"/skill rollback {ref} 1 --version v1", code=1)
        self.cli(stdin=f"/skill rollback {ref} 1 --version v2\n/exit\n")
        self.assertEqual(self.registry.get(ref).version, 2)
        self.assertIn("v3（未启用）", manager("rollback", ref, "1", "--version", "2"))
        self.assertIn("rollback:v1", manager("history", ref))
        self.assertIn("directory · guide source", manager("show", ref))
        self.assertEqual(path.read_text(), GUIDE.source)
        self.assertIn("已启用", self.cli(f"/skills enable {ref} 3"))
        self.assertEqual(self.registry.resolve(ref).version, 3)
        self.assertEqual(list_sessions(self.home), [])
        self.connect.assert_not_called()

    async def test_tui_search_preview_history_diff_and_rollback_preserve_draft(self):
        os.environ.clear()
        self.install("global")
        path = self.install()
        self.install(source=GUIDE.source + "\n新增约束")
        app = LepusApp(Conversation(None, {}))
        async with app.run_test(size=(50, 18)) as pilot:
            await pilot.press("escape")  # 跳过首次模型配置
            app.editor.load_text(TASK)
            await pilot.press("ctrl+k", "slash", *"project/", "enter")
            self.assertEqual(
                [e.item.ref for e in app.screen.entries], ["project/project-guide"]
            )
            await pilot.press("v", "y")
            self.assertIsInstance(app.screen, SkillDetails)
            self.assertIn("来源   user", app.screen.text)
            self.assertIn("新增约束", app.screen.text)
            await pilot.press("escape", "h", "down", "enter")
            self.assertNotIn("新增约束", app.screen.text)
            await pilot.press("escape", "f")
            self.assertIn("+新增约束", app.screen.text)
            await pilot.press("escape", "r")
            self.assertIn("-新增约束", app.screen.text)
            self.assertIn("当前项目", app.screen.question)
            self.assertEqual(self.registry.get("project/project-guide").version, 2)
            await pilot.press("y")
            item = self.registry.get("project/project-guide")
            self.assertEqual((item.version, item.enabled), (3, False))
            self.assertEqual(path.read_text(), GUIDE.source)
            self.assertEqual(app.editor.text, TASK)
            await pilot.press("ctrl+k", "down", "enter")
            self.assertIsInstance(app.screen, SkillPanel)
            await pilot.press("e")
            self.assertIn(GUIDE.content_hash, app.screen.text)
            await pilot.press("y")
            self.assertEqual(self.registry.resolve(item.ref).version, 3)
            self.assertEqual(self.registry.resolve("global/project-guide").version, 1)
            self.assertEqual(app.editor.text, TASK)
            self.assertEqual(app.chat.history, [])
        self.connect.assert_not_called()

    async def test_tui_slash_views_and_late_edit_do_not_reach_the_model(self):
        os.environ.clear()
        self.install()
        path = self.install(source=GUIDE.source + "\n新版")
        app = LepusApp(Conversation(None, {}))
        async with app.run_test() as pilot:
            await pilot.press("escape")  # 跳过首次模型配置
            for prompt, expected in (
                ("/skill project-guide", GUIDE.body),
                ("/skill history project-guide", "v2 当前"),
                ("/skill diff project-guide 1", "+新版"),
            ):
                app.editor.load_text(prompt)
                await pilot.press("enter")
                self.assertIsInstance(app.screen, SkillDetails)
                self.assertIn(expected, app.screen.text)
                await pilot.press("escape")
                await pilot.pause()
            app.editor.load_text("/skill diff project-guide bad")
            await pilot.press("enter")
            self.assertIsNone(app.turn)
            app.editor.load_text("/skills list project-guide")
            await pilot.press("enter", "h", "down", "r")
            path.write_text(GUIDE.source + "\n临时编辑")
            await pilot.press("y")
            self.assertIn("临时编辑", path.read_text())
            self.assertEqual(self.registry.get(GUIDE.name).version, 2)
            self.assertEqual(app.chat.history, [])
            self.assertEqual(list_sessions(self.home), [])
        self.connect.assert_not_called()

    def test_cli_updates_are_explicit_local_and_not_executable_by_pipe(self):
        os.environ.clear()
        path = Path("SKILL.md")
        path.write_text(GUIDE.source)
        ref = "project/project-guide"
        self.cli("/skills install SKILL.md")
        self.cli(f"/skill enable {ref} 1")
        path.write_text(GUIDE.source + "\n新增例子")
        stage = f"/skill update {ref} --version 1"
        self.cli(stdin=f"{stage}\n/exit\n")
        self.assertFalse(
            self.registry.db.execute("SELECT * FROM skill_pending").fetchall()
        )
        result = self.cli(stage)
        self.assertIn("+新增例子", result)
        self.assertIn("更新 #2", result)
        self.assertEqual(result, self.cli(f"/skill pending {ref}"))
        self.cli(
            stdin=f"/skill apply {ref} 2 --version 1\n/skill discard {ref} 2\n/exit\n"
        )
        self.assertEqual(self.registry.resolve(ref).version, 1)
        self.assertIn("已取消", self.cli(f"/skill discard {ref} 2"))
        self.cli(stage)
        self.cli(f"/skill apply {ref} 2 --version 1", code=1)
        self.assertIn("未启用", self.cli(f"/skill apply {ref} 3 --version 1"))
        self.assertEqual(self.registry.snapshot(ref).document.source, path.read_text())
        self.assertFalse(list_sessions(self.home))
        self.connect.assert_not_called()

    async def test_offline_tui_update_and_confirm_do_not_send_snapshots(self):
        os.environ.clear()
        path = Path("SKILL.md")
        path.write_text(GUIDE.source)
        ref = "project/project-guide"
        await install_skill(self.registry, InstallRequest("SKILL.md"))
        path.write_text(GUIDE.source + "\n新版本")
        app = LepusApp(Conversation(None, {}))
        async with app.run_test(size=(50, 18)) as pilot:
            await pilot.press("escape")  # 跳过首次模型配置
            app.editor.load_text(f"/skill update {ref} --version 1")
            await pilot.press("enter")
            self.assertIsInstance(app.screen, SkillDetails)
            self.assertIn("+新版本", app.screen.text)
            await pilot.press("escape")
            await pilot.pause()
            for choice, expected in (("n", 1), ("y", 2)):
                app.editor.load_text(f"/skill apply {ref} 2 --version 1")
                await pilot.press("enter")
                self.assertIn("发布", app.screen.question)
                await pilot.press(choice)
                await pilot.pause()
                self.assertEqual(self.registry.get(ref).version, expected)
            self.assertFalse(self.registry.get(ref).enabled)
            self.assertEqual(app.chat.history, [])
            self.assertFalse(list_sessions(self.home))
        self.connect.assert_not_called()

    def test_cli_install_accepts_quoted_paths_but_not_piped_mutations(self):
        os.environ.clear()
        folder = Path("sample skills")
        folder.mkdir()
        (folder / "SKILL.md").write_text(GUIDE.source)
        command = '/skills install "sample skills" --scope global'
        self.cli(stdin=command + "\n/exit\n")
        self.assertEqual(self.registry.list(include_disabled=True), [])
        self.cli("/skills install", code=1)
        self.cli(command + " --unknown", code=1)
        output = self.cli(command)
        self.assertIn("global/project-guide v1（未启用）", output)
        self.assertNotIn(GUIDE.body, output)
        self.assertIn("保留原版本", self.cli(command))
        self.assertEqual(self.registry.list(), [])
        self.assertEqual(list_sessions(self.home), [])
        self.connect.assert_not_called()

    def test_cli_read_only_preview_works_without_model_or_install_record(self):
        os.environ.clear()
        Path("SKILL.md").write_text(GUIDE.source)
        output = self.cli("/skills preview SKILL.md --scope global")
        self.assertIn("global/project-guide", output)
        self.assertIn(GUIDE.description, output)
        self.assertIn(GUIDE.content_hash, output)
        self.assertIn(
            GUIDE.description, self.cli(stdin="/skills preview SKILL.md\n/exit\n")
        )
        self.assertFalse(
            self.registry.db.execute("SELECT * FROM skill_sources").fetchall()
        )
        self.assertFalse(self.registry.list(include_disabled=True))
        self.connect.assert_not_called()

    def test_cli_interactive_install_declines_by_default(self):
        Path("SKILL.md").write_text(GUIDE.source)
        for answer, code in (("\n", 1), ("y\n", 0)):
            with (
                patch("sys.argv", ["lepus", "/skills install SKILL.md"]),
                patch("sys.stdin", io.StringIO(answer)) as stdin,
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()) as err,
                patch.object(stdin, "isatty", return_value=True),
                patch.object(err, "isatty", return_value=True),
            ):
                self.assertEqual(main(), code)
                self.assertIn(GUIDE.content_hash, err.getvalue())
                self.assertIn("[y/N]", err.getvalue())
            if code:
                self.assertFalse(self.registry.list(include_disabled=True))
        self.assertFalse(self.registry.get(GUIDE.name).enabled)
        self.connect.assert_not_called()

    async def test_tui_preview_and_cancel_keep_content_out_of_chat(self):
        os.environ.clear()
        Path("SKILL.md").write_text(GUIDE.source)
        app = LepusApp(Conversation(None, {}))
        async with app.run_test(size=(50, 18)) as pilot:
            await pilot.press("escape")  # 跳过首次模型配置
            app.editor.load_text("/skills preview SKILL.md")
            await pilot.press("enter", "down", "y")
            self.assertIsInstance(app.screen, SkillReview)
            self.assertFalse(app.screen.can_install)
            self.assertEqual(app.screen.preview.content_hash, GUIDE.content_hash)
            await pilot.press("escape")
            await pilot.pause()
            app.editor.load_text("/skills install SKILL.md")
            await pilot.press("enter")
            self.assertTrue(app.screen.can_install)
            await pilot.press("n")
            await pilot.pause()
            self.assertIsNone(app.turn)
            self.assertTrue(app.editor.has_focus)
            self.assertFalse(self.registry.list(include_disabled=True))
            self.assertEqual(app.chat.history, [])
            self.assertEqual(
                self.registry.db.execute("SELECT status FROM skill_sources").fetchall(),
                [("cancelled",)],
            )
        self.connect.assert_not_called()

    async def test_tui_install_failure_restores_draft_and_retry_stays_local(self):
        os.environ.clear()
        app = LepusApp(Conversation(None, {}))
        async with app.run_test() as pilot:
            await pilot.press("escape")  # 跳过首次模型配置
            command = "/skills install SKILL.md"
            app.editor.load_text(command)
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(app.editor.text, command)
            Path("SKILL.md").write_text(GUIDE.source)
            await pilot.press("enter")
            await pilot.pause()
            self.assertIsInstance(app.screen, SkillReview)
            self.assertEqual(self.registry.list(include_disabled=True), [])
            await pilot.press("y")
            await pilot.pause()
            self.assertEqual(app.editor.text, "")
            self.assertFalse(self.registry.get(GUIDE.name).enabled)
            self.assertEqual(self.registry.snapshot(GUIDE.name).document, GUIDE)
            self.assertEqual(app.chat.history, [])
            self.assertEqual(list_sessions(self.home), [])
        self.connect.assert_not_called()

    async def test_tui_natural_install_requires_confirmation_and_does_not_load_body(
        self,
    ):
        Path("SKILL.md").write_text(GUIDE.source)
        call = ToolCall("install", "skill_install", '{"source":"SKILL.md"}')
        self.complete.side_effect = [
            AssistantMessage(tool_calls=(call,)),
            AssistantMessage("完成"),
        ]
        app = LepusApp(Conversation("install", {}))
        async with app.run_test() as pilot:
            app.editor.load_text("请安装 SKILL.md 中的技能")
            await pilot.press("enter")
            self.assertIsInstance(app.screen, Approval)
            self.assertEqual(self.registry.list(include_disabled=True), [])
            await pilot.press("y")
            await pilot.pause()
            self.assertIsInstance(app.screen, SkillReview)
            self.assertEqual(self.registry.list(include_disabled=True), [])
            self.assertEqual(app.screen.preview.description, GUIDE.description)
            self.complete.assert_awaited_once()
            await pilot.press("y")
            await pilot.pause()
            self.assertFalse(self.registry.get(GUIDE.name).enabled)
            result = self.complete.await_args.args[0][-1]
            self.assertIn("未启用", result.content)
            self.assertNotIn(GUIDE.body, str(self.complete.await_args_list))

    def test_list_checks_current_files_grants_and_untrusted_descriptions(self):
        path = self.install(
            source=GUIDE.source.replace(
                GUIDE.description,
                '"标题\\x1b[31m\\n下一行"\nmetadata: {lepus: {required-tools: [read_file]}}',
            )
        )
        self.install("global", enabled=False)
        listing = self.cli("/skills")
        self.assertNotIn("global/project-guide", listing)
        self.assertNotIn("\x1b", listing)
        self.assertIn("标题 [31m 下一行", listing)
        self.assertIn(
            "不可用", self.cli("--tool-permission", "read_file=deny", "/skills")
        )
        path.write_text(GUIDE.source)
        self.assertIn("文件已变化", self.cli("/skills"))
        self.cli("/skills unexpected", code=1)
        self.connect.assert_not_called()

    def test_empty_auto_and_temporary_off_keep_the_original_request(self):
        self.cli("--new", "--skills", "explicit", TASK)
        self.cli("--new", "--skills", "auto", TASK)
        self.install()
        os.environ["LEPUS_SKILL_ACTIVATION"] = "auto"
        self.cli("--skills", "off", PROMPT)
        self.assertEqual(self.complete.await_count, 3)
        plain, empty, off = self.complete.await_args_list
        self.assertEqual(plain, empty)
        self.assertEqual(off.kwargs["tools"], plain.kwargs["tools"])
        self.assertNotIn("skill_view", [t.name for t in off.kwargs["tools"]])
        self.assertEqual(off.args[0][-1], TextMessage("user", PROMPT))
        self.assertEqual(off.args[0][0], plain.args[0][0])
        self.assertEqual(os.environ["LEPUS_SKILL_ACTIVATION"], "auto")
        self.assertTrue(self.registry.get(GUIDE.name).enabled)

    def test_tui_entry_point_applies_temporary_mode_without_credentials(self):
        os.environ.clear()
        with (
            patch("sys.argv", ["lepus-tui", "--skills", "off"]),
            patch("sys.stdin.isatty", return_value=True),
            patch("sys.stdout.isatty", return_value=True),
            patch.object(LepusApp, "run", autospec=True) as run,
        ):
            self.assertEqual(tui_main(), 0)
        self.assertEqual(run.call_args.args[0].chat.skill_mode, "off")
        self.connect.assert_not_called()

    async def test_offline_benchmark_is_isolated_and_covers_both_languages(self):
        os.environ.clear()
        self.install()
        before = set(self.home.rglob("*"))
        rows = await evaluate()
        self.assertEqual(len(rows), 4)
        self.assertIn("Top-1 12/12", rows[-1])
        self.assertIn("Recall@3 12/12", rows[-1])
        self.assertIn("跨类漏选 0/2", rows[-1])
        self.assertIn("误激活 0/8", rows[-1])
        self.assertIn("误候选 0/8", rows[-1])
        self.assertIn("模拟请求 27", rows[-1])
        self.assertEqual(set(self.home.rglob("*")), before)
        self.assertEqual(self.registry.resolve(GUIDE.name).document, GUIDE)
        self.connect.assert_not_called()

    def test_cli_explicit_tool_and_followup(self):
        self.install()
        Path("README.md").write_text("# Demo\n演示项目\n启动\nuv run demo\n")
        self.complete.side_effect = [
            AssistantMessage(
                tool_calls=(ToolCall("r", "read_file", '{"path":"README.md"}'),)
            ),
            AssistantMessage("README.md:4: uv run demo"),
            AssistantMessage("继续"),
        ]
        output = self.cli("--session", "s", stdin=f"/skills\n{PROMPT}\n继续\n/exit\n")
        self.assertIn("README.md:4: uv run demo", output)
        first, second, third = self.complete.await_args_list
        self.assertEqual(first.args[0][-1], TextMessage("user", TASK))
        for request in (first, second):
            self.assertIn(GUIDE.body, request.args[0][0].content)
        self.assertIsInstance(second.args[0][-1], ToolResult)
        self.assertIn("README.md:4: uv run demo", second.args[0][-1].content)
        self.assertNotIn(GUIDE.body, str(third.args[0]))
        self.assertEqual(
            read_history(self.home, "s", self.root)[0], TextMessage("user", TASK)
        )

    async def test_tui_picker_preserves_draft_and_submits_only_on_enter(self):
        self.install()
        self.install("global")
        app = LepusApp(Conversation("s", {}))
        async with app.run_test(size=(50, 18)) as pilot:
            draft = "$HOME\n" + TASK
            app.editor.load_text(draft)
            await pilot.press("ctrl+k")
            self.assertIsInstance(app.screen, SkillPanel)
            await pilot.press("escape")
            self.assertEqual(app.editor.text, draft)
            await pilot.press("ctrl+k", "enter")
            self.assertEqual(app.editor.text, "$global/project-guide " + draft)
            await pilot.press("ctrl+k", "down", "enter")
            self.assertEqual(app.editor.text, "$project/project-guide " + draft)
            self.assertEqual(app.editor.cursor_location, app.editor.document.end)
            self.assertTrue(app.editor.has_focus)
            self.connect.assert_not_called()
            await pilot.press("enter")
            await pilot.pause()
            self.complete.assert_awaited_once()
            messages = self.complete.await_args.args[0]
            self.assertEqual(messages[-1], TextMessage("user", draft))
            self.assertIn("project/project-guide", messages[0].content)
            self.assertIn(GUIDE.body, messages[0].content)

    async def test_tui_offline_confirmation_cancel_and_stale_version(self):
        self.install()
        os.environ.clear()
        app = LepusApp(Conversation(None, {}))
        async with app.run_test() as pilot:
            await pilot.press("escape")  # 跳过首次模型配置
            app.editor.load_text("/skills")
            await pilot.press("enter", "d", "n")
            self.assertTrue(self.registry.get(GUIDE.name).enabled)
            await pilot.press("ctrl+k", "d")
            self.install(source=GUIDE.source + "\n新增说明")
            await pilot.press("y")
            self.assertTrue(self.registry.get(GUIDE.name).enabled)
            await pilot.press("ctrl+k", "d", "y")
            self.assertFalse(self.registry.get(GUIDE.name).enabled)
            await pilot.press("ctrl+k")
            self.assertEqual(len(app.screen.entries), 1)
            self.assertFalse(app.screen.entries[0].item.enabled)
            await pilot.press("escape")
            self.assertEqual(app.editor.text, "")
        self.connect.assert_not_called()

    async def test_tui_blocks_changed_file_and_keeps_local_commands_offline(self):
        path = self.install()
        path.write_text(GUIDE.source + "\nchange")
        app = LepusApp(Conversation(None, {}))
        async with app.run_test() as pilot:
            app.editor.load_text("/skills disable project/project-guide 1")
            await pilot.press("enter")
            self.assertTrue(self.registry.get(GUIDE.name).enabled)
            app.editor.load_text(TASK)
            await pilot.press("ctrl+k", "enter")
            self.assertIn("文件已变化", app.screen.entries[0].problem)
            await pilot.press("escape")
            self.assertEqual(app.editor.text, TASK)
        self.connect.assert_not_called()

    async def test_tui_off_keeps_selection_local_and_sends_literal_text(self):
        self.install()
        app = LepusApp(Conversation(None, {}, skill_activation="off"))
        async with app.run_test() as pilot:
            app.editor.load_text(PROMPT)
            await pilot.press("ctrl+k", "enter")
            self.assertIsInstance(app.screen, SkillPanel)
            await pilot.press("escape", "enter")
            await pilot.pause()
            self.complete.assert_awaited_once()
            messages = self.complete.await_args.args[0]
            self.assertEqual(messages[-1], TextMessage("user", PROMPT))
            self.assertNotIn(GUIDE.body, str(messages))
            self.assertNotIn(
                "skill_view", [t.name for t in self.complete.await_args.kwargs["tools"]]
            )
