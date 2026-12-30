"""Read one PDF or Word document from stdin and print what it holds as JSON. Run by path, in its own process.

A script rather than a function because the input is untrusted and both parsers are somebody else's code: a crash,
a runaway allocation or an endless loop ends this process and not the one that holds the brain. It imports nothing of
vitruvio, so starting it costs the interpreter and one library.
"""

from __future__ import annotations

import base64
import io
import json
import math
import re
import sys
import unicodedata
import zipfile
from collections import Counter
from collections.abc import Callable
from html.parser import HTMLParser
from typing import Any
from xml.etree import ElementTree as ET

MAX_PAGES = 2048
MAX_ENTRIES = 10_000
MAX_EXPANDED = 512 * 1024 * 1024
MAX_XML = 24 * 1024 * 1024
"""Mammoth takes about 60 times the size of the text it reads, so this is what bounds memory."""
MAX_COLUMNS = 63
"""What Word allows. A cell may claim to cover more."""
MAX_REPEATED = 4_000_000
"""Characters that merged cells may add to one document. A small file could otherwise ask for gigabytes."""
MAX_TEXT = 64 * 1024 * 1024
MAX_MEMORY = 2 * 1024 * 1024 * 1024
"""Address space, on Linux."""
LAYER = "invisible_text_layer"
NO_TEXT = "no-text"
LARGE = 1 / 8
ENOUGH = 20
"""Letters and digits. Fewer is a page number or a stamp, not a page that was read."""
LONG_SIDE = 2400
"""Pixels. An A4 page at 200 DPI fits, and providers shrink anything larger before their model sees it."""
SMALL_SIDE = 48
READABLE_SIDE = 400
"""A strip shrunk to less than this, and to under half its size, has letters too small to read."""
MAX_PIXELS = 64_000_000


WORD = r"[^\W_]{3,}"
FEW = 5
"""Letters. A shorter difference is a symbol of a formula."""
NUMBER = r"(?<![\w.,])\d{1,4}(?![\w]|[.,]\d)"
"""The library takes a short number that stands alone for the number of the page, wherever it is."""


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
            unread.append({"number": number, "reason": page.ocr_reason or reasons.get(number) or NO_TEXT})
    reported = {item["number"]: item for item in unread}
    for number, (text, picture, written) in _native(data, len(pages)).items():
        item = reported.get(number)
        held = _completed(texts[number], text)
        shown = set(held.splitlines())
        typed = "\n".join(line for line in written if ": " not in line or line not in shown)
        texts[number] = "\n\n".join(filter(None, [held, typed]))
        if item is not None and item["reason"] in {LAYER, NO_TEXT} and _letters(text) >= ENOUGH:
            unread.remove(item)
            item = None
        if item is None and picture:
            unread.append({"number": number, "reason": "picture"})
    unread.sort(key=lambda item: int(item["number"]))
    return {
        "unit": "page",
        "count": len(pages),
        "text": "\n\n".join(f"[page {number}]\n{text}" for number, text in texts.items()),
        "unread": unread,
        "omitted": {},
    }


def _letters(text: str) -> int:
    return sum(map(str.isalnum, text))


def _completed(markdown: str, native: str) -> str:
    """
    The library's Markdown with the lines it missed.

    The library empties a page where pictures outweigh text or the characters look wrong, ignores the text layer of a
    searchable scan, and gets some fonts wrong. All of it is text the file really holds, and PDFium has it.
    """
    held = markdown.casefold()
    words = set(re.findall(WORD, held))

    def missing(text: str) -> tuple[int, int]:
        found = re.findall(WORD, text.casefold())
        # A script without capitals may not put spaces between words either, so a run of it is looked for as a piece.
        lost = [word for word in found if word not in words and (word.upper() != word or word not in held)]
        return sum(map(len, lost)), sum(map(len, found))

    lost, whole = missing(native)
    if not words or lost > whole / 2 or _symbols(markdown) - _symbols(native) >= ENOUGH:
        return native or markdown
    numbers = Counter(re.findall(NUMBER, native)) - Counter(re.findall(NUMBER, markdown))
    lines = []
    for line in map(str.strip, native.splitlines()):
        lost, whole = missing(line)
        # Numbers at the end of a line come back with their label. One inside a formula says nothing by itself.
        label = line.split()
        last = []
        while label and re.fullmatch(r"[\d.,]+", label[-1]):
            last.append(label.pop())
        labelled = not label or re.search(WORD, label[-1])
        number = labelled and any(numbers[found] > 0 for found in re.findall(NUMBER, " ".join(last)))
        if (lost >= FEW and lost >= whole / 3) or number:
            lines.append(line)
            numbers.subtract(re.findall(NUMBER, line))
    return "\n\n".join(filter(None, [markdown, "\n".join(lines)]))


