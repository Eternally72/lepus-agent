import asyncio
import json
import logging
import sys
from contextlib import suppress
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from rich.console import Console

from lepus_agent.cli import ask
from lepus_agent.commands.completion import Menu
from lepus_agent.commands.dispatch import describe, render_report, switch_session
from lepus_agent.commands.everyday import everyday
from lepus_agent.commands.links import search_output
from lepus_agent.commands.maintenance import INTERVAL, MemoryMaintenance
from lepus_agent.commands.models import usage
from lepus_agent.commands.personal import (
    PersonalDocument,
    installation_info,
    prepare_home,
)
from lepus_agent.commands.registry import Request, Surface, parse
from lepus_agent.commands.setup import ModelSetup
from lepus_agent.config import Settings, profile_home
from lepus_agent.events import RunEvent
from lepus_agent.lepus_cli import skills
from lepus_agent.lepus_cli.models import configure_model
from lepus_agent.lepus_cli.setup import configure, interactive
from lepus_agent.lepus_cli.surface import (
    Transcript,
    choose_session,
    show_approval,
    show_welcome,
    terminal_console,
)
from lepus_agent.sessions.history import selected_session
from lepus_agent.skills import learn_commands
from lepus_agent.skills.commands import parse_slash
from lepus_agent.skills.releases import ReleasePreview
from lepus_agent.tasks.commands import task_command
from lepus_agent.tasks.snapshots import TaskPaused
from lepus_agent.terminal import (
    TURN_ERRORS,
    Conversation,
    approval_question,
    describe_event,
    memory_options,
    render_answer,
    sandbox_command,
    terminal_parser,
    tool_arguments,
    tool_overrides,
)
from lepus_agent.tools import ToolCall, ToolPolicy


async def _confirm_local(question: str, details: str) -> bool:
    if not (sys.stdin.isatty() and sys.stderr.isatty()):
        return False
    show_approval(question, details)
    return sys.stdin.readline().strip().casefold() in {"y", "yes", "是"}


async def _confirm(call: ToolCall, home: Path | None = None) -> bool:
    return await _confirm_local(
        approval_question(call), tool_arguments(call, approval_home=home)
    )


def _trace(event: RunEvent) -> None:
    print(json.dumps(asdict(event)), file=sys.stderr, flush=True)


def _progress(event: RunEvent) -> None:
    if event.kind == "memory.proposed":
        print(
            f"  · {describe_event(event)}，使用 /review 或 uv run lepus-memory candidates 查看",
            file=sys.stderr,
        )
    elif (
        event.tool_call_id
        or event.kind.startswith("memory.")
        or event.kind in {"skill.observing", "skill.observation_failed", "skill.paused"}
    ):
        print(f"  · {describe_event(event)}", file=sys.stderr, flush=True)


async def _review_release(proposal: ReleasePreview) -> bool:
    print(proposal.details)
    answer = input(f"发布 {proposal.target} v{proposal.version}（未启用）？[y/N] ")
    return answer.strip().casefold() in {"y", "yes", "是"}


def _learn(chat: Conversation, line: str, *, interactive: bool = False) -> None:
    args = learn_commands.parse_learn(line)
    if (
        interactive
        and not sys.stdin.isatty()
        and args.operation not in learn_commands.READ_ONLY
    ):
        raise ValueError("请在交互终端输入，或通过 lepus '/learn ...' 单次执行")

    def progress(message: str) -> None:
        print(message, file=sys.stderr, flush=True)

    print(
        asyncio.run(
            chat.learn(
                args,
                review=_review_release if interactive else None,
                progress=progress if sys.stderr.isatty() else None,
            )
        )
    )


def _skills(chat: Conversation, line: str, *, interactive: bool = False) -> None:
    args = parse_slash(line)
    if not args.enabled_only:
        skills.run(
            args,
            chat.home,
            interactive=interactive,
            overrides=chat.overrides,
            memory_options=chat.memory_options,
        )
        return
    mode = chat.skill_mode
    print(f"技能模式 · {mode}")
    entries = chat.skill_entries(_confirm)
    for entry in entries:
        print(entry.label)
    if not entries:
        print("暂无已启用的技能")
    elif mode == "off":
        print("本次已关闭技能，$名称 会作为普通文本发送")
    else:
        print("输入 $范围/名称 任务 即可使用")
    print(
        "/skills list 查看全部 · /skills show 名称 查看原文 · /help skills 查看管理命令"
    )


