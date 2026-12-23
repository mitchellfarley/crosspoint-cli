"""Plain text / Markdown / HTML -> a minimal, valid EPUB. Standard library only.

The Markdown support is deliberately small (see ``markdown_to_chapters``);
anything it does not understand is kept as literal text. Output is
deterministic: the same input always produces the same bytes.
"""
from __future__ import annotations

import html
import os
import pathlib
import re
import uuid
import zipfile
from html.parser import HTMLParser
from typing import List, Optional, Sequence, Tuple, Union

from .errors import ConversionError, LocalPathError

SUPPORTED_SOURCE_SUFFIXES = (".txt", ".md", ".markdown", ".html", ".htm")

_ZIP_DATE = (1980, 1, 1, 0, 0, 0)
_MODIFIED = "2000-01-01T00:00:00Z"      # fixed so output is deterministic
_UUID_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "https://github.com/crosspoint-cli/convert")
_XML_INVALID = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
_SAFE_URL = re.compile(r"^(https?:|mailto:|#|/|\./|\.\./|[^:/?#]+(?:[/?#]|$))", re.IGNORECASE)

_CSS = """\
body { margin: 0 4%; line-height: 1.4; }
h1, h2, h3, h4, h5, h6 { line-height: 1.2; margin: 1.2em 0 0.5em; }
p { margin: 0 0 0.8em; }
pre { white-space: pre-wrap; font-family: monospace; font-size: 0.9em; margin: 0 0 0.8em; }
code { font-family: monospace; }
blockquote { margin: 0 0 0.8em 1.2em; font-style: italic; }
hr { border: 0; border-top: 1px solid #888; margin: 1.2em 20%; }
ul, ol { margin: 0 0 0.8em; padding-left: 1.4em; }
table { border-collapse: collapse; margin: 0 0 0.8em; }
td, th { border: 1px solid #888; padding: 0.2em 0.4em; }
"""


def _esc(text: str) -> str:
    return html.escape(text, quote=True)


