"""Local terminal actions shared by the CLI and TUI."""

from lepus_agent.observability import report
from lepus_agent.terminal import Conversation

from .personal import installation_info
from .registry import Request, Surface, help_text


def _number(value: str) -> int:
    number = value.removeprefix("#")
    if (
        not number.isascii()
        or not number.isdigit()
        or len(number) > 18
        or not int(number)
    ):
        raise ValueError("请从 /memory index 选择摘要编号")
    return int(number)


def switch_session(chat: Conversation, request: Request) -> None:
    name = request.argument
    exists = name and any(s.session_id == name for s in chat.sessions())
    if request.name == "/sessions" and not exists:
        raise ValueError("请使用 /sessions 中的会话名称或 ID")
    if request.name == "/new" and exists:
        raise ValueError("会话已存在，请使用 /sessions 名称 续聊")
    chat.select(name or None)


def render_report(home, request: Request, session_id: str | None) -> str:
    content = report.render(home, request.text, session_id)
    if request.name == "/usage":
        from lepus_agent.provider.selection import load

        from .models import usage

        active = load(home).active
        if active and active.model and active.account(home).authorized:
            return (
                usage(active.provider)
                + "\n以下为 Lepus 本地统计，不代表套餐余额。\n\n"
                + content
            )
    return content


def describe(
    chat: Conversation, request: Request, surface: Surface, *, width: int | None = None
) -> str:
    if request.route == "report":
        return render_report(chat.home, request, chat.session_id)
    show_ids = surface != "tui"
    name = request.argument or None
    match request.name:
        case "/home":
            return installation_info(chat.home)
        case "/memory" if name:
            if name in ("index", "notes"):
                return chat.session_details(name, show_ids=show_ids)
            if name.split(maxsplit=1)[0] == "forget":
                return chat.forget_summary(_number(name.removeprefix("forget").strip()))
            if name in ("dismiss", "restore"):
                return chat.prediction_feedback(restore=name == "restore")
            if name not in ("changes", "undo"):
                raise ValueError("用法 /memory [index|notes|forget 编号]")
            return chat.automatic_changes(undo=name == "undo")
        case "/help" | "/memory":
            if request.name == "/memory" and chat.memory_policy().summaries:
                return chat.session_details("overview", show_ids=show_ids)
            return help_text(
                surface,
                memory=request.name == "/memory",
                topic=request.argument,
                width=width,
            )
        case "/tools":
            return chat.tool_details(show_ids=show_ids)
        case "/history":
            if name:
                from .history import search

                return search(chat.home, name, chat.memory_policy())
            return (
                "\n".join(
                    f"{'你' if role == 'user' else 'Lepus'} › {content}"
                    for role, content in chat.history
                )
                or "本会话暂无已完成的对话"
            )
        case "/summary":
            return chat.summary(_number(name) if name else None)
        case "/collection":
            return chat.collection(name)
        case "/connections":
            if chat.memory_policy().summaries:
                return "当前使用会话摘要。请用 /memory index 查看跨会话索引。"
            return chat.session_details("connections", show_ids=show_ids)
        case "/episodes":
            return chat.session_details("episodes", show_ids=show_ids)
        case "/stale":
            return chat.stale_details(show_ids=show_ids)
        case "/profile":
            if chat.memory_policy().summaries:
                return "个人偏好 · /profile edit 编辑 USER.md\n" + chat.session_details(
                    "notes"
                )
            user, items = chat.profile_overview()
            entries = "\n\n".join(item.describe(show_ids=show_ids) for item in items)
            return (
                "个人偏好 · USER.md · /profile edit 编辑\n"
                f"{user or '尚未填写'}\n\n"
                f"长期画像与来源\n{entries or '暂无结构化画像'}"
            )
        case _:
            raise ValueError("此命令不可用，请输入 /help 查看可用命令")
