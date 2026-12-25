"""Extract the same HTTPS destinations for display and source attribution."""

import re
from collections.abc import Iterator

from markdown_it import MarkdownIt

_URL = re.compile(r"""https://[^\s<>"`，。；！？、（）【】「」]+""", re.IGNORECASE)


def bare_links(text: str) -> Iterator[tuple[int, str]]:
    for match in _URL.finditer(text):
        url = match.group().rstrip(".,;:!?，。")
        if url.count(")") > url.count("("):
            url = url.rstrip(")")
        yield match.start(), url


def destinations(markdown: str) -> Iterator[str]:
    """Exclude code and the potentially misleading label of a Markdown link."""
    for block in MarkdownIt().parse(markdown):
        if block.type != "inline":
            continue
        linked = False
        for token in block.children or ():
            if token.type == "link_open":
                linked = True
                yield str(token.attrGet("href") or "")
            elif token.type == "link_close":
                linked = False
            elif token.type == "text" and not linked:
                for _, url in bare_links(token.content):
                    yield url
