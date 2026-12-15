import asyncio
import json
import logging
import sys
from contextlib import suppress
from dataclasses import asdict
from uuid import uuid4

from rich.console import Console

from lepus_agent.cli import ask
from lepus_agent.config import Settings
from lepus_agent.events import RunEvent
from lepus_agent.memory.profiles import describe_profiles
from lepus_agent.skills import SkillPreview
from lepus_agent.terminal import (
    TURN_ERRORS,
    Conversation,
    describe_event,
    memory_options,
    render_answer,
    terminal_parser,
    tool_arguments,
)
from lepus_agent.tools import ToolCall, ToolPolicy

HELP = """ /new [名称]      开始新会话
 /sessions       查看会话列表
 /resume 名称    切换到指定会话
 /history        查看当前对话
 /summary        查看会话摘要
 /topics [名称]  查看 L1 主题
 /domains [名称] 查看 L2 领域
 /stale          查看待复核记忆
 /profile        查看 L3 画像和来源
 /declare 键=值  声明或修改项目偏好
 /confirm-profile ID  确认推断画像
 /reject-profile ID   拒绝或撤销推断画像
 /review         查看待审记忆及证据
 /approve ID     批准候选
 /reject ID      拒绝候选
 /tools          查看工具调用和结果
 /skills         查看已启用技能，输入 $名称 任务 点名使用
 /skills preview 来源 [--ref 版本] [--subdir 子目录] [--scope project|global]
 /skills install 来源 [--ref 版本] [--subdir 子目录] [--scope project|global]
 /skills disable 范围/名称 版本号   停用指定版本，全局技能影响所有项目
 /help           显示命令
 /exit           退出"""


async def _confirm(call: ToolCall) -> bool:
    if not (sys.stdin.isatty() and sys.stderr.isatty()):
        return False
    question = (
        "允许读取或下载技能以供预览？"
        if call.name == "skill_install"
        else f"允许执行 {call.name}？"
    )
    print(
        f"{question}\n{tool_arguments(call)}\n仅本次允许 [y/N] ",
        file=sys.stderr,
        end="",
        flush=True,
    )
    return sys.stdin.readline().strip().casefold() in {"y", "yes", "是"}


async def _review_install(preview: SkillPreview) -> bool:
    print(preview.describe(), file=sys.stderr)
    if preview.script_dependent or not (sys.stdin.isatty() and sys.stderr.isatty()):
        return False
    print("安装以上文本并保持新技能停用？ [y/N] ", file=sys.stderr, end="", flush=True)
    return sys.stdin.readline().strip().casefold() in {"y", "yes", "是"}


def _trace(event: RunEvent) -> None:
    print(json.dumps(asdict(event)), file=sys.stderr, flush=True)


def _progress(event: RunEvent) -> None:
    if event.kind == "memory.proposed":
        print(
            f"  · {describe_event(event)}，使用 /review 或 uv run lepus-memory candidates 查看",
            file=sys.stderr,
        )
    elif event.tool_call_id or event.kind.startswith("memory."):
        print(f"  · {describe_event(event)}", file=sys.stderr, flush=True)


def _skills(chat: Conversation, arguments: str) -> None:
    match arguments.split():
        case ["preview", *_]:
            source = arguments.removeprefix("preview").strip()
            preview = asyncio.run(chat.preview(source))
            print(preview.describe())
        case ["install", *_]:
            # A one-shot command is also usable by scripts. Piped mutations are
            # rejected in _command, and the installer never enables a new skill.
            review = _review_install if sys.stdin.isatty() else None
            source = arguments.removeprefix("install").strip()
            print(asyncio.run(chat.install(source, review=review)))
        case []:
            mode = chat.skill_mode
            print(f"技能模式 · {mode}")
            entries = chat.skill_entries(_confirm)
            if not entries:
                print("暂无已启用的技能")
                return
            for entry in entries:
                print(entry.label)
            if mode == "off":
                print("本次已关闭技能，$名称 会作为普通文本发送")
            else:
                print("输入 $范围/名称 任务 即可使用")
            print("停用请用 /skills disable 范围/名称 版本号（全局技能影响所有项目）")
        case ["disable", ref, version] if version.removeprefix("v").isdecimal():
            print(chat.disable_skill(ref, int(version.removeprefix("v"))))
        case _:
            raise ValueError(
                "请使用 /skills、/skills preview 来源、/skills install 来源 或 /skills disable project/名称 1"
            )


