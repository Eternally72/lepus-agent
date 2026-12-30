"""Read-only command index and usage pages. Browsing never edits a draft."""

from typing import ClassVar

from rich.cells import cell_len
from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import OptionList, Static

from lepus_agent.commands.presentation import command_row
from lepus_agent.commands.registry import catalog, help_text


class Usage(Static):
    def __init__(self, topic: str):
        self.topic = topic
        super().__init__(help_text("tui", topic=topic), markup=False)

    def on_resize(self) -> None:
        syntax, _, detail = help_text(
            "tui", topic=self.topic, width=self.content_size.width
        ).partition("\n")
        self.update(Text.assemble((syntax, "bold"), "\n", detail))


class CommandHelp(ModalScreen[None]):
    BINDINGS: ClassVar = [("escape", "dismiss", "返回")]
    commands = catalog("tui")

    def __init__(self, topic: str = ""):
        super().__init__()
        # Resolve unknown commands before the modal is pushed.
        self.usage = Usage(topic) if topic else None

    def compose(self) -> ComposeResult:
        with Vertical(classes="panel"):
            if self.usage is not None:
                yield Static("命令用法", classes="title")
                with VerticalScroll():
                    yield self.usage
                yield Static("↑↓ 滚动    Esc 返回", classes="hint")
            else:
                yield Static("本地命令", classes="title")
                column = max(cell_len(c.name) for c in self.commands)
                yield OptionList(
                    *(
                        command_row(c.name, c.description, column)
                        for c in self.commands
                    ),
                    markup=False,
                )
                yield Static(id="syntax", markup=False)
                yield Static("↑↓ 选择  Enter 详情  Esc 返回", classes="hint")

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted):
        command = self.commands[event.option_index]
        self.query_one("#syntax", Static).update(
            Text.assemble(("用法  ", "dim"), command.syntax)
        )

    def on_option_list_option_selected(self, event: OptionList.OptionSelected):
        self.app.push_screen(CommandHelp(self.commands[event.option_index].name))
