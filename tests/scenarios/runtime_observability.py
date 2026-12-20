"""Compare opt-in run history with a control on two disposable offline profiles."""

import asyncio
from pathlib import Path
from statistics import median, quantiles
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from lepus_agent import api


class Offline:
    async def complete(self, messages, *, tools):
        return api.AssistantMessage(
            "完成", usage=api.TokenUsage(31, 2, cached_tokens=0)
        )


async def compare(root: Path) -> None:
    scopes = [{"home": root / name, "workspace": root} for name in ("off", "on")]
    provider = Offline()
    for scope in scopes:
        await api.run_agent("预热", provider, **scope)
    samples = ([], [])
    for i in range(1001):
        for mode in (i % 2, 1 - i % 2):
            start = perf_counter_ns()
            answer = await api.run_agent(
                "一句话测试", provider, **scopes[mode], record_runs=bool(mode)
            )
            samples[mode].append((perf_counter_ns() - start) / 1e6)
            assert answer == "完成"

    assert not api.list_runs(**scopes[0])
    recorded = scopes[1]
    runs = api.list_runs(**recorded, limit=1000)
    assert len(runs) == 1000 and runs[-1].number == 2 and runs[0].number == 1001
    assert not api.read_run(**recorded, number=1)
    # The warm-up was task #1, before diagnostic recording began. Trimming
    # diagnostic run #1 must not remove task #2 or point it to another run.
    expired = api.read_task(**recorded, number=2)
    assert expired.status == "completed" and expired.run_number is None
    assert api.list_tasks(**recorded, limit=1)[0].run_number == 1001
    assert api.list_tasks(**scopes[0], limit=1)[0].run_number is None
    (usage,) = api.usage_summary(**recorded)
    assert usage.requests == usage.reported == 1000
    assert usage.total_tokens == 33000
    for scope, timings in zip(scopes, samples, strict=True):
        home = scope["home"]
        size = (home / "state.db").stat().st_size
        print(
            f"{home.name} n={len(timings)} median={median(timings):.2f} ms "
            f"p95={quantiles(timings, n=100)[94]:.2f} ms db={size} bytes"
        )


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        asyncio.run(compare(Path(folder)))
