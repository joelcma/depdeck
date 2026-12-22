"""Turn GitHub's rendered PR descriptions into plain text."""

import re
from html.parser import HTMLParser


class DescriptionText(HTMLParser):
    """Convert GitHub's rendered PR description HTML into readable plain text."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.lists = []
        self.links = []
        self.preformatted = False
        self.hidden = 0
        self.cells = 0

    def write(self, text):
        if text:
            self.parts.append(text)

    def newline(self, blank=False):
        if not self.parts:
            return
        trailing = 0
        for part in reversed(self.parts):
            trailing += len(part) - len(part.rstrip("\n"))
            if part.strip("\n"):
                break
        self.write("\n" * max(0, (2 if blank else 1) - trailing))

    def handle_starttag(self, tag, attrs):
        if self.hidden:
            if tag in ("script", "style"):
                self.hidden += 1
            return
        if tag in ("script", "style"):
            self.hidden = 1
        elif tag in ("p", "blockquote", "details", "summary", "div",
                     "h1", "h2", "h3", "h4", "h5", "h6"):
            self.newline(blank=tag in ("p", "h1", "h2", "h3", "h4", "h5", "h6"))
        elif tag == "pre":
            self.newline(blank=True)
            self.preformatted = True
        elif tag in ("ul", "ol"):
            self.newline()
            self.lists.append([tag, 0])
        elif tag == "li":
            self.newline()
            indent = "  " * max(0, len(self.lists) - 1)
            if self.lists and self.lists[-1][0] == "ol":
                self.lists[-1][1] += 1
                marker = f"{self.lists[-1][1]}. "
            else:
                marker = "- "
            self.write(indent + marker)
        elif tag == "a":
            self.links.append((dict(attrs).get("href"), len(self.parts)))
        elif tag == "img":
            self.write(dict(attrs).get("alt") or "")
        elif tag == "br":
            self.newline()
        elif tag == "hr":
            self.newline(blank=True)
            self.write("---")
            self.newline(blank=True)
        elif tag == "tr":
            self.newline()
            self.cells = 0
        elif tag in ("td", "th"):
            if self.cells:
                self.write(" | ")
            self.cells += 1

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if self.hidden:
            if tag in ("script", "style"):
                self.hidden -= 1
            return
        if tag == "a" and self.links:
            href, start = self.links.pop()
            label = "".join(self.parts[start:]).strip()
            if href and label and href != label and not href.startswith("#"):
                self.write(f" ({href})")
        elif tag == "pre":
            self.preformatted = False
            self.newline(blank=True)
        elif tag in ("ul", "ol"):
            if self.lists:
                self.lists.pop()
            self.newline()
        elif tag in ("li", "p", "blockquote", "details", "summary", "div", "tr",
                     "h1", "h2", "h3", "h4", "h5", "h6"):
            self.newline()

    def handle_data(self, data):
        if self.hidden:
            return
        if self.preformatted:
            self.write(data)
            return
        text = re.sub(r"\s+", " ", data)
        if not self.parts or self.parts[-1].endswith(("\n", " ")):
            text = text.lstrip()
        self.write(text)

    def text(self):
        return "".join(self.parts).strip("\n")


def format_description(html):
    parser = DescriptionText()
    parser.feed(html)
    parser.close()
    return parser.text()
