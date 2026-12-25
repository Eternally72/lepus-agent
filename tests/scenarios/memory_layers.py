"""Inspect concrete evidence after each change, using only a temporary database."""

from pathlib import Path
from tempfile import TemporaryDirectory

from lepus_agent import api


def inspect(store: api.AtomicStore, stage: str) -> list[api.Profile]:
    print(f"\n=== {stage} ===")
    for item in store.recent():
        turns = "、".join(store.sources(item))
        print(f"L0 · {turns} v{item.version} · {item.content}")
    for group in (*api.topics(store), *api.domains(store)):
        print(group.describe(show_ids=False))
    profiles = api.profiles(store)
    for profile in profiles:
        print(profile.describe(show_ids=False))
    if not profiles:
        print("L3 · 无画像")
    return profiles


def replay(root: Path) -> None:
    with api.open_state(root / "home") as db:
        store = api.AtomicStore(db, root, "inspect")
        for project in ("青禾", "白鹭"):
            turn = api.AtomicStore(db, root, f"{project}项目")
            for text in (
                f"{project}的测试框架是 pytest。",
                f"{project}的负责人是林工。",
            ):
                turn.record(text, aliases=[project], domain="开发")
            inspect(store, f"加入{project}的两条项目事实")

        for project in ("青禾", "白鹭"):
            api.AtomicStore(db, root, f"{project}复核").record(
                f"{project}的测试框架是 pytest。", aliases=[project], domain="开发"
            )
        inspect(store, "在独立轮次复核测试框架")

        for project in ("青禾", "白鹭"):
            turn = api.AtomicStore(db, root, f"{project}选择")
            choice = turn.record(
                f"我在{project}选择 uv 作为依赖管理工具。",
                kind="decision",
                aliases=[project],
                domain="开发",
            )
            candidates = inspect(store, f"加入{project}的个人选择")

        if candidates:
            [pending] = candidates
            api.review_profile(store, api.MemoryPolicy(), pending.id, approve=True)
            inspect(store, "仅确认画像")
        store.revise(
            choice.id, choice.version, "白鹭使用 uv 是团队要求。", correction=True
        )
        inspect(store, "更正白鹭的选择来源")

        for name, count in (("星河", 2), ("松柏", 10)):
            for i in range(1, count + 1):
                api.AtomicStore(db, root, f"{name}-{i}").record(
                    f"{name}发布了第{i}版。", aliases=[name, "发布"], domain="运维"
                )
        [operations] = api.domains(store, "运维")
        print("\n=== 8 条摘录下的主题覆盖 ===")
        print(operations.describe(show_ids=False))


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lepus-layers-") as directory:
        replay(Path(directory))
