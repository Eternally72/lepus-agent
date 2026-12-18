"""Download one public GitHub archive at an immutable revision, without credentials."""

import asyncio
import re
from urllib.parse import quote, urlsplit

import httpx2

MAX_ARCHIVE_BYTES = 8 * 1024 * 1024
_REPOSITORY = re.compile(
    r"https://github\.com/([a-zA-Z0-9-]+)/([a-zA-Z0-9_][a-zA-Z0-9._-]*)/?"
)
_SHA = re.compile(r"[0-9a-fA-F]{40}")


def repository_url(source: str, revision: str) -> str:
    match = _REPOSITORY.fullmatch(source)
    if not match:
        raise ValueError("GitHub 来源须为 https://github.com/所有者/仓库")
    if (
        not isinstance(revision, str)
        or not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)*", revision)
        or any(part in {".", ".."} for part in revision.split("/"))
    ):
        raise ValueError("GitHub 版本须为分支、标签或提交 SHA")
    owner, name = match.groups()
    return f"https://github.com/{owner}/{name.removesuffix('.git')}"


async def _read(response: httpx2.Response, limit: int) -> bytes:
    if (
        response.status_code != 200
        or response.headers.get("content-encoding", "identity") != "identity"
    ):
        raise ValueError(f"GitHub 未返回预期内容（HTTP {response.status_code}）")
    data = bytearray()
    async for chunk in response.aiter_bytes():
        if len(data) + len(chunk) > limit:
            raise ValueError("GitHub 下载超过大小限制")
        data.extend(chunk)
    return bytes(data)


async def download(source: str, revision: str) -> tuple[bytes, str]:
    repo = repository_url(source, revision).removeprefix("https://github.com/")
    api = f"https://api.github.com/repos/{repo}"
    try:
        async with (
            asyncio.timeout(30),
            httpx2.AsyncClient(
                headers={"User-Agent": "lepus-agent", "Accept-Encoding": "identity"},
                timeout=10,
                trust_env=False,
                follow_redirects=False,
            ) as client,
        ):
            sha = revision.lower()
            if not _SHA.fullmatch(revision):
                async with client.stream(
                    "GET",
                    f"{api}/commits/{quote(revision, safe='')}",
                    headers={"Accept": "application/vnd.github.sha"},
                ) as response:
                    sha = (await _read(response, 128)).decode("ascii").strip().lower()
                if not _SHA.fullmatch(sha):
                    raise ValueError("GitHub 返回的提交 SHA 无效")
            async with client.stream("GET", f"{api}/zipball/{sha}") as response:
                location = response.headers.get("location", "")
                target = urlsplit(location)
                if (
                    response.status_code != 302
                    or target.scheme != "https"
                    or target.netloc != "codeload.github.com"
                ):
                    raise ValueError(
                        f"GitHub 未提供有效的归档地址（HTTP {response.status_code}）"
                    )
            async with client.stream("GET", location) as response:
                return await _read(response, MAX_ARCHIVE_BYTES), sha
    except (httpx2.HTTPError, httpx2.InvalidURL, TimeoutError, UnicodeError) as exc:
        raise ValueError("GitHub 下载失败，请检查网络、公开仓库和版本") from exc
