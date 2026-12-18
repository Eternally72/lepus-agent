"""Standalone and interactive CLI access to the local skill library."""

import argparse
import asyncio
import sys
from pathlib import Path

from lepus_agent.config import profile_home
from lepus_agent.skills import SkillPreview
from lepus_agent.skills.commands import READ_ONLY, execute, parser
from lepus_agent.skills.management import plain
from lepus_agent.terminal import TURN_ERRORS
from lepus_agent.tools import Permission


async def review_install(preview: SkillPreview) -> bool:
    print(preview.describe(), file=sys.stderr)
    if preview.script_dependent or not (sys.stdin.isatty() and sys.stderr.isatty()):
        return False
    print("安装以上文本并保持新技能停用？ [y/N] ", file=sys.stderr, end="", flush=True)
    return sys.stdin.readline().strip().casefold() in {"y", "yes", "是"}


def run(
    args: argparse.Namespace,
    home: Path,
    *,
    interactive: bool = False,
    overrides: dict[str, Permission] | None = None,
    memory_options: dict[str, str] | None = None,
) -> None:
    tty = sys.stdin.isatty()
    if interactive and not tty and args.action not in READ_ONLY:
        raise ValueError("修改技能请在交互终端输入，或用 lepus-skill 单次执行")
    result = asyncio.run(
        execute(
            home,
            args,
            review=review_install if tty else None,
            overrides=overrides,
            memory_options=memory_options,
        )
    )
    print(result.describe() if isinstance(result, SkillPreview) else result)


def main() -> int:
    try:
        run(parser().parse_args(), profile_home())
    except TURN_ERRORS as exc:
        print(f"lepus-skill · {plain(str(exc))}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0
