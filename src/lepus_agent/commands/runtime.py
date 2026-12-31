"""Terminal launch and control of the optional, project-local scheduler process."""

import asyncio
import json
import os
import subprocess
import sys
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Thread
from time import time
from uuid import uuid4

from lepus_agent.application.migrations import validate_home
from lepus_agent.schedules.calendar import local_stamp
from lepus_agent.schedules.requests import parse_interval
from lepus_agent.schedules.runtime import (
    RuntimeStatus,
    registered,
    runtime_status,
    sleep_runtime,
    stop_runtime,
    wake_runtime,
    worker_lock,
)
from lepus_agent.storage.locks import lock_held
from lepus_agent.tools import Permission

LAUNCH = "LEPUS_WORKER_START"
_STATES = {
    "stopped": "未运行 · /runtime start 在后台启动",
    "idle": "待命中",
    "busy": "任务执行中",
    "sleeping": "休眠中 · /runtime wake 唤醒",
    "waking": "正在唤醒",
    "stopping": "正在停止",
    "interrupted": "上次运行已中断 · /runtime start 重新启动",
    "unavailable": "暂时无法调度 · 请检查资料目录和后台模型配置",
}


def describe(status: RuntimeStatus) -> str:
    parts = ["Lepus", _STATES[status.state]]
    if status.busy and status.state != "busy":
        parts.append("本次任务结束后生效")
    if status.wake_at:
        parts.append("唤醒时间 " + local_stamp(status.wake_at))
    if status.active_plans or status.paused_plans:
        parts.extend([f"已启用 {status.active_plans}", f"暂停 {status.paused_plans}"])
    if status.next_at:
        parts.append("下次 " + local_stamp(status.next_at))
    if status.queued_events:
        parts.append(f"事件排队 {status.queued_events} · /schedule list")
    if status.unread:
        parts.append(f"未读 {status.unread} · /inbox")
    return " · ".join(parts)


def control(home: Path, workspace: Path, arguments: list[str]) -> str:
    scope = {"home": home, "workspace": workspace}
    match arguments:
        case [] | ["status"]:
            status = runtime_status(**scope)
        case ["sleep"] | ["sleep", _]:
            until = None
            if len(arguments) == 2:
                until = datetime.now(UTC) + timedelta(
                    seconds=parse_interval(arguments[1])
                )
            status = sleep_runtime(**scope, until=until)
        case ["wake"]:
            status = wake_runtime(**scope)
        case ["stop"]:
            status = stop_runtime(**scope)
        case _:
            raise ValueError("用法 /runtime status|start|serve|sleep [2h]|wake|stop")
    return describe(status)


async def launch(
    home: Path,
    workspace: Path,
    grants: Mapping[str, Permission],
    *,
    memory: str,
    skills: str,
    detect_loops: bool,
) -> str:
    """Start only our installed module. No user text, secrets, PID files or shell."""
    validate_home(home)
    if lock_held(home, worker_lock(workspace)):
        return describe(runtime_status(home=home, workspace=workspace))
    instance = uuid4().hex
    root = workspace.stat()
    ticket = json.dumps(
        {
            "home": str(home),
            "instance": instance,
            "root": [root.st_dev, root.st_ino],
            "tools": grants,
            "skills": skills,
            "memory": memory,
            "detect_loops": detect_loops,
            "expires": time() + 12,
        }
    )
    if len(ticket) > 20000:
        raise ValueError("启动参数过长")
    flags = (
        {
            "creationflags": subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NEW_PROCESS_GROUP
        }
        if os.name == "nt"
        else {"start_new_session": True}
    )
    process = await asyncio.to_thread(
        subprocess.Popen,
        [sys.executable, "-I", "-m", "lepus_agent.lepus_cli.worker"],
        cwd=workspace,
        env={**os.environ, LAUNCH: ticket},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **flags,
    )
    Thread(target=process.wait, daemon=True).start()
    for _ in range(120):
        await asyncio.sleep(0.1)
        if process.returncode is not None:
            if lock_held(home, worker_lock(workspace)):
                return describe(runtime_status(home=home, workspace=workspace))
            raise ValueError("后台启动失败，运行 lepus runtime serve 查看错误")
        if registered(home, workspace, instance):
            return "后台已启动 · /runtime status 查看状态 · /runtime stop 停止"
    raise ValueError("后台启动超时，请查看 /runtime status")
