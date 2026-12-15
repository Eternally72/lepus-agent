from typing import ClassVar

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, OptionList, Static

from lepus_agent.memory.history import SessionSummary
from lepus_agent.skills import SkillPreview
from lepus_agent.terminal import TURN_ERRORS, Conversation, SkillEntry, tool_arguments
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


class SkillPanel(ModalScreen[str | None]):
    BINDINGS: ClassVar = [
        ("escape,n", "dismiss", "返回"),
        ("d", "disable", "停用"),
        ("y", "confirm", "确认停用"),
    ]

    def __init__(self, chat: Conversation, entries: list[SkillEntry]):
        super().__init__()
        self.chat = chat
        self.entries = entries
        self.mode = chat.skill_mode
        self.pending: SkillEntry | None = None
        self.hint = Static(markup=False, classes="hint")

    def compose(self) -> ComposeResult:
        with Vertical(classes="panel"):
            yield Static(f"已启用技能 · {self.mode}", classes="title")
            if self.entries:
                yield OptionList(*(e.label for e in self.entries), markup=False)
                choose = "本次已关闭技能" if self.mode == "off" else "Enter 填入"
                self.hint.update(f"↑ ↓ 选择   {choose}   D 停用   Esc 返回")
            else:
                yield Static(
                    "暂无已启用的技能\n输入 /skills install 来源 可导入文本技能",
                    classes="empty",
                )
                self.hint.update("Esc 返回")
            yield self.hint

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        entry = self.entries[event.option_index]
        if self.pending or self.mode == "off":
            return
        if entry.problem:
            self.notify(entry.label, severity="warning", markup=False)
            return
        self.dismiss(entry.item.ref)

    def action_disable(self) -> None:
        if not self.entries or self.pending:
            return
        options = self.query_one(OptionList)
        if options.highlighted is None:
            return
        self.pending = self.entries[options.highlighted]
        options.disabled = True
        item = self.pending.item
        scope = "当前项目" if item.workspace else "所有项目"
        self.hint.update(
            f"停用 {item.ref} v{item.version}（{scope}）？  Y 确认   N 取消"
        )

    def action_confirm(self) -> None:
        if self.pending is None:
            return
        item = self.pending.item
        try:
            self.notify(self.chat.disable_skill(item.ref, item.version))
        except TURN_ERRORS as exc:
            self.notify(str(exc), severity="error")
        self.dismiss()


class SkillReview(ModalScreen[bool]):
    BINDINGS: ClassVar = [
        ("escape,n", "dismiss(False)", "返回"),
        ("y", "accept", "安装"),
    ]

    def __init__(self, preview: SkillPreview, *, installing: bool = False):
        super().__init__()
        self.preview = preview
        self.can_install = installing and not preview.script_dependent

    def compose(self) -> ComposeResult:
        with Vertical(classes="panel"):
            title = (
                "确认安装 · 新技能保持停用"
                if self.can_install
                else "技能预览 · 仅本地显示"
            )
            yield Static(title, classes="title")
            with VerticalScroll():
                yield Static(self.preview.describe(), markup=False)
            if self.can_install:
                with Horizontal(id="decisions"):
                    yield Button("取消 (N)", id="deny")
                    yield Button("安装 (Y)", id="allow", variant="primary")
            else:
                yield Static("↑ ↓ 滚动    Esc 返回", classes="hint")

    def on_mount(self) -> None:
        self.query_one(VerticalScroll).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(self.can_install and event.button.id == "allow")

    def action_accept(self) -> None:
        if self.can_install:
            self.dismiss(True)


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
            title = (
                "允许读取或下载技能以供预览？"
                if self.call.name == "skill_install"
                else f"允许执行 {self.call.name}？"
            )
            yield Static(title, markup=False, classes="title")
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


class MemoryPanel(ModalScreen[None]):
    BINDINGS: ClassVar = [
        ("1", "page(1)", "候选"),
        ("2", "page(2)", "主题"),
        ("3", "page(3)", "摘要"),
        ("4", "page(4)", "领域"),
        ("5", "page(5)", "画像"),
        ("6", "page(6)", "复核"),
        ("left", "move(-1)", "上条"),
        ("right", "move(1)", "下条"),
        ("y", "decide(True)", "批准"),
        ("n", "decide(False)", "拒绝"),
        ("escape", "dismiss", "返回"),
    ]

    def __init__(self, chat: Conversation):
        super().__init__()
        self.chat = chat
        self.page = 1
        self.index = 0
        self.candidate_id: str | None = None
        self.body = Static(markup=False)
        self.caption = Static(markup=False, classes="title")
        self.actions = Horizontal(id="decisions")

    def compose(self) -> ComposeResult:
        with Vertical(classes="panel"):
            yield Static("1待审 2主题 3摘要 4领域 5画像 6复核", classes="tabs")
            yield self.caption
            with VerticalScroll():
                yield self.body
            with self.actions:
                yield Button("拒绝 (N)", id="deny")
                yield Button("批准 (Y)", id="allow")
            yield Static("← → 切换    ↑ ↓ 滚动    Esc 返回", classes="hint")

    def on_mount(self) -> None:
        self.action_page(1)

    def action_page(self, page: int) -> None:
        if self.page != page:
            self.index = 0
        self.page = page
        self.candidate_id = None
        self.caption.update(
            (
                "待审核候选",
                "L1 主题记忆",
                "当前会话摘要",
                "L2 领域记忆",
                "L3 用户画像",
                "待复核记忆",
            )[page - 1]
        )
        self.query_one("#allow", Button).disabled = False
        try:
            if page == 1:
                queue = self.chat.candidates()
                if queue:
                    self.index %= len(queue)
                    item = queue[self.index]
                    self.candidate_id = item.id
                    self.caption.update(f"待审核候选   {self.index + 1} / {len(queue)}")
                    text = (
                        f"{item.details()}\n"
                        f"{item.kind} · 会话 {item.session_id}\n{item.id}"
                    )
                else:
                    text = "暂无待审核候选"
            elif page == 2:
                text = self.chat.topic_details()
            elif page == 3:
                text = self.chat.summary()
            elif page == 4:
                text = self.chat.domain_details()
            elif page == 6:
                text = self.chat.stale_details()
            else:
                items = self.chat.profile_items()
                if items:
                    self.index %= len(items)
                    profile = items[self.index]
                    self.caption.update(
                        f"L3 用户画像   {self.index + 1} / {len(items)}"
                    )
                    text = profile.describe()
                    if profile.status in ("inferred", "confirmed"):
                        self.candidate_id = profile.id
                        self.query_one("#allow", Button).disabled = (
                            profile.status == "confirmed"
                        )
                else:
                    text = "暂无结构化画像"
        except TURN_ERRORS as exc:
            text = str(exc)
        self.actions.display = self.candidate_id is not None
        self.body.update(text)
        scroll = self.query_one(VerticalScroll)
        scroll.scroll_home(animate=False)
        scroll.focus()

    def action_move(self, step: int) -> None:
        if self.page in (1, 5):
            self.index += step
            self.action_page(self.page)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.action_decide(event.button.id == "allow")

    def action_decide(self, approve: bool) -> None:
        if self.candidate_id is None or (
            approve and self.query_one("#allow", Button).disabled
        ):
            return
        try:
            review = self.chat.profile_review if self.page == 5 else self.chat.review
            message = review(self.candidate_id, approve=approve)
        except TURN_ERRORS as exc:
            self.notify(str(exc), severity="warning")
        else:
            self.notify(message)
        self.action_page(self.page)
