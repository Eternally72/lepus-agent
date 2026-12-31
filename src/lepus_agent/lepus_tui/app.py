import argparse
import asyncio
from collections.abc import Coroutine
from pathlib import Path
from typing import Any, ClassVar

from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import (
    Center,
    Horizontal,
    HorizontalGroup,
    Vertical,
    VerticalGroup,
    VerticalScroll,
)
from textual.theme import Theme
from textual.widgets import Button, Static, TextArea
from textual.worker import Worker, WorkerState

from lepus_agent.application.runtime import open_registry
from lepus_agent.commands.actions import TUI_SKILLS
from lepus_agent.commands.completion import Menu
from lepus_agent.commands.dispatch import describe, switch_session
from lepus_agent.commands.everyday import everyday
from lepus_agent.commands.links import Answer, search_output
from lepus_agent.commands.maintenance import INTERVAL
from lepus_agent.commands.models import manage_model
from lepus_agent.commands.personal import WELCOME, PersonalDocument, prepare_home
from lepus_agent.commands.presentation import HELP_HINT, one_line, shortcut_guide
from lepus_agent.commands.receipts import Receipt
from lepus_agent.commands.registry import Request, parse
from lepus_agent.commands.setup import ModelSetup
from lepus_agent.commands.welcome import WelcomeCard, model_label
from lepus_agent.events import RunEvent
from lepus_agent.schedules.commands import open_notice
from lepus_agent.skills import InstallDeclined, SkillPreview
from lepus_agent.skills.commands import execute, parse_slash
from lepus_agent.skills.engine import split_selector
from lepus_agent.skills.learn_commands import parse_learn
from lepus_agent.skills.learning import show_draft
from lepus_agent.skills.patches import show_patch
from lepus_agent.skills.proposals import proposals
from lepus_agent.skills.releases import ReleasePreview
from lepus_agent.skills.updates import pending_update
from lepus_agent.storage.database import STATE_FILE
from lepus_agent.tasks.commands import TaskRequest, task_command
from lepus_agent.tasks.snapshots import TaskPaused
from lepus_agent.terminal import (
    TURN_ERRORS,
    Conversation,
    describe_event,
    render_answer,
    sandbox_command,
)
from lepus_agent.tools import ToolCall

from .dialogs import (
    Approval,
    MemoryPanel,
    NoticePicker,
    ProposalPanel,
    Sessions,
    SkillDetails,
    SkillPanel,
    SkillReview,
    ToolDetails,
)
from .help import CommandHelp
from .models import ModelPrompts, usage_link
from .personal import PersonalEditor
from .setup import SetupDialog
from .streaming import LiveTurn
from .surface import Composer, HintBar, Status, ToolLine, Welcome
from .themes import (
    LABELS,
    THEMES,
    ThemePicker,
    code_theme,
    load_theme,
    markdown_theme,
    save_theme,
)