def _symbols(text: str) -> int:
    """Characters that stand for no writing: what a font without a proper character table turns into."""
    return sum(unicodedata.category(character) in {"So", "Co", "Cn"} for character in text)


def _native(data: bytes, count: int) -> dict[int, tuple[str, bool, list[str]]]:
    """
    The characters PDFium finds on each page, invisible ones included, whether it shows a large picture, and what a
    person wrote on it.

    It also counts the pages, and a file that two readers count differently is refused: the missing pages would go
    unnoticed.
    """
    import pypdfium2

    try:
        document = pypdfium2.PdfDocument(data)
    except pypdfium2.PdfiumError:
        return {}
    texts: dict[int, tuple[str, bool, list[str]]] = {}
    try:
        if len(document) != count:
            raise RefusedError(f"the PDF is damaged: it can be read as {count} pages or as {len(document)}")
        document.init_forms()
        for number in range(1, count + 1):
            try:
                page = document[number - 1]
                found = page.get_textpage()
                raw, picture = found.get_text_bounded(), _pictured(page, found)
                written = _written(document, page)
            except pypdfium2.PdfiumError:
                continue
            # PDFium marks a word cut at the end of a line with a control character. The word is whole again here.
            whole = re.sub(r"[\x02\ufffe](\r?\n)?", "", raw).strip()
            texts[number] = (_escaped(whole), picture, [_escaped(line) for line in written])
            found.close()
            page.close()
    finally:
        document.close()
    return texts


def _escaped(text: str) -> str:
    """Text is not markup, here as in a Word file."""
    return re.sub(r"^(#|```|~~~)", r"\\\1", text, flags=re.MULTILINE)


def _written(document: Any, page: Any) -> list[str]:
    """What a person filled in or typed over a page, which is not part of its text."""
    import ctypes

    from pypdfium2 import raw

    def string(read: Callable[..., int], *given: Any) -> str:
        size = read(*given, None, 0)
        buffer = ctypes.create_string_buffer(max(size, 2))
        read(*given, ctypes.cast(buffer, ctypes.POINTER(raw.FPDF_WCHAR)), size)
        text = buffer.raw[: max(size - 2, 0)].decode("utf-16-le", "replace")
        return re.sub(r"\r\n?", "\n", text).strip()

    def chosen(note: Any) -> str:
        """The labels a person saw and picked from a list. The value may be a code."""
        picked = [
            string(raw.FPDFAnnot_GetOptionLabel, document.formenv, note, index)
            for index in range(raw.FPDFAnnot_GetOptionCount(document.formenv, note))
            if raw.FPDFAnnot_IsOptionSelected(document.formenv, note, index)
        ]
        return ", ".join(filter(None, picked))

    def answer(note: Any) -> str:
        form = document.formenv
        if raw.FPDFAnnot_GetSubtype(note) == raw.FPDF_ANNOT_FREETEXT:
            return string(raw.FPDFAnnot_GetStringValue, note, b"Contents")
        if raw.FPDFAnnot_GetSubtype(note) != raw.FPDF_ANNOT_WIDGET:
            return ""
        kind = raw.FPDFAnnot_GetFormFieldType(form, note) if form else raw.FPDF_FORMFIELD_UNKNOWN
        if kind <= raw.FPDF_FORMFIELD_UNKNOWN:
            # A page taken out of a form keeps its boxes and not the form.
            name, value = (string(raw.FPDFAnnot_GetStringValue, note, key) for key in (b"T", b"V"))
            return ": ".join(filter(None, [name, value])) if value not in {"", "Off"} else ""
        # The name and the value may be kept by a parent that several boxes share, so the form is asked for them.
        if kind in {raw.FPDF_FORMFIELD_CHECKBOX, raw.FPDF_FORMFIELD_RADIOBUTTON}:
            if not raw.FPDFAnnot_IsChecked(form, note):
                return ""
            value = string(raw.FPDFAnnot_GetFormFieldExportValue, form, note)
        else:
            value = chosen(note) or string(raw.FPDFAnnot_GetFormFieldValue, form, note)
        name = string(raw.FPDFAnnot_GetFormFieldName, form, note)
        return ": ".join(filter(None, [name, value])) if value else ""

    lines: list[str] = []
    fields: set[str] = set()
    for index in range(raw.FPDFPage_GetAnnotCount(page)):
        note = raw.FPDFPage_GetAnnot(page, index)
        if not note:
            continue
        line = "" if raw.FPDFAnnot_GetFlags(note) & raw.FPDF_ANNOT_FLAG_HIDDEN else answer(note)
        field = raw.FPDFAnnot_GetSubtype(note) == raw.FPDF_ANNOT_WIDGET
        raw.FPDFPage_CloseAnnot(note)
        # A field shown in two places has one answer. The same words typed twice are two.
        if line and not (field and line in fields):
            lines.append(line)
            fields.update([line] if field else [])
    return lines


