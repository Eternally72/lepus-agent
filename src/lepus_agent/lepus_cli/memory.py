"""Local memory management and isolated retrieval evaluation."""

import argparse
import asyncio
import json
import sqlite3
import sys
from dataclasses import asdict
from pathlib import Path

from lepus_agent.application.runtime import open_local_memory
from lepus_agent.config import Settings, environment, profile_home
from lepus_agent.memory.display import (
    describe,
    describe_due,
    describe_recall,
    timestamp,
)
from lepus_agent.memory.domains import describe_domains, domains
from lepus_agent.memory.episodes import describe_episodes
from lepus_agent.memory.evaluation import Evaluation, evaluate
from lepus_agent.memory.network import inspect_sessions
from lepus_agent.memory.notes import MemoryStore
from lepus_agent.memory.policy import MemoryPolicy
from lepus_agent.memory.profiles import (
    declare,
    describe_profiles,
    profiles,
    review_profile,
)
from lepus_agent.memory.retrieval import recall
from lepus_agent.memory.reviews import pending_reviews, review
from lepus_agent.memory.routes import disconnect
from lepus_agent.memory.store import KINDS, RELATIONS, AtomicStore
from lepus_agent.memory.topics import describe_topics, topics
from lepus_agent.memory.transfer import export_file, import_file
from lepus_agent.provider.base import ProviderError
from lepus_agent.provider.openai import openai_provider
from lepus_agent.sessions.summary import read_digest


def parser() -> argparse.ArgumentParser:
    app = argparse.ArgumentParser(
        prog="lepus-memory",
        description="本地管理记忆和待审候选。日期和无时区的 ISO 时间按 UTC 解释。",
    )
    commands = app.add_subparsers(dest="command", required=True)
    benchmark = commands.add_parser(
        "evaluate", help="在内存库中使用虚构样例对比检索策略"
    )
    benchmark.add_argument(
        "--k", type=int, default=3, help="每个问题返回的记忆数，1～20"
    )
    benchmark.add_argument("--json", action="store_true", help="输出机器可读指标")
    benchmark.add_argument(
        "--live", action="store_true", help="额外向配置的模型发送 4 次虚构问答请求"
    )
    export = commands.add_parser("export", help="导出原子记忆和关系到 transfers/")
    export.add_argument(
        "--history", action="store_true", help="包括过期、归档和被纠正的旧版本"
    )
    load = commands.add_parser("import", help="预览本地文件并用确认码导入")
    load.add_argument("--apply", metavar="确认码", help="使用预览返回的确认码提交")
    for cmd in (export, load):
        cmd.add_argument("file", metavar="文件名.jsonl")
        cmd.add_argument(
            "--global", dest="shared", action="store_true", help="仅处理全局范围"
        )
        cmd.add_argument(
            "--declarations",
            action="store_true",
            help="包含用户明确声明，导入与导出的选项须一致",
        )
    summary = commands.add_parser("summary", help="查看已压缩的会话摘要")
    summary.add_argument("session")
    commands.add_parser("episodes", help="查看会话情境与来源")
    commands.add_parser("connections", help="查看跨会话同名线索")
    commands.add_parser("overview", help="查看三层记忆概览和当前画像")
    remove = commands.add_parser("disconnect", help="移除当前版本的实体关联，保留情境")
    remove.add_argument("id")
    remove.add_argument("version", type=int)
    remove.add_argument("kind")
    remove.add_argument("name")
    topic = commands.add_parser("topics", help="浏览项目和全局 L1 主题及来源")
    topic.add_argument("label", nargs="?")
    domain = commands.add_parser("domains", help="浏览 L2 领域及证据")
    domain.add_argument("label", nargs="?")
    profile = commands.add_parser("profile", help="浏览长期画像、冲突和来源")
    profile.add_argument("--rejected", action="store_true", help="包含已拒绝推断")
    declaration = commands.add_parser("declare", help="直接声明或更新一项长期偏好")
    declaration.add_argument("signal", metavar="键=值")
    declaration.add_argument(
        "--global", dest="shared", action="store_true", help="跨项目生效"
    )
    commands.add_parser("confirm-profile", help="确认推断画像").add_argument("id")
    commands.add_parser("reject-profile", help="拒绝或撤销推断画像").add_argument("id")
    commands.add_parser("candidates", help="查看待审核候选及原话")
    commands.add_parser("reject", help="拒绝候选").add_argument("id")
    approve = commands.add_parser("approve", help="批准候选并写入当前项目")
    approve.add_argument("id")
    approve.add_argument(
        "--action", choices=("update", "correct"), help="更新状态或纠正错误"
    )
    approve.add_argument("--target", help="审核面板显示的目标记忆 ID")
    approve.add_argument("--version", type=int, help="审核面板显示的目标版本")
    listing = commands.add_parser("list", help="浏览近期记录")
    stale = commands.add_parser("stale", help="查看长期未确认或可信度低的有效记忆")
    stale.add_argument("--limit", type=int, default=20)
    listing.add_argument("--limit", type=int, default=20)
    listing.add_argument("--offset", type=int, default=0)
    listing.add_argument("--since", type=timestamp, help="事件发生时间下界，包含")
    listing.add_argument("--before", type=timestamp, help="事件发生时间上界，不含")
    search = commands.add_parser("search", help="检索记忆并解释命中路径")
    search.add_argument("query")
    search.add_argument(
        "--lifecycle",
        action=argparse.BooleanOptionalAction,
        help="按时效、重要性与可信度重排当前结果",
    )
    search.add_argument("--limit", type=int)
    graph = search.add_mutually_exclusive_group()
    graph.add_argument(
        "--graph", action=argparse.BooleanOptionalAction, help="使用 PPR 扩散"
    )
    graph.add_argument("--graph-mode", choices=("off", "on", "auto"), help="图检索模式")
    get = commands.add_parser("get", help="按 ID 查看内容和来源")
    get.add_argument("id")
    get.add_argument("--version", type=int)
    for cmd in (listing, search, get):
        view = cmd.add_mutually_exclusive_group()
        view.add_argument(
            "--history", action="store_true", help="包括失效、纠正和归档的版本"
        )
        view.add_argument("--at", type=timestamp, help="指定有效时点")
    add = commands.add_parser("add", help="新增一条原子记忆")
    add.add_argument("content")
    add.add_argument("--kind", choices=KINDS, default="fact")
    add.add_argument("--from", dest="start", type=timestamp, help="有效期开始时间")
    add.add_argument("--occurred", type=timestamp, help="事件发生时间")
    add.add_argument("--related", metavar="ID", help="关联的已有记忆")
    add.add_argument("--relation", choices=RELATIONS, help="从新增记忆指向已有记忆")
    add.add_argument(
        "--global", dest="shared", action="store_true", help="允许跨项目读取"
    )
    add.add_argument("--id-only", action="store_true", help="仅输出记忆 ID")
    for action, help_text in (
        ("update", "记录状态变化"),
        ("correct", "纠正原始错误"),
        ("rate", "设置当前版本评分或明确复核"),
        ("archive", "归档"),
        ("restore", "恢复归档"),
        ("forget", "删除全部结构化版本，保留会话原文"),
    ):
        cmd = commands.add_parser(action, help=help_text)
        cmd.add_argument("id")
        cmd.add_argument("--version", type=int, required=True, help="预期的当前版本")
        cmd.add_argument(
            "--global", dest="shared", action="store_true", help="允许修改全局记忆"
        )
        if action == "forget":
            cmd.add_argument(
                "--yes",
                action="store_true",
                required=True,
                help="确认删除该 ID 的所有结构化版本",
            )
        if action == "rate":
            _rating_options(cmd)
            cmd.add_argument(
                "--confirm", action="store_true", help="确认内容仍有效，不延长有效期"
            )
        if action in ("update", "correct"):
            cmd.add_argument("content")
            _content_options(cmd)
    _content_options(add)
    return app