def _command(chat: Conversation, line: str | Request, surface: Surface = "cli") -> None:
    request = parse(line, surface) if isinstance(line, str) else line
    command, line, name = request.name, request.text, request.argument
    if request.route == "model":
        try:
            configure_model(chat.home, request)
        finally:
            chat.reload_settings()
    elif command == "/setup":
        if configure(ModelSetup()):
            chat.reload_settings()
    elif target := request.edit_target:
        if not interactive():
            raise ValueError("请在交互终端编辑，输入 /home 可查看文件位置")
        from .personal import edit

        edit(PersonalDocument(chat, target))
    elif request.route == "everyday":
        result = asyncio.run(
            everyday(line, chat.overrides, lambda call: _confirm(call, chat.home))
        )
        if command == "/search" and sys.stdout.isatty():
            Console().print(search_output(result, tui=False))
        else:
            print(result)
    elif request.route == "consolidate":
        print(asyncio.run(chat.memory_jobs.run()))
    elif request.route == "workflow":
        print(asyncio.run(chat.workflow_command(line)))
    elif command == "/plugin":
        print(asyncio.run(chat.plugin_command(line)))
    elif request.route == "schedule":

        def progress(message: str) -> None:
            print(message + " · Ctrl+C 停止", flush=True)

        print(asyncio.run(chat.schedule_command(line, progress)))
    elif command == "/sandbox":
        print(asyncio.run(sandbox_command(chat.home, line, _confirm_local)))
    elif command == "/sessions" and not name:
        if surface == "cli" and interactive() and sys.stdout.isatty():
            choose_session(chat)
            return
        sessions = chat.sessions()
        for session in sessions:
            current = "*" if chat.session_id == session.session_id else " "
            print(
                f"{current} {session.session_id}  {session.turns} 轮  {session.title}"
            )
        if not sessions:
            print("暂无已完成的会话")
    elif command in ("/sessions", "/new"):
        switch_session(chat, request)
        if interactive() and sys.stdout.isatty():
            if command == "/new":
                print("已新建会话", file=sys.stderr)
            else:
                show_welcome(chat)
        else:
            print(f"会话 ID：{chat.session_id}", file=sys.stderr)
    elif request.route == "skills":
        run = _learn if command == "/learn" else _skills
        run(chat, line, interactive=surface == "cli")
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
        parts = name.split()
        if len(parts) == 1:
            print(chat.review(parts[0], approve=command == "/approve"))
        elif command == "/approve" and len(parts) == 2 and parts[1] == "align":
            print(chat.review(parts[0], approve=True, action="align"))
        elif (
            command == "/approve"
            and len(parts) == 4
            and parts[1] in ("update", "correct")
            and parts[3].isdecimal()
        ):
            print(
                chat.review(
                    parts[0],
                    approve=True,
                    action=parts[1],
                    target_memory_id=parts[2],
                    target_version=int(parts[3]),
                )
            )
        else:
            raise ValueError(
                "使用 /approve 候选ID [align 或 update|correct 目标ID 版本] 或 /reject 候选ID"
            )
    else:
        width = terminal_console().width if sys.stdout.isatty() else None
        print(describe(chat, request, surface, width=width))


class _Answer:
    def __init__(self, transcript: Transcript | None = None):
        self.transcript = transcript
        self.delivered = False

    def __call__(self, answer: str) -> None:
        if self.transcript:
            self.transcript.answer(answer)
        elif sys.stdout.isatty() and "https://" in answer:
            Console().print(render_answer(answer))
        else:
            print(answer, flush=True)
        self.delivered = True