def _pictured(page: Any, text: Any) -> bool:
    """Whether a picture takes an eighth of the page or more with no text over it. A background has text over it."""
    from pypdfium2 import raw

    left, bottom, right, top = page.get_cropbox()
    enough = (right - left) * (top - bottom) * LARGE
    for item in page.get_objects(max_depth=1):
        # Coordinates inside a form are its own, so a form that holds a picture is measured whole.
        if item.type == raw.FPDF_PAGEOBJ_FORM:
            if not any(True for _ in page.get_objects(filter=[raw.FPDF_PAGEOBJ_IMAGE], form=item, level=1)):
                continue
        elif item.type != raw.FPDF_PAGEOBJ_IMAGE:
            continue
        west, south, east, north = item.get_bounds()
        box = (max(west, left), max(south, bottom), min(east, right), min(north, top))
        wide, high = box[2] - box[0], box[3] - box[1]
        if min(wide, high) > 0 and wide * high >= enough and _letters(text.get_text_bounded(*box)) < ENOUGH:
            return True
    return False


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
        self.covering: dict[int, tuple[int, str]] = {}
        self.span = (1, 1)
        self.repeated = 0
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
                self.rows, self.covering = [], {}
        elif tag == "tr" and self.tables == 1:
            self.rows.append({column: text for column, (_, text) in self.covering.items()})
            self.repeated += sum(len(text) for _, text in self.covering.values())
            self.covering = {column: (left - 1, text) for column, (left, text) in self.covering.items() if left > 1}
            self.within_limit()
        elif tag in {"td", "th"} and self.tables == 1:
            self.line = []
            sizes = dict(attrs)
            self.span = (min(int(sizes.get("colspan") or 1), MAX_COLUMNS), int(sizes.get("rowspan") or 1))
        elif tag == "input":
            self.line.append("[x] " if "checked" in dict(attrs) else "[ ] ")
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
            if tall > 1:
                self.covering[place] = (tall - 1, text)
        self.repeated += len(text) * (wide - 1)
        self.within_limit()

    def within_limit(self) -> None:
        if self.repeated > MAX_REPEATED:
            raise RefusedError("the document repeats merged table cells beyond the limit")

    def table(self) -> None:
        """One pipe table, its first row as the header."""
        rows = [row for row in self.rows if any(row.values())]
        self.line = []
        if rows:
            # A short row is not padded: one very wide row would otherwise be paid for by every other.
            lines = ["| " + " | ".join(row.get(place, "") for place in range(max(row) + 1)) + " |" for row in rows]
            lines.insert(1, "|" + " --- |" * (max(rows[0]) + 1))
            self.blocks.append("\n".join(lines))


# Local names throughout: the strict form of the format has the same elements in other namespaces.
BODIES = frozenset({"document", "footnotes", "endnotes"})
READ = frozenset(
    re.findall(
        r"\w+",
        """
        document body footnotes footnote endnotes endnote p r t tab br noBreakHyphen softHyphen sym fldChar
        instrText tbl tr tc sdt sdtContent sdtPr customXml ins del moveFrom moveTo moveFromRangeStart
        moveFromRangeEnd moveToRangeStart moveToRangeEnd object smartTag drawing inline anchor graphic
        graphicData pic blipFill blip group rect roundrect shape textbox txbxContent pict imagedata hyperlink
        bookmarkStart footnoteReference endnoteReference commentReference AlternateContent Choice Fallback oMath
        oMathPara altChunk
        """,
    )
)
"""What mammoth opens, or this module counts. Text inside anything else would be dropped, so that is unwrapped."""
SPELLED = {"cr": "br", "ptab": "tab"}
DROPPED = frozenset({"rt", "rubyPr"})
LEFT_ALONE = frozenset({"del", "moveFrom"})
COUNTED = {"oMath": "equation", "altChunk": "embedded document"}


