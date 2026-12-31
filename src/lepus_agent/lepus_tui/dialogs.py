import asyncio
from pathlib import Path
from typing import ClassVar

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, OptionList, Static

from lepus_agent.application.runtime import open_registry
from lepus_agent.application.schedule_history import ScheduleNotice
from lepus_agent.schedules.commands import run_summary
from lepus_agent.sessions.history import SessionSummary
from lepus_agent.skills import SkillPreview, management
from lepus_agent.skills.learn_commands import parse_learn
from lepus_agent.skills.proposals import Proposal, describe_proposal
from lepus_agent.skills.reviews import PendingReview, accepted, pending
from lepus_agent.terminal import (
    TURN_ERRORS,
    Conversation,
    SkillEntry,
    approval_question,
    tool_arguments,
)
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
                    f"{mark} {session.title or '未命名会话'}  ·  {session.turns} 轮"
                )
            if labels:
                yield OptionList(*labels, markup=False)
            else:
                yield Static("完成一次对话后，会话将显示在这里。", classes="empty")
            yield Static("最近使用优先    Enter 继续    Esc 返回", classes="hint")

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(self.sessions[event.option_index].session_id)


class NoticePicker(ModalScreen[int | None]):
    BINDINGS: ClassVar = [("escape", "dismiss", "关闭")]

    def __init__(self, notices: list[ScheduleNotice]):
        super().__init__()
        self.notices = notices

    def compose(self) -> ComposeResult:
        with Vertical(classes="panel"):
            yield Static("未读通知 · 当前项目", classes="title")
            yield OptionList(*(run_summary(n.run) for n in self.notices), markup=False)
            yield Static(
                "Enter 打开    Esc 返回    /inbox all 查看历史", classes="hint"
            )

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(self.notices[event.option_index].number)


class SkillDetails(ModalScreen[bool]):
    """Local snapshot or diff. Y only has an effect on a named operation."""

    BINDINGS: ClassVar = [
        ("escape,n", "dismiss(False)", "返回"),
        ("y", "confirm", "确认"),
    ]

    def __init__(self, title: str, text: str, question: str = ""):
        super().__init__()
        self.heading, self.text, self.question = title, text, question

    def compose(self) -> ComposeResult:
        with Vertical(classes="panel"):
            yield Static(self.heading, markup=False, classes="title")
            with VerticalScroll():
                yield Static(self.text, markup=False)
            hint = (
                f"{self.question}  Y 确认   N 取消"
                if self.question
                else "↑ ↓ 滚动    Esc 返回"
            )
            yield Static(hint, markup=False, classes="hint")

    def on_mount(self) -> None:
        self.query_one(VerticalScroll).focus()

    def action_confirm(self) -> None:
        if self.question:
            self.dismiss(True)


