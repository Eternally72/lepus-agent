"""Live turn presentation. Draft text never enters the session transcript."""

from rich.text import Text
from textual import events
from textual.containers import HorizontalGroup, VerticalGroup
from textual.widgets import Static

from lepus_agent.commands.presentation import display_fragment, one_line
from lepus_agent.commands.receipts import Receipt, tool_activity, tool_receipt
from lepus_agent.events import RunEvent
from lepus_agent.provider.streaming import StreamDelta
from lepus_agent.tools import ToolCall, ToolResult

from .surface import Status, ToolLine


class SummaryLine(Static):
    """One expandable, provider-supplied summary per request."""

    def __init__(self):
        super().__init__(classes="summary", markup=False)
        self.text = ""
        self.expanded = False
        self.tooltip = "点击展开或收起模型提供的摘要"

    def paint(self) -> None:
        line = Text("▾ 思考摘要  " if self.expanded else "▸ 思考摘要  ", style="bold")
        line.append(
            self.text if self.expanded else one_line(self.text), style="not bold"
        )
        if not self.expanded:
            line.truncate(max(1, self.size.width), overflow="ellipsis")
        self.update(line)

    def on_resize(self):
        self.paint()

    def on_click(self, event: events.Click):
        self.expanded = not self.expanded
        self.paint()
        event.stop()


class LiveTurn:
    """Coalesce tokens into frames while preserving tool and summary order."""

    def __init__(self, thread: VerticalGroup, status: Status):
        self.thread = thread
        self.status = status
        self.draft: HorizontalGroup | None = None
        self.body: Static | None = None
        self.summary: SummaryLine | None = None
        self.calls: dict[tuple[int | None, str], ToolLine] = {}
        self.last_tool: RunEvent | None = None
        self.text: list[str] = []
        self.scheduled = False

    def delta(self, delta: StreamDelta) -> None:
        part = display_fragment(delta.text)
        if not part:
            return
        if delta.kind == "summary":
            if self.summary is None:
                self.summary = SummaryLine()
                self.thread.mount(self.summary)
            self.summary.text += part
        else:
            if self.body is None:
                self.body = Static(markup=False, classes="draft")
                self.draft = HorizontalGroup(
                    Static("●", classes="marker"), self.body, classes="reply"
                )
                self.thread.mount(self.draft)
                self.status.waiting("正在回答…")
            self.text.append(part)
        if not self.scheduled:
            self.scheduled = True
            self.thread.set_timer(1 / 30, self._paint)

    def _paint(self):
        self.scheduled = False
        if self.summary is not None:
            self.summary.paint()
        if self.body is not None:
            self.body.update(Text.assemble("".join(self.text), ("▍", "dim")))

    def discard_draft(self) -> None:
        if self.draft is not None:
            self.draft.remove()
            self.draft = self.body = None
            self.text.clear()
        if self.summary is not None:
            self.summary.paint()
            self.summary = None

    def event(self, event: RunEvent) -> None:
        if not event.tool_call_id or not (title := tool_activity(event)):
            return
        self.discard_draft()
        key = (event.step, event.tool_call_id)
        self.last_tool = event
        pending = Receipt(title, "", tool=event.tool_name or "")
        if key not in self.calls:
            row = ToolLine(pending, saved=False)
            self.calls[key] = row
            self.thread.mount(row)
        else:
            row = self.calls[key]
            row.receipt = pending
            row.paint()

    def tool_result(self, step: int, call: ToolCall, result: ToolResult) -> None:
        row = self.calls.get((step, call.id))
        if row is not None and self.last_tool and self.last_tool.step == step:
            row.receipt = tool_receipt(call, result, self.last_tool)
            row.paint()

    def commit(self, receipt: Receipt | None) -> Receipt | None:
        self.discard_draft()
        if not receipt or not self.calls:
            return receipt
        parts = receipt.parts or (receipt,)
        if len(parts) != len(self.calls):
            # A resumed task may include results from a previous attempt.
            for row in self.calls.values():
                row.remove()
            return receipt
        for row, part in zip(self.calls.values(), parts, strict=True):
            row.receipt = part
            row.saved = True
            row.paint()
        return None
