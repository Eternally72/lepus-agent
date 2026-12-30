"""Extract hosted search evidence from Responses metadata, never from guessed links."""

import json
import re
from urllib.parse import urlsplit

from lepus_agent.provider.base import ProviderError


def _hit(url, title="", excerpt="") -> dict:
    # The web tool enforces the shared public HTTPS policy before displaying any hit.
    if not isinstance(url, str) or len(url) > 2048 or not url.isprintable():
        return {}
    try:
        parsed = urlsplit(url)
        name = title or parsed.hostname
    except ValueError:
        return {}
    # Match the same page cited by web_fetch. Do not rewrite application queries.
    if parsed.query == "utm_source=openai":
        url = parsed._replace(query="").geturl()
    return {"url": url, "title": name, "content": excerpt}


def _citations(part):
    end = 0
    excerpt = ""
    for citation in part.annotations or ():
        if citation.type != "url_citation":
            continue
        start, stop = citation.start_index, citation.end_index
        if (
            type(start) is not int
            or type(stop) is not int
            or not 0 <= start <= stop <= len(part.text)
        ):
            yield _hit(citation.url, citation.title)
            continue
        # Keep the subject on a preceding line, but never cross the previous
        # citation. Adjacent citations can support the same sentence.
        span = part.text[max(end, start - 600) : start]
        span = re.sub(r"https?://\S+", "", span, flags=re.IGNORECASE)
        span = (
            re.sub(r"(?m)^\s*(?:- |#+ )", "", span).replace("**", "").strip(" \n\t()")
        )
        if span:
            excerpt = span
        end = max(end, stop)
        yield _hit(citation.url, citation.title, excerpt)


def search_results(response) -> str:
    if response.status != "completed" or not isinstance(response.output, list):
        raise ProviderError("ChatGPT 搜索未完成")
    searched = False
    citations, sources = {}, []
    for item in response.output:
        if getattr(item, "status", None) not in ("completed", None):
            raise ProviderError("ChatGPT 搜索未完成")
        if item.type == "web_search_call" and item.status == "completed":
            searched = True
            for source in getattr(item.action, "sources", None) or ():
                if source.type == "url":
                    sources.append(_hit(source.url))
        elif item.type == "message":
            for part in item.content:
                if part.type != "output_text":
                    raise ProviderError("ChatGPT 未提供可用的搜索结果")
                for hit in _citations(part):
                    if not hit:
                        continue
                    # Link deduplication must not drop a second fact from the same page.
                    entry = citations.setdefault(hit["url"], hit)
                    if hit["content"] and hit["content"] not in entry["content"]:
                        entry["content"] = (entry["content"] + " " + hit["content"])[
                            :400
                        ]
        elif item.type != "reasoning":
            raise ProviderError("ChatGPT 搜索返回了不支持的操作")
    if not searched:
        raise ProviderError("ChatGPT 未执行网页搜索")
    return json.dumps(
        {"results": list(citations.values()) or sources}, ensure_ascii=False
    )
