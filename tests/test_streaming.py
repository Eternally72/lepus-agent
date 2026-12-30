"""Network-free tests for incremental presentation and the final commit boundary."""

import asyncio
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx2
from openai import AsyncOpenAI

from lepus_agent import api
from lepus_agent.events import RunEvents
from lepus_agent.provider.chatgpt import ChatGPTProvider
from lepus_agent.tools import ECHO
from tests.test_chatgpt_responses import event, response, text_item


def chunk(*, finish=None, usage=None, **delta):
    choices = [] if usage else [{"index": 0, "delta": delta, "finish_reason": finish}]
    data = {
        "id": "chat",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "sample",
        "choices": choices,
    }
    if usage:
        data["usage"] = usage
    return f"data: {json.dumps(data)}\n\n"


class PausedStream(httpx2.AsyncByteStream):
    def __init__(self, first, last):
        self.first = first
        self.last = last
        self.resume = asyncio.Event()
        self.waiting = asyncio.Event()
        self.closed = False

    async def __aiter__(self):
        yield self.first.encode()
        self.waiting.set()
        await self.resume.wait()
        if isinstance(self.last, Exception):
            raise self.last
        yield self.last.encode()

    async def aclose(self):
        self.closed = True


class StreamingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.bodies = []
        self.replies = []

        def send(request):
            self.bodies.append(json.loads(request.content))
            item = self.replies.pop(0)
            if isinstance(item, httpx2.Response):
                return item
            if isinstance(item, str):
                item = httpx2.ByteStream(item.encode())
            return httpx2.Response(
                200, stream=item, headers={"Content-Type": "text/event-stream"}
            )

        client = await self.enterAsyncContext(
            AsyncOpenAI(
                api_key="offline",
                base_url="https://offline.invalid/v1",
                max_retries=0,
                http_client=httpx2.AsyncClient(
                    transport=httpx2.MockTransport(send), trust_env=False
                ),
            )
        )
        self.chat = api.OpenAIProvider(client, "sample")
        self.plan = ChatGPTProvider(client, "sample")
        self.deltas, self.events, self.answers = [], [], []

    async def ask(self, provider):
        return await api.run_agent(
            "问题",
            provider,
            home=self.root / "data",
            workspace=self.root,
            session_id="stream-test",
            on_delta=self.deltas.append,
            on_event=self.events.append,
            on_answer=self.answers.append,
            record_runs=True,
        )

    async def test_responses_delivers_public_text_before_commit_and_keeps_summary_transient(
        self,
    ):
        stream = PausedStream(
            event("response.reasoning_text.delta", delta="hidden-token")
            + event("response.reasoning_summary_text.delta", delta="public-brief")
            + event("response.output_text.delta", delta="第一段"),
            event("response.output_text.delta", delta="第二段")
            + response(text_item("第一段第二段")),
        )
        self.replies.append(stream)
        task = asyncio.create_task(self.ask(self.plan))
        try:
            await asyncio.wait_for(stream.waiting.wait(), 3)
            self.assertFalse(task.done())
            self.assertEqual(self.answers, [])
            self.assertEqual(
                [(d.kind, d.text) for d in self.deltas],
                [("summary", "public-brief"), ("text", "第一段")],
            )
            self.assertTrue(all(d.step == 1 for d in self.deltas))
        finally:
            stream.resume.set()
            result = await task
        self.assertEqual(result, "第一段第二段")
        self.assertEqual(self.answers, [result])
        self.assertEqual(self.bodies[0]["reasoning"], {"summary": "auto"})
        self.assertTrue(stream.closed)
        self.assertTrue(
            all(isinstance(delta, api.StreamDelta) for delta in self.deltas)
        )
        stored = (self.root / "data/state.db").read_bytes()
        for value in ("public-brief", "hidden-token"):
            self.assertNotIn(value.encode(), stored)
            self.assertNotIn(value, repr(self.events))
        self.assertNotIn("第一段", repr(self.events))

    async def test_streamed_chat_calls_are_assembled_before_execution_with_accounting(
        self,
    ):
        def field(index, args, start=False):
            function = {"arguments": args}
            result = {"index": index, "function": function}
            if start:
                function["name"] = "echo"
                result.update(id=f"call-{index}", type="function")
            return result

        self.replies.extend(
            [
                chunk(role="assistant", reasoning_content="private-")
                + chunk(
                    reasoning_content="reason",
                    tool_calls=[field(0, '{"text":', True), field(1, '{"text":', True)],
                )
                + chunk(tool_calls=[field(1, '"乙"}'), field(0, '"甲"}')])
                + chunk(finish="tool_calls"),
                chunk(content="你")
                + chunk(content="好")
                + chunk(finish="stop")
                + chunk(
                    usage={
                        "prompt_tokens": 11,
                        "completion_tokens": 2,
                        "total_tokens": 13,
                    }
                )
                + "data: [DONE]\n\n",
            ]
        )
        result = await api.run_turn(
            "问题", self.chat, tools=(ECHO,), on_delta=self.deltas.append
        )
        self.assertTrue(all(body["stream"] for body in self.bodies))
        self.assertTrue(self.bodies[0]["stream_options"]["include_usage"])
        self.assertEqual(
            self.bodies[1]["messages"][-3]["reasoning_content"], "private-reason"
        )
        self.assertEqual([r.content for r in result.messages[2:4]], ["甲", "乙"])
        self.assertEqual(
            [(d.kind, d.step, d.text) for d in self.deltas],
            [("text", 2, "你"), ("text", 2, "好")],
        )
        self.assertEqual(
            result.messages[-1].usage, api.TokenUsage(11, 2, total_tokens=13)
        )
        self.assertEqual(result.answer, "你好")

    async def test_cancel_closes_stream_and_never_commits_partial_text(self):
        stream = PausedStream(chunk(content="unverified-draft"), chunk(finish="stop"))
        self.replies.append(stream)
        task = asyncio.create_task(self.ask(self.chat))
        try:
            await asyncio.wait_for(stream.waiting.wait(), 3)
            self.assertEqual(self.deltas[0].text, "unverified-draft")
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(stream.closed)
        self.assertEqual(self.answers, [])
        self.assertNotIn(
            b"unverified-draft", (self.root / "data/state.db").read_bytes()
        )
        self.assertIn("turn.cancelled", [e.kind for e in self.events])

    async def test_foreground_does_not_capture_parallel_turns_or_subagent_output(self):
        first = PausedStream(chunk(content="甲"), chunk(content="乙", finish="stop"))
        self.replies.extend(
            [
                first,
                event("response.output_text.delta", delta="另一轮")
                + response(text_item("另一轮")),
                event("response.output_text.delta", delta="内部")
                + response(text_item("内部")),
            ]
        )
        other = []
        task = asyncio.create_task(
            api.run_turn("问题", self.chat, on_delta=self.deltas.append)
        )
        try:
            await asyncio.wait_for(first.waiting.wait(), 3)
            await api.run_turn("并行", self.plan, on_delta=other.append)
            await api.run_turn(
                "子任务", self.plan, purpose="subagent", on_delta=other.append
            )
        finally:
            first.resume.set()
            await task
        self.assertEqual([delta.text for delta in self.deltas], ["甲", "乙"])
        self.assertEqual([delta.text for delta in other], ["另一轮"])
        self.assertNotIn("reasoning", self.bodies[-1])

    async def test_missing_finish_invalid_json_and_length_are_not_answers(self):
        inputs = (
            chunk(content="partial"),
            "data: {bad}\n\n",
            chunk(content="partial", finish="length"),
            chunk(content="partial", finish="interrupted"),
            chunk(content="ignored", finish="stop") + chunk(content="late"),
            chunk(tool_calls=[{"type": "function", "index": 2}], finish="tool_calls"),
        )
        for data in inputs:
            self.replies.append(data)
            with self.subTest(data=data), self.assertRaises(api.ProviderError):
                await self.ask(self.chat)
            self.assertFalse(self.answers)
        self.assertEqual(len(self.bodies), len(inputs))

    async def test_stream_timeouts_and_disconnects_clear_without_retries(self):
        for provider, first in (
            (self.chat, chunk(content="draft")),
            (self.plan, event("response.output_text.delta", delta="draft")),
        ):
            for cause, error in (
                (httpx2.ReadTimeout("sensitive"), api.ProviderTimeout),
                (httpx2.ReadError("sensitive"), api.TransientProviderError),
            ):
                with self.subTest(model=provider, error=error):
                    stream = PausedStream(first, cause)
                    stream.resume.set()
                    self.replies.append(stream)
                    with self.assertRaises(error) as raised:
                        await self.ask(provider)
                    self.assertNotIn("sensitive", str(raised.exception))
                    self.assertTrue(stream.closed)
                    self.assertEqual(self.answers, [])
                    self.assertEqual(self.events[-1].kind, "turn.failed")
        self.assertEqual(len(self.bodies), 4)

    async def test_tool_results_are_local_and_listener_failure_is_isolated(self):
        calls = [
            {
                "type": "function_call",
                "namespace": "lepus",
                "call_id": f"c{i}",
                "name": "echo",
                "arguments": json.dumps({"text": f"result-{i}"}),
            }
            for i in range(2)
        ]
        self.replies.extend([response(*calls), response(text_item("下一步"))])
        received = []

        def completed(step, call, result):
            received.append((step, call.id, result.content, len(self.bodies)))
            raise RuntimeError("renderer failed")

        result = await api.run_turn(
            "继续",
            self.plan,
            tools=(ECHO,),
            on_tool_result=completed,
            events=RunEvents("s", "t", self.events.append),
        )
        self.assertEqual(received, [(1, "c0", "result-0", 1), (1, "c1", "result-1", 1)])
        self.assertNotIn("result-0", repr(self.events))
        self.assertEqual(result.answer, "下一步")

    async def test_denial_waits_for_checked_answer_and_never_previews_success(self):
        call = {
            "type": "function_call",
            "namespace": "lepus",
            "call_id": "c1",
            "name": "write_note",
            "arguments": "{}",
        }
        self.replies.extend(
            [
                response(call),
                event("response.output_text.delta", delta="已保存")
                + response(text_item("已保存")),
            ]
        )
        result = await api.run_turn("写入", self.plan, on_delta=self.deltas.append)
        self.assertNotIn("已保存", result.answer)
        self.assertEqual(self.deltas, [])

    async def test_unsupported_summary_is_omitted_only_on_explicit_rejection(self):
        self.replies.extend(
            [
                httpx2.Response(
                    400,
                    json={
                        "error": {
                            "param": "reasoning.summary",
                            "code": "unsupported_parameter",
                        }
                    },
                ),
                event("response.output_text.delta", delta="公开")
                + response(text_item("公开")),
                httpx2.Response(403, json={"error": {"param": "reasoning.summary"}}),
            ]
        )
        result = await api.run_turn("问题", self.plan, on_delta=self.deltas.append)
        self.assertEqual(result.answer, "公开")
        self.assertNotIn("reasoning", self.bodies[1])
        self.assertEqual([d.text for d in self.deltas], ["公开"])
        with self.assertRaises(api.ProviderError):
            await api.run_turn("问题", self.plan, on_delta=self.deltas.append)
        self.assertEqual(len(self.bodies), 3)

    async def test_summary_only_in_completed_event_and_no_duplicate_on_stream(self):
        summary = {
            "type": "reasoning",
            "id": "rs_test",
            "summary": [{"type": "summary_text", "text": "公开简述"}],
        }
        for prefix in (
            "",
            event("response.reasoning_summary_text.delta", delta="公开简述"),
        ):
            self.deltas.clear()
            self.replies.append(prefix + response(summary, text_item("结束")))
            answer = await api.run_turn("问题", self.plan, on_delta=self.deltas.append)
            self.assertEqual(answer.answer, "结束")
            self.assertEqual(
                [d.text for d in self.deltas if d.kind == "summary"], ["公开简述"]
            )

    async def test_stream_options_rejection_and_non_streaming_json_gateway(self):
        self.replies.extend(
            [
                httpx2.Response(
                    400,
                    json={
                        "error": {
                            "param": "stream_options",
                            "code": "unsupported_parameter",
                        }
                    },
                ),
                chunk(content="实时") + chunk(finish="stop"),
                httpx2.Response(
                    200,
                    json={
                        "id": "json",
                        "model": "compatible",
                        "object": "chat.completion",
                        "created": 0,
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": "整条"},
                                "finish_reason": "stop",
                            }
                        ],
                    },
                ),
            ]
        )
        first = await api.run_turn("问题", self.chat, on_delta=self.deltas.append)
        self.assertNotIn("stream_options", self.bodies[1])
        self.assertEqual(first.answer, "实时")
        second = await api.run_turn("问题", self.chat, on_delta=self.deltas.append)
        self.assertEqual(second.answer, "整条")
        self.assertEqual([d.text for d in self.deltas], ["实时"])
        self.assertEqual(len(self.bodies), 3)

    async def test_no_unparsed_tool_syntax_or_broken_stream_reaches_execution(self):
        call = {
            "index": 0,
            "id": "id",
            "type": "function",
            "function": {"name": "echo", "arguments": '{"text":"ok"}'},
        }
        self.replies.extend(
            [
                chunk(tool_calls=[call]),
                chunk(tool_calls=[call], finish="tool_calls"),
                chunk(content="   <||")
                + chunk(content="DSML||")
                + chunk(content="confusing", finish="stop"),
            ]
        )
        with self.assertRaises(api.ProviderError):
            await api.run_turn(
                "问题", self.chat, tools=(ECHO,), on_delta=self.deltas.append
            )
        self.assertEqual(len(self.bodies), 1)
        with self.assertRaisesRegex(api.ProviderError, "工具标记"):
            await api.run_turn(
                "问题", self.chat, tools=(ECHO,), on_delta=self.deltas.append
            )
        self.assertEqual(self.deltas, [])

    async def test_presentation_errors_do_not_break_turn_or_change_default_provider_contract(
        self,
    ):
        def broken(delta):
            raise RuntimeError("renderer failed")

        self.replies.extend(
            [
                chunk(content="照常", finish="stop"),
                httpx2.Response(
                    200,
                    json={
                        "id": "full",
                        "model": "sample",
                        "object": "chat.completion",
                        "created": 1,
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": "下一轮"},
                                "finish_reason": "stop",
                            }
                        ],
                    },
                ),
            ]
        )
        self.assertEqual(
            (await api.run_turn("问", self.chat, on_delta=broken)).answer, "照常"
        )
        self.assertEqual((await api.run_turn("问", self.chat)).answer, "下一轮")
        self.assertNotIn("stream", self.bodies[-1])
        self.assertNotIn("stream_options", self.bodies[-1])
