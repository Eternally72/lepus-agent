"""Measure local work only. Use the same interpreter and filesystem across runs."""

import asyncio
import json
import math
import platform
import subprocess
import sys
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from lepus_agent import api

SAMPLES = 40


def summary(samples: list[int]) -> dict:
    return {
        "n": len(samples),
        "median_ms": round(median(samples) / 1e6, 3),
        "p95_ms": round(sorted(samples)[math.ceil(len(samples) * 0.95) - 1] / 1e6, 3),
    }


def startup() -> dict:
    elapsed = []
    for _ in range(7):
        start = perf_counter_ns()
        subprocess.run(
            [
                sys.executable,
                "-c",
                "from lepus_agent.cli import main; raise SystemExit(main())",
                "--help",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            timeout=30,
        )
        elapsed.append(perf_counter_ns() - start)
    return summary(elapsed)


def retrieval(home: Path, work: Path, size: int) -> dict:
    with api.open_local_memory(home, workspace=work) as store:
        ids = {}
        for number in range(size):
            key = f"ticket{number:05d}"
            ids[key] = store.record(f"工单 {key} 对应第 {number} 号仓位。").id
        elapsed = []
        for i in range(SAMPLES + 1):
            key = f"ticket{i * 37 % size:05d}"
            start = perf_counter_ns()
            result = api.recall(store, key, graph=False)
            elapsed.append(perf_counter_ns() - start)
            assert result.hits and result.hits[0].memory.id == ids[key]
    return {**summary(elapsed[1:]), "db_bytes": (home / "state.db").stat().st_size}


class Offline:
    async def complete(self, messages, *, tools):
        return api.AssistantMessage("完成")


async def turns(home: Path, work: Path) -> dict:
    scope = {"home": home, "workspace": work}
    with api.open_state(home):
        pass
    db = home / "state.db"
    initial = db.stat().st_size
    elapsed, inputs = [], []
    for _ in range(SAMPLES + 1):
        trace = []
        start = perf_counter_ns()
        answer = await api.run_agent(
            "检查工单", Offline(), session_id="sample", on_trace=trace.append, **scope
        )
        elapsed.append(perf_counter_ns() - start)
        assert answer == "完成"
        (context,) = (event.data for event in trace if event.kind == "context.prepare")
        inputs.append(sum(context["estimated_bytes"].values()))
        assert context["remaining"] >= 0
    tasks = api.list_tasks(**scope, limit=100)
    assert len(tasks) == len(inputs) and all(t.status == "completed" for t in tasks)
    return {
        **summary(elapsed[1:]),
        "turns_saved": len(tasks),
        "db_growth_bytes": db.stat().st_size - initial,
        "first_input_bytes": inputs[0],
        "last_input_bytes": inputs[-1],
    }


def measure() -> dict:
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        work = root / "work"
        work.mkdir()
        report = {
            "python": platform.python_version(),
            "system": platform.system(),
            "cli_help": startup(),
            "recall": {n: retrieval(root / str(n), work, n) for n in (100, 1000)},
            "same_session": asyncio.run(turns(root / "chat", work)),
        }
        if sys.platform == "linux":
            import resource

            report["process_peak_rss_kib"] = resource.getrusage(
                resource.RUSAGE_SELF
            ).ru_maxrss
        return report


if __name__ == "__main__":
    print(json.dumps(measure(), indent=2))