def _name(node: ET.Element) -> str:
    return node.tag.rpartition("}")[2]


def _value(node: ET.Element | None, default: str = "") -> str:
    """The ``val`` of a property, in whichever namespace."""
    found = node.attrib if node is not None else {}
    return next((value for key, value in found.items() if key.rpartition("}")[2] == "val"), default)


def _prepared(data: bytes, omitted: Counter[str], withheld: list[str]) -> bytes:
    """
    The same document with what mammoth would drop in silence put within its reach, or counted.

    Every XML part is checked, whatever its name: relationships and not names say which one is the text. A part that is
    not safe to parse is emptied and the reason noted in ``withheld``. When mammoth needs it, it fails; when it is an SVG
    or a web page kept inside the file, nothing is lost.
    """
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as archive, zipfile.ZipFile(out, "w") as copy:
        entries = archive.infolist()
        if len(entries) > MAX_ENTRIES or sum(entry.file_size for entry in entries) > MAX_EXPANDED:
            raise RefusedError("the document expands beyond the limit")
        names = {entry.filename for entry in entries}
        size = 0
        for entry in entries:
            content = archive.read(entry)
            if content.lstrip(b"\xef\xbb\xbf\xff\xfe\0 \t\r\n").startswith(b"<"):
                # Without its null bytes, UTF-16 reads the same. Word never writes a DTD, and an entity that expands into
                # others is the one use a stranger has for it.
                if b"<!DOCTYPE" in content.replace(b"\0", b""):
                    withheld.append("the document declares a DTD")
                    content = b""
                elif size + len(content) > MAX_XML:
                    withheld.append("the document has more text than can be read safely; split it")
                    content = b""
                else:
                    size += len(content)
                    folder, _, name = entry.filename.rpartition("/")
                    links = f"{folder}/_rels/{name}.rels".lstrip("/")
                    content = _reachable(content, archive.read(links) if links in names else b"", omitted, withheld)
            copy.writestr(entry.filename, content)
    return out.getvalue()


def _reachable(content: bytes, links: bytes, omitted: Counter[str], withheld: list[str]) -> bytes:
    """One part, changed only when it is a body of text."""
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        withheld.append("not a readable .docx file: it is damaged")
        return b""
    if _name(root) == "styles":
        for style in root:
            # Both may be left out, and mammoth fails without them. A style without a type is one for paragraphs.
            for key, value in (("type", "paragraph"), ("styleId", "")):
                style.attrib.setdefault(root.tag.removesuffix("styles") + key, value)
    elif _name(root) not in BODIES:
        return content
    if b"<!DOCTYPE" in links.replace(b"\0", b""):
        return b""
    try:
        held = list(ET.fromstring(links)) if links else []
    except ET.ParseError:
        held = []
    if _name(root) in BODIES:
        _reach(root, {str(link.get("Id")) for link in held}, omitted)
    return bytes(ET.tostring(root, encoding="utf-8", xml_declaration=True))


def _reach(root: ET.Element, links: set[str], omitted: Counter[str]) -> None:
    """Walk the parts of the tree that mammoth walks, unwrapping, repairing and counting."""
    pending = [root]
    while pending:
        node = pending.pop()
        name = _name(node)
        if name in LEFT_ALONE:
            continue
        if name in COUNTED:
            omitted[COUNTED[name]] += 1
            continue
        _unwrap(node)
        if name == "AlternateContent":
            fallback = [child for child in node if _name(child) == "Fallback"]
            omitted["drawing"] += not fallback
            pending.extend(fallback[:1])
            continue
        _repair(node, name, links, omitted)
        pending.extend(node)


def _unwrap(node: ET.Element) -> None:
    """Replace the wrappers mammoth does not open with what is inside them."""
    children: list[ET.Element] = []
    queue = list(node)[::-1]
    while queue:
        child = queue.pop()
        name = _name(child)
        if name in SPELLED:
            child.tag = child.tag.removesuffix(name) + SPELLED[name]
        if name not in READ | DROPPED and any(
            _name(node) == "t" and "wordprocessingml" in node.tag for node in child.iter()
        ):
            queue.extend(list(child)[::-1])
        elif name not in DROPPED:
            children.append(child)
    node[:] = children


