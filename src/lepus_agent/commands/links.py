"""Keep destinations visible in the CLI and handle TUI clicks inside Lepus."""

import re

from markdown_it.token import Token
from rich.markdown import Markdown
from rich.segment import Segment
from rich.style import Style
from rich.text import Text

from lepus_agent.tools.web import link_url

_URL = re.compile(r"""https://[^\s<>"`，。；！？、（）【】「」]+""", re.IGNORECASE)
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def _links(tokens: list[Token], tui: bool):
    """Recognize bare URLs outside code and already linked Markdown text."""
    href = ""
    label = ""
    for token in tokens:
        if token.type == "link_open":
            href = str(token.attrGet("href") or "")
            label = ""
        elif token.type == "link_close":
            if href and href != label and not tui:
                yield Token("text", "", 0, content=f" ({href})")
            href = ""
        elif token.type == "text" and href:
            label += token.content
        elif token.type == "text":
            start = 0
            for match in _URL.finditer(token.content):
                url = match.group().rstrip(".,;:!?，。")
                if url.count(")") > url.count("("):
                    url = url.rstrip(")")
                yield Token("text", "", 0, content=token.content[start : match.start()])
                yield Token("link_open", "a", 1, attrs={"href": url})
                yield Token("text", "", 0, content=url)
                yield Token("link_close", "a", -1)
                start = match.start() + len(url)
            if start:
                yield Token("text", "", 0, content=token.content[start:])
                continue
        yield token


def _style(destination: str, tui: bool) -> Style:
    try:
        url = link_url(destination)
    except ValueError:
        return Style()
    if tui:
        return Style(underline=True, meta={"lepus_url": url})
    return Style(underline=True, link=url)


class Answer(Markdown):
    def __init__(self, text: str, *, tui: bool):
        super().__init__(_CONTROL.sub("", text))
        self.tui = tui
        for block in self.parsed:
            if block.type == "inline" and block.children:
                block.children = list(_links(block.children, tui))

    def __rich_console__(self, console, options):
        for segment in super().__rich_console__(console, options):
            style = segment.style
            if style and style.link:
                style = style.update_link(None) + _style(style.link, self.tui)
            yield Segment(_CONTROL.sub("", segment.text), style, segment.control)


def search_output(text: str, *, tui: bool) -> Text:
    """Treat external titles and snippets as plain text, never as markup."""
    result = Text(text)
    for match in re.finditer(r"^链接 (https://\S+)$", text, re.MULTILINE):
        result.stylize(_style(match[1], tui), *match.span(1))
    return result
