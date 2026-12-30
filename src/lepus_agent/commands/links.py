"""Keep destinations visible in the CLI and handle TUI clicks inside Lepus."""

import re
from urllib.parse import urlsplit

from markdown_it.token import Token
from rich.markdown import CodeBlock, Markdown
from rich.segment import Segment
from rich.style import Style
from rich.syntax import ANSISyntaxTheme, Syntax
from rich.text import Text

from lepus_agent.shared.links import bare_links
from lepus_agent.tools import desktop
from lepus_agent.tools.search import RESULT_LINK
from lepus_agent.tools.web import link_url

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def _links(tokens: list[Token], *, compact: bool):
    """Recognize bare URLs outside code and already linked Markdown text."""
    href = ""
    label = ""
    for token in tokens:
        if token.type == "link_open":
            href = str(token.attrGet("href") or "")
            label = ""
        elif token.type == "link_close":
            if href and href != label:
                # The desktop confirmation shows the full destination before
                # opening. Elsewhere leave a copyable URL in the transcript.
                target = href
                if compact:
                    try:
                        target = urlsplit(link_url(href)).netloc
                    except ValueError:
                        pass
                yield Token("text", "", 0, content=f" ({target})")
            href = ""
        elif token.type == "text" and href:
            label += token.content
        elif token.type == "text":
            start = 0
            for offset, url in bare_links(token.content):
                yield Token("text", "", 0, content=token.content[start:offset])
                yield Token("link_open", "a", 1, attrs={"href": url})
                yield Token("text", "", 0, content=url)
                yield Token("link_close", "a", -1)
                start = offset + len(url)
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


_MONO = ANSISyntaxTheme(
    {
        ("Keyword",): Style(bold=True),
        ("Name", "Builtin"): Style(bold=True),
        ("Comment",): Style(dim=True),
    }
)


class _CodeBlock(CodeBlock):
    """Align code with the response and keep the terminal background."""

    def __rich_console__(self, console, options):
        if self.theme != "mono":
            yield from super().__rich_console__(console, options)
            return
        yield Syntax(
            str(self.text).rstrip(), self.lexer_name, theme=_MONO, word_wrap=True
        )


class Answer(Markdown):
    elements = Markdown.elements | {"fence": _CodeBlock, "code_block": _CodeBlock}

    def __init__(self, text: str, *, tui: bool):
        super().__init__(_CONTROL.sub("", text), code_theme="mono")
        self.tui = tui
        compact = tui and desktop.available()
        for block in self.parsed:
            if block.type == "inline" and block.children:
                block.children = list(_links(block.children, compact=compact))

    def __rich_console__(self, console, options):
        for segment in super().__rich_console__(console, options):
            style = segment.style
            if style and style.link:
                style = style.update_link(None) + _style(style.link, self.tui)
            yield Segment(_CONTROL.sub("", segment.text), style, segment.control)


def search_output(text: str, *, tui: bool) -> Text:
    """Treat external titles and snippets as plain text, never as markup."""
    result = Text(text)
    for match in RESULT_LINK.finditer(text):
        result.stylize(_style(match[1], tui), *match.span(1))
    return result
