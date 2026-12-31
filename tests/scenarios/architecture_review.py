"""Offline diagnostics for the architecture scenarios in docs/development-plan.md.

Assertions cover fixed regressions. Timings are diagnostic and machine dependent.
"""

import asyncio
import json
import os
from contextlib import asynccontextmanager, chdir
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import AsyncMock, Mock, patch

import httpx2
from openai import AsyncOpenAI

from lepus_agent import api
from lepus_agent.application.inspection import inspect_skills
from lepus_agent.application.runtime import open_session
from lepus_agent.application.session_memory import session_memory
from lepus_agent.core.agent import run_agent
from lepus_agent.core.context import ContextBudget
from lepus_agent.lepus_tui.app import LepusApp
from lepus_agent.memory.policy import MemoryPolicy
from lepus_agent.provider.base import AssistantMessage, ProviderError, ProviderTimeout
from lepus_agent.provider.openai import OpenAIProvider
from lepus_agent.sessions.history import read_history
from lepus_agent.skills import SkillRegistry
from lepus_agent.skills.admission import mark
from lepus_agent.skills.engine import SkillRevoked
from lepus_agent.skills.learning import create_draft, from_turns
from lepus_agent.skills.maintenance import change
from lepus_agent.skills.policy import SkillPolicy
from lepus_agent.skills.proposals import proposals
from lepus_agent.skills.releases import preview_release, publish_release
from lepus_agent.skills.retrieval import search_skills
from lepus_agent.skills.reviews import decide, pending
from lepus_agent.terminal import Conversation
from lepus_agent.tools import Permission, ToolCall, ToolPolicy

ROOT = Path(__file__).resolve().parents[2]
GUIDE = (ROOT / "tests/fixtures/skills/project-guide/SKILL.md").read_text(
    encoding="utf-8"
)
FLOW = "每次整理清单时，先按标签分组，再核对数量。"
REVIEW = SkillPolicy(learning="review", observation_calls=0)
READ = ToolCall("read", "read_file", '{"path":"README.md"}')


def install(registry, name):
    path = registry.project_dir / name / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(GUIDE.replace("project-guide", name), encoding="utf-8")
    item = registry.register(f"project/{name}")
    registry.set_enabled(item.ref, True, version=item.version)


async def approval(root, reenable):
    """Change a skill from another connection while its tool awaits approval."""
    home = root / ".lepus"
    with open_session(home, "install") as admin:
        install(SkillRegistry(admin.db, home, root), "project-guide")
    (root / "README.md").write_text("uv run demo", encoding="utf-8")

    async def confirm(call):
        assert call == READ
        with open_session(home, "admin") as admin:
            registry = SkillRegistry(admin.db, home, root)
            registry.set_enabled("project-guide", False, version=1)
            if reenable:
                registry.set_enabled("project-guide", True, version=1)
        return True

    events = []
    replies = [AssistantMessage(tool_calls=(READ,)), AssistantMessage("已读")]
    try:
        await run_agent(
            "$project-guide 请阅读 README.md",
            Mock(complete=AsyncMock(side_effect=replies)),
            home=home,
            workspace=root,
            session_id="read",
            on_event=events.append,
            policy=ToolPolicy({"read_file": Permission.ASK}, confirm),
        )
    except SkillRevoked:
        pass
    trace = [e.kind for e in events if e.kind.startswith(("tool.", "turn."))]
    assert "tool.approval_requested" in trace
    assert "tool.started" not in trace and "turn.failed" in trace
    return trace