class LepusApp(App[None]):
    TITLE = "Lepus"
    CSS_PATH = "lepus.tcss"
    ENABLE_COMMAND_PALETTE = False
    HORIZONTAL_BREAKPOINTS: ClassVar = [(0, "narrow"), (72, "wide")]
    VERTICAL_BREAKPOINTS: ClassVar = [(0, "compact"), (19, "regular")]
    BINDINGS: ClassVar = [
        Binding("f1", "guide", "快捷键", show=False, priority=True),
        Binding("f2", "appearance", "主题", show=False, priority=True),
        Binding("ctrl+j", "newline", "换行", priority=True),
        Binding("ctrl+n", "new", "新建", priority=True),
        Binding("ctrl+s", "sessions", "会话", priority=True),
        Binding("ctrl+o", "excerpt", "工具摘录", priority=True),
        Binding("ctrl+t", "tools", "工具", priority=True),
        Binding("ctrl+k", "skills", "技能", priority=True),
        Binding("ctrl+p", "proposals", "提案", priority=True),
        Binding("ctrl+r", "memory", "记忆", priority=True),
        Binding("escape", "cancel", "中断", key_display="Esc"),
        Binding("ctrl+q", "quit", "退出", priority=True),
        Binding("ctrl+home", "first", "开头", show=False, priority=True),
        Binding("ctrl+end", "latest", "最新", show=False, priority=True),
        Binding("pageup", "scroll_up", show=False, priority=True),
        Binding("pagedown", "scroll_down", show=False, priority=True),
    ]

    def __init__(self, chat: Conversation):
        super().__init__()
        self.chat = chat
        for theme in THEMES.values():
            self.register_theme(theme)
        self.theme = load_theme(chat.home)
        self.hints = HintBar(id="hints")
        self.keys_button = Button(HELP_HINT, id="keys", compact=True)
        self.inbox_button = Button(
            "未读", id="inbox", tooltip="打开收件箱 · /inbox", compact=True
        )
        self.theme_button = Button(
            "F2 主题", id="theme", tooltip="切换主题", compact=True
        )
        self.turn: Worker | None = None
        self._answered = False
        self.thread = VerticalGroup(id="thread")
        self.transcript = VerticalScroll(self.thread, id="messages")
        self.welcome: Welcome | None = None
        self.editor = Composer(
            Menu("tui", chat.home, chat.skill_activation),
            id="prompt",
            highlight_cursor_line=False,
        )
        self.status = Status(markup=False, id="status")
        self.model_label = Button(
            "/model 切换", id="current-model", tooltip="切换模型 · /model", compact=True
        )
        self.plan_usage = Static(id="plan-usage")
        self.latest_button = Button(
            "↓ 回到最新", id="latest", compact=True, tooltip="Ctrl+End 回到最新消息"
        )
        self.guide = VerticalScroll(Static(id="key-reference"), id="guide")
        self.guide.display = False
        self.session_label = Static(markup=False, id="session")
        self.review_label = Static(markup=False, id="review-count")
        self.review_label.tooltip = "Ctrl+P 审核技能提案"
        self.send_button = Button(
            "❯", id="send", compact=True, tooltip="Enter 发送，Ctrl+J 换行"
        )
        # Compact buttons still reserve a cell on each side of their label.
        self.send_button.styles.line_pad = 0

    def compose(self) -> ComposeResult:
        with Center(id="reader"), Vertical(id="conversation"):
            yield self.transcript
            yield self.status
            with Horizontal(id="compose"):
                yield self.send_button
                yield self.editor
            yield self.editor.suggestions
            yield self.guide
            with self.hints:
                yield self.keys_button
                yield Button("/ 命令", id="slash", compact=True)
                yield Button("Ctrl+S 会话", id="sessions", compact=True)
                yield self.theme_button
                yield self.session_label
                yield self.review_label
                yield self.inbox_button
                yield self.model_label
                yield self.plan_usage
                yield self.latest_button

    def on_resize(self, event: events.Resize) -> None:
        self.editor.suggestions.paint_menu(event.size)
        self.call_after_refresh(self._position_changed)
        if self.guide.display:
            self.call_after_refresh(self._paint_guide)

    async def on_mount(self) -> None:
        self.console.push_theme(markdown_theme(self.current_theme))
        self.theme_changed_signal.subscribe(self, self._restyle)
        self.editor.cursor_blink = False
        self.watch(self.transcript, "scroll_y", self._position_changed)
        self.watch(self.transcript, "virtual_size", self._position_changed)
        if self.animation_level == "full":
            self.set_interval(0.125, self._advance_frame)
        await self._render_session()
        if self.chat.settings is None:
            self._setup(first_run=True)
        else:
            try:
                prepare_home(self.chat.home)
            except TURN_ERRORS as exc:
                self.status.update(str(exc))
                return
            self._check_memory()
        self.set_interval(INTERVAL, self._check_memory)
        self.set_interval(30, self._refresh_inbox)

    def _setup(self, *, first_run: bool = False) -> None:
        try:
            form = ModelSetup()
        except (ValueError, OSError) as exc:
            self.status.update(str(exc))
            return
        if form.home != self.chat.home:
            raise ValueError("资料目录已变更，请重新打开终端")
        if form.error:
            self.status.update(form.error)
            return
        if first_run and not form.needed:
            return

        def finish(saved: bool | str) -> None:
            if saved == "login":
                self.call_later(self._start_model, parse("/login", "tui"))
                return
            self.chat.reload_settings()
            self._idle()
            if saved:
                self.notify(WELCOME, title="模型配置已保存", markup=False)

        self.push_screen(SetupDialog(form), finish)

    def _start_model(self, request: Request) -> None:
        self.status.update("正在处理模型设置…")
        self._start_job(self._manage_model(request), "model")

    def _start_job(self, job: Coroutine[Any, Any, None], name: str) -> None:
        self.chat.maintenance.cancel()
        self._hide_guide()
        self.theme_button.disabled = True
        self.send_button.label = "■"
        self.hints.add_class("working")
        self.keys_button.label = "Esc 中断"
        self.hints.fit()
        self.send_button.tooltip = "Esc 中断"
        self._answered = False
        self.turn = self.run_worker(job, name=name)
        self.refresh_bindings()

    async def _manage_model(self, request: Request) -> None:
        try:
            result = await manage_model(self.chat.home, request, ModelPrompts(self))
            if result:
                self.notify(result, title="模型设置", markup=False)
        except TURN_ERRORS as exc:
            self.chat.reload_settings()
            await ModelPrompts(self).choose(
                f"模型设置未完成\n{exc}\n当前模型 · {one_line(self.chat.model)}",
                ["返回"],
            )
        finally:
            self.chat.reload_settings()

    def _check_memory(self) -> None:
        self.run_worker(
            self.chat.memory_jobs.check(),
            name="memory_check",
            group="memory_background",
        )

    def _advance_frame(self) -> None:
        # A queued timer tick can run after Textual removes the last screen.
        if (
            not self.screen_stack
            or not self.app_focus
            or self.focused is not self.editor
        ):
            return
        self.editor.advance()
        self.status.advance()
        if (
            self.editor.pulse % 4 == 0
            and not self.editor.text
            and self.welcome is not None
            and not self.chat.history
            and self.turn is None
        ):
            self.welcome.advance()

    def _restyle(self, theme: Theme) -> None:
        self.editor.suggestions.paint_menu()
        self.theme_button.tooltip = f"切换主题 · {LABELS[theme.name]}"
        self.console.pop_theme()
        self.console.push_theme(markdown_theme(theme))
        for reply in self.transcript.query(Static).filter(".assistant"):
            if isinstance(reply.content, Answer):
                reply.content.code_theme = code_theme(theme)
            reply.refresh()

    def action_newline(self) -> None:
        self.editor.focus()
        self.editor.insert("\n")

    def action_appearance(self) -> None:
        previous = self.theme

        def finish(name: str | None) -> None:
            self.theme = name or previous
            self.editor.focus()
            if name is not None:
                try:
                    save_theme(self.chat.home, name)
                except OSError:
                    self.notify("无法保存主题，本次仍可使用", severity="warning")

        self.push_screen(ThemePicker(previous), finish)

    async def on_unmount(self) -> None:
        self.chat.memory_jobs.stop()
        self.chat.maintenance.cancel()
        await self.chat.close()

    def _idle(self) -> None:
        self.chat.maintenance.schedule()
        self._refresh_model()
        self._position_changed()
        self._review_count()
        self._refresh_inbox()
        if self.chat.settings is None:
            self.status.update(f"{self.chat.configuration_error} · /setup 配置")
        else:
            self.status.update("")
        self.theme_button.disabled = False
        self.editor.set_prompts(self.chat.history)
        self.hints.remove_class("working")
        self.keys_button.label = HELP_HINT
        self.hints.fit()
        self.send_button.tooltip = "Enter 发送，Ctrl+J 换行"
        self.send_button.label = "❯"
        self.refresh_bindings()
        self.editor.focus()

    def _refresh_inbox(self) -> None:
        if self.turn is not None:
            return
        count = len(self.chat.unread_notices())
        self.hints.set_class(bool(count), "unread")
        if count:
            self.inbox_button.label = f"未读 {count}" if count <= 20 else "未读 20+"
        self.hints.fit()

    async def _open_inbox(self) -> None:
        if notices := self.chat.unread_notices():
            number = await self.push_screen_wait(NoticePicker(notices[:20]))
            if number is not None:
                await self._schedule(f"/inbox {number}")

    def _review_count(self) -> None:
        try:
            if not self.chat.learning_policy().observing:
                self.review_label.update("")
                self.hints.remove_class("pending")
                return
            count = 0
            if (self.chat.home / STATE_FILE).is_file():
                with open_registry(self.chat.home) as registry:
                    count = len(proposals(registry, pending_only=True))
            self.review_label.update(f"待审 {count}")
            self.hints.set_class(count > 0, "pending")
        except TURN_ERRORS:
            self.review_label.update("审核暂不可用")
            self.hints.add_class("pending")
        finally:
            self.hints.fit()

    def _refresh_model(self) -> None:
        if self.welcome and self.welcome.card.model != model_label(self.chat):
            self.welcome.card = WelcomeCard.current(self.chat)
            self.welcome.paint()
        plan = self.chat.settings.subscription if self.chat.settings else None
        service = plan.provider if plan else None
        url = service.usage_url if service else None
        self.plan_usage.update(usage_link(url) if url else "")
        self.plan_usage.tooltip = (
            f"{service.name} 套餐用量 · /usage" if service and url else None
        )
        self.hints.set_class(bool(url), "plan")
        self.hints.set_class(not self.chat.settings, "hide-model")

    def _position_changed(self) -> None:
        reading = self.transcript.scroll_y < self.transcript.max_scroll_y
        self.hints.set_class(reading, "reading")
        # Avoid leaving a clipped fragment of the mark above the first message.
        intro = self.welcome
        if intro:
            intro.visible = self.transcript.scroll_y <= intro.virtual_region.y
        label = "/model 切换" if intro and intro.visible else model_label(self.chat)
        if label != str(self.model_label.label):
            self.model_label.label = Text(label)
        self.hints.fit()
        caption = ""
        if reading and self.size.width >= 60:
            for question in self.transcript.query(".user"):
                if question.region.y >= self.transcript.region.y:
                    break
                caption = " ".join(str(question.content).split())
        self.session_label.update(caption)

    async def _render_session(self) -> None:
        await self.thread.remove_children()
        self.welcome = None
        self._hide_guide()
        self.transcript.anchor()
        if self.chat.history:
            for i, (role, content) in enumerate(self.chat.history):
                await self._append(role, content, self.chat.receipts.get(i))
        else:
            self.welcome = Welcome(WelcomeCard.current(self.chat))
            await self.thread.mount(self.welcome)
        if self.turn is None:
            self.editor.load_text("")
            self._idle()

    async def _append(
        self, role: str, text: str, receipt: Receipt | None = None
    ) -> None:
        if role in {"user", "assistant"}:
            if receipt:
                await self.thread.mount(
                    *(ToolLine(part) for part in receipt.parts or (receipt,))
                )
            if role == "assistant":
                answer = render_answer(text, tui=True)
                answer.code_theme = code_theme(self.current_theme)
                body = Static(answer, classes="assistant")
                mark = "●"
            else:
                body = Static(text, markup=False, classes="user")
                mark = "❯"
            await self.thread.mount(
                HorizontalGroup(
                    Static(mark, classes="marker"),
                    body,
                    classes="question" if role == "user" else "reply",
                )
            )
        else:
            await self.thread.mount(Static(text, markup=False, classes=role))

    def on_click(self, event: events.Click) -> None:
        url = event.style.meta.get("lepus_url")
        if not url or self.turn is not None or len(self.screen_stack) > 1:
            return
        event.stop()
        self._start_job(self._open_link(url), "open-link")

    async def _open_link(self, url: str) -> None:
        try:
            result = await everyday(f"/open {url}", self.chat.overrides, self._confirm)
        except TURN_ERRORS as exc:
            result = str(exc)
        self.notify(result, markup=False)

    def on_composer_guide(self) -> None:
        self.action_guide()

    def _paint_guide(self) -> None:
        guide = shortcut_guide(max(1, self.guide.content_size.width - 1), tui=True)
        self.guide.query_one("#key-reference", Static).update(guide)

    def _hide_guide(self) -> None:
        if self.guide.display:
            self.guide.display = False
            self.editor.suggestions.suspended = False
            self.editor.suggestions.sync(self.editor)

    def action_guide(self) -> None:
        self.editor.focus()
        if self.guide.display:
            self._hide_guide()
        else:
            self.editor.suggestions.suspended = True
            self.editor.suggestions.display = False
            self.guide.display = True
            self.guide.scroll_home(animate=False)
            self.call_after_refresh(self._paint_guide)

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        if event.text_area is self.editor:
            self._hide_guide()

    async def on_composer_submitted(self) -> None:
        self._hide_guide()
        await self._send()

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button is self.keys_button:
            if self.turn is not None:
                self.action_cancel()
            else:
                self.action_guide()
        elif event.button.id == "slash":
            self._hide_guide()
            self.editor.focus()
            if not self.editor.text:
                self.editor.insert("/", maintain_selection_offset=False)
            if self.editor.text.startswith("/"):
                self.call_after_refresh(self.editor.suggestions.sync, self.editor)
            else:
                self.push_screen(CommandHelp())
        elif event.button.id == "latest":
            self.action_latest()
            self.editor.focus()
        elif event.button.id == "sessions":
            if self.turn is None:
                self.action_sessions()
        elif event.button is self.inbox_button:
            if self.turn is None:
                self._start_job(self._open_inbox(), "inbox")
        elif event.button is self.theme_button:
            if self.turn is None:
                self.action_appearance()
        elif event.button is self.model_label:
            if self.turn is None:
                self._start_model(parse("/model", "tui"))
        elif event.button is self.send_button:
            if self.turn is not None:
                self.action_cancel()
            else:
                await self._send()

    async def _local(self, request: Request) -> None:
        panel = {
            "/memory": self.action_memory,
            "/sessions": self.action_sessions,
            "/tools": self.action_tools,
        }.get(request.name)
        if request.name == "/help":
            guide = CommandHelp(request.argument)
            self.editor.load_text("")
            self.push_screen(guide)
        elif request.name == "/setup":
            self.editor.load_text("")
            self._setup()
        elif request.route == "model":
            self.editor.load_text("")
            self._start_model(request)
        elif target := request.edit_target:
            document = PersonalDocument(self.chat, target)
            self.editor.load_text("")

            def finish(changed: bool) -> None:
                if changed:
                    self.notify(
                        f"{document.title}已保存到 {document.path.name}", markup=False
                    )

            self.push_screen(PersonalEditor(document), finish)
        elif request.name == "/new" or (
            request.name == "/sessions" and request.argument
        ):
            switch_session(self.chat, request)
            await self._render_session()
        elif panel and not request.argument:
            self.editor.load_text("")
            panel()
        elif request.name == "/exit":
            await self.action_quit()
        else:
            if request.name in (
                "/memory",
                "/summary",
                "/history",
                "/episodes",
                "/profile",
            ):
                text = await asyncio.to_thread(describe, self.chat, request, "tui")
            else:
                text = describe(self.chat, request, "tui")
            self.editor.load_text("")
            title = "任务检查点" if request.name == "/tasks" else request.name
            if request.route == "report" and request.name != "/tasks":
                title = "运行诊断"
            heading = {
                "/home": "安装信息与资料目录",
                "/profile": "手写笔记与个人偏好",
            }.get(request.name, f"{title} · 当前项目")
            self.push_screen(SkillDetails(heading, text))

    async def _send(self) -> None:
        prompt = self.editor.text.strip()
        if not prompt or self.turn is not None:
            return
        try:
            request = parse(prompt, "tui")
            if request.command:
                self.editor.suggestions.menu.record(request.name)
            if request.route in {"local", "report", "model"}:
                await self._local(request)
                return
        except TURN_ERRORS as exc:
            self.status.update(str(exc))
            return
        prompt = request.text
        jobs = {
            "everyday": ("正在准备工具…", self._everyday),
            "consolidate": ("正在整理记忆…", self._consolidate),
            "workflow": ("正在处理本地工作流…", self._workflow),
            "plugin": ("正在处理本地插件…", self._plugin),
            "schedule": ("正在检查定时计划…", self._schedule),
            "task": ("正在检查任务…", self._task_command),
            "sandbox": ("正在检查沙箱…", self._sandbox),
        }
        if request.route in jobs:
            status, run = jobs[request.route]
            self.status.update(status)
            task = run(prompt)
        elif request.route == "skills":
            try:
                args = (
                    parse_learn(prompt)
                    if request.name == "/learn"
                    else parse_slash(prompt)
                )
            except ValueError as exc:
                self.status.update(str(exc))
                return
            if args.action == "list":
                self.editor.load_text("")
                self.action_skills(args.query, include_disabled=not args.enabled_only)
                return
            if args.action == "learn" and args.operation == "review":
                self.editor.load_text("")
                self.action_proposals()
                return
            if args.action not in TUI_SKILLS and args.action != "learn":
                self.status.update(
                    "按 Ctrl+K 管理技能，扫描托管目录请运行 lepus-skill scan"
                )
                return
            status = {
                "learn": "正在处理技能学习请求…",
                "index": "正在更新本地技能索引…",
            }
            self.status.update(status.get(args.action, "正在查看技能…"))
            task = self._inspect_skill(prompt, args)
        elif request.route == "prompt":
            self.status.update("正在准备对话…")
            task = self._respond(prompt)
        else:
            self.status.update("当前界面暂不支持此命令")
            return
        self.editor.load_text("")
        name = "agent" if request.route in {"task", "prompt"} else request.route
        self._start_job(task, name)

    async def _everyday(self, line: str) -> None:
        try:
            result = await everyday(line, self.chat.overrides, self._confirm)
        except TURN_ERRORS as exc:
            result = str(exc)
        if line.split(maxsplit=1)[0] == "/search":
            await self.thread.mount(
                Static(search_output(result, tui=True), classes="assistant")
            )
        else:
            await self._append("notice", result)

    async def _consolidate(self, _line: str) -> None:
        try:
            text = await self.chat.memory_jobs.run()
        except TURN_ERRORS as exc:
            text = str(exc)
        await self.push_screen_wait(SkillDetails("记忆整理 · 当前项目", text))

    async def _workflow(self, line: str) -> None:
        try:
            text = await self.chat.workflow_command(line)
        except TURN_ERRORS as exc:
            text = str(exc)
        await self.push_screen_wait(SkillDetails("工作流 · 当前项目", text))

    async def _plugin(self, line: str) -> None:
        try:
            text = await self.chat.plugin_command(line)
        except TURN_ERRORS as exc:
            text = str(exc)
        await self.push_screen_wait(SkillDetails("插件 · 当前项目", text))

    async def _schedule(self, line: str) -> None:
        def progress(message: str) -> None:
            self.status.update("Esc 停止调度 · " + message)

        words = line.split()
        review = None
        try:
            if (
                words[0] == "/inbox"
                and len(words) == 2
                and words[1].removeprefix("#").isdecimal()
            ):
                notice, text = open_notice(self.chat.home, Path.cwd(), words[1])
                if notice.run.status == "review":
                    review = notice.run.task_number
            else:
                text = await self.chat.schedule_command(line, progress)
        except TURN_ERRORS as exc:
            text = str(exc)
        title = {
            "/inbox": "收件箱",
            "/runtime": "运行状态",
            "/notify": "桌面通知",
            "/event": "本机事件",
        }.get(words[0], "定时计划")
        question = f"继续核对任务 #{review} 的具体操作？" if review else ""
        confirmed = await self.push_screen_wait(
            SkillDetails(f"{title} · 当前项目", text, question)
        )
        if review and confirmed:
            await self._task_command(f"/task resume {review}")

    async def _task_command(self, line: str) -> None:
        async def confirm(question: str, preview: str) -> bool:
            return bool(
                await self.push_screen_wait(
                    SkillDetails("核对任务 · 当前项目", preview, question)
                )
            )

        try:
            request = await task_command(self.chat.home, line, confirm)
        except TURN_ERRORS as exc:
            request = str(exc)
        if isinstance(request, str):
            await self.push_screen_wait(SkillDetails("长任务 · 当前项目", request))
        else:
            await self._respond(request.prompt, task=request)

    async def _sandbox(self, prompt: str) -> None:
        async def confirm(question: str, preview: str) -> bool:
            return bool(
                await self.push_screen_wait(
                    SkillDetails("沙箱变更 · 当前项目", preview, question)
                )
            )

        try:
            text = await sandbox_command(self.chat.home, prompt, confirm)
        except TURN_ERRORS as exc:
            text = str(exc)
        await self.push_screen_wait(SkillDetails("沙箱 · 当前项目", text))

    async def _review_install(self, preview: SkillPreview) -> bool:
        return bool(await self.push_screen_wait(SkillReview(preview, installing=True)))

    async def _review_release(self, proposal: ReleasePreview) -> bool:
        return bool(
            await self.push_screen_wait(
                SkillDetails(
                    "确认技能发布",
                    proposal.details,
                    f"发布 {proposal.target} v{proposal.version}（未启用）？",
                )
            )
        )

    async def _inspect_skill(self, prompt: str, args: argparse.Namespace) -> None:
        try:
            if args.action == "learn":
                if args.operation == "discard":
                    with open_registry(self.chat.home) as registry:
                        details = show_draft(registry, args.draft_id)
                    if not await self.push_screen_wait(
                        SkillDetails(
                            "技能草稿",
                            details,
                            f"删除草稿 #{args.draft_id} 和相关补丁？",
                        )
                    ):
                        return
                elif args.operation in {"approve", "reject"}:
                    approving = args.operation == "approve"
                    with open_registry(self.chat.home) as registry:
                        details = show_patch(
                            registry, args.patch_id, review=args.operation
                        )
                    verb = "批准但不发布" if approving else "拒绝"
                    if not await self.push_screen_wait(
                        SkillDetails(
                            "审核技能补丁", details, f"{verb}补丁 #{args.patch_id}？"
                        )
                    ):
                        return
                result = await self.chat.learn(
                    args,
                    review=self._review_release,
                    progress=self.status.update,
                    show_ids=False,
                )
                await self.push_screen_wait(SkillDetails("技能学习 · 当前项目", result))
                return
            if args.action in {"apply", "discard"}:
                with open_registry(self.chat.home) as registry:
                    details = pending_update(
                        registry, args.ref, update_id=args.update_id
                    )
                verb = "发布为停用版本" if args.action == "apply" else "取消这次更新"
                question = f"更新 #{args.update_id} · {verb}？"
                if not await self.push_screen_wait(
                    SkillDetails(args.ref, details, question)
                ):
                    return
            result = await execute(
                self.chat.home,
                args,
                review=self._review_install,
                overrides=self.chat.overrides,
                memory_options=self.chat.memory_options,
            )
            if isinstance(result, SkillPreview):
                await self.push_screen_wait(SkillReview(result))
                return
            if args.action not in {"install", "apply", "discard"}:
                await self.push_screen_wait(
                    SkillDetails(getattr(args, "ref", "技能库"), result)
                )
                return
        except InstallDeclined:
            return
        except TURN_ERRORS as exc:
            await self._append("error", str(exc))
            if not self.editor.text:
                self.editor.load_text(prompt)
            return
        await self._append("notice", result)

    async def _confirm(self, call: ToolCall) -> bool:
        return bool(await self.push_screen_wait(Approval(call, self.chat.home)))

    def _on_event(self, event: RunEvent) -> None:
        if event.kind == "model.started":
            summary = "正在思考…"
        elif event.kind == "tool.started":
            summary = "等待工具返回…"
        elif event.kind == "skill.paused":
            summary = "有技能收到负面反馈，已暂停自动批准的版本"
        else:
            summary = describe_event(event)
        if summary:
            if event.kind in {"model.started", "tool.started"}:
                self.status.waiting(summary)
            else:
                self.status.update(summary)
        if event.kind == "memory.proposed":
            self.notify(f"{summary} · Ctrl+R 审核")
        elif event.kind in {"memory.extraction_failed", "skill.paused"}:
            self.notify(summary, severity="warning")

    async def _respond(self, prompt: str, *, task: TaskRequest | None = None) -> None:
        live = LiveTurn(self.thread, self.status)

        def progress(event: RunEvent) -> None:
            live.event(event)
            self._on_event(event)

        def committed(answer: str) -> None:
            self._answered = True
            if number is not None:
                live.discard_draft()
                if (
                    self.chat.events
                    and self.chat.events[-1].session_id != self.chat.session_id
                ):
                    self.call_later(
                        self._append,
                        "notice",
                        f"计划任务 #{number} · /inbox all\n{answer}",
                    )
                else:
                    self.call_later(self._render_session)
            else:
                receipt = self.chat.receipts.get(len(self.chat.history) - 1)
                self.call_later(self._append, "assistant", answer, live.commit(receipt))

        number = task.resume if task else None
        if number is None:
            if self.welcome and self.size.height < 19:
                await self.welcome.remove()
                self.welcome = None
            self.transcript.anchor()
            await self._append("user", prompt)
        try:
            await self.chat.send(
                prompt,
                self._confirm,
                progress,
                self._review_install,
                on_delta=live.delta,
                on_tool_result=live.tool_result,
                on_answer=committed,
                interactive=True,
                resumable=task is not None,
                resume_number=number,
            )
        except TaskPaused as exc:
            await self._append("notice", str(exc))
        except TURN_ERRORS as exc:
            hint = " · /tasks 查看进度" if task else ""
            await self._append("error", str(exc) + hint)
            if not task and not self.editor.text:
                # A retry must still send literal slash text to the model.
                self.editor.load_text(
                    "/" + prompt if prompt.startswith("/") else prompt
                )
            return
        finally:
            live.discard_draft()

    async def on_worker_state_changed(self, event: Worker.StateChanged) -> None:
        if event.worker is not self.turn:
            return
        if event.state == WorkerState.CANCELLED:
            message = "回答已保存，学习已中止" if self._answered else "本轮已中断"
            if event.worker.name == "schedule":
                message = "已停止调度 · /schedule list 查看计划"
            if (
                event.worker.name == "agent"
                and self.chat.events
                and self.chat.events[-1].kind == "task.paused"
            ):
                message = "任务已暂停 · /tasks 查看进度"
            await self._append("notice", message)
        if event.state in (
            WorkerState.SUCCESS,
            WorkerState.ERROR,
            WorkerState.CANCELLED,
        ):
            self.turn = None
            self._idle()

    def action_cancel(self) -> None:
        if self.guide.display:
            self._hide_guide()
            return
        if self.turn is not None:
            self.turn.cancel()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if len(self.screen_stack) > 1 and action != "quit":
            return False
        if action == "cancel":
            return self.guide.display or self.turn is not None
        if action in {
            "guide",
            "new",
            "sessions",
            "tools",
            "memory",
            "skills",
            "proposals",
            "appearance",
        }:
            return self.turn is None
        return True

    async def action_new(self) -> None:
        self.chat.select()
        await self._render_session()

    def action_sessions(self) -> None:
        try:
            sessions = self.chat.sessions()
        except TURN_ERRORS as exc:
            self.status.update(str(exc))
            return
        self.push_screen(Sessions(sessions, self.chat.session_id), self._resume)

    async def _resume(self, session_id: str | None) -> None:
        self.editor.focus()
        if session_id is None or session_id == self.chat.session_id:
            return
        try:
            self.chat.select(session_id)
        except TURN_ERRORS as exc:
            self.status.update(str(exc))
            return
        await self._render_session()

    def action_excerpt(self) -> None:
        for row in reversed(list(self.transcript.query(ToolLine))):
            if row.receipt.result:
                row.toggle()
                self.call_after_refresh(row.scroll_visible, animate=False)
                return
        self.notify("本会话暂无可展开的工具摘录")

    def action_tools(self) -> None:
        try:
            self.push_screen(ToolDetails(self.chat.tool_details(show_ids=False)))
        except TURN_ERRORS as exc:
            self.status.update(str(exc))

    def action_memory(self) -> None:
        self.push_screen(MemoryPanel(self.chat), lambda _: self._review_count())

    def action_proposals(self) -> None:
        self.push_screen(ProposalPanel(self.chat), lambda _: self._review_count())

    def action_skills(self, query: str = "", *, include_disabled: bool = True) -> None:
        try:
            entries = self.chat.skill_entries(
                self._confirm, include_disabled=include_disabled
            )
            self.push_screen(SkillPanel(self.chat, entries, query), self._choose_skill)
        except TURN_ERRORS as exc:
            self.status.update(str(exc))

    def _choose_skill(self, ref: str | None) -> None:
        self._review_count()
        if ref is not None:
            _, task = split_selector(self.editor.text)
            self.editor.load_text(f"${ref} {task}")
            self.editor.move_cursor(self.editor.document.end)
        self.editor.focus()

    def action_first(self) -> None:
        self.transcript.release_anchor()
        self.transcript.scroll_home(animate=False)

    def action_latest(self) -> None:
        self.transcript.scroll_end(animate=False)

    def action_scroll_up(self) -> None:
        if self.guide.display:
            self.guide.scroll_page_up(animate=False)
        else:
            self.transcript.scroll_page_up(animate=False)

    def action_scroll_down(self) -> None:
        if self.guide.display:
            self.guide.scroll_page_down(animate=False)
        else:
            self.transcript.scroll_page_down(animate=False)

    async def action_quit(self) -> None:
        if self.turn is not None:
            self.turn.cancel()
        self.exit()
