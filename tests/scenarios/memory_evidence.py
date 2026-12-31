"""Paired offline exercise for L0/L1 memory, checking the actual outgoing context."""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent import api

# Each entry belongs to a separate session. Extraction is fixed across versions.
CARDS = [
    ("暮光项目的校对员是梁伊。", "project 暮光", "person 梁伊"),
    ("暮光项目的策划是马秋。", "project 暮光", "person 马秋"),
    ("暮光项目的插画师是庄林。", "project 暮光", "person 庄林"),
    ("梁伊在暮云阁工作。", "person 梁伊", "place 暮云阁"),
    ("马秋在意林阁工作。", "person 马秋", "place 意林阁"),
    ("庄林在晴雨楼工作。", "person 庄林", "place 晴雨楼"),
    ("梁伊骑行去了嘉陵码头。", "person 梁伊", "place 嘉陵码头"),
    ("意林阁由景和公司管理。", "place 意林阁", "organization 景和公司"),
    ("意林阁旁有家春晖银行。", "place 意林阁", "organization 春晖银行"),
    ("我读过《暮光》，它讲的是古代建筑。", "work 暮光"),
    (
        "《摘星》的译者是吴铭。《破晓》的译者是何松。",
        "work 摘星",
        "work 破晓",
        "person 吴铭",
        "person 何松",
    ),
    ("红亭项目的导游是乐言。", "project 红亭"),
    ("乐言的家在青云街。", "person 乐言", "place 青云街"),
    ("乐言去银河园参加了诗会。", "person 乐言", "place 银河园"),
    ("陈望经常在白木港钓鱼。", "person 陈望", "place 白木港"),
    ("陈望昨天在画室学了素描。", "person 陈望", "place 画室"),
    ("我给陈望带了水蜜桃。", "person 陈望"),
    ("天幕项目由颜心提供法律咨询。", "project 天幕", "person 颜心"),
    ("颜心已经去茶山休假了。", "person 颜心", "place 茶山"),
    (
        "In Project Teal, Devin leads design, and Priya handles outreach.",
        "project Teal",
        "person Devin",
        "person Priya",
    ),
    ("Priya lives in Kent.", "person Priya", "place Kent"),
    ("Devin lives in Essex.", "person Devin", "place Essex"),
    ("Devin spent the summer in Malta.", "person Devin", "place Malta"),
    ("I met Hana for lunch at Hilltop Inn.", "person Hana", "place Hilltop Inn"),
    ("Hana is training for a triathlon.", "person Hana"),
    (
        "The ferry for Project Iris docks in Brock Bay.",
        "project Iris",
        "place Brock Bay",
    ),
    ("Project Iris keeps the records in Elgin.", "project Iris", "place Elgin"),
    ("结绳项目请了归途剧团。", "project 结绳", "organization 归途剧团"),
    ("归途剧团复排《鹤声》。", "organization 归途剧团", "work 鹤声"),
    ("《鹤声》在丹阳首演。", "work 鹤声", "place 丹阳"),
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
    policy = api.MemoryPolicy(strategy="cards", write="auto")
    for i, (text, *entities) in enumerate(CARDS):
        clock += 60
        model.complete.return_value = api.AssistantMessage("好")
        await api.run_agent(
            text, model, **scope, session_id=f"s{i}", memory_policy=policy
        )
        episode = {
            "title": "记录",
            "kind": "fact",
            "sources": [1],
            "summary": text,
            "entities": [
                {"type": kind, "name": name}
                for kind, name in (tag.split(" ", 1) for tag in entities)
            ],
        }
        model.complete.return_value = api.AssistantMessage(
            json.dumps({"episodes": [episode]}, ensure_ascii=False)
        )
        count = await api.consolidate_memory(model, **scope, policy=policy)
        assert count == 1, f"会话 s{i} 整理失败"

    with api.open_state(scope["home"]) as db:
        saved = db.execute(
            """SELECT c.session_id,v.content FROM memory_cards c
               JOIN memory_versions v ON v.id=c.version_id WHERE v.closed_by IS NULL"""
        ).fetchall()
        assert sorted(saved) == sorted((f"s{i}", row[0]) for i, row in enumerate(CARDS))
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    state = await api.session_memory(**scope, policy=policy)
    cards = [c for s in state.sessions for c in s.cards]
    assert len(cards) == len(CARDS)
    assert all(
        len(c.evidence) == 1 and c.evidence[0].quote == c.memory.content for c in cards
    )
    print(f"重开资料库，核对 {len(cards)} 条记忆原文和来源")
    return scope


async def measure(folder: Path):
    model = Mock(complete=AsyncMock())
    scope = await prepare(folder, model)
    model.complete.return_value = api.AssistantMessage("好")
    for limit in (1, 8):
        read = api.MemoryPolicy(
            strategy="cards",
            write="off",
            retrieval=api.RetrievalConfig(recall_limit=limit),
        )
        coverage = noise = clean = 0
        print(f"直接候选上限 {limit}，共 {len(QUESTIONS)} 题")
        for i, (question, required, excluded) in enumerate(QUESTIONS, start=1):
            await api.run_agent(
                question, model, **scope, session_id=f"q{limit}-{i}", memory_policy=read
            )
            messages = model.complete.await_args.args[0]
            context = "\n".join(m.content for m in messages if m.role == "system")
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
