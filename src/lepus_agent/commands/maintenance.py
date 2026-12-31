"""Schedule bounded memory consolidation outside the chat loop."""

import asyncio
import logging
import sqlite3
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from threading import Event, Timer

from lepus_agent import cli
from lepus_agent.application.consolidation import consolidate_memory
from lepus_agent.application.session_memory import maintenance_due
from lepus_agent.config import Settings, environment
from lepus_agent.memory.policy import MemoryPolicy
from lepus_agent.tools import Permission

INTERVAL = 7200
IDLE_SECONDS = 300
logger = logging.getLogger(__name__)


class MemoryMaintenance:
    def __init__(
        self,
        home: Path,
        options: dict[str, str] | None,
        grants: Callable[[], dict[str, Permission]],
    ):
        self.home = home
        self.workspace = Path.cwd().resolve()
        self.options = options
        self.grants = grants
        self._stop = Event()
        self._timer: Timer | None = None

    async def run(self, *, min_age: float | None = 0) -> str:
        if self._stop.is_set() or Path.cwd().resolve() != self.workspace:
            return "已停止整理"
        values = environment(expected_home=self.home)
        policy = MemoryPolicy.from_values(values | (self.options or {}), terminal=True)
        if not policy.collects_sessions:
            return "整理需要开启记忆读取，并设置 --memory-write auto 或 review"
        manual = min_age == 0
        catch_up = min_age is None and policy.write == "auto"
        if min_age is None:
            min_age = IDLE_SECONDS if policy.write == "auto" else 0
        if not maintenance_due(self.home, self.workspace, policy, min_age=min_age):
            return "暂无可整理的对话"
        grants = self.grants()
        settings = Settings.load(terminal=True, memory_options=self.options)
        if (
            settings.home != self.home
            or settings.memory != policy
            or not policy.can_extract(grants)
        ):
            return "配置已变化或无记忆写入权限"
        stats = {"saved": 0, "pending": 0, "archived": 0, "raw_indexed": 0}
        # Per-run quotas cover one extraction. Only catch up in unmetered,
        # idle background work, rechecking grants before each new lease.
        chosen = settings if manual else settings.for_background()
        if policy.summaries and chosen is None:
            return "后台模型未启用，可用 /consolidate 手动整理"
        batches = 3 if chosen and catch_up and settings.limits is None else 1
        async with (
            cli.openai_provider(chosen) if chosen else nullcontext(None) as provider
        ):
            for i in range(batches):
                if i and (
                    self._stop.is_set()
                    or Path.cwd().resolve() != self.workspace
                    or not maintenance_due(
                        self.home,
                        self.workspace,
                        policy,
                        min_age=min_age,
                        queue_only=True,
                    )
                    or self.grants() != grants
                    or Settings.load(terminal=True, memory_options=self.options)
                    != settings
                ):
                    break
                current = {}
                await consolidate_memory(
                    provider,
                    home=self.home,
                    workspace=self.workspace,
                    policy=policy,
                    permissions=grants,
                    stats=current,
                    min_age=min_age,
                    budget=settings.budget,
                    limits=settings.limits,
                    record_runs=settings.record_runs,
                    price=settings.price,
                )
                for key in stats:
                    stats[key] += current.get(key, 0)
        parts = []
        if stats.get("archived"):
            parts.append(f"归档 {stats['archived']} 条旧事件")
        if stats["saved"]:
            parts.append(
                f"已更新 {stats['saved']} 次会话摘要"
                if policy.summaries
                else f"自动保存 {stats['saved']} 条"
            )
        if stats["raw_indexed"]:
            parts.append(f"已索引 {stats['raw_indexed']} 条提问，仅供检索参考")
        if stats["pending"]:
            parts.append(f"待审核 {stats['pending']} 条")
        if not parts:
            parts.append("本批没有新增记忆")
        if manual:
            # Keep the completed batch visible even if the follow-up read fails.
            try:
                if maintenance_due(
                    self.home, self.workspace, policy, min_age=0, queue_only=True
                ):
                    parts.append("还有对话待整理，可再次运行 /consolidate")
            except sqlite3.Error, OSError, ValueError:
                logger.debug("暂时无法检查下一批对话", exc_info=True)
        return " · ".join(parts)

    async def check(self, *, min_age: float | None = None) -> None:
        try:
            await self.run(min_age=min_age)
        except Exception as exc:  # noqa: BLE001 - learning must not abort the foreground
            logger.warning("后台记忆整理暂停，待下次检查（%s）", type(exc).__name__)

    def start_cli(self) -> None:
        # Line-oriented input blocks between independent event loops.
        def schedule(delay: float) -> None:
            timer = Timer(delay, tick)
            timer.daemon = True
            self._timer = timer
            if not self._stop.is_set():
                timer.start()

        def tick() -> None:
            if not self._stop.is_set():
                asyncio.run(self.check())
                schedule(INTERVAL)

        schedule(0)

    def stop(self) -> None:
        self._stop.set()
        if self._timer:
            self._timer.cancel()
