"""Static text browser engine. Runs with only the document in a fresh sandbox."""

import json
from html.parser import HTMLParser
from pathlib import Path

VOID = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}
HIDDEN = {
    "script",
    "style",
    "template",
    "noscript",
    "svg",
    "iframe",
    "object",
    "canvas",
}
BLOCK = {
    "br",
    "p",
    "li",
    "div",
    "section",
    "main",
    "article",
    "tr",
    "td",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "pre",
    "hr",
}


class Document(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hidden = []
        self.in_title = False
        self.title = []
        self.body = []
        self.links = []
        self.href = None
        self.label = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if (
            self.hidden
            or tag in HIDDEN
            or "hidden" in values
            or values.get("aria-hidden") == "true"
        ):
            if tag not in VOID:
                self.hidden.append(tag)
            return
        if tag == "title":
            self.in_title = True
        if tag in BLOCK:
            self.body.append("\n")
        if tag == "a":
            self.href = values.get("href")
            self.label = []

    def handle_endtag(self, tag):
        if self.hidden:
            if self.hidden[-1] == tag:
                self.hidden.pop()
            return
        if tag == "title":
            self.in_title = False
        if tag == "a" and self.href:
            label = " ".join("".join(self.label).split())
            if label and len(self.links) < 64 and len(self.href) <= 2048:
                self.links.append([label[:120], self.href])
            self.href = None
        if tag in BLOCK:
            self.body.append("\n")

    def handle_data(self, data):
        if self.hidden:
            return
        if self.in_title:
            self.title.append(data)
        else:
            self.body.append(data)
            if self.href:
                self.label.append(data)

    def page(self):
        text = "\n".join(
            " ".join(line.split())
            for line in "".join(self.body).splitlines()
            if line.strip()
        )
        result = {
            "title": " ".join("".join(self.title).split())[:200],
            "text": text[:8000],
            "links": [],
            "truncated": len(text) > 8000,
        }
        remaining = 12000
        for link in self.links:
            remaining -= len(json.dumps(link, ensure_ascii=False).encode())
            if remaining < 0:
                break
            result["links"].append(link)
        return result


if __name__ == "__main__":
    page = Document()
    page.feed(json.loads(Path("input.json").read_text())["html"])
    page.close()
    print(json.dumps(page.page(), ensure_ascii=False))