def _clean(text: str) -> str:
    """Normalise newlines and drop characters XML cannot carry."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return _XML_INVALID.sub("", text)


def _safe_url(url: str) -> bool:
    return bool(_SAFE_URL.match(url.strip()))


# --------------------------------------------------------------------------- plain text

def text_to_chapters(text: str) -> List[Tuple[str, str]]:
    """Blank-line-separated paragraphs, one chapter. The chapter title is left
    empty; ``convert_to_epub`` fills in the book title."""
    text = _clean(text)
    paragraphs = []
    for block in re.split(r"\n[ \t]*\n", text):
        lines = [line.strip() for line in block.split("\n") if line.strip()]
        if lines:
            paragraphs.append("<p>%s</p>" % "<br/>\n".join(_esc(line) for line in lines))
    return [("", "\n".join(paragraphs))]


# --------------------------------------------------------------------------- Markdown

_MD_HEADING = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))?[ \t]*$")
_MD_HR = re.compile(r"^ {0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$")
_MD_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_MD_ITEM = re.compile(r"^( *)([-*+]|\d{1,9}[.)])[ \t]+(.*)$")
_MD_QUOTE = re.compile(r"^ {0,3}>[ \t]?(.*)$")
_MD_CODE = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)", re.DOTALL)
_MD_LINK = re.compile(r"\[([^\]\n]+)\]\(\s*([^)\s]+)\s*\)")
_MD_STRONG = re.compile(r"(\*\*|__)(?=\S)(.+?)(?<=\S)\1", re.DOTALL)
_MD_EM_STAR = re.compile(r"\*(?=[^\s*])(.+?)(?<=[^\s*])\*", re.DOTALL)
_MD_EM_UNDER = re.compile(r"(?<![A-Za-z0-9_])_(?=[^\s_])(.+?)(?<=[^\s_])_(?![A-Za-z0-9_])", re.DOTALL)
_MD_TOKEN = re.compile("\x00(\\d+)\x00")


def _md_inline(text: str) -> str:
    """Inline Markdown -> XHTML. Everything is escaped; only the few supported
    constructs produce tags."""
    stash: List[str] = []

    def _keep(fragment: str) -> str:
        stash.append(fragment)
        return "\x00%d\x00" % (len(stash) - 1)

    def _code(match: "re.Match[str]") -> str:
        return _keep("<code>%s</code>" % _esc(match.group(2).strip("\n").replace("\n", " ")))

    text = _MD_CODE.sub(_code, text)
    text = _esc(text)

    def _emphasis(fragment: str) -> str:
        fragment = _MD_STRONG.sub(lambda m: "<strong>%s</strong>" % m.group(2), fragment)
        fragment = _MD_EM_STAR.sub(lambda m: "<em>%s</em>" % m.group(1), fragment)
        fragment = _MD_EM_UNDER.sub(lambda m: "<em>%s</em>" % m.group(1), fragment)
        return fragment

    def _link(match: "re.Match[str]") -> str:
        label, url = match.group(1), html.unescape(match.group(2))
        if not _safe_url(url):
            return match.group(0)
        return _keep('<a href="%s">%s</a>' % (_esc(url), _emphasis(label)))

    text = _MD_LINK.sub(_link, text)
    text = _emphasis(text)
    # Hard line breaks: two trailing spaces or a backslash before the newline.
    text = re.sub(r"(?: {2,}|\\)\n", "<br/>\n", text)

    def _restore(value: str) -> str:
        previous = None
        while previous != value:
            previous = value
            value = _MD_TOKEN.sub(lambda m: stash[int(m.group(1))], value)
        return value

    return _restore(text)


def _plain(xhtml: str) -> str:
    """Text of an XHTML fragment (for titles)."""
    return html.unescape(re.sub(r"<[^>]+>", "", xhtml)).strip()


def _md_list(lines: List[str]) -> str:
    """Render the lines of one list (possibly with nested lists)."""
    first = _MD_ITEM.match(lines[0])
    assert first is not None
    base_indent = len(first.group(1))
    ordered = first.group(2)[0].isdigit()
    items: List[List[str]] = []
    for line in lines:
        match = _MD_ITEM.match(line)
        if match and len(match.group(1)) <= base_indent + 1:
            items.append([match.group(3)])
        elif items:
            items[-1].append(line)
    out = ["<ol>" if ordered else "<ul>"]
    for item in items:
        head = [item[0]]
        rest = item[1:]
        index = 0
        while index < len(rest) and rest[index].strip() and not _MD_ITEM.match(rest[index]):
            head.append(rest[index].strip())
            index += 1
        body = _md_inline("\n".join(head))
        tail = [line for line in rest[index:]]
        while tail and not tail[0].strip():
            tail.pop(0)
        if tail:
            indent = min(len(line) - len(line.lstrip(" ")) for line in tail if line.strip())
            nested = [line[indent:] if line.strip() else "" for line in tail]
            body += "\n" + "\n".join(_md_blocks(nested))
        out.append("<li>%s</li>" % body)
    out.append("</ol>" if ordered else "</ul>")
    return "\n".join(out)


def _md_blocks(lines: List[str]) -> List[str]:
    """Block-level Markdown -> list of XHTML block strings."""
    blocks: List[str] = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if not line.strip():
            i += 1
            continue

        fence = _MD_FENCE.match(line)
        if fence:
            marker = fence.group(1)
            code: List[str] = []
            j = i + 1
            closed = False
            while j < n:
                stripped = lines[j].strip()
                if stripped.startswith(marker) and not stripped.strip(marker[0]):
                    closed = True
                    break
                code.append(lines[j])
                j += 1
            if closed:
                blocks.append("<pre><code>%s</code></pre>" % _esc("\n".join(code)))
                i = j + 1
                continue
            # An unclosed fence is not a code block: keep it as literal text.

        if _MD_HR.match(line):
            blocks.append("<hr/>")
            i += 1
            continue

        heading = _MD_HEADING.match(line)
        if heading:
            level = len(heading.group(1))
            content = re.sub(r"[ \t]+#+$", "", heading.group(2) or "").strip()
            blocks.append("<h%d>%s</h%d>" % (level, _md_inline(content), level))
            i += 1
            continue

        if _MD_QUOTE.match(line):
            inner: List[str] = []
            while i < n and lines[i].strip():
                quote = _MD_QUOTE.match(lines[i])
                inner.append(quote.group(1) if quote else lines[i])
                i += 1
            blocks.append("<blockquote>\n%s\n</blockquote>" % "\n".join(_md_blocks(inner) or ["<p></p>"]))
            continue

        if _MD_ITEM.match(line):
            chunk: List[str] = []
            opener = _MD_ITEM.match(line)
            base = len(opener.group(1))  # type: ignore[union-attr]
            numbered = opener.group(2)[0].isdigit()  # type: ignore[union-attr]
            while i < n:
                current = lines[i]
                sibling = _MD_ITEM.match(current)
                if (chunk and sibling and len(sibling.group(1)) <= base + 1
                        and sibling.group(2)[0].isdigit() != numbered):
                    break  # "1." after "-" (or the reverse) starts a new list
                if not current.strip():
                    # A blank line stays in the list only if the list goes on after it.
                    k = i + 1
                    while k < n and not lines[k].strip():
                        k += 1
                    if k < n and (_MD_ITEM.match(lines[k]) or lines[k].startswith("  ")):
                        chunk.append("")
                        i += 1
                        continue
                    break
                if (chunk and not _MD_ITEM.match(current) and not current.startswith(" ")
                        and (_MD_HEADING.match(current) or _MD_FENCE.match(current)
                             or _MD_QUOTE.match(current) or _MD_HR.match(current))):
                    break
                chunk.append(current)
                i += 1
            blocks.append(_md_list(chunk))
            continue

        paragraph: List[str] = [line]
        i += 1
        while i < n and lines[i].strip():
            nxt = lines[i]
            if (_MD_HEADING.match(nxt) or _MD_HR.match(nxt) or _MD_QUOTE.match(nxt)
                    or _MD_ITEM.match(nxt)):
                break
            if _MD_FENCE.match(nxt):
                # Only a fence that is closed later starts a code block.
                marker = _MD_FENCE.match(nxt).group(1)  # type: ignore[union-attr]
                if any(l.strip().startswith(marker) and not l.strip().strip(marker[0])
                       for l in lines[i + 1:]):
                    break
            paragraph.append(nxt)
            i += 1
        text = "\n".join(part.strip(" \t") if not part.endswith("  ") else part.lstrip(" \t")
                         for part in paragraph)
        blocks.append("<p>%s</p>" % _md_inline(text.rstrip()))
    return blocks


def markdown_to_chapters(text: str) -> List[Tuple[str, str]]:
    """Minimal Markdown: headings, paragraphs, emphasis/strong, inline code,
    fenced code, lists, block quotes, rules and links. A new chapter starts at
    each level-1 heading. Text before the first one becomes its own chapter
    with an empty title."""
    blocks = _md_blocks(_clean(text).expandtabs(4).split("\n"))
    chapters: List[Tuple[str, List[str]]] = []
    for block in blocks:
        if block.startswith("<h1>"):
            chapters.append((_plain(block), [block]))
        else:
            if not chapters:
                chapters.append(("", []))
            chapters[-1][1].append(block)
    if not chapters:
        chapters.append(("", []))
    return [(title, "\n".join(body)) for title, body in chapters]


# --------------------------------------------------------------------------- HTML

_HTML_DROP = frozenset(["script", "style", "head", "noscript", "template", "iframe", "object",
                        "embed", "svg", "math", "canvas", "audio", "video", "select",
                        "textarea", "button", "map"])
_HTML_BLOCK = frozenset(["p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li",
                         "blockquote", "pre", "table", "thead", "tbody", "tfoot", "tr", "td",
                         "th", "dl", "dt", "dd"])
_HTML_INLINE = frozenset(["em", "strong", "b", "i", "u", "s", "code", "a", "span", "sub", "sup",
                          "small", "cite", "q", "kbd", "samp", "var", "abbr", "mark", "del",
                          "ins", "tt"])
_HTML_VOID = frozenset(["br", "hr"])
_HTML_RENAME = {"section": "div", "article": "div", "main": "div", "aside": "div",
                "header": "div", "footer": "div", "nav": "div", "figure": "div",
                "figcaption": "p", "address": "div", "center": "div", "tt": "code",
                "strike": "s"}
# Tags that may only appear inside a particular kind of parent.
_HTML_NEEDS_PARENT = {"li": ("ul", "ol"), "tr": ("table", "thead", "tbody", "tfoot"),
                      "td": ("tr",), "th": ("tr",), "thead": ("table",), "tbody": ("table",),
                      "tfoot": ("table",), "dt": ("dl",), "dd": ("dl",)}
# Containers whose direct children must be elements, never bare text.
_HTML_NO_TEXT = frozenset(["ul", "ol", "table", "thead", "tbody", "tfoot", "tr", "dl"])


class _HtmlToXhtml(HTMLParser):
    """Turns arbitrary HTML into well-formed XHTML limited to common tags."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.chapters: List[Tuple[str, List[str]]] = []
        self.doc_title = ""
        self._out: List[str] = []
        self._chapter_title = ""
        self._stack: List[str] = []
        self._drop: List[str] = []
        self._in_title = False
        self._title_parts: List[str] = []
        self._h1_parts: Optional[List[str]] = None
        self.first_heading = ""
        self._heading_parts: Optional[List[str]] = None

    # -- helpers
    def _open(self, tag: str, attrs: str = "") -> None:
        self._out.append("<%s%s>" % (tag, attrs))
        self._stack.append(tag)

    def _close_top(self) -> None:
        tag = self._stack.pop()
        self._out.append("</%s>" % tag)
        if tag == "h1" and self._h1_parts is not None:
            if not self._chapter_title:
                self._chapter_title = " ".join("".join(self._h1_parts).split())
            self._h1_parts = None
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6") and self._heading_parts is not None:
            if not self.first_heading:
                self.first_heading = " ".join("".join(self._heading_parts).split())
            self._heading_parts = None

    def _close_through(self, tag: str) -> None:
        while self._stack:
            top = self._stack[-1]
            self._close_top()
            if top == tag:
                break

    def _close_all(self) -> None:
        while self._stack:
            self._close_top()

    def _flush_chapter(self) -> None:
        self._close_all()
        body = "".join(self._out).strip()
        if body:
            self.chapters.append((self._chapter_title, [body]))
        self._out = []
        self._chapter_title = ""

    def _ensure_text_container(self) -> None:
        """Make sure bare text or an inline tag has a block element to live in."""
        while self._stack and self._stack[-1] in _HTML_NO_TEXT:
            top = self._stack[-1]
            if top in ("ul", "ol"):
                self._open("li")
            elif top == "dl":
                self._open("dd")
            elif top == "tr":
                self._open("td")
            else:
                self._open("tr")
        if not self._stack or self._stack[-1] in ("div", "blockquote"):
            self._open("p")

    # -- parser callbacks
    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if self._drop:
            if tag in _HTML_DROP:
                self._drop.append(tag)
            elif tag == "title" and self._drop == ["head"]:
                self._in_title = True
            return
        if tag == "title":
            self._in_title = True
            return
        if tag in _HTML_DROP:
            self._drop.append(tag)
            return
        if tag == "img":
            alt = dict(attrs).get("alt") or ""
            if alt.strip():
                self.handle_data(alt)
            return
        tag = _HTML_RENAME.get(tag, tag)
        if tag in _HTML_VOID:
            if tag == "hr":
                self._block_boundary()
                while self._stack and self._stack[-1] in _HTML_NO_TEXT:
                    self._ensure_text_container()
                    if self._stack and self._stack[-1] == "p":
                        self._close_top()
                        break
                self._out.append("<hr/>")
            else:
                self._ensure_text_container()
                self._out.append("<br/>")
            return
        if tag in _HTML_BLOCK:
            self._start_block(tag)
            return
        if tag in _HTML_INLINE:
            self._ensure_text_container()
            attr_text = ""
            if tag == "a":
                href = dict(attrs).get("href")
                if href and _safe_url(href):
                    attr_text = ' href="%s"' % _esc(_XML_INVALID.sub("", href.strip()))
            self._open(tag, attr_text)
            return
        # Unknown tag: dropped, its text content is kept.

    def _block_boundary(self) -> None:
        """A block element is starting: close an open paragraph or heading and
        anything inline inside it."""
        for closer in ("p", "h1", "h2", "h3", "h4", "h5", "h6", "pre"):
            if closer in self._stack:
                self._close_through(closer)

    def _start_block(self, tag: str) -> None:
        if tag == "h1":
            self._flush_chapter()
            self._open("h1")
            self._h1_parts = []
            self._heading_parts = []
            return
        self._block_boundary()
        # Implied end tags.
        if tag == "li":
            self._close_to_parent(("ul", "ol"), ("li",))
        elif tag in ("dt", "dd"):
            self._close_to_parent(("dl",), ("dt", "dd"))
        elif tag == "tr":
            self._close_to_parent(("table", "thead", "tbody", "tfoot"), ("tr", "td", "th"))
        elif tag in ("td", "th"):
            self._close_to_parent(("tr",), ("td", "th"))
        elif tag in ("thead", "tbody", "tfoot"):
            self._close_to_parent(("table",), ("thead", "tbody", "tfoot", "tr", "td", "th"))
        # Supply a missing required parent.
        needed = _HTML_NEEDS_PARENT.get(tag)
        if needed and (not self._stack or self._stack[-1] not in needed):
            self._start_block(needed[0])
        elif not needed and self._stack and self._stack[-1] in _HTML_NO_TEXT:
            # e.g. a <div> directly inside <ul>: give it a legal wrapper.
            self._ensure_text_container()
            if self._stack and self._stack[-1] == "p":
                self._stack.pop()
                self._out.pop()
        self._open(tag)
        if tag in ("h2", "h3", "h4", "h5", "h6"):
            self._heading_parts = []

    def _close_to_parent(self, parents: Tuple[str, ...], closable: Tuple[str, ...]) -> None:
        """Close open ``closable`` elements back to the nearest ``parents`` element."""
        for index in range(len(self._stack) - 1, -1, -1):
            if self._stack[index] in parents:
                while len(self._stack) > index + 1:
                    self._close_top()
                return
            if self._stack[index] not in closable and self._stack[index] in _HTML_BLOCK:
                # some other block is in between (for example a nested list): stop
                return

    def handle_startendtag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in ("br", "hr", "img"):
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
            if not self.doc_title:
                self.doc_title = " ".join("".join(self._title_parts).split())
            return
        if self._drop:
            if tag == self._drop[-1]:
                self._drop.pop()
            elif tag in self._drop:
                del self._drop[self._drop.index(tag):]
            return
        tag = _HTML_RENAME.get(tag, tag)
        if tag in self._stack:
            self._close_through(tag)

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_parts.append(data)
            return
        if self._drop:
            return
        data = _XML_INVALID.sub("", data)
        if not data:
            return
        if not data.strip():
            if self._stack and self._stack[-1] not in _HTML_NO_TEXT:
                self._out.append(data if "pre" in self._stack else " " if "\n" not in data else "\n")
            return
        self._ensure_text_container()
        if self._h1_parts is not None:
            self._h1_parts.append(data)
        if self._heading_parts is not None:
            self._heading_parts.append(data)
        self._out.append(_esc(data))

    def finish(self) -> None:
        self.close()
        self._flush_chapter()