class ProposalPanel(ModalScreen[None]):
    """Only opened on demand. Never hold a session lock awaiting the user."""

    BINDINGS: ClassVar = [
        ("escape", "dismiss", "关闭"),
        ("left", "move(-1)", "上一项"),
        ("right", "move(1)", "下一项"),
        ("a", "review('accept')", "采纳"),
        ("r", "review('reject')", "拒绝"),
        Binding("tab", "toggle", "切换待审和已采纳", priority=True),
        ("g", "generate", "生成候选"),
    ]

    def __init__(self, chat: Conversation):
        super().__init__()
        self.chat = chat
        self.items: list[PendingReview | Proposal] = []
        self.approved = False
        self.index = 0
        self.heading = Static(markup=False, classes="title")
        self.details = Static(markup=False)
        self.hint = Static(markup=False, classes="hint")

    def compose(self) -> ComposeResult:
        with Vertical(classes="panel"):
            yield self.heading
            with VerticalScroll():
                yield self.details
            yield self.hint

    def on_mount(self) -> None:
        self.query_one(VerticalScroll).focus()
        self._reload()

    def _reload(self) -> None:
        try:
            with open_registry(self.chat.home) as registry:
                self.items = (
                    accepted(registry)
                    if self.approved
                    else pending(registry, show_ids=False)
                )
        except TURN_ERRORS as exc:
            self.items = []
            self.heading.update("技能提案 · 无法读取")
            self.details.update(str(exc))
            self.hint.update("Esc 返回")
            return
        self.action_move(0)

    def action_toggle(self) -> None:
        self.approved = not self.approved
        self.index = 0
        self._reload()

    def action_move(self, delta: int) -> None:
        total = len(self.items)
        self.index = max(0, min(self.index + delta, total - 1))
        position = f"  ·  第 {self.index + 1} 项" if total else ""
        page = "已采纳" if self.approved else "待审"
        self.heading.update(f"技能提案 · 当前项目{page} {total} 项{position}")
        switch = "Tab 待审" if self.approved else "Tab 已采纳"
        actions = ""
        if total:
            item = self.items[self.index]
            if isinstance(item, Proposal):
                self.details.update(describe_proposal(item, show_ids=False))
                actions = "G 合并该技能的提案" if item.ref else "G 生成草稿候选"
            else:
                self.details.update(item.details)
                actions = "A 采纳   R 拒绝"
            actions = f"← → 切换   {actions}   "
        else:
            self.details.update(f"当前项目暂无{page}技能提案")
        self.hint.update(f"{actions}{switch}   Esc 返回")
        self.query_one(VerticalScroll).scroll_home(animate=False)

    async def action_generate(self) -> None:
        if not self.items:
            return
        item = self.items[self.index]
        if not isinstance(item, Proposal):
            return
        selector = item.ref or item.procedure.key
        try:
            result = await self.chat.learn(parse_learn(f"/learn generate {selector}"))
        except TURN_ERRORS as exc:
            self.notify(str(exc), severity="error", markup=False)
            self._reload()
            return
        self.app.push_screen(SkillDetails("技能候选 · 生成快照", result))

    def action_review(self, decision: str) -> None:
        if not self.items:
            return
        item = self.items[self.index]
        if not isinstance(item, PendingReview):
            return
        verb = "采纳" if decision == "accept" else "拒绝"

        async def confirm(approved: bool | None) -> None:
            if not approved:
                return
            try:
                await self.chat.learn(
                    parse_learn(f"/learn review {decision} {item.code}")
                )
                self.notify(f"已{verb}提案，未生成草稿或发布版本")
            except TURN_ERRORS as exc:
                self.notify(str(exc), severity="error", markup=False)
            self._reload()

        self.app.push_screen(
            SkillDetails("确认审核决定", item.details, f"{verb}这项提案？"), confirm
        )


