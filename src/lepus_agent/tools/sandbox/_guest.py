"""Trusted bootstrap inside Bubblewrap, using the system Python (3.10+)."""

import ctypes
import errno
import json
import os
import resource
import socket
import stat
import subprocess
import sys
from pathlib import Path


def restrict() -> None:
    # Network namespaces alone don't cover every socket family (e.g. VSOCK).
    # Keep socketpair for local asyncio wakeups, but disallow creating sockets.
    lib = ctypes.CDLL("libseccomp.so.2")
    lib.seccomp_init.restype = ctypes.c_void_p
    lib.seccomp_init.argtypes = [ctypes.c_uint32]
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    lib.seccomp_rule_add_array.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_int,
        ctypes.c_uint,
        ctypes.c_void_p,
    ]
    lib.seccomp_load.argtypes = [ctypes.c_void_p]
    lib.seccomp_release.argtypes = [ctypes.c_void_p]
    ctx = lib.seccomp_init(0x7FFF0000)  # SCMP_ACT_ALLOW
    if not ctx:
        raise RuntimeError("seccomp initialization failed")
    try:
        deny = 0x00050000 | errno.EPERM  # SCMP_ACT_ERRNO
        for name in (
            "socket",
            "connect",
            "bind",
            "listen",
            "io_uring_setup",
            "io_uring_enter",
            "io_uring_register",
            "unshare",
            "setns",
            "mount",
            "ptrace",
            "process_vm_writev",
            "process_vm_readv",
            "pidfd_getfd",
            "keyctl",
            "add_key",
            "request_key",
            "bpf",
            "perf_event_open",
            "userfaultfd",
            "open_by_handle_at",
        ):
            number = lib.seccomp_syscall_resolve_name(name.encode())
            if (
                number < 0
                or lib.seccomp_rule_add_array(ctx, deny, number, 0, None) != 0
            ):
                raise RuntimeError("seccomp rule failed")
        if lib.seccomp_load(ctx) != 0:
            raise RuntimeError("seccomp load failed")
    finally:
        lib.seccomp_release(ctx)
    for kind, limit in (
        (resource.RLIMIT_CORE, 0),
        (resource.RLIMIT_NOFILE, 128),
        (resource.RLIMIT_FSIZE, 4 << 20),
    ):
        resource.setrlimit(kind, (limit, limit))


def run(argv: list[str]) -> dict:
    limit = 65536
    try:
        with subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        ) as child:
            output = child.stdout.read(limit + 1)
            if len(output) > limit:
                child.kill()
            code = child.wait()
    except OSError:
        return {"exit_code": 127, "output": "无法在沙箱内启动命令", "truncated": False}
    return {
        "exit_code": code,
        "output": output[:limit].decode("utf-8", "replace"),
        "truncated": len(output) > limit,
    }


def changes(original: dict[str, str]) -> dict[str, str | None]:
    """Bound the reply inside the guest. The host validates the entire patch again."""
    missing = set(original)
    changed = {}
    remaining = 65536

    def failed(error):
        raise error

    for directory, dirs, files in os.walk(".", onerror=failed):
        root = Path(directory)
        if any((root / name).is_symlink() for name in dirs):
            raise ValueError
        if "__pycache__" in dirs:
            dirs.remove("__pycache__")
        for name in files:
            path = root / name
            info = path.lstat()
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_size > 1 << 20
            ):
                raise ValueError
            raw = path.read_bytes()
            text = raw.decode()
            key = path.as_posix()
            missing.discard(key)
            if text != original.get(key):
                remaining -= len(raw)
                if remaining < 0 or len(changed) >= 12 or b"\0" in raw:
                    raise ValueError
                changed[key] = text
    if len(missing) + len(changed) > 12:
        raise ValueError
    return {**changed, **dict.fromkeys(missing)}


def main() -> None:
    restrict()
    if (
        os.getcwd() != "/work"
        or Path("/proc").exists()
        or not os.statvfs("/").f_flag & os.ST_RDONLY
    ):
        raise RuntimeError("unexpected mounts")
    try:
        socket.socket().close()
    except PermissionError:
        pass
    else:
        raise RuntimeError("network filter inactive")
    Path("/tmp/home").mkdir(mode=0o700)
    print("LEPUS_READY", flush=True)
    request = sys.stdin.buffer.read()
    if request != b"probe":
        job = json.loads(request)
        for name, text in job["files"].items():
            path = Path(name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text.encode())
            if name in job["executable"]:
                path.chmod(0o700)
        result = run(job["argv"])
        if not result["exit_code"] and not result["truncated"]:
            try:
                result["changes"] = changes(job["files"])
            except (OSError, ValueError) as _invalid_change:
                result["changes"] = None
        print(json.dumps(result))


if __name__ == "__main__":
    main()
