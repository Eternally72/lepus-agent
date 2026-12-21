"""Bounded MCP stdio client, run within a new offline sandbox for each operation."""

import json
import subprocess
from pathlib import Path

VERSION = "2025-11-25"


def send(server, method, params, number=None):
    frame = {"jsonrpc": "2.0", "method": method, "params": params}
    if number is not None:
        frame["id"] = number
    server.stdin.write(json.dumps(frame).encode() + b"\n")
    server.stdin.flush()
    if number is None:
        return None
    raw = server.stdout.readline(32769)
    if not raw.endswith(b"\n") or len(raw) > 32768:
        raise ValueError
    reply = json.loads(raw.decode())
    if (
        reply.get("jsonrpc") != "2.0"
        or type(reply.get("id")) is not int
        or reply["id"] != number
        or "error" in reply
        or "method" in reply
        or not isinstance(reply.get("result"), dict)
    ):
        raise ValueError
    return reply["result"]


def request(server, job):
    hello = send(
        server,
        "initialize",
        {
            "protocolVersion": VERSION,
            "capabilities": {},
            "clientInfo": {"name": "lepus", "version": "1"},
        },
        1,
    )
    if (
        hello["protocolVersion"] != VERSION
        or not isinstance(hello["capabilities"]["tools"], dict)
        or not isinstance(hello["serverInfo"]["name"], str)
        or not isinstance(hello["serverInfo"]["version"], str)
    ):
        raise ValueError
    send(server, "notifications/initialized", {})
    listing = send(server, "tools/list", {}, 2)
    if listing.get("nextCursor") is not None:
        raise ValueError
    if "call" not in job:
        return listing
    if listing["tools"] != job["catalog"]:
        raise ValueError
    return send(server, "tools/call", job["call"], 3)


if __name__ == "__main__":
    job = json.loads(Path("input.json").read_text())
    server = subprocess.Popen(
        ["/usr/bin/python3", "-I", "-S", "-B", "-u", "plugin.py"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    try:
        result = request(server, job)
    finally:
        server.stdin.close()
        try:
            server.wait(timeout=0.25)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))
