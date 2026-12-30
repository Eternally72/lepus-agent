"""One-shot OAuth return channel. Only the authorization request leaves this module."""

import asyncio
import base64
import hashlib
import secrets
from collections.abc import Awaitable, Callable
from urllib.parse import parse_qs, urlencode, urlsplit

from lepus_agent.provider.base import ProviderError

ISSUER = "https://auth.openai.com"
AUTHORIZE = ISSUER + "/api/accounts/authorize"
RESOURCE = "https://api.openai.com/v1"
REGISTER = "dynamic_agent_client"
_PATH = "/auth/callback"
type ShowLogin = Callable[[str], Awaitable[None]]


async def _read(reader, host):
    header = await reader.readuntil(b"\r\n\r\n")
    line, *headers = header.decode("ascii").split("\r\n")
    method, path, _ = line.split()
    hosts = [
        s.partition(":")[2].strip() for s in headers if s.lower().startswith("host:")
    ]
    url = urlsplit(path)
    if (
        method != "GET"
        or hosts != [host]
        or url.netloc
        or url.scheme
        or url.path != _PATH
    ):
        return {}
    query = parse_qs(url.query, keep_blank_values=True, max_num_fields=24)
    if not query or any(len(values) != 1 for values in query.values()):
        return {"state": ""}
    return {k: values[0] for k, values in query.items()}


async def _listen(show, query, state):
    loop = asyncio.get_running_loop()
    result = loop.create_future()
    handlers = set()

    async def respond(reader, writer):
        task = asyncio.current_task()
        handlers.add(task)
        try:
            valid = False
            reply = {}
            try:
                reply = await asyncio.wait_for(_read(reader, host), 5)
                if reply and not result.done():
                    valid = secrets.compare_digest(reply.get("state", ""), state)
                    result.set_result(reply if valid else {})
            except (
                ValueError,
                TypeError,
                TimeoutError,
                asyncio.IncompleteReadError,
                asyncio.LimitOverrunError,
            ):
                pass
            status = "200 OK" if valid else "400 Bad Request"
            message = (
                "已收到登录请求。请返回 Lepus 终端确认授权结果和当前模型。"
                if valid and "error" not in reply and reply.get("code")
                else "登录未完成。请返回 Lepus 终端查看提示。"
            )
            writer.write(
                (
                    f"HTTP/1.1 {status}\r\nCache-Control: no-store\r\nConnection: close\r\n"
                    "Content-Type: text/plain; charset=utf-8\r\nReferrer-Policy: no-referrer\r\n\r\n"
                    f"{message}你可以关闭此页。"
                ).encode()
            )
            await writer.drain()
        except OSError:
            pass
        finally:
            writer.close()
            handlers.discard(task)

    server = await asyncio.start_server(respond, "127.0.0.1", 0, limit=16384)
    host = f"127.0.0.1:{server.sockets[0].getsockname()[1]}"
    redirect = f"http://{host}{_PATH}"
    query.update(state=state, redirect_uri=redirect)
    try:
        async with asyncio.timeout(180):
            await show(f"{AUTHORIZE}?{urlencode(query)}")
            return redirect, await result
    finally:
        server.close()
        server.close_clients()
        for task in handlers:
            task.cancel()
        await server.wait_closed()


async def authorize(
    show: ShowLogin, host_id: str, client_id: str | None, *, consent=False
):
    verifier = secrets.token_urlsafe(48)
    nonce = secrets.token_urlsafe()
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    query = {
        "client_id": client_id or REGISTER,
        "ext_agent_host_id": host_id,
        "response_type": "code",
        "resource": RESOURCE,
        "scope": "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct",
        "nonce": nonce,
        "code_challenge_method": "S256",
        "code_challenge": base64.urlsafe_b64encode(digest).decode("ascii").rstrip("="),
    }
    if not client_id:
        query["agent_name_hint"] = "Lepus"
    if consent:
        query["prompt"] = "consent"
    try:
        redirect, reply = await _listen(show, query, secrets.token_urlsafe())
    except TimeoutError:
        raise ProviderError("ChatGPT 登录超时，请使用 /login 重试") from None
    except OSError:
        raise ProviderError(
            "无法启动本机登录回调，请检查 127.0.0.1 的访问权限"
        ) from None
    if not reply:
        raise ProviderError("ChatGPT 登录状态不匹配，请重新登录")
    if "error" in reply:
        raise ProviderError("未完成 ChatGPT 授权，可使用 /login 重试或 /setup 配置 API")
    issued = reply.get("client_id", client_id)
    if (
        not issued
        or issued == REGISTER
        or (client_id and issued != client_id)
        or not reply.get("code")
        or not issued.isascii()
        or not issued.isprintable()
        or " " in issued
        or len(issued) > 512
    ):
        raise ProviderError("ChatGPT 登录回调无效，请重新登录")
    return nonce, {
        "grant_type": "authorization_code",
        "client_id": issued,
        "redirect_uri": redirect,
        "code": reply["code"],
        "code_verifier": verifier,
        "resource": RESOURCE,
    }
