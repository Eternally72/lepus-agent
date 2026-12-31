"""Check that index headings and summaries never come from different revisions."""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent import api


async def exercise(root: Path) -> None:
    home = root / "home"
    scope = {"home": home, "workspace": root}
    policy = api.MemoryPolicy(write="auto")

    async def publish(name, version):
        title = f"{name}记录-{version}"
        statement = f"{name}的交付批次是{version}。"
        reply = json.dumps(
            {"title": title, "summary": statement, "takeaway": statement}
        )
        model = Mock(
            complete=AsyncMock(
                side_effect=[api.AssistantMessage("好的"), api.AssistantMessage(reply)]
            )
        )
        await api.run_agent(
            "更新" + statement, model, **scope, session_id=name, memory_policy=policy
        )
        assert await api.consolidate_memory(model, **scope, policy=policy) == 1

    for name in ("青禾", "白鹭"):
        await publish(name, 0)

    async def change() -> None:
        for i in range(1, 41):
            await publish("白鹭", i)
            await asyncio.sleep(0.004)

    async def inspect(versions: set[int]) -> None:
        for _ in range(60):
            state = await api.session_memory(**scope)
            assert len(state.summaries) == 2
            for item in state.summaries:
                assert item.heading in state.index
                assert item.takeaway in state.index
                label, version = item.title.split("-")
                assert label == item.session_id + "记录"
                assert (
                    item.summary
                    == item.takeaway
                    == f"{item.session_id}的交付批次是{version}。"
                )
                if item.session_id == "白鹭":
                    versions.add(int(version))
                else:
                    assert version == "0"
            await asyncio.sleep(0.002)

    versions = set()
    async with asyncio.timeout(30):
        await asyncio.gather(inspect(versions), inspect(versions), change())
    assert len(versions) > 1
    print(f"40 次更正，120 份快照一致，覆盖 {len(versions)} 个版本。")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lepus-snapshots-") as directory:
        asyncio.run(exercise(Path(directory)))