def _rating_options(cmd: argparse.ArgumentParser) -> None:
    cmd.add_argument("--importance", type=float, help="重要性，0 到 1")
    cmd.add_argument("--confidence", type=float, help="可信度，0 到 1")


def _content_options(cmd: argparse.ArgumentParser) -> None:
    _rating_options(cmd)
    cmd.add_argument("--domain", help="所属领域，更新时默认沿用原领域")
    cmd.add_argument(
        "--signal", default="", metavar="键=值", help="为该版本添加一条画像线索"
    )
    cmd.add_argument(
        "--alias", "--topic", action="append", help="实体别名或主题标签，可重复"
    )
    cmd.add_argument("--until", type=timestamp, help="有效期结束时间，不含")


def execute(store: AtomicStore, args: argparse.Namespace, policy: MemoryPolicy) -> str:
    cmd = args.command
    if policy.read == "off" and cmd != "add":
        raise ValueError("已关闭长期记忆读取")
    if cmd == "export":
        return export_file(
            store,
            profile_home(),
            policy,
            args.file,
            shared=args.shared,
            history=args.history,
            declarations=args.declarations,
        )
    if cmd == "import":
        return import_file(
            store,
            profile_home(),
            policy,
            args.file,
            shared=args.shared,
            apply=args.apply,
            declarations=args.declarations,
        )
    if cmd in ("connections", "overview") or (
        cmd == "episodes" and policy.architecture == "session"
    ):
        user = MemoryStore(profile_home() / "memories").read("user", bounded=True)
        return inspect_sessions(store, store.now(), user).describe(cmd)
    if cmd == "episodes":
        return describe_episodes(store)
    if cmd == "topics":
        return describe_topics(
            topics(store, args.label),
            lifecycle=policy.lifecycle,
            config=policy.retrieval,
        )
    if cmd == "domains":
        return describe_domains(
            domains(store, args.label),
            lifecycle=policy.lifecycle,
            config=policy.retrieval,
        )
    if cmd == "stale":
        return describe_due(
            store.review_due(args.limit, config=policy.retrieval),
            config=policy.retrieval,
        )
    if cmd == "profile":
        user = MemoryStore(profile_home() / "memories").read("user", bounded=True)
        return describe_profiles(
            profiles(store, user), rejected=args.rejected, level=policy.profile_level
        )
    if cmd in ("confirm-profile", "reject-profile"):
        return review_profile(store, policy, args.id, approve=cmd == "confirm-profile")
    if cmd == "candidates":
        return (
            "\n\n".join(
                c.describe()
                for c in pending_reviews(
                    store.db, Path(store.workspace), policy, now=store.now
                )
            )
            or "暂无待审核候选"
        )
    if cmd in ("approve", "reject"):
        return review(
            store,
            policy,
            args.id,
            approve=cmd == "approve",
            action=getattr(args, "action", None),
            target_memory_id=getattr(args, "target", None),
            target_version=getattr(args, "version", None),
            verbose=True,
        )
    if cmd == "list":
        items = store.recent(
            history=args.history,
            at=args.at,
            limit=args.limit,
            offset=args.offset,
            since=args.since,
            before=args.before,
        )
        return "\n\n".join(describe(item, at=args.at) for item in items) or "暂无记忆"
    if cmd == "search":
        return describe_recall(
            recall(
                store,
                args.query,
                history=args.history,
                at=args.at,
                graph=args.graph_mode
                or (policy.graph if args.graph is None else args.graph),
                lifecycle=policy.lifecycle
                if args.lifecycle is None
                else args.lifecycle,
                limit=args.limit,
                config=policy.retrieval,
            ),
            explain=True,
        )
    if cmd == "get":
        item = store.get(
            args.id, history=args.history, at=args.at, version=args.version
        )
        return (
            describe(
                item,
                show_signal=True,
                at=args.at,
                ratings=not args.history,
                config=policy.retrieval,
            )
            + "\n来源 "
            + ", ".join(store.sources(item))
        )
    if policy.write == "off":
        raise ValueError("已关闭长期记忆写入")
    if cmd == "disconnect":
        disconnect(store, args.id, args.version, args.kind, args.name)
        return "已移除实体关联，保留原情境"
    if cmd == "rate":
        return describe(
            store.rate(
                args.id,
                args.version,
                importance=args.importance,
                confidence=args.confidence,
                confirm=args.confirm,
                allow_global=args.shared,
            ),
            ratings=True,
            config=policy.retrieval,
        )
    if cmd == "declare":
        return describe(declare(store, args.signal, shared=args.shared))
    if cmd == "add":
        if args.relation and not args.related:
            raise ValueError("请用 --related 指定关联目标")
        if args.related and policy.read == "off":
            raise ValueError("已关闭长期记忆读取")
        item = store.record(
            args.content,
            kind=args.kind,
            global_scope=args.shared,
            aliases=args.alias,
            domain=args.domain or "",
            signal=args.signal,
            related_id=args.related,
            relation=args.relation or "related_event",
            valid_from=args.start,
            valid_until=args.until,
            occurred_at=args.occurred,
            importance=args.importance,
            confidence=args.confidence,
        )
        return item.id if args.id_only else describe(item, show_signal=True)
    if cmd == "forget":
        store.forget(args.id, args.version, allow_global=args.shared)
        return (
            "已删除该 ID 的所有结构化版本、索引和关系。关联的技能提案失效，派生技能暂停。"
            "会话历史、手写文件与备份仍保留。"
        )
    if cmd in ("archive", "restore"):
        store.archive(
            args.id, args.version, restore=cmd == "restore", allow_global=args.shared
        )
        return "已归档" if cmd == "archive" else "已恢复，仍按有效期判断当前状态"
    return describe(
        store.revise(
            args.id,
            args.version,
            args.content,
            correction=cmd == "correct",
            aliases=args.alias,
            domain=args.domain,
            signal=args.signal,
            valid_until=args.until,
            allow_global=args.shared,
            importance=args.importance,
            confidence=args.confidence,
        )
    )


async def _evaluate(args: argparse.Namespace) -> Evaluation:
    if not args.live:
        return await evaluate(args.k)
    async with openai_provider(Settings.load()) as provider:
        return await evaluate(args.k, provider)


def main() -> int:
    args = parser().parse_args()
    try:
        if args.command == "evaluate":
            report = asyncio.run(_evaluate(args))
            print(
                json.dumps(
                    {**asdict(report), "isolated": report.isolated}, ensure_ascii=False
                )
                if args.json
                else report.describe()
            )
            return 0 if report.isolated else 1
        if args.command == "summary":
            digest = read_digest(profile_home(), Path.cwd(), args.session)
            print(digest.render() or "该会话尚无压缩摘要")
            return 0
        policy = MemoryPolicy.from_values(environment(), terminal=True)
        with open_local_memory(profile_home()) as store:
            print(execute(store, args, policy))
    except (ValueError, OSError, sqlite3.Error, ProviderError) as exc:
        print(f"Lepus · {exc}", file=sys.stderr)
        return 1
    return 0
