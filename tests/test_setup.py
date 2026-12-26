"""First use at the installed settings, CLI and TUI boundaries."""

import io
import os
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from lepus_agent import api
from lepus_agent.cli import main
from lepus_agent.commands.personal import PersonalDocument
from lepus_agent.core.prompt import DEFAULT_IDENTITY, build_system_prompt
from lepus_agent.memory.notes import MemoryStore
from lepus_agent.terminal import Conversation


class SetupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.work = self.root / "project"
        self.work.mkdir()
        self.enterContext(chdir(self.work))
        self.enterContext(
            patch.dict(
                os.environ,
                {"HOME": str(self.root), "USERPROFILE": str(self.root)},
                clear=True,
            )
        )
        self.enterContext(patch("lepus_agent.config.PROJECT_ROOT", None))
        self.config = self.root / ".lepus/.env"
        self.user = self.config.parent / "memories/USER.md"
        self.soul = self.config.parent / "SOUL.md"
        self.notes = self.user.with_name("MEMORY.md")
        self.provider = self.enterContext(patch("lepus_agent.cli.openai_provider"))

    def cli(self, *args, lines="", key="dummy-secret", tty=True):
        stdin = io.StringIO(lines)
        with (
            patch("sys.argv", ["lepus", *args]),
            patch("sys.stdin", stdin),
            redirect_stderr(io.StringIO()) as err,
            redirect_stdout(io.StringIO()) as out,
            patch.object(stdin, "isatty", return_value=tty),
            patch.object(err, "isatty", return_value=tty),
            patch("getpass.getpass", return_value=key) as prompt,
        ):
            status = main()
        return status, out.getvalue(), err.getvalue(), prompt

    def check_templates(self):
        self.assertIn("称呼：", self.user.read_text())
        self.assertEqual(MemoryStore(self.user.parent).read("user", bounded=True), "")
        self.assertEqual(self.soul.read_text().strip(), DEFAULT_IDENTITY)
        self.assertEqual(self.notes.read_bytes(), b"")
        if os.name == "posix":
            for path in (self.user, self.notes, self.soul):
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_info_and_home_work_before_setup_and_never_display_personal_data(self):
        import lepus_agent

        os.environ["LEPUS_HOME"] = "custom"
        home = self.root / "custom"
        for command in ("info", "/home"):
            status, out, _, prompt = self.cli(command)
            self.assertEqual(status, 0)
            prompt.assert_not_called()
            self.assertIn("Lepus Agent", out)
            self.assertIn(str(Path(lepus_agent.__file__).parent), out)
            self.assertIn(str(home / ".env"), out)
            self.assertIn(str(home / "memories/USER.md"), out)
            self.assertIn(str(home / "SOUL.md"), out)
            self.assertFalse(home.exists())
        home.mkdir()
        (home / ".env").write_text("LEPUS_API_KEY=private-key\n")
        (home / "SOUL.md").write_text("private-identity")
        _, out, err, _ = self.cli("info", tty=False)
        self.assertNotIn("private-", out + err)
        self.assertFalse((home / "state.db").exists())
        self.assertFalse(self.config.parent.exists())
        self.provider.assert_not_called()

    def test_setup_preserves_existing_files_including_blank_ones_across_restarts(self):
        self.user.parent.mkdir(parents=True)
        self.user.write_bytes(b"")
        self.notes.write_text("保留原来的笔记")
        self.soul.write_text("保留原来的角色")
        before = {p: p.read_bytes() for p in (self.user, self.soul, self.notes)}
        self.assertEqual(self.cli("setup", lines="https://model.test\nmodel\n\n")[0], 0)
        self.assertEqual(self.cli(lines="/exit\n")[0], 0)
        self.assertEqual(before, {p: p.read_bytes() for p in before})
        self.provider.assert_not_called()

    def test_preconfigured_launch_has_no_placeholder_preferences_in_model_context(self):
        os.environ.update(
            LEPUS_API_KEY="private",
            LEPUS_BASE_URL="https://model.test",
            LEPUS_MODEL="model",
        )
        complete = self.provider.return_value.__aenter__.return_value.complete = (
            AsyncMock(return_value=api.AssistantMessage("ok"))
        )
        self.assertEqual(self.cli("问候", tty=False)[0], 0)
        self.check_templates()
        system = complete.await_args.args[0][0].content
        self.assertNotIn("称呼：", system)
        self.assertIn(DEFAULT_IDENTITY, system)
        self.assertFalse(self.config.exists())

    def test_cli_edits_are_local_and_apply_to_the_next_turn(self):
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput

        self.assertEqual(self.cli("setup", lines="https://model.test\nmodel\n\n")[0], 0)
        with (
            create_pipe_input() as source,
            create_app_session(input=source, output=DummyOutput()),
        ):
            source.send_text("小林\x13")
            self.assertEqual(self.cli("/profile edit")[0], 0)
            self.assertIn("称呼：小林", self.user.read_text())
            source.send_text("取消这次修改\x1b")
            self.assertEqual(self.cli("/soul")[0], 0)
            self.assertEqual(self.soul.read_text().strip(), DEFAULT_IDENTITY)
            source.send_text("\r请先给出结论。\x13")
            self.assertEqual(self.cli("/soul")[0], 0)
        self.assertIn("\n请先给出结论。", self.soul.read_text())
        self.assertIn("称呼：小林", self.cli("/profile")[1])
        self.assertNotIn("回答偏好：", self.cli("/profile")[1])
        self.provider.assert_not_called()
        complete = self.provider.return_value.__aenter__.return_value.complete = (
            AsyncMock(return_value=api.AssistantMessage("ok"))
        )
        self.assertEqual(self.cli("打个招呼")[0], 0)
        messages = complete.await_args.args[0]
        self.assertIn("请先给出结论。", messages[0].content)
        self.assertIn("称呼：小林", messages[0].content)
        self.assertNotIn("回答偏好：", messages[0].content)
        self.assertEqual(len(messages), 2)

    def test_edit_rejects_pipes_invalid_arguments_and_disabled_memory(self):
        for args in (("/profile edit",), ("/soul",), ("/profile typo",), ("/soul x",)):
            with self.assertLogs("lepus", level="ERROR"):
                self.assertEqual(self.cli(*args, tty=False)[0], 1)
        for flag in ("--memory-read", "--memory-write"):
            with self.assertLogs("lepus", level="ERROR") as log:
                self.assertEqual(self.cli(flag, "off", "/profile edit")[0], 1)
            self.assertIn("长期记忆", str(log.output))
        self.assertFalse(self.user.exists())
        self.assertFalse(self.soul.exists())
        self.provider.assert_not_called()

    def test_exact_limits_do_not_truncate_and_empty_soul_restores_default(self):
        chat = Conversation(None)
        user = PersonalDocument(chat, "user")
        user.save("文" * 1375)
        notes = MemoryStore(self.user.parent)
        self.assertEqual(notes.read("user", bounded=True), "文" * 1375)
        style = PersonalDocument(chat, "soul")
        with self.assertRaisesRegex(ValueError, "4000"):
            style.save("简" * 4001)
        self.assertFalse(self.soul.exists())
        style.save("简" * 4000)
        self.assertNotIn("[已截断]", build_system_prompt(chat.home, self.work))
        PersonalDocument(chat, "soul").save("")
        self.assertEqual(self.soul.read_text(), "")
        self.assertIn(DEFAULT_IDENTITY, build_system_prompt(chat.home, self.work))

    def test_edit_checks_profile_and_conflicts_with_tool_writes(self):
        chat = Conversation(None)
        draft = PersonalDocument(chat, "user")
        self.assertFalse(self.user.exists())
        MemoryStore(self.user.parent).update("user", "add", "已确认的偏好")
        with self.assertRaisesRegex(ValueError, "已被其他程序修改"):
            draft.save("丢失的草稿")
        self.assertEqual(self.user.read_text().strip(), "已确认的偏好")
        draft = PersonalDocument(chat, "user")
        with (
            patch.dict(os.environ, LEPUS_MEMORY_WRITE="off"),
            self.assertRaisesRegex(ValueError, "长期记忆"),
        ):
            draft.save("不应写入")
        other = self.root / "elsewhere"
        other.write_text("私人文件")
        self.user.unlink()
        self.user.symlink_to(other)
        with self.assertRaisesRegex(ValueError, "符号链接"):
            draft.save("不应覆盖")
        with self.assertRaisesRegex(ValueError, "符号链接"):
            PersonalDocument(chat, "user")
        with self.assertLogs("lepus", level="ERROR"):
            self.assertEqual(self.cli("setup", lines="https://model.test\nm\n\n")[0], 1)
        self.assertEqual(other.read_text(), "私人文件")
        self.assertFalse(self.config.exists())

    def test_first_cli_launch_saves_once_then_uses_the_configuration(self):
        code, out, err, prompt = self.cli(
            lines="https://provider.test/v1\nmy-model\n\n/exit\n"
        )
        self.assertEqual(code, 0)
        prompt.assert_called_once()
        self.assertNotIn("dummy-secret", out + err)
        settings = api.Settings.load(terminal=True)
        self.assertEqual(settings.base_url, "https://provider.test/v1")
        self.assertEqual(settings.model, "my-model")
        self.assertEqual(settings.api_key, "dummy-secret")
        self.check_templates()
        self.assertIn("/profile edit", err)
        if os.name == "posix":
            self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        self.assertFalse(Path(".env").exists())
        with chdir(self.root):
            code, _, err, prompt = self.cli(lines="/exit\n")
        self.assertEqual(code, 0)
        self.assertIn("my-model", err)
        prompt.assert_not_called()
        self.provider.assert_not_called()

    def test_install_shares_one_profile_and_never_accepts_workspace_model_settings(
        self,
    ):
        Path(".env").write_text("LEPUS_BASE_URL=https://untrusted.invalid\n")
        self.config.parent.mkdir()
        self.config.write_text(
            "LEPUS_BASE_URL=https://provider.test/v1\nLEPUS_MODEL=one\nLEPUS_API_KEY=private\n"
        )
        settings = api.Settings.load()
        self.assertEqual(settings.home, self.root / ".lepus")
        self.assertEqual(settings.base_url, "https://provider.test/v1")
        self.assertEqual(settings.api_key, "private")
        with chdir(self.root):
            self.assertEqual(api.Settings.load(), settings)
        self.assertFalse((self.work / ".lepus").exists())

    def test_setup_rejects_pairing_a_previous_services_file_key_with_a_new_address(
        self,
    ):
        self.config.parent.mkdir()
        original = (
            "LEPUS_BASE_URL=https://previous.test/v1\n"
            "LEPUS_API_KEY=previous-secret\nLEPUS_MODEL=old\n"
        )
        self.config.write_text(original)
        os.environ["LEPUS_API_KEY"] = "temporary-key"
        with self.assertLogs("lepus", level="ERROR") as errors:
            status, out, err, prompt = self.cli(
                "setup", lines="https://other.test/v1\nnew\n\n"
            )
        self.assertNotEqual(status, 0)
        self.assertEqual(self.config.read_text(), original)
        prompt.assert_not_called()
        for key in ("temporary-key", "previous-secret"):
            self.assertNotIn(key, out + err + str(errors.output))
        self.provider.assert_not_called()

    def test_overriding_only_the_endpoint_cannot_redirect_a_saved_key(self):
        self.config.parent.mkdir()
        self.config.write_text(
            "LEPUS_BASE_URL=https://original.test/v1/\n"
            "LEPUS_MODEL=one\nLEPUS_API_KEY=original-secret\n"
        )
        os.environ["LEPUS_BASE_URL"] = "https://other.test/v1"
        with self.assertRaisesRegex(ValueError, "LEPUS_API_KEY"):
            api.Settings.load()
        self.assertEqual(self.cli("/help")[0], 0)
        with self.assertLogs("lepus", level="ERROR") as error:
            self.assertEqual(self.cli("hello", tty=False)[0], 1)
        self.assertNotIn("original-secret", str(error.output))
        self.provider.assert_not_called()
        with patch.dict(os.environ, LEPUS_API_KEY="temporary"):
            self.assertEqual(api.Settings.load().api_key, "temporary")
        os.environ["LEPUS_BASE_URL"] = "https://original.test/v1/chat/completions/"
        settings = api.Settings.load()
        self.assertEqual(settings.base_url, "https://original.test/v1")
        self.assertEqual(settings.api_key, "original-secret")

    def test_pipe_and_local_help_do_not_start_setup_or_consume_credentials(self):
        for args in [("/help",), ("/sessions",)]:
            status, _, _, prompt = self.cli(*args)
            self.assertEqual(status, 0)
            prompt.assert_not_called()
        with self.assertLogs("lepus", level="ERROR") as error:
            status, _, _, prompt = self.cli("hello", lines="hidden\n", tty=False)
        self.assertEqual(status, 1)
        self.assertIn("lepus setup", str(error.output))
        prompt.assert_not_called()
        self.assertFalse(self.config.exists())
        self.provider.assert_not_called()

    def test_cli_setup_applies_before_the_original_question_and_does_not_store_environment_key(
        self,
    ):
        os.environ["LEPUS_API_KEY"] = "only-in-environment"
        complete = self.provider.return_value.__aenter__.return_value.complete = (
            AsyncMock(return_value=api.AssistantMessage("ok"))
        )
        code, out, err, prompt = self.cli(
            "hello", lines="not-a-url\nhttps://example.test/v1\nmodel-a\n\n"
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "ok\n")
        prompt.assert_not_called()
        self.assertNotIn("only-in-environment", out + err + self.config.read_text())
        complete.assert_awaited_once()
        self.assertEqual(complete.await_args.args[0][-1].content, "hello")

    def test_checkout_setup_keeps_other_settings_and_cancellation_is_atomic(self):
        with patch("lepus_agent.config.PROJECT_ROOT", self.work):
            file = Path(".env")
            original = (
                "# custom values\nLEPUS_CONTEXT_TOKENS=64000\nLEPUS_TOOLS=none\n"
                "LEPUS_BASE_URL=https://provider.test/v1\nLEPUS_MODEL=old\nLEPUS_API_KEY=old-secret\n"
            )
            file.write_text(original)
            code, out, err, _ = self.cli("setup", lines="\nnew-model\nn\n")
            self.assertEqual(code, 1)
            self.assertEqual(file.read_text(), original)
            code, out, err, _ = self.cli("/setup", lines="\nnew-model\n\n", key="")
            self.assertEqual(code, 0)
            self.assertNotIn("old-secret", out + err)
            self.assertTrue(
                file.read_text().startswith(
                    "# custom values\nLEPUS_CONTEXT_TOKENS=64000\nLEPUS_TOOLS=none\n"
                )
            )
            self.assertEqual(api.Settings.load().api_key, "old-secret")
            self.assertEqual(api.Settings.load().model, "new-model")
            self.assertFalse(self.config.exists())

    async def test_tui_profile_and_style_editor_on_small_screen(self):
        from textual.widgets import TextArea

        from lepus_agent.lepus_tui.app import LepusApp

        os.environ.update(
            LEPUS_API_KEY="private-key",
            LEPUS_BASE_URL="https://model.test",
            LEPUS_MODEL="model",
        )
        app = LepusApp(Conversation(None))
        async with app.run_test(size=(42, 15)) as pilot:
            self.check_templates()
            app.editor.load_text("/home")
            await pilot.press("enter")
            self.assertIn(str(self.user), app.screen.text)
            self.assertNotIn("private-key", app.screen.text)
            await pilot.press("escape")
            app.editor.load_text("/profile edit")
            await pilot.press("enter")
            draft = app.screen.query_one(TextArea)
            self.assertIs(app.focused, draft)
            self.assertGreaterEqual(draft.content_size.height, 4)
            await pilot.press("l", "i", "n", "ctrl+s")
            self.assertIs(app.focused, app.editor)
            self.assertEqual(app.editor.text, "")
            self.assertIn("称呼：lin", self.user.read_text())
            app.editor.load_text("/profile")
            await pilot.press("enter")
            await pilot.pause()
            self.assertIn("称呼：lin", app.screen.text)
            self.assertNotIn("常用工具：", app.screen.text)
            await pilot.press("escape")
            app.editor.load_text("/soul")
            await pilot.press("enter")
            app.screen.query_one(TextArea).load_text("要取消的草稿")
            await pilot.press("escape")
            self.assertEqual(self.soul.read_text().strip(), DEFAULT_IDENTITY)
            app.editor.load_text("/soul")
            await pilot.press("enter")
            app.screen.query_one(TextArea).load_text("先总结，再展开。")
            self.assertTrue(await pilot.click("#allow"))
            self.assertEqual(self.soul.read_text().strip(), "先总结，再展开。")
            self.assertEqual(app.chat.history, [])
        self.provider.assert_not_called()

    async def test_tui_keeps_an_oversized_or_conflicting_draft_open(self):
        from textual.widgets import TextArea

        from lepus_agent.lepus_tui.app import LepusApp

        app = LepusApp(Conversation(None))
        async with app.run_test() as pilot:
            await pilot.press("escape")
            app.editor.load_text("/profile edit")
            await pilot.press("enter")
            draft = app.screen.query_one(TextArea)
            draft.load_text("字" * 1376)
            await pilot.press("ctrl+s")
            self.assertIn("1375", str(app.screen.query_one("#draft-error").content))
            self.assertFalse(self.user.exists())
            draft.load_text("语言：中文")
            MemoryStore(self.user.parent).update("user", "add", "已有偏好")
            await pilot.press("ctrl+s")
            self.assertIn("已被", str(app.screen.query_one("#draft-error").content))
            self.assertEqual(draft.text, "语言：中文")
            self.assertEqual(self.user.read_text().strip(), "已有偏好")
            await pilot.press("escape")
            self.assertIs(app.focused, app.editor)
        self.provider.assert_not_called()

    async def test_tui_refuses_address_change_without_fresh_key_then_detects_concurrent_edit(
        self,
    ):
        from textual.widgets import Input

        from lepus_agent.lepus_tui.app import LepusApp

        self.config.parent.mkdir()
        original = (
            "LEPUS_BASE_URL=https://previous.test/v1\n"
            "LEPUS_API_KEY=previous-secret\nLEPUS_MODEL=old\n"
        )
        self.config.write_text(original)
        app = LepusApp(Conversation(None))
        async with app.run_test(size=(48, 16)) as pilot:
            app.editor.load_text("/setup")
            await pilot.press("enter")
            app.screen.query_one("#setup-url", Input).value = "https://other.test/v1"
            await pilot.click("#allow")
            self.assertIn("重新输入", str(app.screen.query_one("#setup-error").content))
            self.assertEqual(self.config.read_text(), original)
            self.config.write_text(original + "# elsewhere\n")
            field = app.screen.query_one("#setup-key", Input)
            field.focus()
            field.value = "new-secret"
            await pilot.press("enter")
            self.assertIn("已被", str(app.screen.query_one("#setup-error").content))
            self.assertEqual(self.config.read_text(), original + "# elsewhere\n")
            await pilot.press("escape")
        self.provider.assert_not_called()

    async def test_tui_first_run_can_skip_and_reopen_then_save_without_sending_a_turn(
        self,
    ):
        from textual.widgets import Input

        from lepus_agent.lepus_tui.app import LepusApp

        app = LepusApp(Conversation(None))
        async with app.run_test(size=(72, 24)) as pilot:
            self.assertEqual(app.focused.id, "setup-url")
            await pilot.press("escape")
            self.assertFalse(self.config.exists())
            self.assertIs(app.focused, app.editor)
            self.assertFalse(self.user.exists())
            self.assertFalse(self.soul.exists())
            app.editor.load_text("/home")
            await pilot.press("enter")
            self.assertIn(str(self.config), app.screen.text)
            self.assertFalse(self.config.parent.exists())
            await pilot.press("escape")
            app.editor.load_text("/setup")
            await pilot.press("enter")
            url = app.screen.query_one("#setup-url", Input)
            url.value = "https://api.example.org/v1/chat/completions"
            await pilot.press("enter")
            self.assertEqual(app.focused.id, "setup-model")
            app.focused.value = "test-model"
            await pilot.press("enter")
            self.assertEqual(app.focused.id, "setup-key")
            self.assertTrue(app.focused.password)
            app.focused.value = "test-only-key"
            self.assertNotIn("test-only-key", app.export_screenshot())
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(app.chat.model, "test-model")
            self.assertEqual(app.chat.settings.base_url, "https://api.example.org/v1")
            self.assertEqual(app.chat.settings.api_key, "test-only-key")
            self.check_templates()
            self.assertEqual(app.chat.history, [])
            self.assertIs(app.focused, app.editor)
        self.provider.assert_not_called()
        again = LepusApp(Conversation(None))
        async with again.run_test() as pilot:
            self.assertIs(again.focused, again.editor)
            again.editor.load_text("/setup")
            await pilot.press("enter")
            self.assertEqual(again.screen.query_one("#setup-key", Input).value, "")
            self.assertEqual(
                again.screen.query_one("#setup-model", Input).value, "test-model"
            )
