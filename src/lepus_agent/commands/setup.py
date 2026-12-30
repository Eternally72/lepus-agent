"""Shared setup for both terminals. Never source credentials from the workspace."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory

from dotenv import dotenv_values, set_key

from lepus_agent.commands.personal import prepare_home
from lepus_agent.config import (
    Settings,
    config_file,
    model_environment,
    profile_home,
    service_url,
)
from lepus_agent.provider import selection
from lepus_agent.storage.locks import exclusive_lock

BASE = "LEPUS_BASE_URL"
MODEL = "LEPUS_MODEL"
KEY = "LEPUS_API_KEY"
FIELDS = (BASE, MODEL, KEY)


def _revision(path: Path) -> tuple[int, ...] | None:
    try:
        status = path.lstat()
    except FileNotFoundError:
        return None
    return status.st_dev, status.st_ino, status.st_mtime_ns, status.st_size


class ModelSetup:
    """Snapshot editable fields, not the key. Recheck before replacing the file."""

    def __init__(self):
        self.path = config_file()
        self.revision = _revision(self.path)
        self.home = profile_home()
        self._active = selection.load(self.home).active
        values, error = model_environment(self.path)
        self.locked = {key for key in FIELDS if key in os.environ}
        self.base = (values.get(BASE) or "").strip()
        self.model = (values.get(MODEL) or "").strip()
        self.has_key = bool((values.get(KEY) or "").strip())
        invalid = [
            key
            for key in FIELDS
            if key in self.locked and not (values[key] or "").strip()
        ]
        try:
            self.base = service_url(self.base)
        except ValueError:
            if BASE in self.locked and self.base:
                invalid.append(BASE)
            self.base = ""
        self.error = (
            ("请先修正或取消环境变量 " + "、".join(invalid)) if invalid else error
        )
        if not self.model.isprintable():
            self.model = ""

    @property
    def plan_selected(self) -> bool:
        return self._active is not None

    @property
    def needed(self) -> bool:
        return (
            not self.plan_selected
            and not self.error
            and not (self.base and self.model and self.has_key)
        )

    def save(self, base: str, model: str, key: str) -> None:
        base = service_url(self.base if BASE in self.locked else base)
        model = (self.model if MODEL in self.locked else model).strip()
        key = "" if KEY in self.locked else key.strip()
        if not model or not model.isprintable():
            raise ValueError("请填写单行模型 ID")
        if not key and not self.has_key:
            raise ValueError("请填写 API Key")
        if KEY not in self.locked and not key and base != self.base:
            raise ValueError("服务地址已变更，请重新输入对应的 API Key")
        if key and (
            not key.isascii() or not key.isprintable() or any(c.isspace() for c in key)
        ):
            raise ValueError("API Key 需要是无空格的单行可打印 ASCII 文本")
        changes = {BASE: base, MODEL: model, KEY: key}
        changes = {k: v for k, v in changes.items() if k not in self.locked and v}
        if any("${" in val for val in changes.values()):
            raise ValueError("配置值不能包含变量插值表达式")
        if self.path != config_file() or self.home != profile_home():
            raise ValueError("资料目录已变更，请重新打开终端")
        if not changes:
            prepare_home(self.home)
            selection.select_api(self.home, expected=self._active)
            return
        with exclusive_lock(
            self.home, "model-setup", busy="其他终端正在保存，请稍后重试"
        ):
            if self.path.is_symlink():
                raise ValueError("请直接编辑配置文件，向导不写入符号链接")
            if _revision(self.path) != self.revision:
                raise ValueError("配置已被其他程序修改，请重新打开 /setup")
            # A temporary environment override must not leave a mismatched pair
            # on disk when the user starts a new shell.
            stored = dotenv_values(self.path)
            try:
                old_base = service_url(stored.get(BASE) or "")
            except ValueError:
                old_base = ""
            if old_base != base and (
                (KEY in self.locked and BASE in changes and stored.get(KEY))
                or (BASE in self.locked and KEY in changes)
            ):
                raise ValueError(
                    "服务地址和密钥来自不同配置，请先取消对应的环境变量，再用 /setup 一起修改"
                )
            with TemporaryDirectory(dir=self.path.parent, prefix=".env.") as folder:
                draft = Path(folder) / ".env"
                if self.revision is not None:
                    draft.write_bytes(self.path.read_bytes())
                for name, value in changes.items():
                    set_key(draft, name, value)
                draft.chmod(0o600)
                Settings.load(draft, terminal=True)
                prepare_home(self.home)
                with selection.edit(self.home) as prefs:
                    prefs.switch(self._active, None)
                    draft.replace(self.path)
