"""Fail-closed process boundary. Requests never appear in argv or in the unit name."""

import asyncio
import os
import signal
import socket
import sys
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

_UNAVAILABLE = "沙箱不可用，需要非 root Linux 用户、Bubblewrap、libseccomp、系统 Python 3.10+ 和可限制 CPU、内存及进程数的 systemd 用户会话"
_MAX_RESPONSE = 2 << 20


class SandboxUnavailable(ValueError):
    """Isolation could not be established."""


@dataclass(frozen=True)
class SandboxStatus:
    available: bool
    detail: str


def installed() -> bool:
    """Cheap eligibility check. The full handshake is mandatory before every job."""
    if sys.platform != "linux" or os.getuid() == 0:
        return False
    return (
        all(
            os.access("/usr/bin/" + name, os.X_OK)
            for name in ("bwrap", "systemd-run", "python3")
        )
        and Path(f"/run/user/{os.getuid()}/bus").is_socket()
    )


async def exchange(request: bytes, timeout: float) -> bytes:
    if not installed():
        raise SandboxUnavailable(_UNAVAILABLE)
    unit = f"lepus-sandbox-{uuid4().hex}.scope"
    cmd = (
        "/usr/bin/systemd-run",
        "--user",
        "--scope",
        "--quiet",
        "--no-ask-password",
        "--collect",
        "--unit=" + unit,
        "--description=Lepus sandbox",
        "--property=CPUQuota=100%",
        "--property=MemoryMax=512M",
        "--property=MemorySwapMax=0",
        "--property=TasksMax=48",
        "--property=RuntimeMaxSec=45s",
        "--",
        sys.executable,
        "-I",
        "-B",
        "-S",
        str(Path(__file__).with_name("_launch.py")),
        unit,
    )
    process = None
    ready = False
    try:
        # Some restricted runtimes expose a bus path but forbid local IPC.
        with socket.socket(socket.AF_UNIX):
            pass
        async with asyncio.timeout(6):
            process = await asyncio.create_subprocess_exec(
                *cmd,
                cwd="/",
                start_new_session=True,
                env={"PATH": os.defpath, "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}"},
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            if await process.stdout.readline() != b"LEPUS_READY\n":
                raise SandboxUnavailable(_UNAVAILABLE)
            ready = True
        async with asyncio.timeout(timeout):
            process.stdin.write(request)
            await process.stdin.drain()
            process.stdin.close()
            response = bytearray()
            while chunk := await process.stdout.read(65536):
                if len(response) + len(chunk) > _MAX_RESPONSE:
                    raise ValueError("沙箱返回数据过大，未保留任何变更")
                response.extend(chunk)
            if await process.wait():
                raise ValueError("沙箱进程异常结束或超出资源限制")
            return bytes(response)
    except TimeoutError:
        if ready:
            raise TimeoutError("沙箱执行超时") from None
        raise SandboxUnavailable(_UNAVAILABLE) from None
    except OSError:
        raise SandboxUnavailable(_UNAVAILABLE) from None
    finally:
        if process is not None and process.returncode is None:
            # The launcher is a new session leader. Bubblewrap also kills its
            # PID namespace when the outer supervisor dies.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.stdin.close()
            while await process.stdout.read(65536):
                pass
            await process.wait()


async def sandbox_status() -> SandboxStatus:
    """Exercise the actual isolation path without reading or sending any project file."""
    try:
        await exchange(b"probe", 3)
    except ValueError, TimeoutError:
        return SandboxStatus(False, _UNAVAILABLE)
    return SandboxStatus(
        True,
        "Bubblewrap 已就绪 · 断网 · 1 核 · 512 MiB · 48 个任务 · 临时工作区 64 MiB",
    )
