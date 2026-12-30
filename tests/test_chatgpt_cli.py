"""Offline command and first-run tests with the actual OAuth listener, SDK and database."""

import io
import os
from contextlib import chdir, redirect_stderr, redirect_stdout
from unittest.mock import patch

import httpx2

from lepus_agent.cli import main
from lepus_agent.config import Settings
from lepus_agent.provider.chatgpt.accounts import load
from tests.chatgpt_case import ChatGPTCase
from tests.test_chatgpt_responses import response, text_item
from tests.test_chatgpt_selection import MODELS, RESPONSES


class CommandTests(ChatGPTCase):
    def setUp(self):
        super().setUp()
        self.enterContext(chdir(self.work))
        self.extra[MODELS] = lambda r: httpx2.Response(
            200,
            json={
                "models": [
                    {"slug": "plan-b", "display_name": "Plan B", "visibility": "list"},
                    {"slug": "plan-a", "display_name": "Plan A", "visibility": "list"},
                ]
            },
        )
        self.extra[RESPONSES] = lambda r: httpx2.Response(
            200,
            text=response(text_item("测试成功")),
            headers={"Content-Type": "text/event-stream"},
        )
        self.extra["https://auth.openai.com/api/accounts/oauth/revoke"] = lambda r: (
            httpx2.Response(200)
        )
        self.file = self.home / ".env"

    def cli(self, *args, lines="", tty=True):
        source = io.StringIO(lines)
        with (
            patch("sys.argv", ["lepus", *args]),
            patch("sys.stdin", source),
            redirect_stderr(io.StringIO()) as err,
            redirect_stdout(io.StringIO()) as out,
            patch.object(source, "isatty", return_value=tty),
            patch.object(err, "isatty", return_value=tty),
            patch(
                "getpass.getpass",
                side_effect=AssertionError("unexpected API key prompt"),
            ),
            patch("lepus_agent.lepus_cli.models.show_login", self.browser),
        ):
            code = main()
        for secret in (
            "access-private",
            "refresh-private",
            "api-private",
            "fixture-code",
            self.issued,
        ):
            self.assertNotIn(secret, out.getvalue() + err.getvalue())
        return code, out.getvalue(), err.getvalue()

    def test_login_then_ask_and_check_usage_without_api_config(self):
        code, out, err = self.cli("login")
        self.assertEqual(code, 0, err)
        self.assertIn("Plan B", err)
        self.assertNotIn("Plan A", err)
        self.assertIn("/model", err)
        self.assertIn("https://chatgpt.com/settings/usage", err)
        self.assertEqual(Settings.load().model, "plan-b")
        self.assertFalse(self.file.exists())
        self.assertTrue((self.home / "memories/USER.md").exists())
        code, out, err = self.cli("一个测试", tty=False)
        self.assertEqual(code, 0, err)
        self.assertEqual(out.strip(), "测试成功")
        self.assertIn("ChatGPT", err)
        self.assertTrue((self.home / "state.db").exists())
        data = (self.home / "state.db").read_bytes()
        self.assertNotIn(b"access-private", data)
        code, out, _ = self.cli("/usage", tty=False)
        self.assertEqual(code, 0)
        self.assertIn("https://chatgpt.com/settings/usage", out)
        self.assertEqual(
            [str(r.url) for r in self.requests if str(r.url) == RESPONSES], [RESPONSES]
        )

    def test_first_run_offers_sign_in_and_never_prompts_for_an_api_key(self):
        code, out, err = self.cli("一个测试", lines="1\n")
        self.assertEqual(code, 0, err)
        self.assertIn("Continue with ChatGPT", err)
        self.assertIn("测试成功", out)
        self.assertEqual(Settings.load().model, "plan-b")
        code, out, err = self.cli(lines="/model chatgpt\n2\n/exit\n")
        self.assertEqual(code, 0, err)
        self.assertNotIn("Continue with ChatGPT", err)
        self.assertNotIn("已启用 ChatGPT 套餐", err)
        self.assertEqual(Settings.load().model, "plan-a")
        self.assertEqual(self.cli("/login")[0], 0)
        self.assertEqual(Settings.load().model, "plan-a")
        self.assertEqual(self.authorizations[-1]["client_id"], self.issued)
        self.assertEqual(len(self.authorizations), 2)
        self.assertFalse(self.file.exists())

    def test_logout_persists_and_paid_api_only_returns_by_explicit_choice(self):
        self.home.mkdir()
        original = b"LEPUS_API_KEY=api-private\nLEPUS_BASE_URL=https://example.com/v1\nLEPUS_MODEL=third\n"
        self.file.write_bytes(original)
        self.assertEqual(self.cli("login", lines="\n")[0], 0)
        self.assertEqual(self.cli("logout")[0], 0)
        switched = len(self.requests)
        with self.assertLogs("lepus", "ERROR") as logged:
            self.assertEqual(self.cli("一个测试", tty=False)[0], 1)
        self.assertIn("/login", str(logged.output))
        self.assertEqual(self.cli("/model api")[0], 0)
        self.assertEqual(Settings.load().model, "third")
        self.assertEqual(self.file.read_bytes(), original)
        self.assertEqual(switched, len(self.requests))
        self.assertFalse(load(self.home).find(self.issued).authorized)

    def test_local_commands_reject_pipes_and_cancellation_preserves_configuration(self):
        os.environ.update(
            LEPUS_API_KEY="api-private",
            LEPUS_BASE_URL="https://api.example/v1",
            LEPUS_MODEL="original",
        )
        with self.assertLogs("lepus", "ERROR"):
            for command in ("login", "logout", "model"):
                self.assertEqual(self.cli(command, tty=False)[0], 1)
        self.assertFalse(self.home.exists())
        self.assertEqual(self.cli("model", lines="q\n")[0], 1)
        self.assertEqual(Settings.load().model, "original")
        self.assertIsNone(load(self.home).active)
        self.assertFalse(self.file.exists())
        self.assertFalse((self.home / "state.db").exists())

    def test_setup_explicitly_switches_back_and_does_not_erase_saved_registration(self):
        self.home.mkdir()
        self.file.write_bytes(
            b"LEPUS_API_KEY=api-private\nLEPUS_BASE_URL=https://example.com/v1\nLEPUS_MODEL=third\n"
        )
        self.assertEqual(self.cli("/login", lines="1\n")[0], 0)
        os.environ["LEPUS_API_KEY"] = "api-private"
        code, _, err = self.cli("setup", lines="\nthird-v2\ny\n")
        self.assertEqual(code, 0, err)
        self.assertEqual(Settings.load().model, "third-v2")
        self.assertTrue(load(self.home).find(self.issued).authorized)

    def test_reauthorization_does_not_resume_the_old_background_choice(
        self,
    ):
        os.environ.update(
            LEPUS_API_KEY="api-private",
            LEPUS_BASE_URL="https://api.example/v1",
            LEPUS_MODEL="original",
        )
        self.assertEqual(self.cli("login", lines="\n")[0], 0)
        self.assertEqual(self.cli("/model background same")[0], 0)
        self.assertEqual(self.cli("logout")[0], 0)
        self.assertEqual(self.cli("/login 1")[0], 0)
        self.assertEqual(Settings.load().model, "plan-b")
        self.assertIsNone(Settings.load().for_background())
        self.assertEqual(self.cli("/model chatgpt", lines="\n")[0], 0)
        self.assertEqual(Settings.load().model, "plan-b")
        self.assertIsNone(Settings.load().for_background())
        self.assertEqual(len(self.authorizations), 2)

    def test_model_retry_after_catalog_failure_reuses_login_and_keeps_api_until_ready(
        self,
    ):
        os.environ.update(
            LEPUS_API_KEY="api-private",
            LEPUS_BASE_URL="https://api.example/v1",
            LEPUS_MODEL="original",
        )
        available = self.extra[MODELS]
        self.extra[MODELS] = lambda r: httpx2.Response(503)
        with self.assertLogs("lepus", "ERROR") as logged:
            self.assertEqual(self.cli("login")[0], 1)
        self.assertIn("/model chatgpt", str(logged.output))
        self.assertEqual(Settings.load().model, "original")
        self.extra[MODELS] = available
        self.assertEqual(self.cli("/model chatgpt", lines="2\n")[0], 0)
        self.assertEqual(Settings.load().model, "plan-a")
        self.assertEqual(self.cli("/model api")[0], 0)
        code, _, err = self.cli("/model", lines="1\n1\n")
        self.assertEqual(code, 0)
        self.assertIn("original", err)
        self.assertEqual(Settings.load().model, "plan-b")
        self.assertEqual(len(self.authorizations), 1)
