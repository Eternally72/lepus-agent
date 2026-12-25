"""Read L0–L3 snapshots while correcting one of two independent choices."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from lepus_agent import api


async def exercise(root: Path) -> None:
    home = root / "home"
    original = "我在白鹭选择 uv 作为依赖管理工具。"
    correction = "白鹭使用 uv 是团队要求。"
    with api.open_state(home) as db:

        def turn(name: str) -> api.AtomicStore:
            return api.AtomicStore(db, root, name)

        for name in ("青禾", "白鹭"):
            target = turn(name).record(
                f"我在{name}选择 uv 作为依赖管理工具。",
                kind="decision",
                aliases=[name, "构建"],
                domain="开发",
            )

        async def change() -> None:
            current = target
            for i in range(40):
                current = turn(f"edit-{i}").revise(
                    current.id,
                    current.version,
                    original if i % 2 else correction,
                    correction=True,
                )
                await asyncio.sleep(0.004)

        async def inspect(versions: set[int]) -> None:
            for _ in range(60):
                state = await api.memory_layers(home=home, workspace=root)
                [topic] = state.topics
                [domain] = state.domains
                atom = next(m for m in state.atoms if m.id == target.id)
                versions.add(atom.version)
                assert len(state.atoms) == 2
                assert set(topic.members) == set(domain.members) == set(state.atoms)
                expected = int(atom.content == original)
                assert len(state.profiles) == len(domain.patterns) == expected
                for claim in (*state.profiles, *domain.patterns):
                    assert set(claim.sources) == set(state.atoms)
                await asyncio.sleep(0.002)

        versions = set()
        async with asyncio.timeout(30):
            await asyncio.gather(inspect(versions), inspect(versions), change())
        assert len(versions) > 1
        print(f"40 次更正，120 份快照一致，覆盖 {len(versions)} 个版本。")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lepus-snapshots-") as directory:
        asyncio.run(exercise(Path(directory)))
