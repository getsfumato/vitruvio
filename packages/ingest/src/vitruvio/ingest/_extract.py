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
from html.parser import HTMLParser
from typing import Any

MAX_PAGES = 2048
MAX_ENTRIES = 10_000
MAX_EXPANDED = 512 * 1024 * 1024
MAX_MEMORY = 4 * 1024 * 1024 * 1024
"""Address space, not resident memory: a Rust or CPython process reserves far more than it touches."""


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
    return {
        "unit": "page",
        "count": len(pages),
        "text": "\n\n".join(f"[page {page.page + 1}]\n{page.markdown.strip()}" for page in pages),
        "unread": [
            {
                "number": page.page + 1,
                "reason": page.ocr_reason or reasons.get(page.page + 1) or "no-text",
            }
            for page in pages
            if page.needs_ocr
        ],
    }


class Markdown(HTMLParser):
    """The HTML mammoth emits, as Markdown: headings, paragraphs, lists, tables and image markers.

    Bold, italics and link targets are dropped. A view is read by a search index and by a proposer, and neither gains
    anything from the emphasis.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[str] = []
        self.line: list[str] = []
        self.lists: list[int | None] = []
        self.prefix = ""
        self.rows: list[list[str]] = []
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
            self.lists.append(0 if tag == "ol" else None)
        elif tag == "li":
            self.flush()
            if self.lists and not self.tables:
                number = self.lists[-1]
                if number is not None:
                    self.lists[-1] = number = number + 1
                self.prefix = "  " * (len(self.lists) - 1) + ("- " if number is None else f"{number}. ")
        elif tag == "table":
            self.flush()
            self.tables += 1
            if self.tables == 1:
                self.rows = []
        elif tag == "tr" and self.tables == 1:
            self.rows.append([])
        elif tag in {"td", "th"} and self.tables == 1:
            self.line = []
        elif tag == "br":
            self.line.append(" " if self.tables else "\n")
        elif tag == "img":
            self.images += 1
            alt = next((value for name, value in attrs if name == "alt" and value), "")
            self.line.append(f" [image {self.images}] {alt} ")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"td", "th"} and self.tables == 1 and self.rows:
            self.rows[-1].append(" ".join("".join(self.line).split()).replace("|", "\\|"))
            self.line = []
        elif tag == "table":
            self.tables -= 1
            if not self.tables:
                self.table()
        elif re.fullmatch("p|li|h[1-6]", tag):
            self.flush()
        elif tag in {"ul", "ol"}:
            self.flush()
            if self.lists:
                self.lists.pop()

    def handle_data(self, data: str) -> None:
        self.line.append(data)

    def table(self) -> None:
        """One pipe table, its first row as the header."""
        rows = [row for row in self.rows if any(row)]
        self.line = []
        if rows:
            width = max(map(len, rows))
            lines = ["| " + " | ".join(row + [""] * (width - len(row))) + " |" for row in rows]
            lines.insert(1, "|" + " --- |" * width)
            self.blocks.append("\n".join(lines))


def word(data: bytes) -> dict[str, Any]:
    """Markdown of a ``.docx``, with a numbered marker where each picture stands."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_ENTRIES or sum(entry.file_size for entry in entries) > MAX_EXPANDED:
                raise RefusedError("the document expands beyond the limit")
            if "word/document.xml" not in archive.namelist():
                raise RefusedError("not a Word document: word/document.xml is missing")
            for entry in entries:
                # Word never writes a DTD, and an entity that expands into others is the one use a stranger has for it.
                if entry.filename.endswith((".xml", ".rels")) and b"<!DOCTYPE" in archive.read(entry):
                    raise RefusedError("the document declares a DTD")
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, EOFError) as error:
        raise RefusedError("not a readable .docx file: it is damaged or protected by a password") from error

    import mammoth

    converted = mammoth.convert_to_html(
        io.BytesIO(data),
        style_map="p[style-name='Title'] => h1:fresh",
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
    }


def main() -> None:
    """Print one JSON object: the document, or ``refused`` and why."""
    if sys.platform == "linux":
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (MAX_MEMORY, MAX_MEMORY))
    data = sys.stdin.buffer.read()
    try:
        answer = {"pdf": pdf, "word": word}[sys.argv[1]](data)
    except RefusedError as error:
        answer = {"refused": str(error)}
    sys.stdout.buffer.write(json.dumps(answer).encode())


if __name__ == "__main__":
    main()