def _interactive(chat: Conversation, trace: bool) -> int:
    tty = sys.stdin.isatty()
    prompt = None
    menu = None
    console = terminal_console()
    terminal = (
        tty and sys.stdout.isatty() and console.is_terminal and sys.stderr.isatty()
    )
    transcript = None
    if terminal and not console.is_dumb_terminal and console.encoding == "utf-8":
        transcript = Transcript(console, chat)
        with suppress(OSError, ValueError):
            sys.stdin.fileno()
            sys.stdout.fileno()
            from .completion import command_prompt

            menu = Menu("cli", chat.home, chat.skill_activation)
            prompt = command_prompt(menu, chat=chat)
    if terminal:
        show_welcome(chat)
    else:
        print(f"Lepus  ·  {chat.model}  ·  /help 查看命令", file=sys.stderr)
        print(f"会话 ID：{chat.session_id}", file=sys.stderr)
    if not prompt and chat.settings and chat.settings.subscription:
        print(usage(chat.settings.subscription.provider), file=sys.stderr)
    if chat.configuration_error:
        print(chat.configuration_error, file=sys.stderr)
    elif not terminal:
        print(chat.memory_status, file=sys.stderr)

    def progress(event: RunEvent) -> None:
        if transcript:
            transcript.progress(event)
            if event.tool_call_id:
                return
        _progress(event)

    last_notice = 0
    while True:
        if tty:
            chat.maintenance.schedule()
            notices = chat.unread_notices()
            if notices and notices[0].number > last_notice:
                last_notice = notices[0].number
                print("有新的定时任务结果 · /inbox 查看", file=sys.stderr)
        try:
            line = (prompt() if prompt else input(" ❯ " if terminal else "")).strip()
        except EOFError, KeyboardInterrupt:
            return 0
        finally:
            chat.maintenance.cancel()
        if not line:
            continue
        output = _Answer(transcript)
        try:
            task = None
            request = parse(line, "cli")
            if menu and request.command:
                menu.record(request.name)
            line = request.text
            if request.name == "/exit":
                return 0
            if request.route == "task":
                task = asyncio.run(task_command(chat.home, line, _confirm_local))
                if isinstance(task, str):
                    print(task)
                    continue
                line = task.prompt
            elif request.command:
                _command(chat, request)
                continue
            if transcript:
                transcript.question(line)
            asyncio.run(
                chat.send(
                    line,
                    lambda call: _confirm(call, chat.home),
                    _trace if trace else progress,
                    skills.review_install,
                    on_delta=transcript.delta if transcript and not trace else None,
                    on_tool_result=transcript.tool_result
                    if transcript and not trace
                    else None,
                    on_answer=output,
                    resumable=task is not None,
                    resume_number=task.resume if task else None,
                )
            )
        except KeyboardInterrupt, asyncio.CancelledError:
            if transcript:
                transcript.clear()
            message = "本轮已中断 · /tasks 查看进度" if task else "本轮已取消"
            print(
                "\n回答已保存，学习已中止" if output.delivered else "\n" + message,
                file=sys.stderr,
            )
        except TURN_ERRORS as exc:
            if transcript:
                transcript.clear()
            print(f"Lepus · {exc}", file=sys.stderr)
        finally:
            if transcript:
                transcript.clear()


