"""Search providers produce the same title, URL and snippet before URL validation."""

import json
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

LINK_PREFIX = "链接 "
RESULT_LINK = re.compile(rf"^{re.escape(LINK_PREFIX)}(https://\S+)$", re.MULTILINE)
DEFAULT_SEARCH_URL = "https://lite.duckduckgo.com/lite/"
AUTO_SEARCH = "auto"


@dataclass(frozen=True)
class HostedSearch:
    """An optional subscription search returning the same JSON as a search endpoint."""

    service: str
    query: Callable[[str, int], Awaitable[str]]


def terminal_search_url(values: Mapping[str, str | None]) -> str | None:
    url = (values.get("LEPUS_SEARCH_URL") or "").strip()
    return None if url.lower() == "off" else url or AUTO_SEARCH


def _destination(href: str) -> str:
    try:
        url = urlsplit(href)
        if (
            url.netloc in {"duckduckgo.com", "lite.duckduckgo.com"}
            and url.path == "/l/"
        ):
            return parse_qs(url.query, max_num_fields=16).get("uddg", [""])[0]
    except ValueError:
        return ""
    return href


class _Lite(HTMLParser):
    def __init__(self):
        super().__init__()
        self.results: list[dict[str, str]] = []
        self.field = ""

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = (attrs.get("class") or "").split()
        if tag == "a" and "result-link" in classes:
            self.results.append(
                {
                    "title": "",
                    "url": _destination(attrs.get("href") or ""),
                    "content": "",
                }
            )
            self.field = "title"
        elif tag == "td" and "result-snippet" in classes and self.results:
            self.field = "content"

    def handle_data(self, data):
        if self.field:
            self.results[-1][self.field] += data

    def handle_endtag(self, tag):
        if (self.field, tag) in {("title", "a"), ("content", "td")}:
            self.field = ""


def results(payload: str, *, lite: bool) -> list:
    if lite:
        parser = _Lite()
        parser.feed(payload)
        parser.close()
        if not parser.results and "no-results" not in payload:
            raise ValueError(
                "DuckDuckGo 未返回可解析的结果，可能需要验证。请稍后重试或配置 LEPUS_SEARCH_URL"
            )
        return parser.results
    try:
        response = json.loads(payload)
    except ValueError, RecursionError:
        raise ValueError("搜索服务返回无效 JSON") from None
    if not isinstance(response, dict) or not isinstance(response.get("results"), list):
        raise TypeError("搜索服务没有返回 results 列表")
    return response["results"]
