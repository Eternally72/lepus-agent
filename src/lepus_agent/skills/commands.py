"""Local skill commands. These are never registered as model tools."""

import argparse
import shlex
from pathlib import Path

from lepus_agent.application.inspection import inspect_skills
from lepus_agent.application.runtime import Operation, open_registry
from lepus_agent.tools import Permission

from . import audit, checks, maintenance, management, updates
from .catalog import index_skill_descriptions
from .install import install_skill
from .preview import ReviewInstall, SkillPreview, preview_skill
from .sources import InstallRequest

READ_ONLY = {
    "show",
    "history",
    "diff",
    "list",
    "preview",
    "pending",
    "archived",
    "audit",
    "check",
    "merge-preview",
}
MUTATIONS = {
    *maintenance.ACTIONS,
    "install",
    "scan",
    "index",
    "enable",
    "disable",
    "rollback",
    "update",
    "apply",
    "discard",
}


def _version(value: str) -> int:
    digits = value.removeprefix("v")
    if not digits.isdecimal() or not 0 < int(digits) < 2**63:
        raise argparse.ArgumentTypeError("请提供正整数版本号，例如 1 或 v1")
    return int(digits)


def parser(*, slash: bool = False) -> argparse.ArgumentParser:
    options = {"add_help": not slash, "exit_on_error": not slash, "allow_abbrev": False}
    root = argparse.ArgumentParser(
        prog="/skills" if slash else "lepus-skill",
        description="在本地管理文本技能。修改时请写全 project/名称 或 global/名称，并核对当前版本。",
        **options,
    )
    commands = root.add_subparsers(dest="action", required=True)

    def command(name: str, help: str) -> argparse.ArgumentParser:
        return commands.add_parser(name, help=help, description=help, **options)

    listing = command("list", "列出当前项目和全局库的技能，含未启用项")
    listing.add_argument(
        "query", nargs="?", default="", help="名称、别名、简介、分类或来源类型"
    )
    command("index", "为当前项目已启用的自写技能建立本地简介索引").add_argument(
        "--clear", action="store_true", help="移除当前项目的简介向量，不改变启用状态"
    )
    command("scan", "扫描托管目录，登记新文件和手动修改，变更后保持停用")
    command("archived", "列出已归档技能")
    history = command("audit", "查看当前项目的维护记录或一条记录的证据与撤销方式")
    history.add_argument("number", type=_version, nargs="?")
    history.add_argument("--before", type=_version)
    check = command("check", "检查重复、失效引用和过期依赖，不修改技能")
    check.add_argument("--limit", type=int, default=checks.MAX_ITEMS)
    check.add_argument("--after", type=int, default=0, help="上一页返回的起点")
    merge = command("merge-preview", "预览另一项技能可补充的规则，不写入文件")
    merge.add_argument("ref", help="保留的技能")
    merge.add_argument("other", help="参考的技能")
    for action, help in maintenance.ACTIONS.items():
        sub = command(action, help)
        sub.add_argument("ref")
        sub.add_argument("version", type=_version, help="当前版本")
        if action == "importance":
            sub.add_argument("value", help="0～1 或 clear")
    for action, help in (
        ("preview", "预览外部技能包"),
        ("install", "导入文本技能，新技能默认停用"),
    ):
        sub = command(action, help)
        sub.add_argument("source", help="项目内相对路径或 GitHub 仓库地址")
        sub.add_argument("--scope", choices=("project", "global"), default="project")
        sub.add_argument("--ref", help="GitHub 分支、标签或提交")
        sub.add_argument("--subdir", help="包内子目录")
    show = command("show", "查看已登记的原文快照和来源")
    show.add_argument("ref")
    show.add_argument("--version", type=_version, help="默认查看当前版本")
    command("history", "列出版本历史").add_argument("ref")
    diff = command("diff", "比较两版原文，默认与当前版本比较")
    diff.add_argument("ref")
    diff.add_argument("before", type=_version)
    diff.add_argument("after", nargs="?", type=_version)
    for action, help in (("enable", "启用已核对版本"), ("disable", "停用指定版本")):
        sub = command(action, help)
        sub.add_argument("ref")
        sub.add_argument("version", type=_version, help="当前版本")
    restore = command("rollback", "将历史快照恢复为新的停用版本，保留所有历史")
    restore.add_argument("ref")
    restore.add_argument("target", type=_version, help="要恢复的旧版本")
    restore.add_argument("--version", required=True, type=_version, help="当前版本")
    update = command("update", "检查已导入技能的上游版本并暂存差异，不写入生效文件")
    update.add_argument("ref")
    update.add_argument("--version", required=True, type=_version, help="当前版本")
    update.add_argument(
        "--ref", dest="revision", help="改用指定的 GitHub 分支、标签或提交"
    )
    command("pending", "查看待发布更新和差异").add_argument("ref")
    for action, help in (
        ("apply", "发布指定更新，新版本保持停用"),
        ("discard", "取消指定更新"),
    ):
        sub = command(action, help)
        sub.add_argument("ref")
        sub.add_argument("update_id", type=_version, help="待发布更新编号")
        if action == "apply":
            sub.add_argument("--version", required=True, type=_version, help="当前版本")
    return root


