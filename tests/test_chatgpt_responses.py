"""Exercise the pinned SDK against the ChatGPT plan HTTP/SSE contract."""

import json
import unittest

import httpx2
from openai import AsyncOpenAI

from lepus_agent.core.loop import run_turn
from lepus_agent.provider.chatgpt import ChatGPTProvider


def event(name, **values):
    data = json.dumps(dict(type=name, sequence_number=1, **values))
    return f"event: {name}\ndata: {data}\n\n"


def text_item(text):
    return {
        "type": "message",
        "id": "msg_a",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }


def response(*items, status="completed", **values):
    return event(
        "response." + status,
        response=dict(
            id="resp_test",
            model="fixture",
            object="response",
            created_at=1,
            status=status,
            output=list(items),
            **values,
        ),
    )


class ResponsesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []
        self.responses = []

        def send(req):
            self.assertEqual(
                req.url, httpx2.URL("https://offline.invalid/v1/responses")
            )
            self.requests.append(json.loads(req.content))
            result = self.responses.pop(0)
            if isinstance(result, httpx2.Response):
                return result
            return httpx2.Response(
                200,
                content=result.encode(),
                headers={"Content-Type": "text/event-stream"},
            )

        self.client = await self.enterAsyncContext(
            AsyncOpenAI(
                api_key="fixture",
                base_url="https://offline.invalid/v1",
                max_retries=0,
                http_client=httpx2.AsyncClient(
                    transport=httpx2.MockTransport(send), trust_env=False
                ),
            )
        )
        self.provider = ChatGPTProvider(self.client, "fixture")

    async def test_text_turn_uses_request_context_and_reports_final_usage(self):
        self.responses.append(
            event("response.output_text.delta", delta="未完")
            + response(
                text_item("答案"),
                usage={
                    "input_tokens": 130,
                    "output_tokens": 15,
                    "input_tokens_details": {"cached_tokens": 64},
                    "total_tokens": 145,
                },
            )
        )
        result = await run_turn("问题", self.provider, system_prompt="中文回答")
        self.assertEqual(result.answer, "答案")
        usage = result.messages[-1].usage
        self.assertEqual(
            (
                usage.input_tokens,
                usage.output_tokens,
                usage.cached_tokens,
                usage.total_tokens,
            ),
            (130, 15, 64, 145),
        )
        (body,) = self.requests
        self.assertEqual(body["model"], "fixture")
        self.assertIs(body["stream"], True)
        self.assertIs(body["store"], False)
        self.assertEqual(
            body["input"],
            [
                {"role": "developer", "content": "中文回答"},
                {"role": "user", "content": "问题"},
            ],
        )
        self.assertFalse(
            set(body)
            & {
                "temperature",
                "previous_response_id",
                "max_tokens",
                "max_completion_tokens",
                "max_output_tokens",
                "metadata",
                "conversation",
            }
        )

    async def test_tools_keep_their_namespace_and_call_id_across_a_real_lepus_turn(
        self,
    ):
        from lepus_agent.provider.base import AssistantMessage, TextMessage
        from lepus_agent.tools import ECHO, ToolResult

        call = {
            "type": "function_call",
            "name": "echo",
            "namespace": "lepus",
            "arguments": '{"text":"回执"}',
            "call_id": "call_7",
        }
        self.responses.extend(
            [
                response(text_item("查询"), dict(call, id="fc_a", status="completed")),
                response(text_item("完成")),
            ]
        )
        result = await run_turn(
            "测试",
            self.provider,
            tools=[ECHO],
            history=[
                TextMessage("user", "旧问题"),
                AssistantMessage("旧答案", reasoning_content="其他服务私有信息"),
            ],
        )
        self.assertEqual(result.answer, "完成")
        self.assertIn(ToolResult("call_7", "回执"), result.messages)
        first, second = self.requests
        (group,) = first["tools"]
        self.assertEqual((group["type"], group["name"]), ("namespace", "lepus"))
        self.assertEqual(group["tools"][0]["name"], "echo")
        self.assertFalse(group["tools"][0]["strict"])
        self.assertNotIn("其他服务私有信息", str(second))
        self.assertIn({"role": "assistant", "content": "旧答案"}, second["input"])
        self.assertEqual(second["input"][-2], call)
        self.assertEqual(
            second["input"][-1],
            {"type": "function_call_output", "call_id": "call_7", "output": "回执"},
        )

    async def test_errors_before_or_during_stream_do_not_turn_partial_text_into_answers(
        self,
    ):
        from lepus_agent.provider.base import ProviderError, TransientProviderError

        limit = "subscription_sharing_usage_limit_exceeded"
        for fixture, expected in (
            (
                response(status="failed", error={"code": limit, "message": "secret"}),
                "https://chatgpt.com/settings/usage",
            ),
            (
                httpx2.Response(
                    429, json={"error": {"code": limit, "message": "secret"}}
                ),
                "https://chatgpt.com/settings/usage",
            ),
            (httpx2.Response(403, json={"detail": "secret"}), "权限"),
            (httpx2.Response(401, json={"detail": "secret"}), "/login"),
            (
                response(
                    status="incomplete",
                    usage={"input_tokens": 20, "output_tokens": 4, "total_tokens": 24},
                ),
                "不完整",
            ),
            (
                event(
                    "error",
                    code="subscription_sharing_user_not_eligible",
                    message="secret",
                ),
                "不支持",
            ),
            (event("response.output_text.delta", delta="secret"), "中断"),
        ):
            with self.subTest(expected=expected):
                self.responses.append(fixture)
                with self.assertRaisesRegex(ProviderError, expected) as result:
                    await run_turn("test", self.provider)
                self.assertNotIsInstance(result.exception, TransientProviderError)
                self.assertNotIn("secret", str(result.exception))
                if expected == "不完整":
                    self.assertEqual(result.exception.usage.total_tokens, 24)
        self.assertEqual(len(self.requests), 7)

    async def test_refusals_are_text_but_broken_messages_and_unknown_actions_are_rejected(
        self,
    ):
        from lepus_agent.provider.base import ProviderError

        refusal = text_item("")
        refusal["content"] = [{"type": "refusal", "refusal": "不执行。"}]
        self.responses.append(response(refusal))
        self.assertEqual((await run_turn("test", self.provider)).answer, "不执行。")
        for bad in [
            response(),
            response(text_item("partial"), status="in_progress"),
            response(
                {
                    "type": "function_call",
                    "name": "echo",
                    "namespace": "other",
                    "arguments": "{}",
                    "call_id": "a",
                }
            ),
            response(
                {
                    "type": "function_call",
                    "name": "echo",
                    "namespace": "lepus",
                    "arguments": "{}",
                    "call_id": "",
                }
            ),
            response(
                text_item("字幕"),
                {"type": "web_search_call", "id": "ws", "status": "completed"},
            ),
            "data: {not-json}\n\n",
        ]:
            with self.subTest(bad=bad):
                self.responses.append(bad)
                with self.assertRaises(ProviderError):
                    await self.provider.complete([])

    async def test_completed_items_fill_empty_output_only_after_the_stream_completes(
        self,
    ):
        from lepus_agent.provider.base import ProviderError

        item = event(
            "response.output_item.done", output_index=0, item=text_item("逐项送达")
        )
        self.responses.extend(
            [item + response(), item + response(text_item("以汇总为准")), item]
        )
        self.assertEqual((await self.provider.complete([])).content, "逐项送达")
        self.assertEqual((await self.provider.complete([])).content, "以汇总为准")
        with self.assertRaises(ProviderError):
            await self.provider.complete([])
        for malformed in (
            item + item,
            event(
                "response.output_item.done", output_index=1, item=text_item("缺首项")
            ),
        ):
            self.responses.append(malformed + response())
            with self.assertRaises(ProviderError):
                await self.provider.complete([])

    async def test_structured_memory_extraction_only_affects_the_expected_request(self):
        from lepus_agent.provider.base import TextMessage, response_schema

        schema = {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
            "required": [],
        }
        self.responses.extend([response(text_item("{}"))] * 3)
        for hint in (schema, {}, None):
            with response_schema.set(hint):
                await self.provider.complete([TextMessage("user", "返回 JSON")])
        first, second, last = self.requests
        self.assertEqual(
            first["text"]["format"],
            {"type": "json_schema", "name": "result", "strict": True, "schema": schema},
        )
        self.assertEqual(second["text"]["format"], {"type": "json_object"})
        self.assertNotIn("text", last)

    async def test_opaque_reasoning_and_phase_are_replayed_only_for_live_tool_turns(
        self,
    ):
        from lepus_agent.tools import ECHO

        thought = {
            "type": "reasoning",
            "id": "rs_1",
            "summary": [],
            "encrypted_content": "opaque_fixture",
        }
        call = {
            "type": "function_call",
            "namespace": "lepus",
            "name": "echo",
            "call_id": "call",
            "arguments": '{"text":"回执"}',
        }
        self.responses.extend(
            [
                response(thought, dict(text_item("查询"), phase="commentary"), call),
                response(text_item("结果")),
                response(text_item("下一轮")),
            ]
        )
        first = await run_turn("测试", self.provider, tools=[ECHO])
        replay = self.requests[1]["input"]
        self.assertEqual(replay[-4]["encrypted_content"], "opaque_fixture")
        self.assertEqual(replay[-3]["phase"], "commentary")
        self.assertNotIn("opaque_fixture", str(first.messages))
        await run_turn("再见", self.provider, history=first.messages)
        self.assertNotIn("opaque_fixture", str(self.requests[-1]))

    async def test_network_interruption_after_headers_hides_stream_data(self):
        from lepus_agent.provider.base import ProviderError, TextMessage

        class CutOff(httpx2.AsyncByteStream):
            async def __aiter__(self):
                yield event("response.output_text.delta", delta="partial").encode()
                raise httpx2.ReadError("sensitive upstream text")

        self.responses.append(
            httpx2.Response(
                200, stream=CutOff(), headers={"content-type": "text/event-stream"}
            )
        )
        with self.assertRaises(ProviderError) as caught:
            await self.provider.complete([TextMessage("user", "question")])
        self.assertNotIn("sensitive", str(caught.exception))
        self.assertEqual(len(self.requests), 1)
