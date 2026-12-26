"""A separate multiline buffer, always displayed on the interactive terminal."""

import sys

from prompt_toolkit import PromptSession
from prompt_toolkit.document import Document
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from prompt_toolkit.output import create_output
from prompt_toolkit.validation import ValidationError

from lepus_agent.commands.personal import PRIVACY, PersonalDocument


def edit(document: PersonalDocument) -> None:
    keys = KeyBindings()

    @keys.add("c-s")
    def save(event: KeyPressEvent) -> None:
        buffer = event.current_buffer
        try:
            changed = document.save(buffer.text)
        except (ValueError, OSError) as exc:
            buffer.validation_error = ValidationError(
                cursor_position=buffer.cursor_position, message=str(exc)
            )
            return
        event.app.exit(
            result=f"已保存到 {document.path.name}" if changed else "内容未变更"
        )

    @keys.add("escape", eager=True)
    @keys.add("c-c")
    def cancel(event: KeyPressEvent) -> None:
        event.app.exit(exception=KeyboardInterrupt)

    session: PromptSession[str] = PromptSession(
        multiline=True,
        erase_when_done=True,
        key_bindings=keys,
        output=create_output(stdout=sys.stderr),
        message=lambda: (
            f"Ctrl+S 保存  Esc 取消  Enter 换行    "
            f"{len(session.default_buffer.text)}/{document.limit}\n"
        ),
    )
    print(
        f"✦ {document.title} · {document.path.name}\n{document.hint}\n{PRIVACY}",
        file=sys.stderr,
    )
    try:
        result = session.prompt(default=Document(document.text, document.cursor))
    except KeyboardInterrupt, EOFError:
        result = "已取消编辑"
    print(result, file=sys.stderr)
