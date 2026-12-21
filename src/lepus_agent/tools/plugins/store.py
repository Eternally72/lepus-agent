"""An installation snapshots source and its advertised tools, never a live path."""

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from lepus_agent.application.migrations import open_state
from lepus_agent.storage.database import open_readonly
from lepus_agent.storage.migration import schema_version
from lepus_agent.storage.transaction import new_transaction
from lepus_agent.workspace import open_workspace_file

from ..base import ToolDefinition
from ..sandbox.isolated import run_worker

WORKER = Path(__file__).with_name("_mcp_guest.py")
_TYPES = {"integer": int, "string": str, "boolean": bool, "number": (int, float)}
_NAME = re.compile("[a-zA-Z][a-zA-Z0-9_-]{0,39}")


@dataclass(frozen=True)
class Plugin:
    number: int
    filename: str
    digest: str
    enabled: bool
    revision: int
    tools: tuple[ToolDefinition, ...]


def _definitions(items) -> tuple[ToolDefinition, ...]:
    try:
        if not isinstance(items, list) or not 1 <= len(items) <= 8:
            raise ValueError
        tools = {}
        for item in items:
            name, schema = item["name"], item["inputSchema"]
            description = item.get("description", "")
            props = schema.get("properties", {})
            required = schema.get("required", [])
            if (
                not _NAME.fullmatch(name)
                or name in tools
                or not isinstance(description, str)
                or len(description) > 300
                or not description.isprintable()
                and description
                or schema["type"] != "object"
                or not isinstance(props, dict)
                or len(props) > 12
                or set(schema)
                - {
                    "type",
                    "properties",
                    "required",
                    "additionalProperties",
                    "description",
                    "title",
                    "$schema",
                }
                or not isinstance(required, list)
                or set(required) - props.keys()
            ):
                raise ValueError
            for key, prop in props.items():
                if (
                    not _NAME.fullmatch(key)
                    or prop["type"] not in _TYPES
                    or set(prop) - {"type", "description", "title"}
                ):
                    raise ValueError
            tools[name] = ToolDefinition(name, description, schema)
        return tuple(tools.values())
    except KeyError, TypeError, ValueError, AttributeError:
        raise ValueError("不支持该插件工具声明，请检查名称、数量和参数类型") from None


async def install_plugin(
    path: str, *, home: Path, workspace: Path, timeout: float = 8
) -> Plugin:
    workspace = workspace.resolve()
    home = home.absolute()
    if not isinstance(path, str) or not path.endswith(".py") or not path.isprintable():
        raise ValueError("请指定工作区内的 Python 单文件插件")
    if type(timeout) not in (float, int) or not 0 < timeout <= 15:
        raise ValueError("插件发现超时应大于 0 且不超过 15 秒")
    try:
        with open_workspace_file(workspace, home.resolve(), path) as (relative, file):
            raw = file.read(65537)
    except OSError:
        raise ValueError("无法读取插件文件") from None
    if len(raw) > 65536 or b"\0" in raw:
        raise ValueError("插件应为 64 KiB 以内的 UTF-8 文本")
    code = raw.decode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()
    catalog = (await run_worker(WORKER, {}, timeout, plugin=code)).get("tools")
    tools = _definitions(catalog)
    with open_state(home) as db, new_transaction(db, write=True):
        try:
            number = db.execute(
                """INSERT INTO tool_plugins(workspace,filename,source,digest,catalog)
                VALUES(?,?,?,?,?)""",
                (
                    str(workspace),
                    relative.name,
                    code,
                    digest,
                    json.dumps(catalog, allow_nan=False),
                ),
            ).lastrowid
        except sqlite3.IntegrityError:
            raise ValueError("当前项目已安装该版本") from None
    return Plugin(number, relative.name, digest, False, 1, tools)


def list_plugins(*, home: Path, workspace: Path) -> list[Plugin]:
    with open_readonly(home) as db:
        if db is None or schema_version(db) < 35:
            return []
        return [
            Plugin(
                n, path, digest, bool(enabled), rev, _definitions(json.loads(catalog))
            )
            for n, path, digest, enabled, rev, catalog in db.execute(
                """SELECT number,filename,digest,enabled,revision,catalog FROM tool_plugins
               WHERE workspace=? ORDER BY number""",
                (str(workspace.resolve()),),
            )
        ]


def _change(number: int, enabled: bool | None, home: Path, workspace: Path) -> None:
    if type(number) is not int or not 0 < number < 1 << 63:
        raise ValueError("插件编号无效")
    with open_state(home) as db, new_transaction(db, write=True):
        scope = (str(workspace.resolve()), number)
        if enabled is None:
            row = db.execute(
                "DELETE FROM tool_plugins WHERE workspace=? AND number=?", scope
            )
        else:
            if (
                enabled
                and db.execute(
                    "SELECT count(*) FROM tool_plugins WHERE workspace=? AND number!=? AND enabled=1",
                    scope,
                ).fetchone()[0]
                >= 4
            ):
                raise ValueError("当前项目已达上限，最多启用 4 个插件")
            row = db.execute(
                "UPDATE tool_plugins SET enabled=?,revision=revision+1 WHERE workspace=? AND number=?",
                (enabled, *scope),
            )
        if not row.rowcount:
            raise ValueError("当前项目没有该插件")


def set_plugin_enabled(
    number: int, enabled: bool, *, home: Path, workspace: Path
) -> None:
    if type(enabled) is not bool:
        raise ValueError("启用状态无效")
    _change(number, enabled, home, workspace)


def remove_plugin(number: int, *, home: Path, workspace: Path) -> None:
    _change(number, None, home, workspace)


def checked_source(plugin: Plugin, home: Path, workspace: Path) -> tuple[str, list]:
    """Re-read the exact installed version after any wait for approval."""
    with open_readonly(home) as db:
        row = (
            db.execute(
                """SELECT source,catalog FROM tool_plugins
            WHERE workspace=? AND number=? AND revision=? AND digest=? AND enabled=1""",
                (
                    str(workspace.resolve()),
                    plugin.number,
                    plugin.revision,
                    plugin.digest,
                ),
            ).fetchone()
            if db is not None
            else None
        )
    if not row or hashlib.sha256(row[0].encode()).hexdigest() != plugin.digest:
        raise ValueError("插件已撤销或状态变化，请重新查看 /plugin list")
    return row[0], json.loads(row[1])


def check_inputs(definition: ToolDefinition, arguments: dict) -> None:
    schema = definition.parameters
    props = schema.get("properties", {})
    if (
        not isinstance(arguments, dict)
        or set(arguments) - props.keys()
        or set(schema.get("required", ())) - arguments.keys()
        or len(json.dumps(arguments, allow_nan=False).encode()) > 8192
    ):
        raise ValueError("插件参数缺失、过大或含未知字段")
    for name, value in arguments.items():
        kind = props[name]["type"]
        if (
            not isinstance(value, _TYPES[kind])
            or kind in {"integer", "number"}
            and isinstance(value, bool)
        ):
            raise ValueError("插件参数类型错误")