def _html_parse(text: str) -> Tuple[List[Tuple[str, str]], str, str]:
    """(chapters, <title> text, first heading text)."""
    parser = _HtmlToXhtml()
    try:
        parser.feed(_clean(text))
        parser.finish()
    except Exception as exc:  # html.parser is lenient; this is a last resort
        raise ConversionError("Could not read the HTML: %s." % exc)
    chapters = [(title, "\n".join(body)) for title, body in parser.chapters]
    if not chapters:
        chapters = [("", "")]
    return chapters, parser.doc_title, parser.first_heading


def html_to_chapters(text: str) -> List[Tuple[str, str]]:
    """HTML -> chapters of well-formed XHTML. Scripts, styles, the head,
    comments and all attributes except safe link targets are dropped; images
    are replaced by their alt text. A new chapter starts at each <h1>."""
    return _html_parse(text)[0]


# --------------------------------------------------------------------------- EPUB

def _chapter_document(title: str, body: str, language: str) -> str:
    lang = _esc(language)
    return ('<?xml version="1.0" encoding="utf-8"?>\n'
            '<!DOCTYPE html>\n'
            '<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="%s" lang="%s">\n'
            '<head>\n<meta charset="utf-8"/>\n<title>%s</title>\n'
            '<link rel="stylesheet" type="text/css" href="style.css"/>\n</head>\n'
            '<body>\n%s\n</body>\n</html>\n') % (lang, lang, _esc(title), body or "<p></p>")


