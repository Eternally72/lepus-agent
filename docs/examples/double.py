"""Lepus local MCP stdio example. Only accepts a single number."""

import json
import sys

TOOL = {
    "name": "double",
    "description": "计算整数的两倍",
    "inputSchema": {
        "type": "object",
        "properties": {"n": {"type": "integer"}},
        "required": ["n"],
        "additionalProperties": False,
    },
}


def handle(method, params):
    if method == "initialize":
        return {
            "protocolVersion": "2025-11-25",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "double", "version": "1"},
        }
    if method == "tools/list":
        return {"tools": [TOOL]}
    if method == "tools/call" and params["name"] == "double":
        n = params["arguments"]["n"]
        if type(n) is int:
            return {"content": [{"type": "text", "text": str(n * 2)}]}
    raise ValueError("unsupported method or parameters")


if __name__ == "__main__":
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        response = {"jsonrpc": "2.0", "id": request["id"]}
        try:
            response["result"] = handle(request["method"], request.get("params", {}))
        except (KeyError, TypeError, ValueError):  # fmt: skip
            response["error"] = {"code": -32602, "message": "Invalid params"}
        print(json.dumps(response), flush=True)
