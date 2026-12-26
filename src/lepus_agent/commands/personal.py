"""Local onboarding and editing for the two terminal interfaces."""

import os
import platform
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from lepus_agent import config
from lepus_agent.application.migrations import validate_home
from lepus_agent.core.prompt import DEFAULT_IDENTITY, IDENTITY_LIMIT
from lepus_agent.memory.notes import USER_FIELDS, USER_TEMPLATE, MemoryStore
from lepus_agent.storage.database import STATE_FILE
from lepus_agent.storage.markdown import markdown_lock, replace_markdown

if TYPE_CHECKING:
    from lepus_agent.terminal import Conversation

type EditTarget = Literal["user", "soul"]
USER_FILE, USER_LIMIT = MemoryStore.targets["user"]
MEMORY_FILE, _ = MemoryStore.targets["memory"]
WELCOME = "输入 /profile edit 填写个人偏好，/soul 调整助手风格，/home 查看资料目录。"
PRIVACY = "所有项目共用，内容可能发给模型。请勿填写密钥。"


def prepare_home(home: Path) -> None:
    """Fill missing files only, including when two terminals start together."""
    validate_home(home)
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    notes = home / "memories"
    notes.mkdir(mode=0o700, exist_ok=True)
    for path, text in (
        (home / "SOUL.md", DEFAULT_IDENTITY),
        (notes / USER_FILE, USER_TEMPLATE),
        (notes / MEMORY_FILE, ""),
    ):
        if path.is_file():
            continue
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            if not path.is_file() or path.is_symlink():
                raise ValueError(f"{path.name} 需要是普通文件") from None
        else:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                if text:
                    file.write(text + "\n")


def installation_info(home: Path) -> str:
    try:
        release = version("lepus-agent")
    except PackageNotFoundError:
        release = "未安装"
    mode = "源码运行" if config.PROJECT_ROOT else "安装版"
    return "\n".join(
        (
            f"Lepus Agent {release} · {mode} · Python {platform.python_version()}",
            f"资料目录    {home}",
            f"模型配置    {config.config_file()}   /setup",
            f"个人偏好    {home / 'memories' / USER_FILE}   /profile edit",
            f"助手风格    {home / 'SOUL.md'}   /soul",
            f"长期笔记    {home / 'memories' / MEMORY_FILE}",
            f"会话和记忆  {home / STATE_FILE}",
            f"程序源码    {Path(__file__).resolve().parents[1]}",
            f"当前工作区  {Path.cwd()}",
        )
    )


class PersonalDocument:
    """Hold a draft without locking the file while the user is typing."""

    def __init__(self, chat: Conversation, target: EditTarget):
        self.chat = chat
        self.target = target
        if target == "user":
            self.path = chat.home / "memories" / USER_FILE
            self.title = "个人偏好"
            self.hint = "写下称呼、语言和回答偏好。可按行填写，也可自由书写。"
            self.limit = USER_LIMIT
            default = USER_TEMPLATE
        else:
            self.path = chat.home / "SOUL.md"
            self.title = "助手风格"
            self.hint = "描述希望 Lepus 如何回答。清空后恢复默认风格。"
            self.limit = IDENTITY_LIMIT
            default = DEFAULT_IDENTITY
        self._check_access()
        self.original = self._snapshot()
        self.text = (
            default if self.original is None else self.original.removesuffix("\n")
        )
        self.cursor = (
            len(USER_FIELDS[0])
            if target == "user" and self.text == USER_TEMPLATE
            else len(self.text)
        )

    def _check_access(self) -> None:
        validate_home(self.chat.home)
        if self.target == "user":
            policy = self.chat.memory_policy()
            if policy.read == "off" or policy.write == "off":
                raise ValueError("编辑个人偏好需要开启长期记忆的读取和写入")
        elif config.profile_home() != self.chat.home:
            raise ValueError("资料目录已变更，请重新打开终端")

    def _snapshot(self) -> str | None:
        if self.path.exists() and not self.path.is_file():
            raise ValueError(f"{self.path.name} 需要是普通文件")
        try:
            return self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None

    def save(self, text: str) -> bool:
        self._check_access()
        if len(text) > self.limit:
            raise ValueError(f"超过 {self.limit} 字符，请精简后保存")
        if "\x00" in text:
            raise ValueError("文本中不能包含空字符")
        with markdown_lock(self.path):
            if self._snapshot() != self.original:
                raise ValueError("文件已被其他程序修改，请先复制草稿，再重新打开")
            if self.original is not None and self.text == text:
                return False
            replace_markdown(self.path, text)
        return True