def build_epub(dest: Union[str, os.PathLike], *, title: str, author: Optional[str],
               chapters: Sequence[Tuple[str, str]], language: str = "en",
               identifier: Optional[str] = None) -> pathlib.Path:
    """Write an EPUB 3 file (with an EPUB 2 NCX) and return its path.

    ``chapters`` is a sequence of (title, xhtml_body); each body must already
    be well-formed XHTML block content. Replaces ``dest`` if it exists; the
    no-overwrite check is ``convert_to_epub``'s job.
    """
    dest_path = pathlib.Path(dest)
    chapters = [(_XML_INVALID.sub("", t), _XML_INVALID.sub("", b)) for t, b in chapters]
    if not chapters:
        raise ConversionError("There is nothing to put in the book: no chapters were found.")
    title = _XML_INVALID.sub("", title).strip() or "Untitled"
    author = _XML_INVALID.sub("", author).strip() if author else None
    language = (language or "en").strip() or "en"
    if identifier is None:
        seed = "\x1f".join([title, author or "", language] + [t + "\x1e" + b for t, b in chapters])
        identifier = "urn:uuid:%s" % uuid.uuid5(_UUID_NAMESPACE, seed)

    labels = []
    for index, (chapter_title, _body) in enumerate(chapters, 1):
        label = chapter_title.strip()
        if not label:
            label = title if len(chapters) == 1 else "Part %d" % index
        labels.append(label)
    names = ["chapter-%03d.xhtml" % index for index in range(1, len(chapters) + 1)]

    manifest = ['<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
                '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
                '<item id="css" href="style.css" media-type="text/css"/>']
    spine = []
    for index, name in enumerate(names, 1):
        manifest.append('<item id="chapter-%03d" href="%s" media-type="application/xhtml+xml"/>'
                        % (index, name))
        spine.append('<itemref idref="chapter-%03d"/>' % index)

    creator = ""
    if author:
        creator = "<dc:creator>%s</dc:creator>\n" % _esc(author)
    opf = ('<?xml version="1.0" encoding="utf-8"?>\n'
           '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="book-id">\n'
           '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
           '<dc:identifier id="book-id">%s</dc:identifier>\n'
           '<dc:title>%s</dc:title>\n'
           '<dc:language>%s</dc:language>\n'
           '%s'
           '<meta property="dcterms:modified">%s</meta>\n'
           '</metadata>\n'
           '<manifest>\n%s\n</manifest>\n'
           '<spine toc="ncx">\n%s\n</spine>\n'
           '</package>\n') % (_esc(identifier), _esc(title), _esc(language), creator, _MODIFIED,
                              "\n".join(manifest), "\n".join(spine))

    nav_items = "\n".join('<li><a href="%s">%s</a></li>' % (name, _esc(label))
                          for name, label in zip(names, labels))
    lang = _esc(language)
    nav = ('<?xml version="1.0" encoding="utf-8"?>\n'
           '<!DOCTYPE html>\n'
           '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" '
           'xml:lang="%s" lang="%s">\n'
           '<head>\n<meta charset="utf-8"/>\n<title>%s</title>\n</head>\n'
           '<body>\n<nav epub:type="toc" id="toc">\n<h1>Contents</h1>\n<ol>\n%s\n</ol>\n</nav>\n'
           '</body>\n</html>\n') % (lang, lang, _esc(title), nav_items)

    nav_points = "\n".join(
        '<navPoint id="nav-%03d" playOrder="%d"><navLabel><text>%s</text></navLabel>'
        '<content src="%s"/></navPoint>' % (index, index, _esc(label), name)
        for index, (name, label) in enumerate(zip(names, labels), 1))
    ncx = ('<?xml version="1.0" encoding="utf-8"?>\n'
           '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
           '<head>\n<meta name="dtb:uid" content="%s"/>\n<meta name="dtb:depth" content="1"/>\n'
           '<meta name="dtb:totalPageCount" content="0"/>\n<meta name="dtb:maxPageNumber" content="0"/>\n'
           '</head>\n'
           '<docTitle><text>%s</text></docTitle>\n'
           '<navMap>\n%s\n</navMap>\n</ncx>\n') % (_esc(identifier), _esc(title), nav_points)

    container = ('<?xml version="1.0" encoding="utf-8"?>\n'
                 '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
                 '<rootfiles>\n<rootfile full-path="OEBPS/content.opf" '
                 'media-type="application/oebps-package+xml"/>\n</rootfiles>\n</container>\n')

    files: List[Tuple[str, str]] = [
        ("META-INF/container.xml", container),
        ("OEBPS/content.opf", opf),
        ("OEBPS/nav.xhtml", nav),
        ("OEBPS/toc.ncx", ncx),
        ("OEBPS/style.css", _CSS),
    ]
    for name, label, (_t, body) in zip(names, labels, chapters):
        files.append(("OEBPS/" + name, _chapter_document(label, body, language)))

    def _info(name: str, method: int) -> zipfile.ZipInfo:
        info = zipfile.ZipInfo(name, date_time=_ZIP_DATE)
        info.compress_type = method
        info.create_system = 3                 # same bytes on every platform
        info.external_attr = 0o100644 << 16
        return info

    tmp_path = dest_path.with_name(dest_path.name + ".part")
    try:
        with zipfile.ZipFile(tmp_path, "w") as archive:
            archive.writestr(_info("mimetype", zipfile.ZIP_STORED), b"application/epub+zip")
            for name, content in files:
                archive.writestr(_info(name, zipfile.ZIP_DEFLATED), content.encode("utf-8"))
        os.replace(tmp_path, dest_path)
    except OSError as exc:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise LocalPathError("Could not write %s: %s." % (dest_path, exc.strerror or exc))
    return dest_path


