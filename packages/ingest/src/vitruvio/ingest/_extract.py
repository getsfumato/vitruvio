"""Read one PDF or Word document from stdin and print what it holds as JSON. Run by path, in its own process.

A script rather than a function because the input is untrusted and both parsers are somebody else's code: a crash,
a runaway allocation or an endless loop ends this process and not the one that holds the brain. It imports nothing of
vitruvio, so starting it costs the interpreter and one library.
"""

from __future__ import annotations

import io
import json
import re
import sys
import zipfile
from collections import Counter
from html.parser import HTMLParser
from typing import Any
from xml.etree import ElementTree as ET

MAX_PAGES = 2048
MAX_ENTRIES = 10_000
MAX_EXPANDED = 512 * 1024 * 1024
MAX_XML = 24 * 1024 * 1024
"""Mammoth takes about 60 times the size of the text it reads, so this is what bounds memory."""
MAX_SPAN = 64
MAX_MEMORY = 2 * 1024 * 1024 * 1024
"""Address space, on Linux."""
LAYER = "invisible_text_layer"
ENOUGH = 20
"""Letters and digits. Fewer is a page number or a stamp, not a page that was read."""


class RefusedError(Exception):
    """The document cannot be read, and the message says why in words a person can act on."""


def pdf(data: bytes) -> dict[str, Any]:
    """Markdown per page, and which pages the library could not read."""
    import pdf_inspector

    try:
        count = pdf_inspector.classify_pdf_bytes(data).page_count
        if count > MAX_PAGES:
            raise RefusedError(f"the PDF claims {count} pages, over the limit of {MAX_PAGES}")
        found = pdf_inspector.extract_pages_markdown_bytes(data)
    except ValueError as error:
        raise RefusedError(str(error)) from error
    reasons = {entry.page: ", ".join(entry.reasons) for entry in found.ocr_reasons_by_page}
    pages = sorted(found.pages, key=lambda page: page.page)
    texts: dict[int, str] = {}
    unread: list[dict[str, Any]] = []
    for page in pages:
        number = page.page + 1
        texts[number] = page.markdown.strip()
        if page.needs_ocr:
            unread.append({"number": number, "reason": page.ocr_reason or reasons.get(number) or "no-text"})
    # The library empties a page where pictures outweigh text, and drops the text layer of a searchable scan. Both
    # are text the file really holds. With any other reason its characters are not to be trusted.
    wanted = [item for item in unread if item["reason"] in {"scanned", LAYER} and not texts[item["number"]]]
    native = _native(data, {item["number"] for item in wanted}, len(pages))
    for item in wanted:
        texts[item["number"]] = text = native.get(item["number"], "")
        if item["reason"] == LAYER and sum(map(str.isalnum, text)) >= ENOUGH:
            unread.remove(item)
    return {
        "unit": "page",
        "count": len(pages),
        "text": "\n\n".join(f"[page {number}]\n{text}" for number, text in texts.items()),
        "unread": unread,
        "omitted": {},
    }


def _native(data: bytes, wanted: set[int], count: int) -> dict[int, str]:
    """
    The characters PDFium finds on each page named, invisible ones included, without headings or tables.

    It also counts the pages, and a file that two readers count differently is refused: the missing pages would go
    unnoticed.
    """
    import pypdfium2

    try:
        document = pypdfium2.PdfDocument(data)
    except pypdfium2.PdfiumError:
        return {}
    try:
        if len(document) != count:
            raise RefusedError(f"the PDF is damaged: it can be read as {count} pages or as {len(document)}")
        return {number: document[number - 1].get_textpage().get_text_bounded().strip() for number in sorted(wanted)}
    finally:
        document.close()


