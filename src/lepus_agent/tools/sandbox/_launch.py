"""Trusted entry in a transient systemd scope. No workspace code runs here."""

import os
import sys
from pathlib import Path


def main() -> None:
    unit = sys.argv[1]
    group = Path("/sys/fs/cgroup") / Path(
        "/proc/self/cgroup"
    ).read_text().strip().removeprefix("0::/")
    # A user manager can accept settings for a controller it wasn't delegated.
    # Require the kernel's actual limits on every invocation.
    if group.name != unit or not group.is_relative_to("/sys/fs/cgroup"):
        raise RuntimeError("missing sandbox scope")
    for name, limit in (
        ("memory.max", 512 << 20),
        ("memory.swap.max", 0),
        ("pids.max", 48),
    ):
        if int((group / name).read_text()) > limit:
            raise RuntimeError("missing resource limit")
    quota, period = (group / "cpu.max").read_text().split()
    if not 0 < int(quota) <= int(period):
        raise RuntimeError("missing CPU limit")

    guest = Path(__file__).with_name("_guest.py").read_text(encoding="utf-8")
    args = [
        "/usr/bin/bwrap",
        "--unshare-all",
        "--unshare-user",
        "--disable-userns",
        "--assert-userns-disabled",
        "--new-session",
        "--die-with-parent",
        "--cap-drop",
        "ALL",
        "--hostname",
        "lepus",
        "--clearenv",
        "--setenv",
        "PATH",
        "/usr/bin:/bin",
        "--setenv",
        "HOME",
        "/tmp/home",
        "--setenv",
        "LANG",
        "C.UTF-8",
        "--setenv",
        "PYTHONDONTWRITEBYTECODE",
        "1",
    ]
    for name in ("bin", "lib", "lib64"):
        system = f"/usr/{name}"
        if Path(system).is_dir():
            args.extend(
                ("--ro-bind", system, system, "--symlink", f"usr/{name}", f"/{name}")
            )
    args.extend(
        (
            "--dev",
            "/dev",
            "--remount-ro",
            "/dev",
            "--size",
            str(32 << 20),
            "--tmpfs",
            "/tmp",
            "--size",
            str(64 << 20),
            "--tmpfs",
            "/work",
            "--chdir",
            "/work",
            "--remount-ro",
            "/",
            "--",
            "/usr/bin/python3",
            "-I",
            "-S",
            "-B",
            "-c",
            guest,
        )
    )
    os.execv(args[0], args)


if __name__ == "__main__":
    main()