class SkillPanel(ModalScreen[str | None]):
    BINDINGS: ClassVar = [
        ("escape", "back", "返回"),
        ("slash", "search", "搜索"),
        ("h", "inspect('history')", "历史"),
        ("v", "inspect('show')", "预览"),
        ("f", "inspect('diff')", "差异"),
        ("r", "inspect('rollback')", "回滚"),
        ("e", "inspect('enable')", "启用"),
        ("d", "inspect('disable')", "停用"),
    ]

    def __init__(self, chat: Conversation, entries: list[SkillEntry], query: str = ""):
        super().__init__()
        self.chat = chat
        self.mode = chat.skill_mode
        self.items = entries
        self.entries: list[SkillEntry] = []
        self.selected: SkillEntry | None = None
        self.versions: list[int] = []
        self.heading = Static(markup=False, classes="title")
        self.search = Input(
            query, placeholder="/ 搜索名称、别名、分类或来源", id="skill-search"
        )
        self.options = OptionList(markup=False)
        self.hint = Static(markup=False, classes="hint")

    def compose(self) -> ComposeResult:
        with Vertical(classes="panel"):
            yield self.heading
            yield self.search
            yield self.options
            yield self.hint

    def on_mount(self) -> None:
        self._list()
        self.options.focus()

    def _list(self) -> None:
        self.selected = None
        self.search.display = True
        self.entries = [
            e for e in self.items if management.matches(e.item, self.search.value)
        ]
        self.heading.update(f"技能库 · {len(self.entries)} 项 · {self.mode}")
        self.options.clear_options().add_options(e.label for e in self.entries)
        self.options.highlighted = 0 if self.entries else None
        choose = "本次已关闭技能" if self.mode == "off" else "Enter 填入"
        if not self.entries:
            self.hint.update(
                "暂无匹配项 · / 搜索 · Esc 返回\n用 /skills install 来源 导入"
            )
        else:
            self.hint.update(f"{choose}  V 预览  H 历史  E 启用  D 停用  Esc 返回")

    def _history(self, entry: SkillEntry, rows: list[tuple[int, str]]) -> None:
        self.selected = entry
        self.versions = [v for v, _ in rows]
        self.search.display = False
        self.heading.update(f"{entry.item.ref} · 版本历史")
        self.options.clear_options().add_options(text for _, text in rows)
        self.options.highlighted = 0
        self.hint.update("Enter 预览   F 与当前版比较   R 回滚   Esc 返回")

    def on_input_changed(self) -> None:
        if not self.selected:
            self._list()

    def on_input_submitted(self) -> None:
        self.options.focus()

    def action_search(self) -> None:
        if not self.selected:
            self.search.focus()

    def action_back(self) -> None:
        if self.search.has_focus:
            self.options.focus()
        elif self.selected:
            index = self.entries.index(self.selected)
            self._list()
            self.options.highlighted = index
        else:
            self.dismiss()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if self.selected:
            self.action_inspect("show")
            return
        entry = self.entries[event.option_index]
        if self.mode == "off":
            return
        if entry.problem or not entry.item.enabled:
            self.notify(entry.label, severity="warning", markup=False)
            return
        self.dismiss(entry.item.ref)

    def action_inspect(self, action: str) -> None:
        index = self.options.highlighted
        if index is None or self.search.has_focus:
            return
        entry = self.selected or self.entries[index]
        item = entry.item
        ref, current = item.ref, item.version
        target = self.versions[index] if self.selected else current
        if self.selected and action in {"history", "enable", "disable"}:
            return
        try:
            with open_registry(self.chat.home) as registry:
                if registry.get(ref) != item:
                    raise ValueError("技能状态已变化，请重新打开面板")
                if action == "history":
                    rows = management.history(registry, ref)
                    self._history(entry, rows)
                    return
                if action in {"diff", "rollback"}:
                    if not self.selected:
                        target = current - 1
                    if not 1 <= target < current:
                        raise ValueError("请在历史中选择早于当前版本的快照")
                    if action == "rollback" and item.origin == "bundled":
                        raise ValueError("随附技能只读，不能回滚")
                    versions = (
                        (current, target) if action == "rollback" else (target, current)
                    )
                    text = management.diff(registry, ref, *versions)
                else:
                    text = management.show(registry, ref, target)
        except TURN_ERRORS as exc:
            self.notify(str(exc), severity="error", markup=False)
            return

        scope = "当前项目" if item.workspace else "所有项目"
        questions = {
            "enable": f"启用 v{current}（{scope}）？",
            "disable": f"停用 v{current}（{scope}）？",
            "rollback": f"将 v{current} 回滚至 v{target} 并生成停用的新版本（{scope}）？",
        }
        dialog = SkillDetails(ref, text, questions.get(action, ""))
        if not dialog.question:
            self.app.push_screen(dialog)
            return

        def decide(approved: bool | None) -> None:
            if approved:
                try:
                    with open_registry(self.chat.home) as registry:
                        result = management.change(
                            registry, action, ref, current, target
                        )
                    self.notify(result, markup=False)
                except TURN_ERRORS as exc:
                    self.notify(str(exc), severity="error", markup=False)
            self.dismiss()

        self.app.push_screen(dialog, decide)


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
    BINDINGS: ClassVar = [
        ("escape,n", "reject", "拒绝"),
        ("y", "allow", "允许一次"),
        ("up", "pick('deny')", "拒绝"),
        ("down", "pick('allow')", "允许一次"),
        ("pageup", "details('up')", "上页"),
        ("pagedown", "details('down')", "下页"),
    ]

    def __init__(self, call: ToolCall, home: Path | None = None):
        super().__init__()
        self.call = call
        self.home = home

    def compose(self) -> ComposeResult:
        with Vertical(classes="panel"):
            title = approval_question(self.call)
            yield Static(title, markup=False, classes="title")
            with VerticalScroll():
                yield Static(
                    tool_arguments(self.call, approval_home=self.home), markup=False
                )
            yield Button("1. 拒绝          N", id="deny", compact=True)
            yield Button("2. 仅本次允许    Y", id="allow", compact=True)
            yield Static("↑↓ 选择   Enter 确认   Esc 取消", classes="hint")

    def on_mount(self) -> None:
        self.query_one("#deny").focus()

    def action_pick(self, choice: str) -> None:
        self.query_one("#" + choice).focus()

    def action_details(self, direction: str) -> None:
        details = self.query_one(VerticalScroll)
        if direction == "up":
            details.scroll_page_up(animate=False)
        else:
            details.scroll_page_down(animate=False)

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
        ("7", "page(7)", "情境"),
        ("left", "move(-1)", "上条"),
        ("right", "move(1)", "下条"),
        ("e", "choose('align')", "实体类型"),
        ("u", "choose('update')", "更新"),
        ("c", "choose('correct')", "纠错"),
        ("t", "next_target", "切换目标"),
        ("y", "decide(True)", "批准"),
        ("n", "decide(False)", "拒绝"),
        ("escape", "dismiss", "返回"),
    ]

    def __init__(self, chat: Conversation):
        super().__init__()
        self.chat = chat
        self.summaries = chat.memory_policy().summaries
        self.page = 1
        self.index = 0
        self.candidate_id: str | None = None
        self.targets: tuple[tuple[str, int], ...] = ()
        self.target_index = 0
        self.choice: str | None = None
        self.body = Static(markup=False)
        self.caption = Static(markup=False, classes="title")
        self.actions = Horizontal(id="decisions")

    def compose(self) -> ComposeResult:
        with Vertical(classes="panel"):
            yield Static(
                "1 长期索引   2 会话摘要   3 当前会话   4 手写笔记"
                if self.summaries
                else "1待处理 2情境 3摘要 4关联 5画像 6复核 7总览",
                classes="tabs",
            )
            yield self.caption
            with VerticalScroll():
                yield self.body
            with self.actions:
                yield Button("拒绝 (N)", id="deny")
                yield Button("批准 (Y)", id="allow")
            yield Static("← → 切换    ↑ ↓ 滚动    Esc 返回", classes="hint")

    async def on_mount(self) -> None:
        await self.action_page(1, initial=True)

    async def action_page(self, page: int, *, initial: bool = False) -> None:
        if self.summaries:
            await self._summary_page(page)
            return
        if self.page != page:
            self.index = 0
        self.page = page
        self.candidate_id = None
        self.targets = ()
        self.target_index = 0
        self.choice = None
        self.required_action = None
        self.can_align = False
        self.query_one("#allow", Button).label = "批准 (Y)"
        self.caption.update(
            (
                "待审核候选",
                "L0 会话情境",
                "当前会话摘要",
                "L1 跨会话线索",
                "L2 用户画像",
                "待复核记忆",
                "记忆总览",
            )[page - 1]
        )
        self.query_one("#allow", Button).disabled = False
        try:
            if page == 1:
                queue = await asyncio.to_thread(self.chat.candidates)
                if initial and not queue:
                    await self.action_page(2)
                    return
                if queue:
                    self.index %= len(queue)
                    item = queue[self.index]
                    self.candidate_id = item.id
                    if item.stale or item.requires_choice:
                        self.query_one("#allow", Button).disabled = True
                        if not item.stale:
                            self.targets = item.decision.versions
                    label = "待审核候选"
                    self.caption.update(f"{label}   {self.index + 1} / {len(queue)}")
                    text = item.details(show_ids=False)
                    if not item.stale and item.can_align:
                        self.can_align = True
                        text = "E 选择建议的实体类型 · Y 确认\n" + text
                    if self.targets:
                        self.required_action = item.action
                        actions = "U 更新" if item.action == "update" else "C 纠错"
                        switch = " · T 切换目标" if len(self.targets) > 1 else ""
                        text = f"{actions}{switch} · Y 确认\n" + text
                        self._show_target()
                else:
                    text = "暂无待审核候选"
            elif page in (2, 4, 7):
                text = await asyncio.to_thread(
                    self.chat.session_details,
                    {2: "episodes", 4: "connections", 7: "overview"}[page],
                    show_ids=False,
                )
                if page == 7:
                    text += (
                        "\n\n/memory changes 查看最近自动保存 · /memory undo 撤销整批"
                        "\n/memory dismiss 停用上轮推断 · /memory restore 恢复推断"
                    )
            elif page == 3:
                text = self.chat.summary()
            elif page == 6:
                text = self.chat.stale_details(show_ids=False)
            else:
                items = await asyncio.to_thread(self.chat.profile_items)
                if items:
                    self.index %= len(items)
                    profile = items[self.index]
                    self.caption.update(
                        f"L2 用户画像   {self.index + 1} / {len(items)}"
                    )
                    text = profile.describe(show_ids=False)
                    if profile.status in (
                        "inferred",
                        "supported",
                        "confirmed",
                        "updated",
                    ):
                        self.candidate_id = profile.id
                        self.query_one("#allow", Button).disabled = profile.status in (
                            "confirmed",
                            "updated",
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

    async def _summary_page(self, page: int) -> None:
        if not 1 <= page <= 4:
            return
        self.page = page
        self.actions.display = False
        self.caption.update(("长期索引", "近期摘要", "当前会话", "手写笔记")[page - 1])
        try:
            if page == 3:
                text = await asyncio.to_thread(self.chat.summary)
            else:
                text = await asyncio.to_thread(
                    self.chat.session_details,
                    {1: "index", 2: "episodes", 4: "notes"}[page],
                    show_ids=False,
                )
        except TURN_ERRORS as exc:
            text = str(exc)
        self.body.update(text)
        scroll = self.query_one(VerticalScroll)
        scroll.scroll_home(animate=False)
        scroll.focus()

    async def action_move(self, step: int) -> None:
        if self.summaries:
            await self.action_page(1 + (self.page + step - 1) % 4)
        elif self.page in (1, 5):
            self.index += step
            await self.action_page(self.page)

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        await self.action_decide(event.button.id == "allow")

    def _show_target(self) -> None:
        self.caption.update(
            f"选择旧记忆   {self.target_index + 1} / {len(self.targets)}"
        )
        button = self.query_one("#allow", Button)
        button.disabled = self.choice is None
        button.label = {"update": "确认更新 (Y)", "correct": "确认纠错 (Y)"}.get(
            self.choice, "选择操作"
        )

    def action_next_target(self) -> None:
        if self.targets:
            self.target_index = (self.target_index + 1) % len(self.targets)
            self.choice = None
            self._show_target()

    def action_choose(self, action: str) -> None:
        if self.summaries:
            return
        if action == "align":
            if self.can_align:
                self.choice = None if self.choice == "align" else "align"
                self.query_one("#allow", Button).label = (
                    "调整并批准 (Y)" if self.choice else "批准 (Y)"
                )
            return
        if self.targets and self.required_action in (None, action):
            self.choice = action
            self._show_target()

    async def action_decide(self, approve: bool) -> None:
        if self.candidate_id is None or (
            approve and self.query_one("#allow", Button).disabled
        ):
            return
        try:
            if self.page == 5:
                message = self.chat.profile_review(self.candidate_id, approve=approve)
            elif approve and self.choice == "align":
                message = self.chat.review(
                    self.candidate_id, approve=True, action="align"
                )
            elif approve and self.choice:
                key, version = self.targets[self.target_index]
                message = self.chat.review(
                    self.candidate_id,
                    approve=True,
                    action=self.choice,
                    target_memory_id=key,
                    target_version=version,
                )
            else:
                message = self.chat.review(self.candidate_id, approve=approve)
        except TURN_ERRORS as exc:
            self.notify(str(exc), severity="warning")
        else:
            self.notify("已保存记忆" if self.page == 1 and approve else message)
        await self.action_page(self.page)