def main() -> int:
    parser = terminal_parser("lepus", "输入问题获取一次回答，省略问题进入交互模式。")
    parser.add_argument(
        "prompt",
        nargs="?",
        help="问题、login 登录订阅、model 切换模型、logout 退出、setup 配置或 info 查看路径",
    )
    parser.add_argument("arguments", nargs="*", help="login、logout、model 的可选参数")
    parser.add_argument("--trace", action="store_true", help="在标准错误显示运行事件")
    args = parser.parse_args()
    if args.prompt is not None and not args.prompt.strip():
        parser.error("请输入非空问题")
    logging.basicConfig(format="%(name)s: %(message)s")
    output = _Answer()
    task = None
    try:
        shortcuts = {
            name: "/" + name for name in ("setup", "login", "logout", "model", "usage")
        }
        shortcuts["info"] = "/home"
        command = shortcuts.get(args.prompt, args.prompt or "")
        if args.arguments:
            if command not in {"/login", "/logout", "/model"}:
                parser.error("请用引号把一条问题括起来")
            command = " ".join([command, *args.arguments])
        request = parse(command, "once")
        if request.name == "/home":
            print(installation_info(profile_home()))
            return 0
        if args.prompt is not None:
            args.prompt = request.text
        if request.route == "model":
            return 0 if configure_model(profile_home(), request) else 1
        if request.name == "/setup":
            return 0 if configure(ModelSetup()) else 1
        if request.route == "prompt" and interactive():
            form = ModelSetup()
            if form.needed and not configure(form) and args.prompt is not None:
                return 1
        if request.route == "sandbox":
            print(
                asyncio.run(
                    sandbox_command(profile_home(), args.prompt, _confirm_local)
                )
            )
            return 0
        if request.route == "report":
            print(render_report(profile_home(), request, args.session))
            return 0
        if args.prompt is None or request.route not in ("task", "prompt"):
            chat = Conversation(
                args.session,
                lambda: tool_overrides(args),
                memory_options(args),
                args.skills,
                detect_loops=args.detect_loops,
            )
            if args.prompt is None:
                if chat.settings and interactive():
                    prepare_home(chat.home)
                chat.memory_jobs.start_cli()
                try:
                    return _interactive(chat, args.trace)
                finally:
                    chat.memory_jobs.stop()
            _command(chat, request, "once")
            return 0
        overrides = tool_overrides(args)
        if request.route == "task":
            task = asyncio.run(
                task_command(profile_home(), args.prompt, _confirm_local)
            )
            if isinstance(task, str):
                print(task)
                return 0
        settings = Settings.load(
            terminal=True,
            memory_options=memory_options(args),
            skill_activation=args.skills,
        )
        prepare_home(settings.home)
        if settings.subscription:
            print(usage(settings.subscription.provider), file=sys.stderr)
        if settings.memory.collects_sessions:
            # Repeated one-shot invocations must not turn consolidation into a per-turn call.
            jobs = MemoryMaintenance(
                settings.home, memory_options(args), lambda: overrides
            )
            asyncio.run(jobs.check(min_age=INTERVAL))
        session_id = args.session
        if not (task and task.resume):
            if session_id is None:
                session_id = selected_session(settings.home, Path.cwd()) or uuid4().hex
            if args.trace or not sys.stderr.isatty():
                print(f"会话 ID：{session_id}", file=sys.stderr)
        console = terminal_console()
        if (
            not args.trace
            and console.is_terminal
            and sys.stdout.isatty()
            and not console.is_dumb_terminal
            and console.encoding == "utf-8"
            and sys.stderr.isatty()
        ):
            output.transcript = Transcript(console)

        def progress(event: RunEvent) -> None:
            if output.transcript:
                output.transcript.progress(event)
            if settings.memory.write == "review" and not (
                output.transcript and event.tool_call_id
            ):
                _progress(event)

        asyncio.run(
            ask(
                task.prompt if task else args.prompt,
                settings,
                detect_loops=args.detect_loops,
                resumable=task is not None,
                resume_number=task.resume if task else None,
                session_id=session_id,
                on_delta=output.transcript.delta if output.transcript else None,
                on_tool_result=output.transcript.tool_result
                if output.transcript
                else None,
                on_answer=output,
                policy=ToolPolicy(
                    overrides,
                    lambda call: _confirm(call, settings.home),
                    skills.review_install,
                ),
                on_event=_trace if args.trace else progress,
            )
        )
    except TaskPaused as exc:
        print(str(exc), file=sys.stderr)
        return 0
    except TURN_ERRORS as exc:
        hint = " · /tasks 查看进度" if task else ""
        logging.getLogger("lepus").error("%s%s", exc, hint)
        return 1
    except KeyboardInterrupt, asyncio.CancelledError:
        if output.delivered:
            print("回答已保存，学习已中止", file=sys.stderr)
            return 0
        if task:
            print("本轮已中断 · /tasks 查看进度", file=sys.stderr)
        return 130
    finally:
        if output.transcript:
            output.transcript.clear()
    return 0