def _repair(node: ET.Element, name: str, links: set[str], omitted: Counter[str]) -> None:
    """Undo what would make mammoth misplace a cell, lose its text or fail."""
    if name == "tr":
        _shift(node)
    elif name == "gridSpan" and _value(node) == "0":
        node.attrib.clear()
    elif name == "drawing":
        # Only a picture directly inside leaves a mark.
        held = [_name(child) for data in node.iter() if _name(data) == "graphicData" for child in data]
        if "pic" not in held:
            omitted["chart" if "chart" in held else "drawing"] += 1
    elif name == "r":
        _choose(node)
    named = {key: value for key, value in node.attrib.items() if "relationships}" in key}
    for key, value in named.items():
        if value not in links:
            del node.attrib[key]
    if name in {"blip", "imagedata"}:
        omitted["picture"] += not any(value in links for value in named.values())


def _choose(run: ET.Element) -> None:
    """Write what a drop-down field of the old kind has selected, which it keeps as a number."""
    for index, field in reversed(list(enumerate(run))):
        listed = next((part for part in field.iter() if _name(part) == "ddList"), None)
        if _name(field) != "fldChar" or listed is None:
            continue
        entries = [_value(part) for part in listed if _name(part) == "listEntry"]
        chosen = {_name(part): _value(part) for part in listed}
        place = chosen.get("result") or chosen.get("default") or "0"
        if place.isdecimal() and int(place) < len(entries):
            text = ET.Element(field.tag.removesuffix("fldChar") + "t")
            text.text = entries[int(place)]
            run.insert(index, text)


def _shift(row: ET.Element) -> None:
    """Give a row that starts further right the empty cells mammoth does not know about."""
    cells = [index for index, child in enumerate(row) if _name(child) == "tc"]
    before = next((item for part in row if _name(part) == "trPr" for item in part if _name(item) == "gridBefore"), None)
    count = _value(before, "0")
    if cells and count.isdecimal():
        for _ in range(min(int(count), MAX_COLUMNS)):
            row.insert(cells[0], ET.Element(row[cells[0]].tag))


def word(data: bytes) -> dict[str, Any]:
    """Markdown of a ``.docx``, with a numbered marker where each picture stands."""
    omitted: Counter[str] = Counter()
    withheld: list[str] = []
    try:
        prepared = _prepared(data, omitted, withheld)
        parser = Markdown()
        converted = _html(prepared, lambda _image: {"src": ""})
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, EOFError, ET.ParseError) as error:
        raise RefusedError("not a readable .docx file: it is damaged or protected by a password") from error
    except OSError as error:
        raise RefusedError("not a Word document: it has no text part") from error
    except Exception as error:
        if withheld and not isinstance(error, RefusedError):
            raise RefusedError(withheld[0]) from error
        raise
    # Mammoth knows most symbols, and says which ones it did not.
    omitted["symbol"] = sum("w:sym" in message for message in converted[1])
    parser.feed(converted[0])
    parser.close()
    parser.flush()
    return {
        "unit": "image",
        "count": parser.images,
        "text": "\n\n".join(parser.blocks),
        "unread": [{"number": number, "reason": "picture"} for number in range(1, parser.images + 1)],
        "omitted": {kind: count for kind, count in sorted(omitted.items()) if count},
    }


def _html(prepared: bytes, picture: Callable[[Any], dict[str, str]]) -> tuple[str, list[str]]:
    """The document as HTML, and what mammoth had to say about it."""
    import mammoth

    converted = mammoth.convert_to_html(
        io.BytesIO(prepared),
        style_map="p[style-name='Title'] => h1:fresh",
        # A file may carry a map of its own, and with it hide paragraphs that Word shows.
        include_embedded_style_map=False,
        convert_image=mammoth.images.img_element(picture),
    )
    return converted.value, [message.message for message in converted.messages]


def _plain(image: Any) -> bool:
    """Whether every pixel is the same."""
    return all(low == high for low, high in image.getextrema())


