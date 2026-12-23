"""Text / Markdown / HTML to EPUB (architecture 11)."""
from __future__ import annotations

import re
import struct
import unittest
import xml.dom.minidom
import zipfile

try:
    from tests import support
except ImportError:
    import support

from xpoint import convert, errors

MARKDOWN = """# Chapter One

Plain paragraph with **bold**, *emphasis*, _also emphasis_ and `inline code`.

## A section

- first item
- second item

1. step one
2. step two

> a quoted line

```
print("fenced <code> & more")
```

A [link](https://example.org/a?b=1&c=2) and a raw <script>alert(1)</script> tag.

---

# Chapter Two

Second chapter text with an ampersand & a less-than <.
"""

HTML = """<!DOCTYPE html>
<html><head><title>Head Title</title><style>p { color: red }</style>
<script>var secret = "SCRIPT-SECRET";</script></head>
<body onload="evil()">
<!-- COMMENT-SECRET -->
<h1>First Part</h1>
<p onclick="evil()" class="x">Hello <b>bold</b> and <i>italic</i><br>line two
<p>Unclosed paragraph &amp; an entity &nbsp; here
<img src="cover.png" alt="ALT-TEXT-KEPT">
<script>document.write("SCRIPT-SECRET")</script>
<ul><li>one<li>two</ul>
<h1>Second Part</h1>
<p>More text <a href="https://example.org/">a link</a></p>
</body></html>
"""


def parse_fragment(body: str) -> xml.dom.minidom.Document:
    """Chapter bodies must be well-formed XHTML fragments."""
    wrapped = ('<?xml version="1.0" encoding="utf-8"?><div xmlns="http://www.w3.org/1999/xhtml" '
               'xmlns:epub="http://www.idpf.org/2007/ops">%s</div>' % body)
    return xml.dom.minidom.parseString(wrapped.encode("utf-8"))


def text_of(node) -> str:
    out = []
    for child in node.childNodes:
        if child.nodeType == child.TEXT_NODE:
            out.append(child.data)
        else:
            out.append(text_of(child))
    return "".join(out)


