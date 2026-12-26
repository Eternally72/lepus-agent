"""Edit a personal Markdown file without touching the chat composer."""

from typing import ClassVar

from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Static, TextArea

from lepus_agent.commands.personal import PRIVACY, PersonalDocument


class PersonalEditor(ModalScreen[bool]):
    BINDINGS: ClassVar = [
        Binding("ctrl+s", "save", "保存", priority=True),
        Binding("escape", "dismiss(False)", "取消", priority=True),
    ]

    def __init__(self, document: PersonalDocument):
        super().__init__()
        self.document = document
        self.draft = TextArea(document.text, tab_behavior="focus", id="draft")
        self.counter = Static("", markup=False, id="draft-count")
        self.error = Static("", markup=False, id="draft-error")

    def compose(self) -> ComposeResult:
        with Vertical(classes="panel"):
            yield Static(
                f"✦ {self.document.title}   ·   {self.document.path.name}",
                classes="title",
            )
            yield Static(self.document.hint, id="draft-hint")
            yield self.draft
            yield Static(PRIVACY, id="draft-notice")
            yield self.error
            with Horizontal(id="decisions"):
                yield self.counter
                yield Button("取消 Esc", id="deny")
                yield Button("保存 Ctrl+S", id="allow", variant="primary")

    def on_mount(self) -> None:
        self.draft.focus()
        self.draft.move_cursor(
            self.draft.document.get_location_from_index(self.document.cursor)
        )
        self.on_text_area_changed()

    def on_resize(self, event: events.Resize) -> None:
        self.set_class(event.size.height < 20 or event.size.width < 54, "small")

    def on_text_area_changed(self) -> None:
        length = len(self.draft.text)
        self.counter.update(f"{length}/{self.document.limit}")
        self.counter.set_class(length > self.document.limit, "over")
        self.error.update("")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "allow":
            self.action_save()
        else:
            self.dismiss(False)

    def action_save(self) -> None:
        try:
            changed = self.document.save(self.draft.text)
        except (ValueError, OSError) as exc:
            self.error.update(str(exc))
            self.draft.focus()
            return
        self.dismiss(changed)
