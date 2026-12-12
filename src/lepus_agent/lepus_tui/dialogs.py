from typing import ClassVar

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, OptionList, Static

from lepus_agent.memory.history import SessionSummary
from lepus_agent.terminal import tool_arguments
from lepus_agent.tools import ToolCall


class Sessions(ModalScreen[str | None]):
    BINDINGS: ClassVar = [("escape", "dismiss", "关闭")]

    def __init__(self, sessions: list[SessionSummary], active: str):
        super().__init__()
        self.sessions = sessions
        self.active = active

    def compose(self) -> ComposeResult:
        with Vertical(classes="panel"):
            yield Static("会话记录", classes="title")
            labels = []
            for session in self.sessions:
                mark = "●" if session.session_id == self.active else " "
                labels.append(
                    f"{mark} {session.title}\n  {session.turns} 轮 · {session.session_id}"
                )
            if labels:
                yield OptionList(*labels, markup=False)
            else:
                yield Static("完成一次对话后，会话将显示在这里。", classes="empty")
            yield Static("↑ ↓ 选择    Enter 继续    Esc 返回", classes="hint")

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(self.sessions[event.option_index].session_id)


class ToolDetails(ModalScreen):
    BINDINGS: ClassVar = [("escape", "dismiss", "关闭")]

    def __init__(self, details: str):
        super().__init__()
        self.details = details

    def compose(self) -> ComposeResult:
        with Vertical(classes="panel"):
            yield Static("工具调用", classes="title")
            with VerticalScroll():
                yield Static(self.details, markup=False)
            yield Static("↑ ↓ 滚动    Esc 返回", classes="hint")


class Approval(ModalScreen[bool]):
    BINDINGS: ClassVar = [("escape,n", "reject", "拒绝"), ("y", "allow", "允许一次")]

    def __init__(self, call: ToolCall):
        super().__init__()
        self.call = call

    def compose(self) -> ComposeResult:
        with Vertical(classes="panel"):
            yield Static(f"允许执行 {self.call.name}？", markup=False, classes="title")
            with VerticalScroll():
                yield Static(tool_arguments(self.call), markup=False)
            with Horizontal(id="decisions"):
                yield Button("拒绝 (N)", id="deny")
                yield Button("允许一次 (Y)", id="allow", variant="primary")

    def on_mount(self) -> None:
        self.query_one("#deny").focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "allow")

    def action_reject(self) -> None:
        self.dismiss(False)

    def action_allow(self) -> None:
        self.dismiss(True)