async def interrupt(root):
    """Press Escape after the main response commits, before extraction returns."""
    waiting = asyncio.Event()

    async def reply(messages, *, tools):
        if tools:
            return AssistantMessage("已完成核对")
        waiting.set()
        await asyncio.Event().wait()

    @asynccontextmanager
    async def provider(settings):
        yield Mock(complete=reply)

    root.mkdir()
    with chdir(root), patch("lepus_agent.cli.openai_provider", provider):
        chat = Conversation(
            "daily",
            {},
            {"LEPUS_MEMORY_WRITE": "auto"},
        )
        app = LepusApp(chat)
        async with app.run_test() as pilot:
            app.editor.load_text("项目使用 uv")
            await pilot.press("enter")
            await pilot.pause()
            assert app.turn is None
            app.editor.load_text("/consolidate")
            await pilot.press("enter")
            await asyncio.wait_for(waiting.wait(), timeout=3)
            await pilot.press("escape")
            await pilot.pause()
            assert app.turn is None
            saved = read_history(chat.home, "daily", root)
            assert saved[-1].content == "已完成核对"
            assert len(app.query(".assistant")) == 1 and len(chat.history) == 2
            state = await session_memory(home=chat.home, workspace=root)
            assert state.unprocessed == 1 and not state.summaries
            return {
                "events": [e.kind for e in chat.events],
                "queued": state.unprocessed,
                "answers_visible": len(app.query(".assistant")),
                "history_messages": len(chat.history),
                "persisted_messages": len(saved),
            }


async def requests(root):
    """Measure main and optional calls independently, using one session."""
    calls = []

    async def reply(messages, *, tools):
        if tools:
            calls.append("main")
            return AssistantMessage("已收到")
        assert len(messages) == 2 and messages[-1].content == prompt
        if '"quote"' in messages[0].content:
            calls.append("quote")
            return AssistantMessage('{"quote":"标题应该短一点"}')
        raise AssertionError("记忆整理不应占用本轮模型请求")

    rows = {}
    for prompt in ("项目使用 uv", "不对，标题应该短一点", "不对，标题改为两行", FLOW):
        calls.clear()
        await run_agent(
            prompt,
            Mock(complete=reply),
            home=root / ".lepus",
            workspace=root,
            session_id="cost",
            memory_policy=MemoryPolicy(write="auto"),
            skill_policy=SkillPolicy(learning="review"),
        )
        rows[prompt] = calls.copy()
    return rows


async def routing(root):
    """Look for actual body injection on mention-only and negative requests."""
    home = root / ".lepus"
    with open_session(home, "admin") as admin:
        install(SkillRegistry(admin.db, home, root), "project-guide")
    rows = {}
    for prompt in (
        "用 project-guide 介绍启动步骤",
        "什么是 project-guide？",
        "不要使用 project-guide，直接解释 README",
        "别用 project-guide，直接解释 README",
        "先禁用 project-guide，回答普通问题",
        "请把 project-guide 这个名字翻译成中文",
        "Do not use project-guide. Just say hello.",
        "Skip project-guide and say hello.",
    ):
        model = Mock(complete=AsyncMock(return_value=AssistantMessage("收到")))
        await run_agent(
            prompt,
            model,
            home=home,
            workspace=root,
            skill_policy=SkillPolicy(activation="auto"),
        )
        system = model.complete.await_args.args[0][0].content
        rows[prompt] = "找不到命令时说明缺失" in system
    assert list(rows.values()) == [True] + [False] * 7
    return rows


