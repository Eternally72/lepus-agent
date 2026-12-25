"""First use at the installed settings, CLI and TUI boundaries."""

import io
import os
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from lepus_agent import api
from lepus_agent.cli import main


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
        from unittest.mock import AsyncMock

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

    async def test_tui_refuses_address_change_without_fresh_key_then_detects_concurrent_edit(
        self,
    ):
        from textual.widgets import Input

        from lepus_agent.lepus_tui.app import LepusApp
        from lepus_agent.terminal import Conversation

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
        from lepus_agent.terminal import Conversation

        app = LepusApp(Conversation(None))
        async with app.run_test(size=(72, 24)) as pilot:
            self.assertEqual(app.focused.id, "setup-url")
            await pilot.press("escape")
            self.assertFalse(self.config.exists())
            self.assertIs(app.focused, app.editor)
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
