import asyncio
import io
import os
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

from openai import APITimeoutError

from lepus_agent.cli import main
from lepus_agent.provider.base import AssistantMessage, TextMessage
from lepus_agent.tools import ToolCall, ToolResult


class CliTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(chdir(directory))
        self.enterContext(patch("lepus_agent.config.PROJECT_ROOT", Path(directory)))
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.enterContext(patch("sys.argv", ["lepus", "hello"]))
        Path(".env").write_text(
            "LEPUS_BASE_URL=https://example.test/v1\n"
            "LEPUS_API_KEY=test-key\n"
            "LEPUS_MODEL=file-model\n"
            "LEPUS_HOME=.test-lepus\n"
        )

    def test_dotenv_to_answer(self):
        os.environ["LEPUS_MODEL"] = "env-model"
        os.environ["LEPUS_OUTPUT_TOKENS"] = "512"
        os.environ["LEPUS_OUTPUT_PARAMETER"] = "max_tokens"
        output = io.StringIO()
        with (
            patch("lepus_agent.provider.openai.AsyncOpenAI") as sdk,
            redirect_stdout(output),
        ):
            client = sdk.return_value.__aenter__.return_value
            create = client.chat.completions.create = AsyncMock()
            message = Mock(content="world", tool_calls=[], reasoning_content=None)
            create.return_value.choices = [Mock(message=message, finish_reason="stop")]
            self.assertEqual(main(), 0)
        self.assertEqual(output.getvalue(), "world\n")
        sdk.assert_called_once_with(
            api_key="test-key",
            base_url="https://example.test/v1",
            timeout=30.0,
            max_retries=0,
        )
        self.assertEqual(create.await_args.kwargs["model"], "env-model")
        self.assertEqual(create.await_args.kwargs["max_tokens"], 512)
        self.assertNotIn("max_completion_tokens", create.await_args.kwargs)
        sdk.return_value.__aexit__.assert_awaited_once()

    def test_cli_executes_echo_and_prints_only_the_final_answer(self):
        reply = AssistantMessage(
            tool_calls=(ToolCall("abc", "echo", '{"text":"hello"}'),)
        )
        complete = AsyncMock(side_effect=[reply, AssistantMessage("done")])
        output = io.StringIO()
        with (
            patch("lepus_agent.cli.openai_provider") as connect,
            redirect_stdout(output),
        ):
            connect.return_value.__aenter__.return_value.complete = complete
            self.assertEqual(main(), 0)
        self.assertEqual(output.getvalue(), "done\n")
        self.assertEqual(complete.await_count, 2)
        self.assertEqual(complete.await_args.kwargs["tools"][0].name, "echo")
        self.assertEqual(complete.await_args.args[0][-1], ToolResult("abc", "hello"))

    def test_review_queues_without_second_inline_request(self):
        os.environ["LEPUS_MEMORY_WRITE"] = "review"
        with (
            patch("lepus_agent.cli.openai_provider") as connect,
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()) as err,
        ):
            connect.return_value.__aenter__.return_value.complete = AsyncMock(
                side_effect=[AssistantMessage("已记录"), asyncio.CancelledError()]
            )
            self.assertEqual(main(), 0)
        self.assertEqual(out.getvalue(), "已记录\n")
        self.assertNotIn("学习已中止", err.getvalue())
        connect.return_value.__aenter__.return_value.complete.assert_awaited_once()

    def test_skill_mode_is_applied_from_dotenv_and_environment(self):
        prompt = "$missing 请阅读 README.md"
        with Path(".env").open("a") as env:
            env.write("LEPUS_SKILL_ACTIVATION=off\n")
        complete = AsyncMock(return_value=AssistantMessage("ok"))
        with (
            patch("sys.argv", ["lepus", prompt]),
            patch("lepus_agent.cli.openai_provider") as connect,
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            connect.return_value.__aenter__.return_value.complete = complete
            self.assertEqual(main(), 0)
            self.assertEqual(
                complete.await_args.args[0][-1], TextMessage("user", prompt)
            )
            os.environ["LEPUS_SKILL_ACTIVATION"] = "explicit"
            with self.assertLogs("lepus", level="ERROR") as logs:
                self.assertEqual(main(), 1)
            self.assertIn("未找到", logs.output[0])
            os.environ["LEPUS_SKILL_ACTIVATION"] = "unsupported"
            with self.assertLogs("lepus", level="ERROR") as logs:
                self.assertEqual(main(), 1)
            self.assertIn("LEPUS_SKILL_ACTIVATION", logs.output[0])
        complete.assert_awaited_once()

    def test_missing_setting_reports_its_name(self):
        os.environ["LEPUS_MODEL"] = ""
        with self.assertLogs("lepus", level="ERROR") as logs:
            self.assertEqual(main(), 1)
        self.assertIn("LEPUS_MODEL", logs.output[0])

    def test_invalid_budget_stops_cli_before_connecting(self):
        os.environ["LEPUS_CONTEXT_TOKENS"] = "1"
        with (
            patch("lepus_agent.cli.openai_provider") as connect,
            self.assertLogs("lepus", level="ERROR") as logs,
        ):
            self.assertEqual(main(), 1)
        connect.assert_not_called()
        self.assertIn("LEPUS_CONTEXT_TOKENS", logs.output[0])

    def test_headless_ask_denies_memory_without_reading_stdin(self):
        memory = ToolCall(
            "write1", "memory", '{"target":"user","action":"add","content":"中文"}'
        )
        complete = AsyncMock(
            side_effect=[AssistantMessage(tool_calls=(memory,)), AssistantMessage("ok")]
        )
        with (
            patch("sys.stdin") as stdin,
            patch("lepus_agent.cli.openai_provider") as connect,
            redirect_stdout(io.StringIO()),
        ):
            stdin.isatty.return_value = False
            connect.return_value.__aenter__.return_value.complete = complete
            self.assertEqual(main(), 0)
        stdin.readline.assert_not_called()
        self.assertEqual(
            complete.await_args.args[0][-1],
            ToolResult("write1", "权限拒绝：memory 未执行"),
        )

    def test_session_id_printed_by_cli_can_resume_an_unnamed_session(self):
        complete = AsyncMock(return_value=AssistantMessage("ok"))

        def send(*argv):
            errors = io.StringIO()
            with (
                patch("sys.argv", ["lepus", *argv]),
                redirect_stdout(io.StringIO()),
                redirect_stderr(errors),
            ):
                self.assertEqual(main(), 0)
            return errors.getvalue().strip().removeprefix("会话 ID：")

        with patch("lepus_agent.cli.openai_provider") as connect:
            connect.return_value.__aenter__.return_value.complete = complete
            session_id = send("first")
            self.assertTrue(session_id)
            self.assertEqual(send("again"), session_id)
            self.assertNotEqual(send("--new", "second"), session_id)
            self.assertEqual(len(complete.await_args.args[0]), 2)
            self.assertEqual(send("--session", session_id, "third"), session_id)
            self.assertEqual(
                complete.await_args.args[0][1:],
                [
                    TextMessage("user", "first"),
                    AssistantMessage("ok"),
                    TextMessage("user", "again"),
                    AssistantMessage("ok"),
                    TextMessage("user", "third"),
                ],
            )

    def test_timeout_exits_with_error_and_no_answer(self):
        output = io.StringIO()
        with (
            patch("lepus_agent.provider.openai.AsyncOpenAI") as sdk,
            redirect_stdout(output),
        ):
            client = sdk.return_value.__aenter__.return_value
            timeout = APITimeoutError(request=Mock(headers={}))
            client.chat.completions.create = AsyncMock(side_effect=timeout)
            with self.assertLogs("lepus", level="ERROR") as logs:
                self.assertEqual(main(), 1)
        self.assertIn("超时", logs.output[0])
        self.assertEqual(output.getvalue(), "")
