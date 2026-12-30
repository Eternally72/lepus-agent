"""The native terminal keeps the conversation. Only the active prompt is redrawn."""

from collections.abc import Callable
from functools import lru_cache

from prompt_toolkit import PromptSession
from prompt_toolkit.application import get_app
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition, to_filter
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from prompt_toolkit.styles import Style
from rich.cells import set_cell_size
from rich.console import Console
from rich.text import Text

from lepus_agent.commands.completion import Menu
from lepus_agent.commands.presentation import input_history, one_line, shortcut_guide
from lepus_agent.commands.welcome import WelcomeCard
from lepus_agent.terminal import Conversation


def _fragments(text: Text) -> FormattedText:
    # Only pass our presentation styles, never parse terminal input as ANSI.
    return FormattedText(
        [
            (
                "bold"
                if style and style.bold
                else "dim"
                if style and style.dim
                else "",
                part,
            )
            for part, style, _ in text.render(Console())
        ]
    )


def command_prompt(
    menu: Menu | None = None, *, chat: Conversation | None = None
) -> Callable[[], str]:
    menu = menu or Menu("cli")
    bindings = KeyBindings()
    card: WelcomeCard | None = None
    shown = ""
    current_session = ""
    panel = ""

    @Condition
    def active() -> bool:
        app = get_app()
        buffer = app.current_buffer
        if (
            app.is_done
            or buffer.selection_state
            or buffer is not session.default_buffer
        ):
            return False
        menu.update(buffer.text, buffer.cursor_position)
        return bool(menu.items)

    def choices(width: int, height: int) -> FormattedText:
        rows = FormattedText()
        for item, selected in menu.visible(max(1, min(6, height - 6))):
            key_width = 9 if width < 45 else 16
            text = f"{'❯' if selected else ' '} {item.value:<{key_width}}  {item.description}"
            rows.append(
                ("bold reverse" if selected else "", set_cell_size(text, width) + "\n")
            )
        hint = f"  {menu.index + 1}/{len(menu.items)}   ↑↓ 选择    Tab 补全    Esc 关闭"
        rows.append(("dim", set_cell_size(hint, width)))
        return rows

    @lru_cache(maxsize=2)
    def welcome(width: int, height: int) -> FormattedText:
        return (
            _fragments(card.render(width, height, tui=False))
            if card
            else FormattedText()
        )

    def message() -> FormattedText:
        app = get_app()
        size = app.output.get_size()
        width = max(1, size.columns - 1)
        rows = FormattedText()
        if not app.is_done:
            if active():
                if not app.renderer.height_is_known:
                    rows.extend(choices(width, size.rows))
                    rows.append(("", "\n"))
            elif panel == "guide":
                guide = shortcut_guide(width, tui=False)
                rows.extend(_fragments(guide))
                rows.append(("", "\n"))
            elif panel == "tools":
                record = chat.latest_receipt if chat else None
                if record:
                    rows.extend(
                        _fragments(record.heading(width, expanded=True, tui=False))
                    )
                    rows.append(("", "\n"))
                    for line in record.result.splitlines()[
                        : max(1, min(size.rows - 6, 6))
                    ]:
                        rows.append(("dim", set_cell_size("  " + line, width) + "\n"))
                else:
                    rows.append(("dim", "  本会话暂无工具记录\n"))
            elif card and size.rows >= 8:
                rows.extend(welcome(width, size.rows - 6))
                rows.append(("", "\n\n"))
            if size.rows > 4:
                tail = " ·─✦ · ──" if width > 32 and not card else ""
                rows.append(("dim", "─" * (width - len(tail)) + tail + "\n"))
        rows.append(("bold", " ❯ "))
        return rows

    def footer() -> FormattedText:
        size = get_app().output.get_size()
        width = max(1, size.columns - 1)
        rows = FormattedText([("dim", "─" * width + "\n")])
        if active():
            rows.extend(choices(width, size.rows))
        else:
            keys = " Esc 返回" if panel else " ? 快捷键   / 命令"
            model = one_line(chat.model) if chat and not card else ""
            if model and Text(keys + model).cell_len + 4 <= width:
                keys = set_cell_size(keys, width - Text(model).cell_len - 1) + model
            rows.append(("dim", set_cell_size(keys, width)))
        return rows

    @bindings.add(
        "?", filter=Condition(lambda: not get_app().current_buffer.text), eager=True
    )
    def guide(event: KeyPressEvent) -> None:
        nonlocal panel
        panel = "" if panel == "guide" else "guide"

    @bindings.add("c-o", eager=True)
    def tools(event: KeyPressEvent) -> None:
        nonlocal panel
        panel = "" if panel == "tools" else "tools"

    @bindings.add("escape", filter=Condition(lambda: bool(panel)) & ~active, eager=True)
    def close(event: KeyPressEvent) -> None:
        nonlocal panel
        panel = ""

    @bindings.add("c-j", eager=True)
    def newline(event: KeyPressEvent) -> None:
        event.current_buffer.insert_text("\n")

    def bind(key: str, action: str) -> None:
        @bindings.add(key, filter=active, eager=True)
        def handle(event: KeyPressEvent) -> None:
            buf = event.current_buffer
            result = menu.key(action)
            if result is not None:
                buf.document = Document(*result)
            elif action == "enter":
                buf.validate_and_handle()
            elif action == "space":
                buf.insert_text(" ")

    for key in ("up", "down", "tab", "escape", "enter", "space"):
        bind(key, key)
    bind("s-tab", "shift+tab")
    session: PromptSession[str] = PromptSession(
        message,
        placeholder=lambda: (
            FormattedText([("dim", "  输入消息，或按 / 查看命令")])
            if card and not panel and get_app().output.get_size().columns >= 36
            else ""
        ),
        prompt_continuation=lambda width, _line, _wrap: " " * width,
        key_bindings=bindings,
        erase_when_done=True,
        bottom_toolbar=footer,
        style=Style.from_dict(
            {"bottom-toolbar": "noreverse", "bottom-toolbar.text": "noreverse"}
        ),
    )

    # Keep the closing rule beside the cursor even when the shell has space below.
    session.layout.current_window.dont_extend_height = to_filter(True)

    def close_on_edit(_) -> None:
        nonlocal panel
        panel = ""

    session.default_buffer.on_text_changed += close_on_edit

    def read() -> str:
        nonlocal card, shown, panel, current_session
        if chat and current_session != chat.session_id:
            current_session = chat.session_id
            session.default_buffer.history = InMemoryHistory(
                input_history(chat.history)
            )
        panel = ""
        menu.update("", 0)
        welcome.cache_clear()
        card = None
        if chat and not chat.history and chat.session_id != shown:
            card = WelcomeCard.load(chat.home, chat.model)
        line = session.prompt()
        if (
            chat
            and line.strip()
            and (not line.startswith("/") or line.startswith("//"))
        ):
            shown = chat.session_id
        return line

    return read