class EpubStructure(support.TempDirCase):
    def make(self, name="book.md", data=MARKDOWN.encode("utf-8"), **kwargs):
        source = self.write_local(name, data)
        return convert.convert_to_epub(source, **kwargs)

    def test_default_destination_and_return_value(self):
        out = self.make()
        self.assertEqual(out, self.tmp / "book.epub")
        self.assertTrue(out.is_file())
        self.assertTrue(zipfile.is_zipfile(str(out)))

    def test_mimetype_is_first_stored_and_has_no_extra_field(self):
        out = self.make()
        with zipfile.ZipFile(str(out)) as archive:
            self.assertIsNone(archive.testzip())
            first = archive.infolist()[0]
            self.assertEqual(first.filename, "mimetype")
            self.assertEqual(first.compress_type, zipfile.ZIP_STORED)
            self.assertEqual(first.extra, b"")
            self.assertEqual(archive.read("mimetype"), b"application/epub+zip")
        raw = out.read_bytes()
        # Local file header: the OCF rule is that the mimetype is readable at byte 38.
        self.assertEqual(raw[:4], b"PK\x03\x04")
        method, = struct.unpack("<H", raw[8:10])
        name_len, extra_len = struct.unpack("<HH", raw[26:30])
        self.assertEqual((method, name_len, extra_len), (0, 8, 0))
        self.assertEqual(raw[30:38], b"mimetype")
        self.assertEqual(raw[38:58], b"application/epub+zip")

    def test_required_members(self):
        with zipfile.ZipFile(str(self.make())) as archive:
            names = archive.namelist()
        for required in ("mimetype", "META-INF/container.xml", "OEBPS/content.opf", "OEBPS/nav.xhtml",
                         "OEBPS/toc.ncx", "OEBPS/style.css", "OEBPS/chapter-001.xhtml",
                         "OEBPS/chapter-002.xhtml"):
            self.assertIn(required, names)
        self.assertEqual(len(names), len(set(names)))

    def test_container_points_at_the_package(self):
        with zipfile.ZipFile(str(self.make())) as archive:
            doc = xml.dom.minidom.parseString(archive.read("META-INF/container.xml"))
        self.assertEqual(doc.documentElement.namespaceURI, "urn:oasis:names:tc:opendocument:xmlns:container")
        rootfiles = doc.getElementsByTagName("rootfile")
        self.assertEqual(len(rootfiles), 1)
        self.assertEqual(rootfiles[0].getAttribute("full-path"), "OEBPS/content.opf")
        self.assertEqual(rootfiles[0].getAttribute("media-type"), "application/oebps-package+xml")

    def test_every_xml_member_is_well_formed(self):
        with zipfile.ZipFile(str(self.make())) as archive:
            for name in archive.namelist():
                if name.endswith((".xml", ".opf", ".ncx", ".xhtml")):
                    try:
                        xml.dom.minidom.parseString(archive.read(name))
                    except Exception as exc:  # pragma: no cover - failure path
                        self.fail("%s is not well-formed XML: %s" % (name, exc))

    def test_package_document(self):
        out = self.make(title="My <Title> & Co", author="Ann Author", language="de")
        with zipfile.ZipFile(str(out)) as archive:
            names = set(archive.namelist())
            opf = xml.dom.minidom.parseString(archive.read("OEBPS/content.opf"))
        package = opf.documentElement
        self.assertEqual(package.getAttribute("version")[:1], "3")
        self.assertEqual(text_of(opf.getElementsByTagName("dc:title")[0]), "My <Title> & Co")
        self.assertEqual(text_of(opf.getElementsByTagName("dc:creator")[0]), "Ann Author")
        self.assertEqual(text_of(opf.getElementsByTagName("dc:language")[0]), "de")
        identifier = opf.getElementsByTagName("dc:identifier")[0]
        self.assertTrue(text_of(identifier).strip())
        self.assertEqual(package.getAttribute("unique-identifier"), identifier.getAttribute("id"))
        modified = [m for m in opf.getElementsByTagName("meta") if m.getAttribute("property") == "dcterms:modified"]
        self.assertEqual(len(modified), 1)
        self.assertRegex(text_of(modified[0]), r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

        items = {i.getAttribute("id"): i for i in opf.getElementsByTagName("item")}
        hrefs = {i.getAttribute("href") for i in items.values()}
        for href in hrefs:
            self.assertIn("OEBPS/" + href, names, "manifest item missing from the zip")
        for name in names:
            if name.startswith("OEBPS/") and name != "OEBPS/content.opf":
                self.assertIn(name[len("OEBPS/"):], hrefs, "zip member missing from the manifest")
        nav = [i for i in items.values() if "nav" in i.getAttribute("properties").split()]
        self.assertEqual([i.getAttribute("href") for i in nav], ["nav.xhtml"])
        ncx = [i for i in items.values() if i.getAttribute("media-type") == "application/x-dtbncx+xml"]
        self.assertEqual([i.getAttribute("href") for i in ncx], ["toc.ncx"])
        spine = opf.getElementsByTagName("spine")[0]
        self.assertEqual(spine.getAttribute("toc"), ncx[0].getAttribute("id"))
        spine_hrefs = [items[r.getAttribute("idref")].getAttribute("href")
                       for r in opf.getElementsByTagName("itemref")]
        self.assertEqual(spine_hrefs, ["chapter-001.xhtml", "chapter-002.xhtml"])

    def test_nav_and_ncx_list_the_chapters(self):
        with zipfile.ZipFile(str(self.make())) as archive:
            nav = archive.read("OEBPS/nav.xhtml").decode("utf-8")
            ncx = archive.read("OEBPS/toc.ncx").decode("utf-8")
        for document in (nav, ncx):
            self.assertIn("chapter-001.xhtml", document)
            self.assertIn("chapter-002.xhtml", document)
            self.assertIn("Chapter One", document)
            self.assertIn("Chapter Two", document)
        self.assertIn('epub:type="toc"', nav)

    def test_no_author_means_no_creator(self):
        with zipfile.ZipFile(str(self.make())) as archive:
            opf = xml.dom.minidom.parseString(archive.read("OEBPS/content.opf"))
        self.assertEqual(opf.getElementsByTagName("dc:creator"), [])
        self.assertEqual(text_of(opf.getElementsByTagName("dc:language")[0]), "en")

    def test_output_is_deterministic(self):
        first = self.make("one/book.md").read_bytes()
        second = self.make("two/book.md").read_bytes()
        self.assertEqual(first, second)
        with zipfile.ZipFile(str(self.tmp / "one" / "book.epub")) as archive:
            for info in archive.infolist():
                self.assertEqual(info.date_time, (1980, 1, 1, 0, 0, 0), info.filename)
        different = self.make("three/book.md", MARKDOWN.replace("Second", "2nd").encode("utf-8")).read_bytes()
        self.assertNotEqual(first, different)

    def test_identifier_depends_on_title_and_author(self):
        def ident(path):
            with zipfile.ZipFile(str(path)) as archive:
                opf = xml.dom.minidom.parseString(archive.read("OEBPS/content.opf"))
            return text_of(opf.getElementsByTagName("dc:identifier")[0])

        a = ident(self.make("a/book.md", author="Ann"))
        b = ident(self.make("b/book.md", author="Bob"))
        self.assertNotEqual(a, b)
        self.assertRegex(a, r"[0-9a-f]{8}-[0-9a-f]{4}-5[0-9a-f]{3}-[0-9a-f]{4}-[0-9a-f]{12}")

    def test_title_defaults(self):
        def title(path):
            with zipfile.ZipFile(str(path)) as archive:
                opf = xml.dom.minidom.parseString(archive.read("OEBPS/content.opf"))
            return text_of(opf.getElementsByTagName("dc:title")[0])

        self.assertEqual(title(self.make("md/anything.md")), "Chapter One")  # first heading
        self.assertEqual(title(self.make("txt/My Plain Notes.txt", b"just\n\ntext")), "My Plain Notes")  # stem
        self.assertEqual(title(self.make("html/page.html", HTML.encode())), "First Part")

    def test_explicit_destination(self):
        source = self.write_local("in.txt", b"hello")
        out = convert.convert_to_epub(source, self.tmp / "elsewhere.epub")
        self.assertEqual(out, self.tmp / "elsewhere.epub")
        self.assertFalse((self.tmp / "in.epub").exists())

    def test_refuses_to_overwrite(self):
        source = self.write_local("in.txt", b"hello")
        existing = self.write_local("in.epub", b"precious")
        with self.assertRaises(errors.LocalPathError):
            convert.convert_to_epub(source)
        with self.assertRaises(errors.LocalPathError):
            convert.convert_to_epub(source, existing)
        self.assertEqual(existing.read_bytes(), b"precious")

    def test_unsupported_suffix(self):
        source = self.write_local("doc.pdf", b"%PDF-1.4")
        with self.assertRaises(errors.ConversionError) as ctx:
            convert.convert_to_epub(source)
        self.assertEqual(ctx.exception.exit_code, 8)
        self.assertFalse((self.tmp / "doc.epub").exists())

    def test_missing_source(self):
        with self.assertRaises((errors.LocalPathError, errors.ConversionError)):
            convert.convert_to_epub(self.tmp / "nope.txt")

    def test_undecodable_input(self):
        # invalid UTF-8, and 0x81 / 0x8d are undefined in cp1252
        source = self.write_local("bad.txt", b"abc \xff\x81\x8d def")
        with self.assertRaises(errors.ConversionError):
            convert.convert_to_epub(source)
        self.assertFalse((self.tmp / "bad.epub").exists())

    def test_every_supported_suffix(self):
        self.assertEqual(convert.SUPPORTED_SOURCE_SUFFIXES, (".txt", ".md", ".markdown", ".html", ".htm"))
        for suffix in (".txt", ".md", ".markdown", ".html", ".htm", ".TXT", ".Md"):
            out = self.make("s%s/file%s" % (suffix.strip("."), suffix), b"# Heading\n\ntext\n")
            self.assertTrue(zipfile.is_zipfile(str(out)), suffix)

    def chapter_text(self, name, data):
        with zipfile.ZipFile(str(self.make(name, data))) as archive:
            return archive.read("OEBPS/chapter-001.xhtml").decode("utf-8")

    def test_utf8_bom_is_tolerated(self):
        chapter = self.chapter_text("bom.txt", b"\xef\xbb\xbfCaf\xc3\xa9 au lait")
        self.assertIn("Café au lait", chapter)
        self.assertNotIn("\ufeff", chapter)

    def test_cp1252_fallback(self):
        chapter = self.chapter_text("legacy.txt", b"Caf\xe9 \x93quoted\x94")
        self.assertIn("Café", chapter)
        self.assertIn("\u201cquoted\u201d", chapter)

    def test_chapters_are_xhtml_documents(self):
        with zipfile.ZipFile(str(self.make())) as archive:
            doc = xml.dom.minidom.parseString(archive.read("OEBPS/chapter-001.xhtml"))
        self.assertEqual(doc.documentElement.tagName, "html")
        self.assertEqual(doc.documentElement.namespaceURI, "http://www.w3.org/1999/xhtml")
        self.assertEqual(len(doc.getElementsByTagName("body")), 1)
        links = [l.getAttribute("href") for l in doc.getElementsByTagName("link")]
        self.assertIn("style.css", links)


class TextChapters(unittest.TestCase):
    def test_paragraphs(self):
        chapters = convert.text_to_chapters("First paragraph\nstill first.\n\n\nSecond paragraph.\n")
        self.assertEqual(len(chapters), 1)
        title, body = chapters[0]
        self.assertIsInstance(title, str)
        doc = parse_fragment(body)
        paragraphs = [" ".join(text_of(p).split()) for p in doc.getElementsByTagName("p")]
        self.assertEqual(paragraphs, ["First paragraph still first.", "Second paragraph."])

    def test_escaping(self):
        _title, body = convert.text_to_chapters("1 < 2 & 3 > 2 <script>alert('x')</script>")[0]
        self.assertNotIn("<script", body)
        self.assertIn("&lt;script&gt;", body)
        self.assertIn("&amp;", body)
        parse_fragment(body)

    def test_empty_text_still_gives_one_chapter(self):
        chapters = convert.text_to_chapters("")
        self.assertEqual(len(chapters), 1)
        parse_fragment(chapters[0][1])


class MarkdownChapters(unittest.TestCase):
    def setUp(self):
        self.chapters = convert.markdown_to_chapters(MARKDOWN)

    def test_new_chapter_at_each_level_one_heading(self):
        self.assertEqual([title for title, _body in self.chapters], ["Chapter One", "Chapter Two"])

    def test_bodies_are_well_formed(self):
        for _title, body in self.chapters:
            parse_fragment(body)

    def test_inline_and_block_syntax(self):
        doc = parse_fragment(self.chapters[0][1])

        def texts(tag):
            return [" ".join(text_of(n).split()) for n in doc.getElementsByTagName(tag)]

        self.assertIn("bold", texts("strong"))
        self.assertIn("emphasis", texts("em"))
        self.assertIn("also emphasis", texts("em"))
        self.assertIn("inline code", texts("code"))
        self.assertEqual(texts("h2"), ["A section"])
        uls = doc.getElementsByTagName("ul")
        ols = doc.getElementsByTagName("ol")
        self.assertEqual(len(uls), 1)
        self.assertEqual(len(ols), 1)
        self.assertEqual([" ".join(text_of(li).split()) for li in uls[0].getElementsByTagName("li")],
                         ["first item", "second item"])
        self.assertEqual([" ".join(text_of(li).split()) for li in ols[0].getElementsByTagName("li")],
                         ["step one", "step two"])
        self.assertEqual(len(doc.getElementsByTagName("blockquote")), 1)
        self.assertIn("a quoted line", texts("blockquote")[0])
        pre = doc.getElementsByTagName("pre")
        self.assertEqual(len(pre), 1)
        self.assertIn('print("fenced <code> & more")', text_of(pre[0]))
        self.assertEqual(len(doc.getElementsByTagName("hr")), 1)
        anchors = doc.getElementsByTagName("a")
        self.assertEqual([(a.getAttribute("href"), text_of(a)) for a in anchors],
                         [("https://example.org/a?b=1&c=2", "link")])

    def test_raw_html_is_escaped_not_passed_through(self):
        body = self.chapters[0][1]
        self.assertNotIn("<script", body)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", body)
        second = self.chapters[1][1]
        self.assertIn("&amp;", second)
        self.assertIn("&lt;", second)

    def test_text_before_the_first_heading_is_kept(self):
        chapters = convert.markdown_to_chapters("Preface text.\n\n# One\n\nBody.\n")
        joined = " ".join(body for _t, body in chapters)
        self.assertIn("Preface text.", joined)
        self.assertIn("One", [t for t, _b in chapters])

    def test_no_headings(self):
        chapters = convert.markdown_to_chapters("Just a paragraph.\n\nAnother.\n")
        self.assertEqual(len(chapters), 1)
        parse_fragment(chapters[0][1])

    def test_unsupported_syntax_stays_literal_and_safe(self):
        source = "| a | b |\n|---|---|\n| 1 | 2 |\n\n![img](x.png) ~~strike~~ **unclosed and *odd_\n"
        for _title, body in convert.markdown_to_chapters(source):
            parse_fragment(body)

    def test_javascript_links_are_not_live(self):
        chapters = convert.markdown_to_chapters('[click](javascript:alert(1)) and [q](" onmouseover="x)')
        for _title, body in chapters:
            doc = parse_fragment(body)
            for anchor in doc.getElementsByTagName("a"):
                self.assertFalse(anchor.getAttribute("href").lower().startswith("javascript:"))
                self.assertFalse(anchor.hasAttribute("onmouseover"))


class HtmlChapters(unittest.TestCase):
    def setUp(self):
        self.chapters = convert.html_to_chapters(HTML)
        self.joined = "\n".join(body for _t, body in self.chapters)

    def test_new_chapter_at_each_h1(self):
        self.assertEqual([title for title, _b in self.chapters], ["First Part", "Second Part"])

    def test_output_is_well_formed_even_for_tag_soup(self):
        for _title, body in self.chapters:
            parse_fragment(body)
        for soup in ("<p>one<p>two<br>three", "<div><b>bold <i>both</b> italic</i></div>",
                     "</p></div>stray closers", "<ul><li>a<li>b", "text & more <", "<p>&bogus; &#x41; &copy;</p>"):
            for _title, body in convert.html_to_chapters(soup):
                parse_fragment(body)

    def test_scripts_styles_head_and_comments_are_dropped(self):
        self.assertNotIn("SCRIPT-SECRET", self.joined)
        self.assertNotIn("COMMENT-SECRET", self.joined)
        self.assertNotIn("color: red", self.joined)
        self.assertNotIn("Head Title", self.joined)
        self.assertNotIn("<script", self.joined.lower())
        self.assertNotIn("<style", self.joined.lower())

    def test_event_attributes_are_dropped(self):
        self.assertNotIn("onclick", self.joined.lower())
        self.assertNotIn("onload", self.joined.lower())
        self.assertNotIn("evil()", self.joined)

    def test_images_are_dropped_but_alt_text_is_kept(self):
        self.assertNotIn("<img", self.joined.lower())
        self.assertNotIn("cover.png", self.joined)
        self.assertIn("ALT-TEXT-KEPT", self.joined)

    def test_content_survives(self):
        doc = parse_fragment(self.chapters[0][1])
        text = " ".join(text_of(doc).split())
        for expected in ("Hello bold and italic", "line two", "Unclosed paragraph & an entity", "one", "two"):
            self.assertIn(expected, text)
        self.assertEqual(len(doc.getElementsByTagName("li")), 2)
        second = parse_fragment(self.chapters[1][1])
        anchors = second.getElementsByTagName("a")
        self.assertEqual([(a.getAttribute("href"), text_of(a)) for a in anchors],
                         [("https://example.org/", "a link")])

    def test_dangerous_links_and_embeds(self):
        nasty = ('<p><a href="javascript:alert(1)">x</a><iframe src="http://evil.example/"></iframe>'
                 '<object data="x"></object><form action="/x"><input name="q"></form>'
                 '<a href="#" onmouseover="evil()">y</a></p>')
        joined = "\n".join(body for _t, body in convert.html_to_chapters(nasty)).lower()
        for forbidden in ("javascript:", "<iframe", "<object", "<form", "<input", "onmouseover"):
            self.assertNotIn(forbidden, joined)


class BuildEpub(support.TempDirCase):
    def test_build_directly(self):
        out = convert.build_epub(self.tmp / "made.epub", title="Built", author=None,
                                 chapters=[("One", "<p>first</p>"), ("Two", "<p>second</p>"),
                                           ("Three", "<p>third</p>")],
                                 language="fr", identifier="urn:uuid:12345678-1234-5678-1234-567812345678")
        self.assertEqual(out, self.tmp / "made.epub")
        with zipfile.ZipFile(str(out)) as archive:
            names = archive.namelist()
            opf = archive.read("OEBPS/content.opf").decode("utf-8")
            third = archive.read("OEBPS/chapter-003.xhtml").decode("utf-8")
        self.assertEqual(names[0], "mimetype")
        self.assertEqual(sorted(n for n in names if "chapter-" in n),
                         ["OEBPS/chapter-001.xhtml", "OEBPS/chapter-002.xhtml", "OEBPS/chapter-003.xhtml"])
        self.assertIn("12345678-1234-5678-1234-567812345678", opf)
        self.assertIn("third", third)
        self.assertEqual(len(re.findall(r"<itemref\b", opf)), 3)

    def test_same_arguments_same_bytes(self):
        kwargs = dict(title="T", author="A", chapters=[("One", "<p>x</p>")])
        a = convert.build_epub(self.tmp / "a.epub", **kwargs).read_bytes()
        b = convert.build_epub(self.tmp / "b.epub", **kwargs).read_bytes()
        self.assertEqual(a, b)


if __name__ == "__main__":
    unittest.main()
