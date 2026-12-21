"""Local management shared by both terminal interfaces."""

from pathlib import Path

from .store import (
    Plugin,
    install_plugin,
    list_plugins,
    remove_plugin,
    set_plugin_enabled,
)

_USAGE = "/plugin list · add 相对路径.py · show 编号 · enable 编号 · disable 编号 · remove 编号"


def _label(item: Plugin) -> str:
    return f"#{item.number} {item.filename} · {'启用' if item.enabled else '停用'} · {len(item.tools)} 个工具 · {item.digest[:12]}"


async def plugin_command(home: Path, line: str, *, can_read: bool) -> str:
    parts = line.split(maxsplit=2)
    if len(parts) == 1:
        return _USAGE
    action = parts[1]
    scope = {"workspace": Path.cwd(), "home": home}
    if action == "list" and len(parts) == 2:
        return "\n".join(map(_label, list_plugins(**scope))) or "暂无插件 · " + _USAGE
    if len(parts) != 3:
        raise ValueError(_USAGE)
    arg = parts[2]
    if action == "add":
        if not can_read:
            raise ValueError("安装插件需要允许 read_file")
        item = await install_plugin(arg, **scope)
        return (
            _label(item)
            + f"\n先用 /plugin show {item.number} 核对工具，启用后才可申请调用。"
        )
    if not arg.isascii() or not arg.isdigit() or len(arg) > 19:
        raise ValueError(_USAGE)
    number = int(arg)
    if action == "show":
        for item in list_plugins(**scope):
            if item.number == number:
                lines = [_label(item), f"SHA-256 {item.digest}"]
                for tool in item.tools:
                    fields = tool.parameters.get("properties", {})
                    required = tool.parameters.get("required", [])
                    params = ", ".join(
                        f"{name}{'' if name in required else '?'}: {prop['type']}"
                        for name, prop in fields.items()
                    )
                    lines.append(f"{tool.name}({params}) · {tool.description}")
                return "\n".join(lines)
        raise ValueError("当前项目没有该插件")
    if action in {"enable", "disable"}:
        set_plugin_enabled(number, action == "enable", **scope)
        return f"插件 #{number} 已" + (
            "启用 · 调用时逐次确认" if action == "enable" else "停用"
        )
    if action == "remove":
        remove_plugin(number, **scope)
        return f"已移除插件 #{number} 的快照，保留原文件"
    raise ValueError(_USAGE)
