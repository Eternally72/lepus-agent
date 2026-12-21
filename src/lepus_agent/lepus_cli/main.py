import asyncio
import json
import logging
import sys
from contextlib import suppress
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from rich.console import Console

from lepus_agent.branding import terminal_logo
from lepus_agent.cli import ask
from lepus_agent.config import Settings, profile_home
from lepus_agent.events import RunEvent
from lepus_agent.lepus_cli import skills
from lepus_agent.memory.profiles import describe_profiles
from lepus_agent.observability import report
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

HELP = """ /new [名称]      开始新会话
 /sessions       查看会话列表
 /resume 名称    切换到指定会话
 /history        查看当前对话
 /runs [编号]    查看当前项目最近运行或执行过程
 /tasks [编号]   查看当前项目的任务状态、检查点和待核对操作
 /task           暂存、暂停、恢复或放弃长任务
 /schedule       管理定时计划、执行到期任务或查看回答
 /plugin         查看、安装或启停本项目的隔离插件
 /workflow       从已明确授权的任务中学习和审核只读工具
 /usage [编号]   查看当前项目或单次运行的模型用量
 /budget         查看当前会话和项目的 Token 配额
 /context [编号] 查看最近一次或指定运行的上下文用量
 /summary        查看会话摘要
 /topics [名称]  查看 L1 主题
 /domains [名称] 查看 L2 领域
 /stale          查看待复核记忆
 /profile        查看 L3 画像和来源
 /declare 键=值  声明或修改项目偏好
 /confirm-profile ID  确认推断画像
 /reject-profile ID   拒绝或撤销推断画像
 /review         查看待审记忆及证据
 /approve ID     批准候选。改写请追加 update|correct 目标ID 版本
 /reject ID      拒绝候选
 /tools          查看工具调用和结果
 /sandbox        检查隔离环境，使用 diff、apply、discard、undo 管理变更
 /learn          创建技能草稿、编辑规则和审核补丁
 /learn inbox    查看本项目待审记忆和技能提案的来源
 /learn edit [--model] 目标 修改要求    仅生成指定规则的补丁
 /learn publish draft/编号 或 patch/编号    确认并发布停用版本
 /skills         查看已启用技能，输入 $名称 任务 点名使用
 /skills list [关键词]  搜索全部已登记技能，含未启用项
 /skill 名称 [--version 版本号]   查看快照和来源
 /skill history 名称    查看版本历史
 /skill diff 名称 旧版 [新版]    比较快照
 /skill rollback 范围/名称 旧版 --version 当前版本    恢复为停用的新版本
 /skill update 范围/名称 --version 当前版本 [--ref 上游版本]   检查并暂存更新
 /skill pending 范围/名称    查看待发布差异
 /skill apply 范围/名称 更新编号 --version 当前版本   发布为停用的新版本
 /skill discard 范围/名称 更新编号   取消更新
 /skills scan    登记托管目录的手动改动
 /skills check [--limit 数量] [--after 起点]   检查重复、引用和依赖
 /skills merge-preview 保留技能 参考技能    对照两项技能的规则
 /skills pin|unpin|archive|restore 范围/名称 版本号    固定、归档或恢复
 /skills importance 范围/名称 版本号 0～1|clear    标注重要性
 /skills archived    查看已归档技能
 /skills audit [编号]    维护历史、证据与撤销方式
 /skills preview 来源 [--ref 版本] [--subdir 子目录] [--scope project|global]
 /skills install 来源 [--ref 版本] [--subdir 子目录] [--scope project|global]
 /skills enable|disable 范围/名称 版本号   启停指定版本，全局技能影响所有项目
 /help           显示命令
 /exit           退出"""


async def _confirm_local(question: str, details: str) -> bool:
    if not (sys.stdin.isatty() and sys.stderr.isatty()):
        return False
    print(
        f"{question}\n{details}\n仅本次允许 [y/N] ",
        file=sys.stderr,
        end="",
        flush=True,
    )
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
    if line.strip() != "/skills":
        skills.run(
            parse_slash(line),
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
    print("/skills list 查看全部 · /skill 名称 查看原文 · /help 查看管理命令")


def _command(chat: Conversation, line: str) -> None:
    command, *rest = line.split(maxsplit=1)
    name = rest[0] if rest else ""
    if command in report.COMMANDS:
        print(report.render(chat.home, line, chat.session_id))
    elif command == "/workflow":
        print(asyncio.run(chat.workflow_command(line)))
    elif command == "/plugin":
        print(asyncio.run(chat.plugin_command(line)))
    elif command == "/schedule":

        def progress(message: str) -> None:
            print(message + " · Ctrl+C 停止", flush=True)

        print(asyncio.run(chat.schedule_command(line, progress)))
    elif command == "/sandbox":
        print(asyncio.run(sandbox_command(chat.home, line, _confirm_local)))
    elif command == "/sessions":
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
    elif command == "/learn":
        _learn(chat, line, interactive=True)
    elif command in {"/skill", "/skills"}:
        _skills(chat, line, interactive=True)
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
        parts = name.split()
        if len(parts) == 1:
            print(chat.review(parts[0], approve=command == "/approve"))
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
                "使用 /approve 候选ID [update|correct 目标ID 版本] 或 /reject 候选ID"
            )
    elif command == "/help":
        print(HELP)
    else:
        raise ValueError("未知命令，输入 /help 查看可用命令")


