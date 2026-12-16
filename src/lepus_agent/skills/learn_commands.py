"""Parse /learn separately so user material never falls through to a chat turn."""

import argparse
import re
import shlex

HELP = """ /learn [--name 名称] 描述   整理为当前项目的本地技能草稿
 /learn --file 路径      从项目内的 UTF-8 文本整理
 /learn turns           查看本会话最近 20 轮的编号
 /learn --turns 1,3-4   选取最多 8 轮，last 表示最近一轮
 /learn list            查看当前项目的技能草稿
 /learn show 编号       查看完整草稿
 /learn discard 编号    删除指定草稿
 创建时在材料前加 --model 可将所选内容发给配置的模型整理。
 草稿不会自动发布或启用。"""

READ_ONLY = {"help", "list", "show", "turns"}


def parse_learn(line: str) -> argparse.Namespace:
    parts = line.strip().split(maxsplit=1)
    raw = parts[1].strip() if len(parts) > 1 else ""
    if raw in {"", "help", "--help", "-h", "list", "turns"}:
        return argparse.Namespace(
            action="learn", operation=raw if raw in {"list", "turns"} else "help"
        )
    first, *rest = raw.split(maxsplit=1)
    if first in {"show", "discard"}:
        if not rest or not rest[0].isdecimal() or not 0 < int(rest[0]) < 2**63:
            raise ValueError(f"用法 /learn {first} 草稿编号")
        return argparse.Namespace(
            action="learn", operation=first, draft_id=int(rest[0])
        )

    parser = argparse.ArgumentParser(
        prog="/learn", exit_on_error=False, add_help=False, allow_abbrev=False
    )
    parser.add_argument("--name")
    parser.add_argument("--model", action="store_true")
    sources = parser.add_mutually_exclusive_group()
    sources.add_argument("--file")
    sources.add_argument("--turns")
    # Tokenize the command prefix only. Quotes, indentation and line breaks
    # in a pasted procedure are content, not shell syntax.
    prefix = re.match(r"(?:(?:--model|--name(?:=|\s+)\S+)(?:\s+|$))*", raw)[0]
    text = raw[len(prefix) :]
    if text.startswith("--"):
        prefix, text = raw, ""
    try:
        args = parser.parse_args(shlex.split(prefix))
    except argparse.ArgumentError as exc:
        raise ValueError(f"学习命令参数错误 · {exc}") from exc
    if sum([args.file is not None, args.turns is not None, bool(text)]) != 1:
        raise ValueError("请指定一种学习材料，可用描述、--file 路径或 --turns 轮次")
    args.description = text
    args.action = "learn"
    args.operation = "create"
    return args
