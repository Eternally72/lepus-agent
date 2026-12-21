"""The same bounded composition is used in the offline comparison and at runtime.

This module is also loaded by the sandbox's system Python (3.10+).
"""

import inspect
import json


async def run_steps(plan, tools, check=None):
    sections = []
    for name, arguments in plan:
        if check:
            check()
        result = tools[name].handler(**arguments)
        if inspect.isawaitable(result):
            result = await result
        sections.append({"tool": name, "output": result})
    if check:
        check()
    text = json.dumps(sections, ensure_ascii=False, separators=(",", ":"))
    if len(text) > 12000:
        raise ValueError("组合工具输出超过 12000 字符，请缩小操作范围")
    return text