# --------------------------------------------------------------------------- front door

def _decode(data: bytes, source: pathlib.Path) -> str:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = data.decode("cp1252")
        except UnicodeDecodeError:
            raise ConversionError("%s is not text this tool can read (tried UTF-8 and "
                                  "Windows-1252). Save it as UTF-8 and try again." % source)
    if "\x00" in text:
        raise ConversionError("%s looks like a binary file, not text. Only %s files can be "
                              "converted." % (source, ", ".join(SUPPORTED_SOURCE_SUFFIXES)))
    return text


def _convert_with_info(source: Union[str, os.PathLike],
                       dest: Optional[Union[str, os.PathLike]] = None, *,
                       title: Optional[str] = None, author: Optional[str] = None,
                       language: str = "en") -> Tuple[pathlib.Path, int]:
    """convert_to_epub, also returning the number of chapters."""
    source_path = pathlib.Path(source)
    suffix = source_path.suffix.lower()
    if not source_path.exists():
        raise LocalPathError("There is no file called %s." % source_path)
    if not source_path.is_file():
        raise LocalPathError("%s is not a file." % source_path)
    if suffix not in SUPPORTED_SOURCE_SUFFIXES:
        raise ConversionError("Cannot convert %s: only %s files can be turned into an EPUB."
                              % (source_path, ", ".join(SUPPORTED_SOURCE_SUFFIXES)))
    dest_path = pathlib.Path(dest) if dest is not None else source_path.with_suffix(".epub")
    if dest_path.exists():
        raise LocalPathError("%s already exists. Choose another name with -o, or remove it first."
                             % dest_path)
    try:
        data = source_path.read_bytes()
    except OSError as exc:
        raise LocalPathError("Could not read %s: %s." % (source_path, exc.strerror or exc))
    text = _decode(data, source_path)

    heading = ""
    if suffix == ".txt":
        chapters = text_to_chapters(text)
    elif suffix in (".md", ".markdown"):
        chapters = markdown_to_chapters(text)
        match = re.search(r"<h[1-6]>(.*?)</h[1-6]>", "\n".join(b for _t, b in chapters), re.DOTALL)
        if match:
            heading = _plain(match.group(1))
    else:
        chapters, doc_title, first_heading = _html_parse(text)
        heading = first_heading or doc_title

    book_title = (title or "").strip() or heading or source_path.stem
    if not any(body.strip() for _t, body in chapters):
        raise ConversionError("%s has no text to convert." % source_path)
    build_epub(dest_path, title=book_title, author=author, chapters=chapters, language=language)
    return dest_path, len(chapters)


def convert_to_epub(source: Union[str, os.PathLike],
                    dest: Optional[Union[str, os.PathLike]] = None, *,
                    title: Optional[str] = None, author: Optional[str] = None,
                    language: str = "en") -> pathlib.Path:
    """Convert a .txt, .md, .markdown, .html or .htm file to EPUB.

    ``dest`` defaults to the source with the suffix ``.epub``. Refuses to
    overwrite an existing ``dest`` (LocalPathError). An unsupported suffix or
    input that cannot be decoded raises ConversionError.
    """
    return _convert_with_info(source, dest, title=title, author=author, language=language)[0]
