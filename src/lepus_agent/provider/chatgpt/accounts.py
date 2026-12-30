"""Local ChatGPT account registrations. No credentials in the workspace config or SQLite."""

import json
import math
import os
import stat
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import UUID, uuid4

from lepus_agent.storage.locks import exclusive_lock

FILENAME = ".env.chatgpt.json"
PLAN_SCOPE = "chatgpt.tokens.use.direct"


@dataclass(repr=False, frozen=True)
class Account:
    client_id: str
    subject: str
    email: str
    scopes: str
    expires_at: float
    access_token: str
    refresh_token: str
    id_token: str

    def __post_init__(self):
        for value in (
            self.subject,
            self.client_id,
            self.email,
            self.scopes,
            self.access_token,
            self.refresh_token,
            self.id_token,
        ):
            if not isinstance(value, str) or not value.isprintable():
                raise ValueError("ChatGPT 授权字段无效")
        if not (
            self.subject
            and self.client_id
            and type(self.expires_at) in (int, float)
            and math.isfinite(self.expires_at)
        ):
            raise ValueError("ChatGPT 授权信息无效")
        if not self.access_token.isascii() or " " in self.access_token:
            raise ValueError("ChatGPT 凭据格式无效")

    @property
    def authorized(self) -> bool:
        return bool(self.access_token and PLAN_SCOPE in self.scopes.split())


@dataclass(frozen=True)
class Selection:
    client_id: str
    # After logout keep the registration selected to prevent implicit API billing.
    model: str | None = None
    background: str = "off"

    def __post_init__(self):
        values = [self.client_id, self.background]
        if self.model is not None:
            values.append(self.model)
        elif self.background != "off":
            raise ValueError("未选择对话模型，不能启用后台模型")
        if not all(
            isinstance(v, str) and v.strip() and v.isprintable() for v in values
        ):
            raise ValueError("ChatGPT 模型选择无效")


@dataclass
class Profile:
    host_id: str = field(default_factory=lambda: uuid4().urn)
    accounts: list[Account] = field(default_factory=list, repr=False)
    active: Selection | None = None
    welcomed: bool = False

    @property
    def using_plan(self) -> bool:
        return bool(
            self.active
            and self.active.model
            and self.find(self.active.client_id).authorized
        )

    def update_grant(self, account: Account) -> None:
        old = self.find(account.client_id)
        if old.subject != account.subject:
            raise ValueError("ChatGPT 账户不匹配")
        self.accounts[self.accounts.index(old)] = account
        if (
            not account.authorized
            and self.active
            and self.active.client_id == account.client_id
        ):
            self.active = Selection(account.client_id)

    def find(self, client_id: str) -> Account:
        for account in self.accounts:
            if account.client_id == client_id:
                return account
        raise ValueError("找不到对应的 ChatGPT 账户，请使用 /login")


def load(home: Path) -> Profile:
    path = home / FILENAME
    try:
        info = path.lstat()
    except FileNotFoundError:
        return Profile()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_size > 1024 * 1024
    ):
        raise ValueError("ChatGPT 授权文件须为普通文件，不能使用链接")
    if os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ValueError(
            f"ChatGPT 授权文件必须仅限本人读写，请检查 {FILENAME} 的权限（600）"
        )
    try:
        with open(
            path,
            "rb",
            opener=lambda name, flags: os.open(
                name,
                flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
            ),
        ) as source:
            if not os.path.samestat(info, os.fstat(source.fileno())):
                raise ValueError
            doc = json.load(source)
        host = doc["host_id"]
        accounts = [Account(**row) for row in doc["accounts"]]
        if UUID(host).urn != host or len({a.client_id for a in accounts}) != len(
            accounts
        ):
            raise ValueError
        active = Selection(**doc["active"]) if doc["active"] is not None else None
        profile = Profile(host, accounts, active, doc.get("welcomed") is True)
        if active:
            profile.find(active.client_id)
        return profile
    except (
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        RecursionError,
        OverflowError,
    ):
        raise ValueError("ChatGPT 授权文件无效，请检查本地资料目录") from None


def save(home: Path, profile: Profile) -> None:
    with NamedTemporaryFile(
        "w", encoding="utf-8", dir=home, prefix=FILENAME + "-", delete=False
    ) as f:
        draft = Path(f.name)
        try:
            json.dump(asdict(profile), f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
            f.close()
            draft.replace(home / FILENAME)
        finally:
            draft.unlink(missing_ok=True)


@contextmanager
def edit(home: Path):
    with exclusive_lock(
        home, "chatgpt", busy="另一个终端正在更新 ChatGPT 账户，请稍后重试"
    ):
        profile = load(home)
        yield profile
        save(home, profile)
