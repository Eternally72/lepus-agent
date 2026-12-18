import argparse
from pathlib import Path
from typing import ClassVar

from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.message import Message
from textual.widgets import Button, Footer, Static, TextArea
from textual.worker import Worker, WorkerState

from lepus_agent.application.runtime import open_registry
from lepus_agent.events import RunEvent
from lepus_agent.skills import InstallDeclined, SkillPreview
from lepus_agent.skills.commands import READ_ONLY, execute, parse_slash
from lepus_agent.skills.engine import split_selector
from lepus_agent.skills.learn_commands import parse_learn
from lepus_agent.skills.learning import show_draft
from lepus_agent.skills.maintenance import ACTIONS
from lepus_agent.skills.patches import show_patch
from lepus_agent.skills.proposals import proposals
from lepus_agent.skills.releases import ReleasePreview
from lepus_agent.skills.updates import pending_update
from lepus_agent.storage.database import STATE_FILE
from lepus_agent.terminal import (
    TURN_ERRORS,
    Conversation,
    describe_event,
    render_answer,
)
from lepus_agent.tools import ToolCall

from .dialogs import (
    Approval,
    MemoryPanel,
    ProposalPanel,
    Sessions,
    SkillDetails,
    SkillPanel,
    SkillReview,
    ToolDetails,
)

LOGO = r"""
 (\_/)    █    █▀▀  █▀█  █ █  █▀▀
 (•.•)    █    █▀▀  █▀▀  █ █  ▀▀█
 /   \    ▀▀▀  ▀▀▀  ▀    ▀▀▀  ▀▀▀
"""


class Composer(TextArea):
    class Submitted(Message):
        pass

    def on_key(self, event: events.Key) -> None:
        if event.key in ("enter", "shift+enter", "ctrl+j"):
            event.stop()
            event.prevent_default()
            if event.key == "enter":
                self.post_message(self.Submitted())
            else:
                self.insert("\n")