async def continuity(root):
    """Run the SDK over an in-memory HTTP transport, including interrupted turns."""
    home = root / ".lepus"
    a, b = root / "a", root / "b"
    a.mkdir(parents=True)
    b.mkdir()
    (a / "README.md").write_text("中文说明" * 3000, encoding="utf-8")
    payloads = []

    async def respond(request):
        assert request.url.path == "/v1/chat/completions"
        payload = json.loads(request.content)
        payloads.append(payload)
        last = payload["messages"][-1]
        if last["content"] == "超时":
            raise httpx2.ReadTimeout("offline", request=request)
        if last["content"] == "限流":
            return httpx2.Response(429, json={"error": {"message": "busy"}})
        if last["content"] == "读大文件":
            message = {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": READ.id,
                        "type": "function",
                        "function": {"name": READ.name, "arguments": READ.arguments},
                    }
                ],
            }
        else:
            message = {
                "role": "assistant",
                "content": "已读" if last["role"] == "tool" else "好",
            }
        return httpx2.Response(
            200,
            json={
                "id": "local",
                "model": "offline",
                "object": "chat.completion",
                "created": 1,
                "choices": [
                    {
                        "index": 0,
                        "message": message,
                        "finish_reason": "tool_calls"
                        if "tool_calls" in message
                        else "stop",
                    }
                ],
            },
        )

    async with AsyncOpenAI(
        base_url="https://offline.invalid/v1",
        api_key="offline",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    ) as client:
        # Fix the SDK telemetry header for this offline fixture. Automatic OS
        # detection uses a thread whose wakeup is blocked in some sandboxes.
        client._platform = "Linux"
        provider = OpenAIProvider(client, "offline", output_tokens=512)

        async def send(prompt, workspace=a):
            return await run_agent(
                prompt,
                provider,
                home=home,
                workspace=workspace,
                session_id="daily",
                budget=ContextBudget(window=9000, output=512),
            )

        await send("目标是完成甲方巡检")
        for i in range(1, 30):
            await send(f"核对清单第 {i} 项")
        assert "目标是完成甲方巡检" in payloads[-1]["messages"][0]["content"]
        assert len(read_history(home, "daily", a)) == 40
        for prompt, error in (("限流", ProviderError), ("超时", ProviderTimeout)):
            before = read_history(home, "daily", a)
            try:
                await send(prompt)
            except error as exc:
                if prompt == "限流":
                    assert "429" in str(exc)
            else:
                raise AssertionError(prompt)
            assert read_history(home, "daily", a) == before
        await send("读大文件")
        result = payloads[-1]["messages"][-1]
        assert (
            result["tool_call_id"] == READ.id and "工具结果已截断" in result["content"]
        )
        await send("继续核对")
        assert any(m["content"] == "已读" for m in payloads[-1]["messages"])
        with open_session(home, "daily", a):
            await send("乙方任务", b)
        assert len(payloads[-1]["messages"]) == 2
        assert "甲方" not in payloads[-1]["messages"][0]["content"]
        with open_session(home, "check") as admin:
            assert admin.db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            assert admin.db.execute("PRAGMA foreign_key_check").fetchall() == []
            turns = admin.db.execute("SELECT count(*) FROM turns").fetchone()[0]
        assert turns == 33 and len(payloads) == 36
        return {
            "requests": len(payloads),
            "saved_turns": turns,
            "other_project_completed": True,
        }


async def lineage(root, replay):
    """Compare teaching from a direct citation with teaching from a follow-up."""
    home = root / ".lepus"
    text = "核对蓝杉项目的验收清单并暂停发货"
    ref = "project/checklist"
    with open_session(home, "admin") as admin:
        registry = SkillRegistry(admin.db, home, root)
        policy = MemoryPolicy(write="auto")
        scope = {"home": home, "workspace": root}
        seed = Mock(
            complete=AsyncMock(
                side_effect=[
                    AssistantMessage("收到"),
                    AssistantMessage(json.dumps({"title": "验收", "summary": text})),
                ]
            )
        )
        await run_agent(
            "计划：" + text, seed, session_id="seed", memory_policy=policy, **scope
        )
        await api.consolidate_memory(seed, policy=policy, **scope)
        [item] = (await session_memory(**scope)).summaries
        call = ToolCall("lookup", "memory_search", json.dumps({"query": f"#{item.id}"}))
        replies = [
            AssistantMessage(tool_calls=(call,)),
            AssistantMessage(text),
            AssistantMessage(text),
        ]
        model = Mock(complete=AsyncMock(side_effect=replies))
        for prompt in ("查一下验收要求", "把刚才的答复原样重复一遍"):
            await run_agent(
                prompt, model, home=home, workspace=root, session_id="handover"
            )
        assert text in model.complete.await_args_list[1].args[0][-1].content
        last = model.complete.await_args.args[0]
        assert last[-2].content == text and text not in last[0].content
        material = from_turns(registry, "handover", "2" if replay else "1")
        await create_draft(registry, material, name="checklist")
        preview = preview_release(registry, "draft/1")
        publish_release(registry, "draft/1", preview.confirmation)
        assert not registry.get(ref).enabled
        registry.set_enabled(ref, True, version=1)
        change(registry, "archive", ref, 1)
        assert not search_skills(registry, "checklist")
        change(registry, "restore", ref, 1)
        assert not registry.get(ref).enabled
        registry.set_enabled(ref, True, version=1)
        inspect_skills(registry, limit=5, idle=True)
        audit = admin.db.execute(
            "SELECT operation,model_calls FROM skill_maintenance_runs ORDER BY id"
        ).fetchall()
        assert audit == [("archive", 0), ("restore", 0), ("check", 0)]
        api.forget_summary(item.id, **scope)
    with open_session(home, "restart") as session:
        registry = SkillRegistry(session.db, home, root)
        path = registry.project_dir / "checklist" / "SKILL.md"
        state = {
            "enabled": registry.get(ref).enabled,
            "in_file": text in path.read_text(encoding="utf-8"),
            "searchable": bool(search_skills(registry, "checklist")),
        }
        assert not any(state.values())
        return state