def _command(chat: Conversation, line: str) -> None:
    command, *rest = line.split(maxsplit=1)
    name = rest[0] if rest else ""
    if command == "/sessions":
        sessions = chat.sessions()
        for session in sessions:
            current = "*" if chat.session_id == session.session_id else " "
            print(
                f"{current} {session.session_id}  {session.turns} 轮  {session.title}"
            )
        if not sessions:
            print("暂无已完成的会话")
    elif command in ("/resume", "/new"):
        exists = name and any(s.session_id == name for s in chat.sessions())
        if command == "/resume" and not exists:
            raise ValueError("请使用 /sessions 中的会话名称或 ID")
        if command == "/new" and exists:
            raise ValueError("会话已存在，请使用 /resume 续聊")
        chat.select(name or None)
        print(f"会话 ID：{chat.session_id}", file=sys.stderr)
    elif command == "/history":
        for role, content in chat.history:
            print("你" if role == "user" else "Lepus", "›", content)
        if not chat.history:
            print("本会话暂无已完成的对话")
    elif command == "/tools":
        print(chat.tool_details())
    elif command == "/skills":
        if name and name.split(maxsplit=1)[0] != "preview" and not sys.stdin.isatty():
            raise ValueError(
                "安装或停用技能请在交互终端输入，或用 lepus '/skills ...' 单次执行"
            )
        _skills(chat, name)
    elif command == "/summary":
        print(chat.summary())
    elif command == "/topics":
        print(chat.topic_details(name or None))
    elif command == "/domains":
        print(chat.domain_details(name or None))
    elif command == "/stale":
        print(chat.stale_details())
    elif command == "/profile":
        print(describe_profiles(chat.profile_items()))
    elif command in ("/declare", "/confirm-profile", "/reject-profile"):
        if not name or not sys.stdin.isatty():
            raise ValueError("请在交互终端提供参数，或使用 lepus-memory 命令管理画像")
        if command == "/declare":
            print(chat.declare(name))
        else:
            print(chat.profile_review(name, approve=command == "/confirm-profile"))
    elif command == "/review":
        print("\n\n".join(c.describe() for c in chat.candidates()) or "暂无待审核候选")
    elif command in ("/approve", "/reject"):
        if not name or not sys.stdin.isatty():
            raise ValueError("请在交互终端给出候选 ID，或使用 lepus-memory 命令审核")
        print(chat.review(name, approve=command == "/approve"))
    elif command == "/help":
        print(HELP)
    else:
        raise ValueError("未知命令，输入 /help 查看可用命令")


def _interactive(chat: Conversation, trace: bool) -> int:
    tty = sys.stdin.isatty()
    if tty:
        # Enable input editing and in-memory history on supported terminals.
        with suppress(ImportError):
            import readline

            readline.set_auto_history(True)
    console = Console(highlight=False)
    print(f"Lepus  ·  {chat.model}  ·  /help 查看命令", file=sys.stderr)
    print(f"会话 ID：{chat.session_id}", file=sys.stderr)
    if chat.configuration_error:
        print(chat.configuration_error, file=sys.stderr)
    else:
        print(chat.memory_status, file=sys.stderr)
    while True:
        try:
            line = input("你 › " if tty else "").strip()
        except EOFError, KeyboardInterrupt:
            return 0
        if not line:
            continue
        if line in {"/exit", "/quit"}:
            return 0
        try:
            if line.startswith("/"):
                _command(chat, line)
                continue
            answer = asyncio.run(
                chat.send(
                    line, _confirm, _trace if trace else _progress, _review_install
                )
            )
            if tty and console.is_terminal:
                console.print("Lepus", style="bold #7fd9cd")
                console.print(render_answer(answer))
                console.print()
            else:
                print(answer, flush=True)
        except KeyboardInterrupt:
            print("\n本轮已取消", file=sys.stderr)
        except TURN_ERRORS as exc:
            print(f"Lepus · {exc}", file=sys.stderr)


def main() -> int:
    parser = terminal_parser("lepus", "输入问题获取一次回答，省略问题进入交互模式。")
    parser.add_argument("prompt", nargs="?", help="要发送给模型的问题")
    parser.add_argument("--trace", action="store_true", help="在标准错误显示运行事件")
    args = parser.parse_args()
    if args.prompt is not None and not args.prompt.strip():
        parser.error("请输入非空问题")
    logging.basicConfig(format="%(name)s: %(message)s")
    try:
        overrides = dict(args.tool_permission)
        if args.prompt is None or args.prompt.split(maxsplit=1)[0] == "/skills":
            chat = Conversation(
                args.session, overrides, memory_options(args), args.skills
            )
            if args.prompt is None:
                return _interactive(chat, args.trace)
            _skills(chat, args.prompt.strip().removeprefix("/skills").strip())
            return 0
        settings = Settings.load(
            memory_options=memory_options(args), skill_activation=args.skills
        )
        session_id = uuid4().hex if args.session is None else args.session
        print(f"会话 ID：{session_id}", file=sys.stderr)
        answer = asyncio.run(
            ask(
                args.prompt,
                settings,
                session_id=session_id,
                policy=ToolPolicy(overrides, _confirm, _review_install),
                on_event=_trace
                if args.trace
                else (_progress if settings.memory.write == "review" else None),
            )
        )
    except TURN_ERRORS as exc:
        logging.getLogger("lepus").error("%s", exc)
        return 1
    except KeyboardInterrupt:
        return 130
    print(answer)
    return 0