def parse_slash(line: str) -> argparse.Namespace:
    _, *args = shlex.split(line)
    if args and args[0] not in READ_ONLY | MUTATIONS:
        args.insert(0, "show")
    try:
        parsed = parser(slash=True).parse_args(args or ["list"])
        parsed.enabled_only = not args
        return parsed
    except argparse.ArgumentError as exc:
        raise ValueError(
            f"技能命令参数错误，运行 lepus-skill --help 查看用法 · {exc}"
        ) from exc


async def execute(
    home: Path,
    args: argparse.Namespace,
    *,
    review: ReviewInstall | None = None,
    overrides: dict[str, Permission] | None = None,
    memory_options: dict[str, str] | None = None,
) -> str | SkillPreview:
    action = args.action
    if action in {"preview", "install"}:
        request = InstallRequest(args.source, args.scope, args.ref, args.subdir)
        if action == "preview":
            return await preview_skill(request, workspace=Path.cwd(), home=home)
        with open_registry(home, operation=Operation.INSTALL) as registry:
            return (await install_skill(registry, request, review=review)).describe()
    with open_registry(home) as registry:
        if action == "index":
            count = await index_skill_descriptions(registry, clear=args.clear)
            return (
                f"已清除 {count} 项技能简介索引"
                if args.clear
                else f"已索引 {count} 项本项目自写技能 · 本地 MiniLM"
            )
        if action == "audit":
            return audit.history(registry, args.number, before=args.before)
        if action == "check":
            return inspect_skills(
                registry,
                overrides=overrides,
                memory_options=memory_options,
                limit=args.limit,
                after=args.after,
            )
        if action == "merge-preview":
            return maintenance.merge_preview(registry, args.ref, args.other)
        if action in maintenance.ACTIONS:
            return maintenance.change(
                registry, action, args.ref, args.version, getattr(args, "value", None)
            )
        if action == "archived":
            return (
                "\n".join(
                    management.label(item)
                    for item in registry.list(include_disabled=True)
                    if item.archived
                )
                or "暂无已归档技能"
            )
        if action == "update":
            return await updates.stage_update(
                registry, args.ref, version=args.version, revision=args.revision
            )
        if action == "pending":
            return updates.pending_update(registry, args.ref)
        if action == "apply":
            item = updates.apply_update(
                registry, args.ref, args.update_id, version=args.version
            )
            return f"已更新 {item.ref} v{item.version}（未启用）"
        if action == "discard":
            updates.discard_update(registry, args.ref, args.update_id)
            return f"已取消 {args.ref} 更新 #{args.update_id}"
        if action == "list":
            return (
                "\n".join(
                    management.label(item)
                    for item in registry.list(include_disabled=True)
                    if management.matches(item, args.query)
                )
                or "暂无匹配的技能"
            )
        if action == "scan":
            issues = registry.scan()
            lines = [
                f"项目目录   {registry.project_dir}",
                f"全局目录   {registry.global_dir}",
            ]
            lines.extend(f"{issue.ref} · {issue.reason}" for issue in issues)
            lines.append(f"扫描结束 · {len(issues)} 个问题 · 用 list 查看登记状态")
            return management.plain("\n".join(lines))
        if action == "show":
            return management.show(registry, args.ref, args.version)
        if action == "history":
            return "\n".join(
                label for _, label in management.history(registry, args.ref)
            )
        if action == "diff":
            return management.diff(registry, args.ref, args.before, args.after)
        return management.change(
            registry, action, args.ref, args.version, getattr(args, "target", None)
        )