class LepusApp(App[None]):
    TITLE = "Lepus"
    CSS_PATH = "lepus.tcss"
    ENABLE_COMMAND_PALETTE = False
    VERTICAL_BREAKPOINTS: ClassVar = [(0, "compact"), (19, "regular")]
    BINDINGS: ClassVar = [
        Binding("ctrl+n", "new", "新会话", priority=True),
        Binding("ctrl+s", "sessions", "会话", priority=True),
        Binding("ctrl+t", "tools", "工具", priority=True),
        Binding("ctrl+k", "skills", "技能", priority=True),
        Binding("ctrl+p", "proposals", "提案", priority=True),
        Binding("ctrl+r", "memory", "记忆", priority=True),
        Binding("escape", "cancel", "中断"),
        Binding("ctrl+q", "quit", "退出", priority=True),
        Binding("pageup", "scroll_up", show=False, priority=True),
        Binding("pagedown", "scroll_down", show=False, priority=True),
    ]

    def __init__(self, chat: Conversation):
        super().__init__()
        self.chat = chat
        self.turn: Worker | None = None
        self._answered = False
        self.transcript = VerticalScroll(id="messages")
        self.editor = Composer(
            placeholder="输入问题…", id="prompt", highlight_cursor_line=False
        )
        self.status = Static(markup=False, id="status")
        self.session_label = Static(markup=False, id="session")
        self.review_label = Static(markup=False, id="review-count")
        self.model_label = Static(markup=False, id="model")
        self.send_button = Button("发送 ↵", id="send")

    def compose(self) -> ComposeResult:
        with Horizontal(id="top"):
            yield Static("LEPUS", id="brand")
            yield self.session_label
            yield self.review_label
            yield self.model_label
        yield self.transcript
        yield self.status
        with Horizontal(id="compose"):
            yield self.editor
            yield self.send_button
        yield Footer()

    async def on_mount(self) -> None:
        await self._render_session()

    def on_unmount(self) -> None:
        self.chat.maintenance.cancel()

    def _idle(self) -> None:
        self.chat.maintenance.schedule()
        self.model_label.update(self.chat.model)
        self._review_count()
        if self.chat.configuration_error:
            self.status.update(f"{self.chat.configuration_error} · 保存后重新发送")
        else:
            self.status.update(
                f"Enter 发送   Ctrl+J 换行   ·   {self.chat.memory_status}"
            )
        self.send_button.label = "发送 ↵"
        self.refresh_bindings()
        self.editor.focus()

    def _review_count(self) -> None:
        try:
            if not self.chat.learning_policy().observing:
                self.review_label.update("")
                return
            count = 0
            if (self.chat.home / STATE_FILE).is_file():
                with open_registry(self.chat.home) as registry:
                    count = len(proposals(registry, pending_only=True))
            self.review_label.update(f"待审 {count} · Ctrl+P")
        except TURN_ERRORS:
            self.review_label.update("待审 ? · Ctrl+P")

    async def _render_session(self) -> None:
        self.session_label.update(self.chat.session_id)
        await self.transcript.remove_children()
        if self.chat.history:
            for role, content in self.chat.history:
                await self._append(role, content)
        else:
            await self.transcript.mount(
                Static(
                    f"{LOGO}\n{Path.cwd().name.center(34)}", id="welcome", markup=False
                )
            )
        self.editor.load_text("")
        self._idle()

    async def _append(self, role: str, text: str) -> None:
        if role == "assistant":
            await self.transcript.mount(
                Static("Lepus", classes="author"),
                Static(render_answer(text), classes="assistant"),
            )
        else:
            await self.transcript.mount(Static(text, markup=False, classes=role))
        self.call_after_refresh(self.transcript.scroll_end, animate=False)

    def on_composer_submitted(self) -> None:
        self._send()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button is self.send_button:
            if self.turn is not None:
                self.action_cancel()
            else:
                self._send()

    def _send(self) -> None:
        prompt = self.editor.text.strip()
        if not prompt or self.turn is not None:
            return
        command = prompt.split(maxsplit=1)[0]
        inspecting = command in {"/skill", "/skills", "/learn"}
        if inspecting:
            try:
                args = (
                    parse_learn(prompt) if command == "/learn" else parse_slash(prompt)
                )
            except ValueError as exc:
                self.status.update(str(exc))
                return
            if args.action == "list":
                self.editor.load_text("")
                self.action_skills(args.query, include_disabled=prompt != "/skills")
                return
            if args.action == "learn" and args.operation == "review":
                self.editor.load_text("")
                self.action_proposals()
                return
            if args.action not in READ_ONLY | {
                *ACTIONS,
                "install",
                "update",
                "apply",
                "discard",
                "learn",
            }:
                self.status.update(
                    "按 Ctrl+K 管理技能，扫描托管目录请运行 lepus-skill scan"
                )
                return
            self.status.update(
                "正在处理技能学习请求…" if args.action == "learn" else "正在查看技能…"
            )
            task = self._inspect_skill(prompt, args)
        else:
            self.status.update("正在准备对话…")
            task = self._respond(prompt)
        self.chat.maintenance.cancel()
        self.editor.load_text("")
        self.send_button.label = "中断"
        self._answered = False
        self.turn = self.run_worker(task, name="skills" if inspecting else "agent")
        self.refresh_bindings()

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
                    args, review=self._review_release, progress=self.status.update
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
        await self.transcript.query("#welcome").remove()
        await self._append("notice", result)

    async def _confirm(self, call: ToolCall) -> bool:
        return bool(await self.push_screen_wait(Approval(call)))

    def _on_event(self, event: RunEvent) -> None:
        summary = describe_event(event)
        if summary:
            self.status.update(summary)
        if event.kind == "memory.proposed":
            self.notify(f"{summary} · Ctrl+R 审核")
        elif event.kind in {"memory.extraction_failed", "skill.paused"}:
            self.notify(summary, severity="warning")

    def _show_answer(self, answer: str) -> None:
        self._answered = True
        self.call_later(self._append, "assistant", answer)

    async def _respond(self, prompt: str) -> None:
        await self.transcript.query("#welcome").remove()
        await self._append("user", prompt)
        try:
            await self.chat.send(
                prompt,
                self._confirm,
                self._on_event,
                self._review_install,
                on_answer=self._show_answer,
            )
        except TURN_ERRORS as exc:
            await self._append("error", str(exc))
            if not self.editor.text:
                self.editor.load_text(prompt)
            return

    async def on_worker_state_changed(self, event: Worker.StateChanged) -> None:
        if event.worker is not self.turn:
            return
        if event.state == WorkerState.CANCELLED:
            await self._append(
                "notice", "回答已保存，学习已中止" if self._answered else "本轮已中断"
            )
        if event.state in (
            WorkerState.SUCCESS,
            WorkerState.ERROR,
            WorkerState.CANCELLED,
        ):
            self.turn = None
            self._idle()

    def action_cancel(self) -> None:
        if self.turn is not None:
            self.turn.cancel()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if len(self.screen_stack) > 1 and action != "quit":
            return False
        if action == "cancel":
            return self.turn is not None
        if (
            action in {"new", "sessions", "tools", "memory", "skills", "proposals"}
            and self.turn is not None
        ):
            return None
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
        if session_id is None or session_id == self.chat.session_id:
            return
        try:
            self.chat.select(session_id)
        except TURN_ERRORS as exc:
            self.status.update(str(exc))
            return
        await self._render_session()

    def action_tools(self) -> None:
        try:
            self.push_screen(ToolDetails(self.chat.tool_details()))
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

    def action_scroll_up(self) -> None:
        self.transcript.scroll_page_up(animate=False)

    def action_scroll_down(self) -> None:
        self.transcript.scroll_page_down(animate=False)

    async def action_quit(self) -> None:
        if self.turn is not None:
            self.turn.cancel()
        self.exit()