class _Answer:
    def __init__(self, console: Console | None = None):
        self.console = console
        self.delivered = False

    def __call__(self, answer: str) -> None:
        if self.console is not None:
            self.console.print("Lepus", style="bold #7fd9cd")
            self.console.print(render_answer(answer))
            self.console.print()
        else:
            print(answer, flush=True)
        self.delivered = True


def _interactive(chat: Conversation, trace: bool) -> int:
    tty = sys.stdin.isatty()
    if tty:
        # Enable input editing and in-memory history on supported terminals.
        with suppress(ImportError):
            import readline

            readline.set_auto_history(True)
    console = Console(highlight=False)
    prefix = "Lepus  ·  "
    if tty and console.is_terminal and sys.stderr.isatty():
        banner = Console(stderr=True, highlight=False)
        if banner.width >= 40 and banner.height >= 14:
            ascii_only = banner.is_dumb_terminal or banner.encoding != "utf-8"
            banner.print(terminal_logo(banner.width, 8, ascii_only=ascii_only))
            prefix = ""
    print(f"{prefix}{chat.model}  ·  /help 查看命令", file=sys.stderr)
    print(f"会话 ID：{chat.session_id}", file=sys.stderr)
    if chat.configuration_error:
        print(chat.configuration_error, file=sys.stderr)
    else:
        print(chat.memory_status, file=sys.stderr)
    while True:
        if tty:
            chat.maintenance.schedule()
        try:
            line = input("你 › " if tty else "").strip()
        except EOFError, KeyboardInterrupt:
            return 0
        finally:
            chat.maintenance.cancel()
        if not line:
            continue
        if line in {"/exit", "/quit"}:
            return 0
        output = _Answer(console if tty and console.is_terminal else None)
        try:
            task = None
            if line.split(maxsplit=1)[0] == "/task":
                task = asyncio.run(task_command(chat.home, line, _confirm_local))
                if isinstance(task, str):
                    print(task)
                    continue
                line = task.prompt
            elif line.startswith("/"):
                _command(chat, line)
                continue
            asyncio.run(
                chat.send(
                    line,
                    lambda call: _confirm(call, chat.home),
                    _trace if trace else _progress,
                    skills.review_install,
                    on_answer=output,
                    resumable=task is not None,
                    resume_number=task.resume if task else None,
                )
            )
        except KeyboardInterrupt, asyncio.CancelledError:
            message = "本轮已中断 · /tasks 查看进度" if task else "本轮已取消"
            print(
                "\n回答已保存，学习已中止" if output.delivered else "\n" + message,
                file=sys.stderr,
            )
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
    output = _Answer()
    task = None
    try:
        if args.prompt and args.prompt.split(maxsplit=1)[0] == "/sandbox":
            print(
                asyncio.run(
                    sandbox_command(profile_home(), args.prompt, _confirm_local)
                )
            )
            return 0
        if args.prompt and args.prompt.split(maxsplit=1)[0] in report.COMMANDS:
            print(report.render(profile_home(), args.prompt, args.session))
            return 0
        if args.prompt is None or args.prompt.split(maxsplit=1)[0] in {
            "/workflow",
            "/plugin",
            "/schedule",
            "/skill",
            "/skills",
            "/learn",
        }:
            chat = Conversation(
                args.session,
                lambda: tool_overrides(args),
                memory_options(args),
                args.skills,
                detect_loops=args.detect_loops,
            )
            if args.prompt is None:
                return _interactive(chat, args.trace)
            if args.prompt.split(maxsplit=1)[0] in {
                "/schedule",
                "/plugin",
                "/workflow",
            }:
                _command(chat, args.prompt)
            elif args.prompt.split(maxsplit=1)[0] == "/learn":
                _learn(chat, args.prompt)
            else:
                _skills(chat, args.prompt)
            return 0
        overrides = tool_overrides(args)
        if args.prompt.split(maxsplit=1)[0] == "/task":
            task = asyncio.run(
                task_command(profile_home(), args.prompt, _confirm_local)
            )
            if isinstance(task, str):
                print(task)
                return 0
        settings = Settings.load(
            memory_options=memory_options(args), skill_activation=args.skills
        )
        session_id = args.session
        if not (task and task.resume):
            if session_id is None:
                session_id = uuid4().hex
            print(f"会话 ID：{session_id}", file=sys.stderr)
        asyncio.run(
            ask(
                task.prompt if task else args.prompt,
                settings,
                detect_loops=args.detect_loops,
                resumable=task is not None,
                resume_number=task.resume if task else None,
                session_id=session_id,
                on_answer=output,
                policy=ToolPolicy(
                    overrides,
                    lambda call: _confirm(call, settings.home),
                    skills.review_install,
                ),
                on_event=_trace
                if args.trace
                else (_progress if settings.memory.write == "review" else None),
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
    return 0
