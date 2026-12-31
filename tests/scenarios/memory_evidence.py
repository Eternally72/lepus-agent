"""Check bounded summary coverage in the actual outgoing context, without network calls."""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent import api

# Each entry belongs to a separate session. Extraction is fixed across versions.
SUMMARIES = [
    "暮光项目的校对员是梁伊。",
    "暮光项目的策划是马秋。",
    "暮光项目的插画师是庄林。",
    "梁伊在暮云阁工作。",
    "马秋在意林阁工作。",
    "庄林在晴雨楼工作。",
    "梁伊骑行去了嘉陵码头。",
    "意林阁由景和公司管理。",
    "意林阁旁有家春晖银行。",
    "我读过《暮光》，它讲的是古代建筑。",
    "《摘星》的译者是吴铭。《破晓》的译者是何松。",
    "红亭项目的导游是乐言。",
    "乐言的家在青云街。",
    "乐言去银河园参加了诗会。",
    "陈望经常在白木港钓鱼。",
    "陈望昨天在画室学了素描。",
    "我给陈望带了水蜜桃。",
    "天幕项目由颜心提供法律咨询。",
    "颜心已经去茶山休假了。",
    "In Project Teal, Devin leads design, and Priya handles outreach.",
    "Priya lives in Kent.",
    "Devin lives in Essex.",
    "Devin spent the summer in Malta.",
    "I met Hana for lunch at Hilltop Inn.",
    "Hana is training for a triathlon.",
    "The ferry for Project Iris docks in Brock Bay.",
    "Project Iris keeps the records in Elgin.",
    "结绳项目请了归途剧团。",
    "归途剧团复排《鹤声》。",
    "《鹤声》在丹阳首演。",
]

# Question, required evidence and confounders. Query in fresh sessions.
QUESTIONS = [
    ("暮光项目的策划在哪里工作？", ("策划是马秋", "意林阁工作"), ("暮云阁", "晴雨楼")),
    (
        "暮光项目插画师在哪里工作？",
        ("插画师是庄林", "晴雨楼工作"),
        ("暮云阁", "意林阁"),
    ),
    (
        "暮光项目校对员在哪里工作？",
        ("校对员是梁伊", "暮云阁工作"),
        ("意林阁", "嘉陵码头", "晴雨楼"),
    ),
    (
        "暮光项目策划工作的大楼由哪家公司管理？",
        ("策划是马秋", "意林阁工作", "景和公司"),
        ("春晖银行", "晴雨楼"),
    ),
    ("梁伊骑行去了哪儿？", ("嘉陵码头",), ("暮云阁", "插画师")),
    ("《暮光》讲的是什么？", ("古代建筑",), ("策划", "校对员")),
    ("《破晓》的译者是谁？", ("何松",), ("吴铭",)),
    ("《摘星》和《破晓》的译者分别是谁？", ("何松", "吴铭"), ()),
    ("红亭项目的导游家在哪里？", ("导游是乐言", "青云街"), ("银河园",)),
    ("乐言在哪里参加了诗会？", ("银河园",), ("青云街",)),
    ("陈望常去哪里钓鱼？", ("白木港",), ("画室", "水蜜桃")),
    ("我给陈望带了什么？", ("水蜜桃",), ("画室", "白木港")),
    ("天幕项目提供法律咨询的人在哪儿工作？", ("颜心提供法律咨询",), ("茶山",)),
    (
        "Where does the design lead of Project Teal live?",
        ("Devin leads design", "Essex"),
        ("Malta", "Kent"),
    ),
    (
        "Where does the person handling outreach for Project Teal live?",
        ("Priya handles outreach", "Kent"),
        ("Essex", "Malta"),
    ),
    ("Where did Devin spend the summer?", ("Malta",), ("Kent", "Essex")),
    ("What is Hana training for?", ("triathlon",), ("Hilltop Inn",)),
    ("Where did I meet Hana for lunch?", ("Hilltop Inn",), ("triathlon",)),
    ("Where does the ferry for Project Iris dock?", ("Brock Bay",), ("Elgin",)),
    (
        "结绳项目请的剧团复排的作品在哪座城市首演？",
        ("结绳项目请了归途剧团", "归途剧团复排", "丹阳"),
        ("茶山", "银河园"),
    ),
]


async def prepare(folder: Path, model):
    clock = 1798559200

    def now():
        return clock

    scope = {"home": folder / "home", "workspace": folder, "now": now}
    policy = api.MemoryPolicy(write="auto")
    for i, text in enumerate(SUMMARIES):
        clock += 60
        model.complete.return_value = api.AssistantMessage("好")
        await api.run_agent(
            f"会话原文标记-{i}。本次讨论内容为{text}",
            model,
            **scope,
            session_id=f"s{i}",
            memory_policy=policy,
        )
        model.complete.return_value = api.AssistantMessage(
            json.dumps({"title": "项目记录", "summary": text}, ensure_ascii=False)
        )
        count = await api.consolidate_memory(model, **scope, policy=policy)
        assert count == 1, f"会话 s{i} 整理失败"

    with api.open_state(scope["home"]) as db:
        saved = db.execute("SELECT session_id,summary FROM memory_digests").fetchall()
        assert sorted(saved) == sorted(
            (f"s{i}", text) for i, text in enumerate(SUMMARIES)
        )
        assert db.execute("SELECT count(*) FROM memory_cards").fetchone() == (0,)
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    state = await api.session_memory(**scope, policy=policy)
    assert len(state.summaries) == len(SUMMARIES)
    assert (
        len(await api.search_history("原文标记", home=scope["home"], workspace=folder))
        > 0
    )
    print(f"重开资料库核对 {len(state.summaries)} 份会话摘要")
    return scope


async def measure(folder: Path):
    model = Mock(complete=AsyncMock())
    scope = await prepare(folder, model)
    model.complete.return_value = api.AssistantMessage("好")
    for limit in (1, 3):
        read = api.MemoryPolicy(
            write="off", retrieval=api.RetrievalConfig(max_sources=limit)
        )
        coverage = noise = clean = 0
        print(f"直接候选上限 {limit}，共 {len(QUESTIONS)} 题")
        for i, (question, required, excluded) in enumerate(QUESTIONS, start=1):
            await api.run_agent(
                question, model, **scope, session_id=f"q{limit}-{i}", memory_policy=read
            )
            messages = model.complete.await_args.args[0]
            context = "\n".join(m.content for m in messages if m.role == "system")
            assert "会话原文标记" not in context
            assert context.count("## 相关会话摘要") <= limit
            missing = [x for x in required if x not in context]
            extra = [x for x in excluded if x in context]
            coverage += not missing
            noise += bool(extra)
            clean += not (missing or extra)
            if extra or missing:
                print(f"  第 {i} 题缺少 {missing}，混入 {extra}")
        print(
            f"  证据齐全 {coverage}，含指定干扰 {noise}，证据齐全且无指定干扰 {clean}"
        )


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        asyncio.run(measure(Path(directory)))
