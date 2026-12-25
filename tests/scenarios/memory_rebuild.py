"""Offline inspection of approved spans, scoped views, final requests and read cost."""

import asyncio
import json
from datetime import datetime
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import AsyncMock, Mock

from lepus_agent import api


def stamp(day: str) -> float:
    return datetime.fromisoformat(day + "T12:00").timestamp()


async def through_review(work: Path) -> None:
    home = work / "home"
    policy = api.MemoryPolicy(
        write="review", extraction=api.ExtractionConfig(max_retries=0)
    )
    turns = 0
    with api.open_state(home) as db:

        async def approve(day, quote, **fields):
            nonlocal turns
            turns += 1
            entry = {"content": quote, "kind": "fact", "evidence": quote, **fields}
            model = Mock(
                complete=AsyncMock(
                    side_effect=[
                        api.AssistantMessage("收到"),
                        api.AssistantMessage(
                            json.dumps({"candidates": [entry]}, ensure_ascii=False)
                        ),
                    ]
                )
            )

            def now():
                return stamp(day)

            await api.run_agent(
                quote + "这句旁白没有授权。",
                model,
                session_id="lab",
                home=home,
                workspace=work,
                now=now,
                memory_policy=policy,
            )
            [item] = api.pending(db, work, policy, now=now)
            target = {}
            if item.action == "correct":
                target = {
                    "action": "correct",
                    "target_memory_id": item.target_memory_id,
                    "target_version": item.target_version,
                }
            else:
                assert item.action == "add", item.action
            result = api.decide(
                db, work, policy, item.id, approve=True, now=now, **target
            )
            assert model.complete.await_count == 2
            return result

        for day in ["2026-11-09", "2026-12-21"]:
            await approve(
                day,
                "我上周五和朋友骑行。",
                kind="event",
                topics=["朋友", "骑行"],
                domain="运动",
            )
        for project in ("晴川", "清溪"):
            await approve(
                "2026-12-21",
                f"{project}把交接点设在云台。",
                topics=[project],
                domain="交通",
                entity=project,
                attribute="交接点",
                value="云台",
            )
            await approve("2026-12-21", f"{project}的负责人是林工。", topics=[project])
        for name in ("青禾", "白鹭"):
            target = await approve(
                "2026-12-21",
                f"我在{name}选择 uv 作为构建工具。",
                topics=[name],
                kind="decision",
            )

        def now():
            return stamp("2026-12-23")

        async def read():
            state = await api.memory_layers(home=home, workspace=work, now=now)
            active = {(m.id, m.version) for m in state.atoms}
            assert {(s.memory_id, s.version) for s in state.evidence} == active
            assert all("旁白" not in s.quote for s in state.evidence)
            assert {m for e in state.episodes for m in e.members} == set(state.atoms)
            for e in state.episodes:
                assert {(s.memory_id, s.version) for s in e.evidence} == {
                    (m.id, m.version) for m in e.members
                }
            return state

        before = await read()
        assert len(before.episodes) == 6
        assert len(before.profiles) == 1 and not before.profiles[0].active
        assert any(
            p.statement == "交接点=云台"
            for area in before.domains
            for p in area.findings
        )
        for source in before.evidence:
            print(f"L0 · v{source.version} · {source.quote}")
        for episode in before.episodes:
            print(episode.describe(show_ids=False))
        for group in (*before.domains, *before.profiles):
            print(group.describe(show_ids=False))
        api.review_profile(
            api.AtomicStore(db, work, "review", now=now),
            policy,
            before.profiles[0].id,
            approve=True,
        )
        assert (await read()).profiles[0].active
        amended = await approve(
            "2026-12-22",
            "更正，我在白鹭使用 uv 是公司规定，不是我的选择。",
            topics=["白鹭"],
        )
        assert amended.id == target.id and amended.version == 2
        assert not (await read()).profiles
        model = Mock(complete=AsyncMock(return_value=api.AssistantMessage("收到")))
        await api.run_agent(
            "我上周五和朋友做了什么？",
            model,
            home=home,
            workspace=work,
            now=now,
            memory_policy=api.MemoryPolicy(write="off"),
        )
        assert model.complete.await_count == 1
        prompt = "".join(
            m.content for m in model.complete.await_args.args[0] if m.role == "system"
        )
        assert "2026-12-18" in prompt and prompt.count("骑行") == 1
        assert not any(w in prompt for w in ("旁白", "2026-11-06", "构建工具", "云台"))
        print(
            f"更正后画像撤回。{turns} 轮审核，1 次追问，共 {2 * turns + 1} 次模拟调用。"
        )
        print(f"追问 · {len(prompt.encode())} 字节 · 仅 12 月 18 日的骑行记录")


def latency(samples):
    return f"中位 {median(samples):.2f} / P95 {sorted(samples)[-2]:.2f} ms"


async def measure(work: Path) -> None:
    home = work / "home"

    def now():
        return stamp("2026-12-23")

    with api.open_state(home) as db:
        previous = 0
        for size in (128, 1024, 4096):
            with db:
                db.execute("BEGIN")
                for i in range(previous, size):
                    store = api.AtomicStore(db, work, f"row-{i}", now=now)
                    if i == 0:
                        store.record("星光的交付地点是东馆。", aliases=["星光"])
                    else:
                        store.record(
                            f"测试记录第{i}号。",
                            aliases=[f"分组{i % 48}"],
                            domain=f"领域{i % 6}",
                        )
            previous = size
            reads = []
            automatic = []
            for _ in range(22):
                start = perf_counter()
                snapshot = await api.memory_layers(home=home, workspace=work, now=now)
                middle = perf_counter()
                engine = api.MemoryEngine(
                    db, home, work, "inspect", api.MemoryPolicy(), now=now
                )
                engine.prepare("星光的交付地点在哪里？")
                refs = engine.context_references()
                end = perf_counter()
                assert (
                    len(snapshot.atoms) == size
                    and len(refs) == 1
                    and "东馆" in refs[0].content
                )
                reads.append((middle - start) * 1000)
                automatic.append((end - middle) * 1000)
            print(
                f"{size} 条 · 完整快照 {latency(reads[1:])} · 单次直查 {latency(automatic[1:])}"
            )


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lepus-rebuild-") as directory:
        root = Path(directory)
        asyncio.run(through_review(root))
        asyncio.run(measure(root / "cost"))
