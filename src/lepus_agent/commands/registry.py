"""The command catalog drives routing, help and completion in both terminals."""

from dataclasses import dataclass
from functools import cache
from typing import Literal

from rich.cells import cell_len, chop_cells, set_cell_size

from .actions import actions

type Surface = Literal["cli", "tui", "once"]
ALL = ("cli", "tui", "once")
INTERACTIVE = ("cli", "tui")
CLI = ("cli",)
LINE = ("cli", "once")


@dataclass(frozen=True, slots=True)
class Command:
    name: str
    description: str
    usage: str = ""
    route: str = "local"
    surfaces: tuple[str, ...] = ALL
    aliases: tuple[str, ...] = ()

    @property
    def syntax(self) -> str:
        return f"{self.name} {self.usage}".rstrip()


COMMANDS = (
    Command("/tasks", "查看任务进度、检查点和待核对操作", "[编号]", "report"),
    Command("/task", "开始、暂停或恢复长任务", "操作 …", "task"),
    Command(
        "/memory",
        "查看长期索引、手写记忆或移除摘要",
        "[index|notes|forget 编号]",
        surfaces=LINE,
    ),
    Command(
        "/memory",
        "查看长期索引、手写记忆或移除摘要",
        "[index|notes|forget 编号]",
        surfaces=("tui",),
        aliases=("/review",),
    ),
    Command(
        "/skills",
        "查看已启用技能，按名称看原文或管理技能库",
        "[操作或名称 …]",
        "skills",
        aliases=("/skill",),
    ),
    Command("/setup", "登录订阅或配置 API 地址、模型和密钥"),
    Command("/login", "登录或切换订阅账户", "[服务商] [new|账户编号]", "model"),
    Command("/logout", "断开订阅账户并撤销授权", "[服务商] [账户编号]", "model"),
    Command("/model", "选择模型或切换计费方式", "[服务商|api|background]", "model"),
    Command("/home", "查看资料目录、版本和源码位置"),
    Command("/soul", "编辑助手的身份和回答风格"),
    Command("/search", "搜索公开资料并列出链接，不调用模型", "关键词", "everyday"),
    Command(
        "/open",
        "在 Windows 打开应用或链接，逐次确认",
        "[应用名或 HTTPS 地址]",
        "everyday",
    ),
    Command("/tools", "查看工具调用记录", surfaces=INTERACTIVE),
    Command(
        "/sessions",
        "查看或切换会话",
        "[名称]",
        surfaces=INTERACTIVE,
        aliases=("/resume",),
    ),
    Command("/sessions", "查看历史会话", surfaces=("once",)),
    Command("/new", "新建会话", "[名称]", surfaces=INTERACTIVE),
    Command("/history", "查看当前对话，提供关键词时在本地查本项目原话", "[关键词]"),
    Command("/summary", "查看当前或指定会话的摘要", "[编号]"),
    Command("/runs", "查看运行记录和执行过程", "[编号]", "report"),
    Command("/usage", "查看模型用量", "[编号]", "report"),
    Command("/budget", "查看会话和项目的 Token 配额", route="report"),
    Command("/context", "查看上下文占用", "[编号]", "report"),
    Command("/episodes", "浏览近期会话摘要"),
    Command("/connections", "查看跨会话线索（卡片模式）"),
    Command("/collection", "本会话的自动整理权限，skip 跳过下一轮", "[on|off|skip]"),
    Command("/consolidate", "整理一批已授权对话，按记忆策略保存", route="consolidate"),
    Command("/profile", "查看画像和来源，edit 编辑个人偏好", "[edit]"),
    Command("/stale", "查看待复核记忆"),
    Command("/review", "查看待审核记忆候选和证据", surfaces=LINE),
    Command("/declare", "声明或修改项目偏好", "键=值", surfaces=CLI),
    Command("/confirm-profile", "确认推断画像", "ID", surfaces=CLI),
    Command("/reject-profile", "拒绝或撤销推断画像", "ID", surfaces=CLI),
    Command(
        "/approve",
        "批准记忆候选",
        "ID [align 或 update|correct 目标ID 版本]",
        surfaces=CLI,
    ),
    Command("/reject", "拒绝记忆候选", "ID", surfaces=CLI),
    Command("/schedule", "管理定时计划与执行结果", "[操作 …]", "schedule"),
    Command("/inbox", "查看当前项目的定时结果和失败通知", "[编号|all]", "schedule"),
    Command("/plugin", "管理隔离插件", "[操作 …]", "plugin"),
    Command("/workflow", "学习和审核只读工作流", "[操作 …]", "workflow"),
    Command("/sandbox", "检查沙箱与管理工作区变更", "[操作]", "sandbox"),
    Command("/learn", "学习技能、编辑规则和审核提案", "[操作或描述 …]", "skills"),
    Command("/help", "查看命令或子命令用法", "[命令]"),
    Command("/exit", "退出", surfaces=INTERACTIVE, aliases=("/quit",)),
)