def median_ms(fn):
    fn()
    times = []
    for _ in range(5):
        start = perf_counter()
        fn()
        times.append((perf_counter() - start) * 1000)
    return round(median(times), 2)


async def scale(root):
    """Measure the synchronous part of the TUI counter on a warm connection."""
    home = root / ".lepus"
    rows = {}
    with open_session(home, "admin") as admin:
        registry = SkillRegistry(admin.db, home, root)
        events = []
        await run_agent(
            FLOW,
            Mock(complete=AsyncMock(return_value=AssistantMessage("好"))),
            home=home,
            workspace=root,
            session_id="lists",
            on_event=events.append,
            skill_policy=REVIEW,
        )
        turn = events[0].turn_id

        def count():
            return len(proposals(registry, pending_only=True))

        previous = 0
        for size in (10, 100, 500):
            for n in range(previous, size):
                install(registry, f"guide-{n:04}")
            previous = size
            before = median_ms(count)
            mark(registry, "lists", turn, "priority", policy=REVIEW)
            statements = []
            admin.db.set_trace_callback(statements.append)
            try:
                assert count() == 1
            finally:
                admin.db.set_trace_callback(None)
            rows[size] = {
                "counter_empty_ms": before,
                "counter_pending_ms": median_ms(count),
                "counter_sql": len(statements),
                "search_ms": median_ms(lambda: search_skills(registry, "启动步骤")),
            }
            if size < 500:
                mark(registry, "lists", turn, "clear", policy=REVIEW)

        [review] = pending(registry)
        timing = {}

        def trace(sql):
            if sql in ("BEGIN IMMEDIATE", "COMMIT"):
                timing[sql] = perf_counter()

        admin.db.set_trace_callback(trace)
        try:
            decide(registry, review.code, "reject", policy=REVIEW)
        finally:
            admin.db.set_trace_callback(None)
        assert count() == 0
        rows[size]["review_transaction_ms"] = round(
            (timing["COMMIT"] - timing["BEGIN IMMEDIATE"]) * 1000, 2
        )
        rows[size]["counter_after_rejection_ms"] = median_ms(count)
    return rows


async def main(root):
    for reenable in (False, True):
        print(
            f"disable, reenable={reenable}",
            await approval(root / str(reenable), reenable),
        )
    print("cancel", await interrupt(root / "tui"))
    print("calls", await requests(root / "requests"))
    print("loaded", await routing(root / "routing"))
    for replay in (False, True):
        print(
            f"after forget, replay={replay}",
            await lineage(root / f"replay-{replay}", replay),
        )
    print("sdk", await continuity(root / "sdk"))
    print("scale", json.dumps(await scale(root / "scale")))


if __name__ == "__main__":
    parent = ROOT / ".lepus"
    parent.mkdir(exist_ok=True)
    offline = {
        "LEPUS_BASE_URL": "https://offline.invalid/v1",
        "LEPUS_API_KEY": "offline",
        "LEPUS_MODEL": "offline",
    }
    with (
        TemporaryDirectory(dir=parent) as tmp,
        patch.dict(os.environ, offline, clear=True),
        patch("lepus_agent.config.PROJECT_ROOT", Path(tmp)),
    ):
        asyncio.run(main(Path(tmp)))
