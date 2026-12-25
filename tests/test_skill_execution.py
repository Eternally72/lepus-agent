import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

from lepus_agent.application.runtime import open_session
from lepus_agent.core.agent import run_agent
from lepus_agent.core.context import ContextBudget
from lepus_agent.memory.policy import MemoryPolicy
from lepus_agent.provider.base import AssistantMessage, TextMessage
from lepus_agent.skills import SkillRegistry, load_skill
from lepus_agent.skills.maintenance import change
from lepus_agent.skills.policy import SkillPolicy
from lepus_agent.tools import Permission, ToolCall, ToolPolicy, ToolResult

GUIDE = load_skill(Path(__file__).parent / "fixtures/skills/project-guide/SKILL.md")
PROMPT = "$project-guide 请阅读 README.md"
READ = ToolCall("r1", "read_file", '{"path":"README.md"}')
REQUEST = AssistantMessage(tool_calls=(READ,))


class SkillExecutionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / ".lepus"
        self.readme = self.root / "README.md"
        self.readme.write_text("# Demo\n演示项目\n启动\nuv run demo\n")
        db = self.enterContext(open_session(self.home, "management")).db
        self.registry = SkillRegistry(db, self.home, self.root)
        self.complete = AsyncMock(return_value=AssistantMessage("完成"))
        self.events = []

    def install(self, source=GUIDE.source, *, scope="project", enabled=True):
        directory = (
            self.registry.project_dir
            if scope == "project"
            else self.registry.global_dir
        )
        path = directory / GUIDE.name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
        item = self.registry.register(f"{scope}/{GUIDE.name}")
        if enabled:
            self.registry.set_enabled(item.ref, True, version=item.version)
        return path

    async def turn(self, prompt=PROMPT, *, workspace=None, **options):
        return await run_agent(
            prompt,
            Mock(complete=self.complete),
            home=self.home,
            workspace=workspace or self.root,
            session_id="demo",
            on_event=self.events.append,
            **options,
        )

    def messages(self, index=-1):
        return self.complete.await_args_list[index].args[0]

    def history(self):
        with open_session(self.home, "demo", self.root) as session:
            return session.load()

    async def test_explicit_read_uses_two_requests_and_does_not_replay_the_skill(self):
        self.install()
        (self.home / "memories").mkdir()
        (self.home / "memories" / "USER.md").write_text("偏好简洁")
        (self.root / "AGENTS.md").write_text("项目规范")

        async def respond(messages, *, tools):
            self.assertIn("read_file", [tool.name for tool in tools])
            if isinstance(messages[-1], ToolResult):
                citation = messages[-1].content.splitlines()[3]
                self.assertEqual(citation, "README.md:4: uv run demo")
                return AssistantMessage(citation)
            return REQUEST

        self.complete.side_effect = respond
        self.assertEqual(await self.turn(), "README.md:4: uv run demo")
        self.assertEqual(self.complete.await_count, 2)
        first, second = self.messages(0), self.messages(1)
        self.assertEqual(first[1:], [TextMessage("user", "请阅读 README.md")])
        self.assertEqual(second[:2], first)
        system = first[0].content
        self.assertEqual(system.count(GUIDE.body), 1)
        self.assertIn("project/project-guide", system)
        self.assertNotIn(GUIDE.description, system)
        self.assertLess(system.index("项目规范"), system.index(GUIDE.body))
        self.assertLess(system.index(GUIDE.body), system.index("偏好简洁"))
        self.assertEqual(
            self.history(), [*second[1:], AssistantMessage("README.md:4: uv run demo")]
        )
        self.complete.side_effect = None
        await self.turn("继续")
        self.assertNotIn(GUIDE.body, self.messages()[0].content)
        self.assertNotIn("$project-guide", str(self.messages()))
        self.assertEqual(
            self.complete.await_args.kwargs["tools"],
            self.complete.await_args_list[0].kwargs["tools"],
        )

    async def test_missing_command_preserves_instructions_and_reports_only_the_read(
        self,
    ):
        self.install()
        self.readme.write_text("用途说明")
        self.complete.side_effect = [REQUEST, AssistantMessage("未提供启动步骤")]
        await self.turn()
        self.assertEqual(self.messages()[-1], ToolResult("r1", "README.md:1: 用途说明"))
        self.assertIn(
            "找不到命令时说明缺失，禁止自行补造。", self.messages()[0].content
        )

    async def test_unavailable_disabled_other_workspace_and_changed_file_do_not_fall_back(
        self,
    ):
        with self.assertRaisesRegex(ValueError, "未找到"):
            await self.turn()
        path = self.install(enabled=False)
        with self.assertRaisesRegex(ValueError, "未启用"):
            await self.turn()
        self.registry.set_enabled(GUIDE.name, True, version=1)
        with self.assertRaisesRegex(ValueError, "未找到"):
            await self.turn(workspace=self.root / "elsewhere")
        path.write_text(GUIDE.source + "手动修改")
        with self.assertRaisesRegex(ValueError, "重新扫描"):
            await self.turn()
        self.complete.assert_not_awaited()
        self.assertEqual(self.history(), [])

    async def test_namesakes_require_qualified_selection(self):
        self.install()
        self.install(GUIDE.source + "全局版本", scope="global")
        with self.assertRaisesRegex(ValueError, "同名"):
            await self.turn()
        self.complete.assert_not_awaited()
        await self.turn("$global/project-guide 读文档")
        self.assertIn("全局版本", self.messages()[0].content)
        await self.turn("  $project/project-guide\n读文档")
        self.assertNotIn("全局版本", self.messages()[0].content)
        self.assertIn(GUIDE.body, self.messages()[0].content)

    async def test_plain_questions_and_off_mode_do_not_lookup_skills(self):
        self.install()
        with patch.object(SkillRegistry, "__init__", side_effect=AssertionError):
            for text in [
                "普通问题",
                "解释 $project-guide",
                "$HOME 如何设置",
                "$10 怎么换算",
                "$x$ 怎么读",
            ]:
                await self.turn(text)
                self.assertEqual(self.messages()[-1], TextMessage("user", text))
            await self.turn(skill_policy=SkillPolicy("off"))
        self.assertEqual(self.messages()[-1], TextMessage("user", PROMPT))
        self.assertNotIn(GUIDE.body, self.messages()[0].content)

    async def test_invalid_explicit_request_does_not_send_anything(self):
        self.install()
        for prompt in [
            "$project-guide   ",
            "$project/../project-guide 读文档",
            "$global//tmp 读文档",
        ]:
            with self.subTest(prompt=prompt), self.assertRaises(ValueError):
                await self.turn(prompt)
        self.complete.assert_not_awaited()

    async def test_newly_approved_version_only_appears_on_the_next_explicit_turn(self):
        self.install()

        async def update(messages, *, tools):
            if not isinstance(messages[-1], ToolResult):
                self.install(GUIDE.source + "新版本标记")
                return REQUEST
            return AssistantMessage("完成")

        self.complete.side_effect = update
        await self.turn()
        self.assertEqual(self.complete.await_count, 2)
        self.assertEqual(self.messages(0)[0], self.messages(1)[0])
        self.assertIn("版本 1", self.messages()[0].content)
        self.assertNotIn("新版本标记", self.messages()[0].content)
        self.complete.side_effect = None
        await self.turn()
        self.assertIn("版本 2", self.messages()[0].content)
        self.assertIn("新版本标记", self.messages()[0].content)

    async def test_raw_file_edits_never_enter_a_running_turn(self):
        path = self.install()

        async def edit(messages, *, tools):
            if not isinstance(messages[-1], ToolResult):
                path.write_text(GUIDE.source + "未审核的指令")
                return REQUEST
            return AssistantMessage("完成")

        self.complete.side_effect = edit
        await self.turn()
        self.assertEqual(self.messages(0)[0], self.messages(1)[0])
        self.assertNotIn("未审核的指令", self.messages()[0].content)
        with self.assertRaisesRegex(ValueError, "重新扫描"):
            await self.turn()
        self.assertEqual(self.complete.await_count, 2)

    async def test_revoked_after_selection_is_reported_before_the_first_request(self):
        self.install()

        def revoke(event):
            self.events.append(event)
            if event.kind == "skill.selected":
                self.registry.set_enabled(GUIDE.name, False, version=1)

        with self.assertRaisesRegex(ValueError, "停用"):
            await run_agent(
                PROMPT,
                Mock(complete=self.complete),
                home=self.home,
                workspace=self.root,
                session_id="demo",
                on_event=revoke,
            )
        self.assertEqual(
            [(e.kind, e.detail) for e in self.events if e.kind.startswith("skill.")],
            [("skill.selected", "explicit"), ("skill.skipped", "revoked")],
        )
        self.complete.assert_not_awaited()
        self.assertFalse(self.history())

    async def test_revoked_during_model_request_stops_before_tool_or_commit(self):
        self.install()

        async def revoke(messages, *, tools):
            self.registry.set_enabled(GUIDE.name, False, version=1)
            return REQUEST

        self.complete.side_effect = revoke
        with self.assertRaisesRegex(ValueError, "停用"):
            await self.turn()
        self.complete.assert_awaited_once()
        self.assertNotIn("tool.started", [e.kind for e in self.events])
        self.assertEqual(self.events[-1].kind, "turn.failed")
        self.assertFalse(self.history())

    async def test_revoked_during_confirmation_prevents_execution(self):
        self.install()
        self.complete.return_value = REQUEST

        async def confirm(call):
            self.registry.set_enabled(GUIDE.name, False, version=1)
            return True

        with self.assertRaisesRegex(ValueError, "停用"):
            await self.turn(policy=ToolPolicy({"read_file": Permission.ASK}, confirm))
        kinds = [e.kind for e in self.events]
        self.assertIn("tool.approval_requested", kinds)
        self.assertNotIn("tool.started", kinds)
        self.complete.assert_awaited_once()
        self.assertFalse(self.history())

    async def test_reenable_after_disable_or_archive_never_resumes_pending_call(self):
        self.install()
        ref = f"project/{GUIDE.name}"
        for action in ("disable", "archive"):
            self.events.clear()
            self.complete.side_effect = [REQUEST, AssistantMessage("已读")]

            async def confirm(call, action=action):
                if action == "archive":
                    change(self.registry, "archive", ref, 1)
                    change(self.registry, "restore", ref, 1)
                else:
                    self.registry.set_enabled(ref, False, version=1)
                self.registry.set_enabled(ref, True, version=1)
                return True

            with self.assertRaisesRegex(ValueError, "停用"):
                await self.turn(
                    policy=ToolPolicy({"read_file": Permission.ASK}, confirm)
                )
            self.assertNotIn("tool.started", [e.kind for e in self.events])
            self.assertFalse(self.history())
        self.complete.side_effect = None
        self.assertEqual(await self.turn(), "完成")

    async def test_allowed_tools_metadata_cannot_bypass_policy(self):
        self.install(
            GUIDE.source.replace(
                "description:", "allowed-tools: read_file\ndescription:"
            )
        )
        self.complete.side_effect = [REQUEST, AssistantMessage("已拒绝")]
        await self.turn(policy=ToolPolicy({"read_file": Permission.DENY}))
        self.assertNotIn("allowed-tools", self.messages()[0].content)
        self.assertEqual(
            self.messages()[-1], ToolResult("r1", "权限拒绝：read_file 未执行")
        )
        self.assertNotIn("tool.started", [e.kind for e in self.events])

    async def test_required_tools_obey_registration_memory_policy_and_approval(self):
        def source(requirements):
            return GUIDE.source.replace(
                "description:",
                f"metadata:\n  lepus:\n    required-tools: {requirements}\ndescription:",
            )

        for requirements, options in [
            ("read_file", {}),
            ("[unknown]", {}),
            ("[memory_search]", {"memory_policy": MemoryPolicy(read="off")}),
            ("[read_file]", {"policy": ToolPolicy({"read_file": Permission.DENY})}),
            ("[read_file]", {"policy": ToolPolicy({"read_file": Permission.ASK})}),
        ]:
            with self.subTest(requirements=requirements, options=options):
                self.install(source(requirements))
                with self.assertRaisesRegex(ValueError, "工具"):
                    await self.turn(**options)
        self.complete.assert_not_awaited()
        confirm = AsyncMock(return_value=False)
        self.complete.side_effect = [REQUEST, AssistantMessage("已拒绝")]
        await self.turn(policy=ToolPolicy({"read_file": Permission.ASK}, confirm))
        confirm.assert_awaited_once_with(READ)
        self.assertIn("权限拒绝", self.messages()[-1].content)

    async def test_oversize_skill_fails_before_request_without_persisting_prompt(self):
        self.install(GUIDE.source + "内容" * 2000)
        with self.assertRaisesRegex(ValueError, "上下文预算.*project-guide"):
            await self.turn(budget=ContextBudget(6000, 500))
        self.complete.assert_not_awaited()
        self.assertFalse(self.history())
        self.assertEqual(
            [e.kind for e in self.events],
            ["turn.started", "skill.selected", "skill.skipped", "turn.failed"],
        )

    async def test_long_tool_output_yields_space_to_the_entire_skill(self):
        self.install()
        self.readme.write_text("资料" * 2000)
        self.complete.side_effect = [REQUEST, AssistantMessage("读到部分内容")]
        await self.turn(budget=ContextBudget(5500, 500))
        self.assertIn("工具结果已截断", self.messages()[-1].content)
        self.assertIn(GUIDE.body, self.messages()[0].content)
        self.assertEqual(self.messages(0)[0], self.messages(1)[0])
        self.assertNotIn("已截断", self.history()[-2].content)

    async def test_untrimmable_second_request_stops_without_dropping_steps(self):
        self.install()
        self.complete.return_value = AssistantMessage(
            tool_calls=(READ,), reasoning_content="x" * 6000
        )
        with self.assertRaisesRegex(ValueError, "上下文预算.*project-guide"):
            await self.turn(budget=ContextBudget(5500, 500))
        self.complete.assert_awaited_once()
        self.assertIn(GUIDE.body, self.messages()[0].content)
        self.assertFalse(self.history())