class Markdown(HTMLParser):
    """The HTML mammoth emits, as Markdown: headings, paragraphs, lists, tables and image markers.

    Bold, italics and link targets are dropped. A view is read by a search index and by a proposer, and neither gains
    anything from the emphasis.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[str] = []
        self.line: list[str] = []
        self.lists = 0
        self.prefix = ""
        self.rows: list[dict[int, str]] = []
        self.below: dict[int, dict[int, str]] = {}
        self.span = (1, 1)
        self.tables = 0
        self.images = 0

    def flush(self) -> None:
        """End the current block. Inside a table, a block is only a space."""
        if self.tables:
            self.line.append(" ")
            return
        text = "\n".join(" ".join(part.split()) for part in "".join(self.line).split("\n")).strip()
        self.line = []
        if text:
            if not self.prefix.startswith("#"):
                # What a person typed is not markup: a paragraph that starts with a hash is not a section.
                text = re.sub(r"^(#|```|~~~)", r"\\\1", text, flags=re.MULTILINE)
            else:
                text = text.replace("\n", " ")
            self.blocks.append(self.prefix + text)
        self.prefix = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if re.fullmatch("h[1-6]", tag):
            self.flush()
            self.prefix = "" if self.tables else "#" * int(tag[1]) + " "
        elif tag == "p" and not self.lists:
            self.flush()
        elif tag in {"ul", "ol"}:
            self.flush()
            self.lists += 1
        elif tag == "li":
            self.flush()
            if self.lists and not self.tables:
                # No numbers: the HTML does not say where a list starts, and a wrong clause number is worse than none.
                self.prefix = "  " * (self.lists - 1) + "- "
        elif tag == "table":
            self.flush()
            self.tables += 1
            if self.tables == 1:
                self.rows, self.below = [], {}
        elif tag == "tr" and self.tables == 1:
            self.rows.append(self.below.pop(len(self.rows), {}))
        elif tag in {"td", "th"} and self.tables == 1:
            self.line = []
            sizes = dict(attrs)
            wide, tall = (min(int(sizes.get(name) or 1), MAX_SPAN) for name in ("colspan", "rowspan"))
            self.span = (wide, tall)
        elif tag == "br":
            self.line.append(" " if self.tables else "\n")
        elif tag == "img":
            self.images += 1
            alt = next((value for name, value in attrs if name == "alt" and value), "")
            self.line.append(f" [image {self.images}] {alt} ")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"td", "th"} and self.tables == 1 and self.rows:
            self.cell(" ".join("".join(self.line).split()).replace("|", "\\|"))
            self.line = []
        elif tag == "table":
            self.tables -= 1
            if not self.tables:
                self.table()
        elif re.fullmatch("p|li|h[1-6]", tag):
            self.flush()
        elif tag in {"ul", "ol"}:
            self.flush()
            self.lists = max(self.lists - 1, 0)

    def handle_data(self, data: str) -> None:
        self.line.append(data)

    def cell(self, text: str) -> None:
        """Put a cell in the first free column, and repeat it over every column and row it was merged across."""
        row, (wide, tall) = self.rows[-1], self.span
        column = next(place for place in range(len(row) + 1) if place not in row)
        for place in range(column, column + wide):
            row[place] = text
            for offset in range(tall - 1):
                self.below.setdefault(len(self.rows) + offset, {})[place] = text

    def table(self) -> None:
        """One pipe table, its first row as the header."""
        rows = [row for row in self.rows if any(row.values())]
        self.line = []
        if rows:
            width = max(max(row) for row in rows if row) + 1
            lines = ["| " + " | ".join(row.get(place, "") for place in range(width)) + " |" for row in rows]
            lines.insert(1, "|" + " --- |" * width)
            self.blocks.append("\n".join(lines))


def word(data: bytes) -> dict[str, Any]:
    """Markdown of a ``.docx``, with a numbered marker where each picture stands."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_ENTRIES or sum(entry.file_size for entry in entries) > MAX_EXPANDED:
                raise RefusedError("the document expands beyond the limit")
            if sum(entry.file_size for entry in entries if entry.filename.endswith((".xml", ".rels"))) > MAX_XML:
                raise RefusedError("the document has more text than can be read safely; split it")
            if "word/document.xml" not in archive.namelist():
                raise RefusedError("not a Word document: word/document.xml is missing")
            for entry in entries:
                # Word never writes a DTD, and an entity that expands into others is the one use a stranger has for it.
                # Without its null bytes, UTF-16 reads the same.
                if entry.filename.endswith((".xml", ".rels")) and b"<!DOCTYPE" in archive.read(entry).replace(
                    b"\0", b""
                ):
                    raise RefusedError("the document declares a DTD")
            omitted: Counter[str] = Counter()
            for name in ("document", "footnotes", "endnotes"):
                if f"word/{name}.xml" in archive.namelist():
                    _omitted(ET.fromstring(archive.read(f"word/{name}.xml")), omitted)
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, EOFError, ET.ParseError) as error:
        raise RefusedError("not a readable .docx file: it is damaged or protected by a password") from error

    import mammoth

    converted = mammoth.convert_to_html(
        io.BytesIO(data),
        style_map="p[style-name='Title'] => h1:fresh",
        # A file may carry a map of its own, and with it hide paragraphs that Word shows.
        include_embedded_style_map=False,
        convert_image=mammoth.images.img_element(lambda _image: {"src": ""}),
    )
    parser = Markdown()
    parser.feed(converted.value)
    parser.close()
    parser.flush()
    return {
        "unit": "image",
        "count": parser.images,
        "text": "\n\n".join(parser.blocks),
        "unread": [{"number": number, "reason": "picture"} for number in range(1, parser.images + 1)],
        "omitted": dict(sorted(omitted.items())),
    }


def _omitted(element: ET.Element, found: Counter[str]) -> None:
    """Count what mammoth leaves out without a mark, walking the parts of the tree that it walks."""
    pending = [element]
    while pending:
        node = pending.pop()
        name = node.tag.rpartition("}")[2]
        if name == "AlternateContent":
            fallback = next((child for child in node if child.tag.endswith("}Fallback")), None)
            if fallback is None:
                found["drawing"] += 1
            else:
                pending.append(fallback)
        elif name == "oMath":
            found["equation"] += 1
        elif name == "drawing":
            inside = {child.tag.rpartition("}")[2] for child in node.iter()}
            direct = any(
                child.tag.endswith("}pic")
                for data in node.iter()
                if data.tag.endswith("}graphicData")
                for child in data
            )
            if not direct:
                found["chart" if "chart" in inside else "drawing"] += 1
        elif name not in {"del", "moveFrom"}:
            pending.extend(node)


def main() -> None:
    """Print one JSON object: the document, or ``refused`` and why."""
    if sys.platform == "linux":
        import resource

        allowed = [limit for limit in resource.getrlimit(resource.RLIMIT_AS) if limit != resource.RLIM_INFINITY]
        limit = min([MAX_MEMORY, *allowed])
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    data = sys.stdin.buffer.read()
    try:
        answer = {"pdf": pdf, "word": word}[sys.argv[1]](data)
    except RefusedError as error:
        answer = {"refused": str(error)}
    sys.stdout.buffer.write(json.dumps(answer).encode())


if __name__ == "__main__":
    main()