def encoded(image: Any) -> dict[str, str]:
    """One picture as a JPEG small enough for every provider, or why it is not worth sending."""
    from PIL import Image

    if min(image.size) < SMALL_SIDE:
        return {"skipped": "small-picture"}
    if image.mode in {"RGBA", "LA", "P", "PA"}:
        # Transparent means white on paper, and black to an encoder that drops the channel.
        # Unless the ink is white.
        layer = image.convert("RGBA")
        for paper in ("white", "black"):
            image = Image.new("RGB", layer.size, paper)
            image.paste(layer, mask=layer.getchannel("A"))
            if not _plain(image):
                break
    elif image.mode.startswith(("I", "F")):
        # Sixteen bits or more, which a plain conversion clips to white.
        image = image.convert("F")
        low, high = image.getextrema()
        image = image.point(lambda value: value * (255 / ((high - low) or 1)) - low * (255 / ((high - low) or 1)))
        image = image.convert("L")
    image = image.convert("RGB")
    if _plain(image):
        return {"skipped": "blank"}
    shrunk = LONG_SIDE / max(image.size)
    image.thumbnail((LONG_SIDE, LONG_SIDE))
    if shrunk < 0.4 and min(image.size) < READABLE_SIDE:
        return {"skipped": "too-long-to-read"}
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=90)
    return {"jpeg": base64.b64encode(buffer.getvalue()).decode()}


def pdf_pictures(data: bytes, wanted: set[int]) -> dict[int, dict[str, str]]:
    """Draw the pages named, at 200 DPI unless that makes a side longer than :data:`LONG_SIDE`."""
    import pypdfium2

    answer: dict[int, dict[str, str]] = {}
    document = pypdfium2.PdfDocument(data)
    try:
        for number in sorted(wanted):
            try:
                page = document[number - 1]
                width, height = page.get_size()
                if min(width, height) > 0 and math.isfinite(max(width, height)):
                    scale = min(200 / 72, LONG_SIDE / max(width, height))
                    answer[number] = encoded(page.render(scale=scale).to_pil())
                else:
                    answer[number] = {"skipped": "cannot-be-drawn"}
            except (IndexError, ValueError, OSError, pypdfium2.PdfiumError):
                answer[number] = {"skipped": "cannot-be-drawn"}
    finally:
        document.close()
    return answer


def word_pictures(data: bytes, wanted: set[int]) -> dict[int, dict[str, str]]:
    """The pictures named, counted in the order their markers have in the view."""
    from PIL import Image

    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    answer: dict[int, dict[str, str]] = {}
    held: list[bytes] = []

    def keep(image: Any) -> dict[str, str]:
        try:
            with image.open() as stream:
                held.append(stream.read())
        except (KeyError, OSError, ValueError):  # A link to a file that is not in the document.
            held.append(b"")
        return {"src": str(len(held) - 1)}

    class Order(HTMLParser):
        """Which picture each marker stands for: the same walk over the same HTML as the view."""

        def __init__(self) -> None:
            super().__init__()
            self.sources: list[int] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            if tag == "img":
                self.sources.append(int(dict(attrs)["src"] or 0))

    walk = Order()
    walk.feed(_html(_prepared(data, Counter(), []), keep)[0])
    for number in sorted(wanted):
        try:
            with Image.open(io.BytesIO(held[walk.sources[number - 1]])) as image:
                large = image.width * image.height > MAX_PIXELS
                answer[number] = {"skipped": "picture-too-large"} if large else encoded(image)
        except (IndexError, ValueError, OSError, SyntaxError, Image.DecompressionBombError):
            # Mostly WMF and EMF, the drawings of old Office versions.
            answer[number] = {"skipped": "unsupported-picture"}
    return answer


def main() -> None:
    """Print one JSON object: the document, the pictures of the pages named, or ``refused`` and why."""
    if sys.platform == "linux":
        import resource

        allowed = [limit for limit in resource.getrlimit(resource.RLIMIT_AS) if limit != resource.RLIM_INFINITY]
        limit = min([MAX_MEMORY, *allowed])
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    data = sys.stdin.buffer.read()
    try:
        answer: dict[str, Any]
        if len(sys.argv) > 2:
            drawer = {"pdf": pdf_pictures, "word": word_pictures}[sys.argv[1]]
            answer = {"pictures": drawer(data, {int(number) for number in sys.argv[2].split(",")})}
        else:
            answer = {"pdf": pdf, "word": word}[sys.argv[1]](data)
            if len(answer["text"]) > MAX_TEXT:
                answer = {"refused": "the document has more text than can be kept as one view"}
    except RefusedError as error:
        answer = {"refused": str(error)}
    sys.stdout.buffer.write(json.dumps(answer).encode())


if __name__ == "__main__":
    main()