@cache
def catalog(surface: Surface) -> tuple[Command, ...]:
    return tuple(cmd for cmd in COMMANDS if surface in cmd.surfaces)


@cache
def _lookup(surface: Surface) -> dict[str, Command]:
    table = {}
    for cmd in catalog(surface):
        for key in (cmd.name, *cmd.aliases):
            if key in table:
                raise ValueError(f"{surface} 命令名重复 {key}")
            table[key] = cmd
    return table


def canonical_name(name: str, surface: Surface) -> str:
    """Compatibility spellings are input-only, never separate menu entries."""
    command = _lookup(surface).get(name)
    return command.name if command else name


@dataclass(frozen=True, slots=True)
class Request:
    text: str
    command: Command | None = None
    argument: str = ""

    @property
    def name(self) -> str:
        return self.command.name if self.command else ""

    @property
    def route(self) -> str:
        return self.command.route if self.command else "prompt"

    @property
    def edit_target(self) -> Literal["user", "soul"] | None:
        if self.name == "/soul":
            return "soul"
        if self.name == "/profile" and self.argument == "edit":
            return "user"
        return None


def parse(text: str, surface: Surface) -> Request:
    """Resolve exact names only. Unknown slash input stays on this device."""
    stripped = text.strip()
    if not stripped.startswith("/"):
        return Request(text)
    if stripped.startswith("//"):
        return Request(stripped[1:])
    name, *rest = stripped.split(maxsplit=1)
    command = _lookup(surface).get(name)
    if command is None:
        if name in _lookup("cli"):
            raise ValueError("请在交互式 CLI 使用此命令，输入 /help 查看本界面命令")
        raise ValueError("未知命令，输入 /help 查看命令，发送以 / 开头的正文请用 //")
    if rest and not command.usage:
        raise ValueError(f"用法 {command.name}")
    argument = rest[0] if rest else ""
    if name == "/profile" and argument not in ("", "edit"):
        raise ValueError("用法 /profile [edit]")
    if name != command.name:
        # The former bare singular command listed disabled skills as well.
        if name == "/skill" and not rest:
            argument = "list"
        stripped = f"{command.name} {argument}".rstrip()
    return Request(stripped, command, argument)


_MEMORY = {
    "/history",
    "/summary",
    "/episodes",
    "/connections",
    "/collection",
    "/consolidate",
    "/profile",
    "/review",
    "/stale",
    "/declare",
    "/approve",
    "/reject",
    "/confirm-profile",
    "/reject-profile",
}


def help_text(
    surface: Surface, *, memory: bool = False, topic: str = "", width: int | None = None
) -> str:
    """Keep syntax in the detail view and align descriptions by terminal cells."""
    lines: list[str] = []
    rows: list[tuple[str, str]] = []
    if topic:
        command = _lookup(surface).get("/" + topic.removeprefix("/"))
        if command is None:
            raise ValueError("用法 /help [命令]")
        lines.extend((command.syntax, command.description))
        rows.extend(
            (f"{command.name} {key}", label)
            for key, label in actions(command.name, surface).items()
        )
        if rows:
            lines.append("")
    else:
        if memory:
            rows.extend(
                (f"/memory {key}", label)
                for key, label in actions("/memory", surface).items()
            )
        rows.extend(
            (cmd.name, cmd.description)
            for cmd in catalog(surface)
            if not memory or cmd.name in _MEMORY
        )
    column = max((cell_len(name) for name, _ in rows), default=0) + 2
    for name, label in rows:
        if width is not None and width - column < 12:
            lines.append(name)
            lines.extend("  " + part for part in chop_cells(label, max(2, width - 2)))
        else:
            parts = chop_cells(label, width - column) if width else [label]
            lines.append(set_cell_size(name, column) + parts[0])
            lines.extend(" " * column + part for part in parts[1:])
    return "\n".join(lines)
