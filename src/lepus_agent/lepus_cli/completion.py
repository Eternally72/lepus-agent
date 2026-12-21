"""Interactive line editor. Pipes and non-interactive commands never load it."""

from collections.abc import Callable

from prompt_toolkit import PromptSession
from prompt_toolkit.application import get_app
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from rich.cells import set_cell_size

from lepus_agent.commands.completion import Menu


def command_prompt(menu: Menu | None = None) -> Callable[[], str]:
    menu = menu or Menu("cli")
    bindings = KeyBindings()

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

    def message() -> FormattedText:
        rows = FormattedText()
        if active():
            size = get_app().output.get_size()
            width = max(1, size.columns - 1)
            for item, selected in menu.visible(max(1, min(6, size.rows - 4))):
                text = (
                    f"{'›' if selected else ' '} {item.value:<16}  {item.description}"
                )
                rows.append(
                    (
                        "bold reverse" if selected else "",
                        set_cell_size(text, width) + "\n",
                    )
                )
            hint = f"  {menu.index + 1}/{len(menu.items)}   ↑↓ 选择    Tab 补全    Esc 关闭"
            rows.append(("dim", set_cell_size(hint, width) + "\n"))
        rows.append(("bold", "你 › "))
        return rows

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
    session: PromptSession[str] = PromptSession(message, key_bindings=bindings)

    def read() -> str:
        menu.update("", 0)
        return session.prompt()

    return read
