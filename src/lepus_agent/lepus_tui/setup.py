"""Edit a model connection without placing any credentials in the composer."""

from typing import ClassVar

from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Static

from lepus_agent.commands.models import setup_title
from lepus_agent.commands.setup import BASE, KEY, MODEL, ModelSetup


class SetupDialog(ModalScreen[bool | str]):
    BINDINGS: ClassVar = [("escape", "cancel", "稍后")]

    def __init__(self, form: ModelSetup):
        super().__init__()
        self.form = form
        self.url = Input(
            form.base,
            id="setup-url",
            placeholder="https://api.example.com/v1",
            disabled=BASE in form.locked,
        )
        self.model = Input(
            form.model,
            id="setup-model",
            placeholder="服务提供的模型 ID",
            disabled=MODEL in form.locked,
        )
        key_hint = "已设置，留空保留" if form.has_key else "输入时隐藏"
        self.key = Input(
            id="setup-key",
            password=True,
            placeholder=key_hint,
            disabled=KEY in form.locked,
        )
        self.fields = (self.url, self.model, self.key)

    def compose(self) -> ComposeResult:
        with Vertical(classes="panel"):
            yield Static("✦ Lepus   ·   模型配置", classes="title")
            yield Button(
                setup_title(),
                id="setup-subscription",
                compact=True,
                tooltip="使用订阅额度",
            )
            with VerticalScroll():
                yield Static("或使用 API Key  ·  由对应服务计费")
                for name, field in zip(("Base URL", "Model", "API Key"), self.fields):
                    suffix = "    由环境变量提供" if field.disabled else ""
                    yield Static(name + suffix, classes="field-label")
                    yield field
                yield Static(str(self.form.path), markup=False, classes="hint")
            yield Static("", id="setup-error", markup=False)
            with Horizontal(id="decisions"):
                yield Button("稍后  Esc", id="deny")
                yield Button(
                    "切换到 API ↵" if self.form.plan_selected else "保存 ↵",
                    id="allow",
                    variant="primary",
                )

    def on_mount(self) -> None:
        editable = [field for field in self.fields if not field.disabled]
        if editable:
            next((f for f in editable if not f.value), editable[0]).focus()

    def on_resize(self, event: events.Resize) -> None:
        self.set_class(event.size.height < 26, "short-form")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        for field in self.fields[self.fields.index(event.input) + 1 :]:
            if not field.disabled:
                field.focus()
                return
        self._save()

    def action_cancel(self) -> None:
        self.key.value = ""
        self.dismiss(False)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "setup-subscription":
            self.key.value = ""
            self.dismiss("login")
        elif event.button.id == "allow":
            self._save()
        else:
            self.action_cancel()

    def _save(self) -> None:
        try:
            self.form.save(self.url.value, self.model.value, self.key.value)
        except (ValueError, OSError) as exc:
            self.query_one("#setup-error", Static).update(str(exc))
            return
        self.key.value = ""
        self.dismiss(True)
