"""Exercise the HTTP client and TLS on loopback without public DNS or traffic."""

import asyncio
import socket
import ssl
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from lepus_agent import api


class Reader:
    async def complete(self, messages, *, tools=()):
        if isinstance(messages[-1], api.ToolResult):
            valid, mismatched = (m for m in messages if isinstance(m, api.ToolResult))
            assert "demo" in valid.content
            assert (
                "工具调用失败" in mismatched.content
                and "demo" not in mismatched.content
            )
            return api.AssistantMessage("完成")
        return api.AssistantMessage(
            tool_calls=(
                api.ToolCall(
                    "1", "web_fetch", '{"url":"https://docs.example.org/info"}'
                ),
                api.ToolCall(
                    "2", "web_fetch", '{"url":"https://other.example.org/info"}'
                ),
            )
        )


async def check(root: Path) -> None:
    cert = root / "cert.pem"
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(cert, root / "key.pem")
    names, requests = [], []
    server.set_servername_callback(lambda _, name, ctx: names.append(name))

    async def respond(reader, writer):
        try:
            requests.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 4\r\nConnection: close\r\n\r\ndemo"
            )
            await writer.drain()
        finally:
            writer.close()

    listener = await asyncio.start_server(respond, "127.0.0.1", 0, ssl=server)
    local = listener.sockets[0].getsockname()
    connect = socket.socket.connect
    pinned = ("93.184.216.34", 443)

    def loopback(sock, address):
        if address != pinned:
            raise AssertionError("Unexpected connection target")
        return connect(sock, local)

    trust = ssl.create_default_context(cafile=str(cert))
    async with listener:
        # Only replace DNS, TCP destination and the test trust root. Use the
        # real TLS handshake, hostname validation, HTTP parser and streaming.
        with (
            patch.object(
                asyncio.get_running_loop(),
                "getaddrinfo",
                return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", pinned)],
            ),
            patch.object(socket.socket, "connect", loopback),
            patch("httpcore2.default_ssl_context", return_value=trust),
        ):
            workspace = root / "project"
            workspace.mkdir()
            await api.run_agent(
                "核对文档",
                Reader(),
                home=root / "profile",
                workspace=workspace,
                tool_policy=api.ToolPolicy({"web_fetch": api.Permission.ALLOW}),
            )
    assert names == ["docs.example.org", "other.example.org"], names
    assert len(requests) == 1 and b"Host: docs.example.org\r\n" in requests[0]
    print("TLS OK · correct SNI and Host · mismatched hostname rejected")


def main():
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=docs.example.org",
                "-addext",
                "subjectAltName=DNS:docs.example.org",
                "-keyout",
                "key.pem",
                "-out",
                "cert.pem",
            ],
            cwd=root,
            check=True,
            capture_output=True,
        )
        asyncio.run(check(root))


if __name__ == "__main__":
    main()
