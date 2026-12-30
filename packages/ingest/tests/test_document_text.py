"""PDF and Word files become text, and what could not be read is named."""

from __future__ import annotations

import hashlib
import io
import re
import subprocess
import zipfile
from collections.abc import Sequence

import pytest

from vitruvio.ingest import documents, suggest
from vitruvio.ingest.documents import PDF, WORD, DocumentUnreadableError, extract

SCAN = b"q 200 0 0 200 50 50 cm /Im0 Do Q"


def pdf(*pages: bytes, side: int = 8, notes: bytes = b"", form: bytes = b"", more: Sequence[bytes] = ()) -> bytes:
    """A PDF with one content stream per page, written by hand so its bytes never move with a library."""
    count = len(pages)
    kids = " ".join(f"{5 + 2 * index} 0 R" for index in range(count))
    image = b"\x80" * side * side
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R %s >>" % form,
        f"<< /Type /Pages /Kids [{kids}] /Count {count} >>".encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Type /XObject /Subtype /Image /Width %d /Height %d /ColorSpace /DeviceGray /BitsPerComponent 8 "
        b"/Length %d >>\nstream\n%s\nendstream" % (side, side, side * side, image),
    ]
    for index, content in enumerate(pages):
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents %d 0 R "
            b"/Annots [%s] /Resources << /Font << /F1 3 0 R >> /XObject << /Im0 4 0 R >> >> >>" % (6 + 2 * index, notes)
        )
        objects.append(b"<< /Length %d >>\nstream\n%s\nendstream" % (len(content), content))
    objects.extend(more)
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    start = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, start)
    return bytes(out)


def prose(title: str) -> bytes:
    lines = b"".join(
        b"0 -16 Td (Sentence %d of the body, long enough to read as a paragraph.) Tj " % n for n in range(8)
    )
    return b"BT /F1 26 Tf 72 720 Td (%s) Tj /F1 11 Tf 0 -20 Td %sET" % (title.encode(), lines)


def docx(body: str, extra: dict[str, bytes] | None = None) -> bytes:
    """A minimal ``.docx`` around the given body XML."""
    names = (
        'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"'
    )
    package = "http://schemas.openxmlformats.org/package/2006"
    office = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    styles = "".join(
        f'<w:style w:type="paragraph" w:styleId="{key}"><w:name w:val="{name}"/></w:style>'
        for key, name in (("T", "Title"), ("H1", "heading 1"), ("H2", "heading 2"))
    )
    parts: dict[str, str | bytes] = {
        "[Content_Types].xml": f'<Types xmlns="{package}/content-types"><Default Extension="xml" '
        'ContentType="application/xml"/><Default Extension="png" ContentType="image/png"/></Types>',
        "_rels/.rels": f'<Relationships xmlns="{package}/relationships"><Relationship Id="r1" '
        f'Type="{office}/officeDocument" Target="word/document.xml"/></Relationships>',
        "word/_rels/document.xml.rels": f'<Relationships xmlns="{package}/relationships">'
        f'<Relationship Id="s" Type="{office}/styles" Target="styles.xml"/>'
        f'<Relationship Id="i" Type="{office}/image" Target="media/one.png"/></Relationships>',
        "word/styles.xml": f"<w:styles {names}>{styles}</w:styles>",
        "word/document.xml": f"<w:document {names}><w:body>{body}</w:body></w:document>",
        "word/media/one.png": b"\x89PNG",
        **(extra or {}),
    }
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in parts.items():
            archive.writestr(zipfile.ZipInfo(name), content)
    return out.getvalue()


def paragraph(text: str, style: str = "") -> str:
    mark = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
    return f"<w:p>{mark}<w:r><w:t>{text}</w:t></w:r></w:p>"


PICTURE = (
    '<w:p><w:r><w:drawing><wp:inline><wp:docPr id="1" name="p" descr="A chart"/><a:graphic><a:graphicData>'
    '<pic:pic xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture"><pic:blipFill>'
    '<a:blip r:embed="i"/></pic:blipFill></pic:pic></a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>'
)


class TestPdf:
    def test_a_digital_page_keeps_its_heading_and_its_page_number(self) -> None:
        found = extract(pdf(prose("Quarterly report")), PDF)
        assert found.text.startswith("[page 1]\n# Quarterly report\n")
        assert "Sentence 7 of the body" in found.text
        assert (found.unit, found.count, found.unread) == ("page", 1, ())

    def test_only_the_scanned_page_is_reported_as_unread(self) -> None:
        found = extract(pdf(prose("First"), SCAN, prose("Third")), PDF)
        assert found.count == 3
        assert [item.number for item in found.unread] == [2]
        assert found.unread[0].reason
        assert "[page 2]" in found.text
        assert "# Third" in found.text

    def test_text_beside_a_large_picture_is_kept_and_the_page_still_reported(self) -> None:
        page = prose("Letterhead") + b" q 100 0 0 80 400 680 cm /Im0 Do Q"
        found = extract(pdf(page, side=1000), PDF)
        assert "Letterhead" in found.text
        assert "Sentence 7 of the body" in found.text
        assert [(item.number, item.reason) for item in found.unread] == [(1, "scanned")]

    def test_the_text_layer_of_a_searchable_scan_is_its_text(self) -> None:
        page = b"q 612 0 0 792 0 0 cm /Im0 Do Q " + prose("Scanned letter").replace(b"BT ", b"BT 3 Tr ")
        found = extract(pdf(page, side=1000), PDF)
        assert "Sentence 7 of the body" in found.text
        assert found.unread == ()

    def test_a_visible_stamp_does_not_hide_the_text_layer(self) -> None:
        layer = prose("Scanned letter").replace(b"BT ", b"BT 3 Tr ")
        stamp = b" BT 0 Tr /F1 12 Tf 72 40 Td (Received 12 May 2024) Tj ET"
        found = extract(pdf(b"q 612 0 0 792 0 0 cm /Im0 Do Q " + layer + stamp, side=1000), PDF)
        assert "Sentence 7 of the body" in found.text
        assert "Received 12 May 2024" in found.text

    def test_typed_text_does_not_hide_a_layer_of_the_same_length(self) -> None:
        layer = b" ".join(
            b"BT 3 Tr /F1 11 Tf 72 %d Td (Hidden paragraph %d, scanned) Tj ET" % (400 - 16 * n, n) for n in range(8)
        )
        text = extract(pdf(prose("Typed") + b" " + layer), PDF).text
        assert "Typed" in text
        assert text.count("Sentence 7 of the body") == 1
        assert all(f"Hidden paragraph {n}, scanned" in text for n in range(8))

    def test_a_second_scan_without_a_layer_is_still_listed(self) -> None:
        layer = b" ".join(
            b"BT 3 Tr /F1 11 Tf 72 %d Td (Hidden line %d of a scan) Tj ET" % (700 - 16 * n, n) for n in range(8)
        )
        page = b"q 500 0 0 300 50 450 cm /Im0 Do Q q 500 0 0 300 50 50 cm /Im0 Do Q " + layer
        found = extract(pdf(page, side=1000), PDF)
        assert "Hidden line 7 of a scan" in found.text
        assert [(item.number, item.reason) for item in found.unread] == [(1, "picture")]

    @pytest.mark.parametrize(
        ("label", "number", "other"),
        [
            ("Final score", b"72 300 Td (87)", False),
            ("Total due in euro", b"400 700 Td (1850)", False),
            ("Total due in euro", b"400 700 Td (1850)", True),
        ],
    )
    def test_a_short_number_that_stands_alone_is_kept(self, label: str, number: bytes, other: bool) -> None:
        """The library takes it for the number of the page."""
        title = b"BT /F1 11 Tf 72 700 Td (%s) Tj ET " % label.encode()
        if other:
            title += b"BT /F1 11 Tf 330 700 Td (15) Tj ET "
        text = extract(pdf(title + b"BT /F1 11 Tf " + number + b" Tj ET"), PDF).text
        assert not other or f"{label} 15 1850" in text
        assert text.count(number.split(b"(")[1].decode().rstrip(")")) == 1

    @pytest.mark.parametrize("whole", [True, False])
    def test_a_form_keeps_what_a_person_saw(self, whole: bool) -> None:
        """Also a page taken out of a form, which has the boxes and not the form."""
        box = b"/Type /Annot /Rect [72 40 300 60]"
        fields = [
            b"<< %s /Subtype /Widget /FT /Ch /Ff 131072 /T (country) /V (34) /Opt [[(34) (Spain)] [(39) (Italy)]] >>"
            % box,
            b"<< %s /Subtype /Widget /FT /Tx /Ff 4096 /T (notes) /V (one\\r# two) >>" % box,
            b"<< %s /Subtype /Widget /FT /Tx /T (income) /V (1) >>" % box,
        ]
        typed = b" ".join(
            b"<< %s /Subtype /FreeText /Contents (%s) >>" % (box, word) for word in (b"No", b"Yes", b"No")
        )
        form = b"/AcroForm << /Fields [7 0 R 8 0 R 9 0 R] >>" if whole else b""
        page = b"BT /F1 11 Tf 72 700 Td (other income: 1850) Tj ET"
        text = extract(pdf(page, notes=b"7 0 R 8 0 R 9 0 R " + typed, form=form, more=fields), PDF).text
        country = "Spain" if whole else "34"
        assert text.endswith(f"\ncountry: {country}\nnotes: one\n\\# two\nincome: 1\nNo\nYes\nNo\n")

    @pytest.mark.parametrize("scanned", [True, False])
    def test_what_a_person_wrote_on_a_page_is_kept(self, scanned: bool) -> None:
        def field(entries: bytes) -> bytes:
            return b"<< /Type /Annot /Subtype /Widget /Rect [72 40 300 60] %s >>" % entries

        def typed(text: bytes) -> bytes:
            return b"<< /Type /Annot /Subtype /FreeText /Rect [72 40 300 60] /Contents (%s) >>" % text

        def option(name: bytes, state: bytes) -> bytes:
            return field(b"/Parent 9 0 R /AS /%s /AP << /N << /%s 4 0 R /Off 4 0 R >> >>" % (state, name))

        # One page takes the first six objects, so these are numbered from 7.
        fields = [
            field(b"/Parent 8 0 R"),
            b"<< /FT /Tx /T (claimant) /V (Margaret Thornton) /Kids [7 0 R 10 0 R] >>",
            b"<< /FT /Btn /Ff 49152 /T (children) /V /no /Kids [11 0 R 12 0 R] >>",
            field(b"/Parent 8 0 R"),
            option(b"yes", b"Off"),
            option(b"no", b"no"),
            field(b"/F 2 /FT /Tx /T (secret) /V (never shown)"),
        ]
        notes = b"7 0 R 10 0 R 11 0 R 12 0 R 13 0 R " + typed(b"No") + typed(b"1850") + typed(b"# Seen by Lee")
        page = prose("Form")
        if scanned:
            page = b"q 612 0 0 792 0 0 cm /Im0 Do Q " + page.replace(b"BT ", b"BT 3 Tr ")
        form = b"/AcroForm << /Fields [8 0 R 9 0 R 13 0 R] >>"
        text = extract(pdf(page, side=1000, notes=notes, form=form, more=fields), PDF).text
        assert text.endswith("\nclaimant: Margaret Thornton\nchildren: no\nNo\n1850\n\\# Seen by Lee\n")
        assert "never shown" not in text

    @pytest.mark.parametrize(("place", "listed"), [("400 0 0 350 100 40", True), ("60 0 0 60 500 20", False)])
    def test_a_large_picture_below_the_text_is_listed(self, place: str, listed: bool) -> None:
        page = f"q {place} cm /Im0 Do Q ".encode() + prose("A page with a table pasted as a picture")
        found = extract(pdf(page, side=50), PDF)
        assert "Sentence 7 of the body" in found.text
        assert [item.number for item in found.unread] == ([1] if listed else [])

    def test_a_word_cut_at_the_end_of_a_line_is_whole(self) -> None:
        page = b"q 612 0 0 792 0 0 cm /Im0 Do Q BT 3 Tr /F1 11 Tf 72 700 Td (This is an exam-) Tj 0 -14 Td (ple of it) Tj ET"
        text = extract(pdf(page, side=1000), PDF).text
        assert not re.search(r"[\x00-\x08\ufffe]", text)
        assert re.search("exam-?\\s?ple", text)

    def test_the_text_pdfium_supplies_never_moves(self) -> None:
        page = b"q 612 0 0 792 0 0 cm /Im0 Do Q " + prose("Layer").replace(b"BT ", b"BT 3 Tr ")
        view = documents.PdfMarkdownPipeline().normalize(pdf(page, side=1000))
        assert hashlib.sha256(view).hexdigest() == "12b0fdf5d6186b6b493b1891ac41dd4f21f4a030007a53efbfe8dc296b2e3488"

    def test_a_damaged_file_that_would_lose_pages_is_refused(self) -> None:
        whole = pdf(prose("One"), prose("Two"), prose("Three"))
        offsets = list(re.finditer(rb"\d{10} 00000 n", whole))
        at = offsets[6].start()  # The second page.
        damaged = whole[:at] + b"%010d" % (int(whole[at : at + 10]) + 3) + whole[at + 10 :]
        with pytest.raises(DocumentUnreadableError, match="as 2 pages or as 3"):
            extract(damaged, PDF)

    def test_the_view_of_a_fixed_document_never_moves(self) -> None:
        """Fails on a library upgrade that changes the output, which then needs its own pipeline version."""
        view = documents.PdfMarkdownPipeline().normalize(pdf(prose("Fixed"), SCAN))
        assert hashlib.sha256(view).hexdigest() == "5222d71439dec6c0474c5401d2c6d158b24977f108cc87bfe4537706f3a58af7"

    @pytest.mark.parametrize("data", [b"", b"%PDF-1.4 nothing else", b"plain text"])
    def test_a_damaged_file_is_refused_with_a_reason(self, data: bytes) -> None:
        with pytest.raises(DocumentUnreadableError):
            extract(data, PDF)


class TestWord:
    def test_headings_lists_tables_and_pictures_survive(self) -> None:
        cell = "<w:tc>{}</w:tc>"
        rows = "".join(
            "<w:tr>" + "".join(cell.format(paragraph(text)) for text in row) + "</w:tr>"
            for row in (("Year", "Total"), ("2026", "a|b"))
        )
        body = (
            paragraph("Annual plan", "T")
            + paragraph("Costs", "H2")
            + paragraph("They went up.")
            + f"<w:tbl>{rows}</w:tbl>"
            + PICTURE
        )
        found = extract(docx(body), WORD)
        assert found.text == (
            "# Annual plan\n\n## Costs\n\nThey went up.\n\n| Year | Total |\n| --- | --- |\n| 2026 | a\\|b |\n\n"
            "[image 1] A chart\n"
        )
        assert (found.unit, found.count) == ("image", 1)
        assert [item.number for item in found.unread] == [1]

    def test_a_merged_cell_is_repeated_where_it_applies(self) -> None:
        def cell(text: str, mark: str = "") -> str:
            return f"<w:tc><w:tcPr>{mark}</w:tcPr>{paragraph(text)}</w:tc>"

        start, more = '<w:vMerge w:val="restart"/>', "<w:vMerge/>"
        table = "".join(
            f"<w:tr>{row}</w:tr>"
            for row in (
                cell("Region") + cell("Sales", '<w:gridSpan w:val="2"/>'),
                cell("North", start) + cell("Q1") + cell("10"),
                cell("", more) + cell("Q2") + cell("20"),
            )
        )
        assert extract(docx(f"<w:tbl>{table}</w:tbl>"), WORD).text == (
            "| Region | Sales | Sales |\n| --- | --- | --- |\n| North | Q1 | 10 |\n| North | Q2 | 20 |\n"
        )

    def test_a_long_merged_cell_and_a_shifted_row_stay_in_their_columns(self) -> None:
        def row(first: str, second: str, before: str = "") -> str:
            return f"<w:tr><w:trPr>{before}</w:trPr>{first}<w:tc>{paragraph(second)}</w:tc></w:tr>"

        merged = "<w:tc><w:tcPr><w:vMerge{}/></w:tcPr>{}</w:tc>"
        rows = row(merged.format(' w:val="restart"', paragraph("Cat")), "r0")
        rows += "".join(row(merged.format("", paragraph("")), f"r{number}") for number in range(1, 100))
        rows += row("", "late", '<w:gridBefore w:val="1"/>')
        text = extract(docx(f"<w:tbl>{rows}</w:tbl>"), WORD).text
        assert "| Cat | r99 |" in text
        assert "|  | late |" in text

    def test_a_small_file_cannot_ask_for_a_huge_view(self) -> None:
        cell = '<w:tc><w:tcPr><w:gridSpan w:val="64"/><w:vMerge{}/></w:tcPr>{}</w:tc>'
        first = cell.format(' w:val="restart"', paragraph("x" * 20_000))
        rows = f"<w:tr>{first}</w:tr>"
        rows += f"<w:tr>{cell.format('', paragraph(''))}</w:tr>" * 63
        with pytest.raises(DocumentUnreadableError, match="merged table cells"):
            extract(docx(f"<w:tbl>{rows}</w:tbl>"), WORD)

    def test_text_inside_a_field_a_reading_aid_or_a_direction_is_kept(self) -> None:
        run = "<w:r><w:t>{}</w:t></w:r>"
        body = (
            f'<w:p>{run.format("The customer is ")}<w:fldSimple w:instr="MERGEFIELD x">{run.format("ACME")}</w:fldSimple></w:p>'
            f"<w:p><w:bdo>{run.format('right to left')}</w:bdo></w:p>"
            f"<w:p><w:r><w:ruby><w:rubyPr/><w:rt>{run.format('aid')}</w:rt><w:rubyBase>{run.format('base')}</w:rubyBase>"
            "</w:ruby></w:r></w:p>"
        )
        assert extract(docx(body), WORD).text == "The customer is ACME\n\nright to left\n\nbase\n"

    def test_a_style_without_a_type_does_not_cost_the_text(self) -> None:
        names = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
        styles = f'<w:styles {names}><w:style w:styleId="H1"><w:name w:val="heading 1"/></w:style><w:style/></w:styles>'
        body = '<w:p><w:pPr><w:pStyle w:val="H1"/></w:pPr><w:r><w:t>Protocol</w:t></w:r></w:p>'
        assert extract(docx(body, {"word/styles.xml": styles.encode()}), WORD).text == "# Protocol\n"

    def test_a_drop_down_keeps_its_answer(self) -> None:
        choices = '<w:listEntry w:val="Spain"/><w:listEntry w:val="Italy"/>'
        begin = f'<w:ffData><w:ddList><w:result w:val="1"/>{choices}</w:ddList></w:ffData>'
        body = (
            f'<w:p><w:r><w:t xml:space="preserve">Country: </w:t></w:r><w:r><w:fldChar w:fldCharType="begin">{begin}'
            "</w:fldChar></w:r><w:r><w:instrText> FORMDROPDOWN </w:instrText></w:r>"
            '<w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>'
        )
        assert extract(docx(body), WORD).text == "Country: Italy\n"

    def test_a_checkbox_keeps_its_answer(self) -> None:
        w14 = 'xmlns:w14="http://schemas.microsoft.com/office/word/2010/wordml"'
        box = (
            f'<w:sdt {w14}><w:sdtPr><w14:checkbox><w14:checked w14:val="{{}}"/></w14:checkbox></w:sdtPr>'
            "<w:sdtContent><w:r><w:t>?</w:t></w:r></w:sdtContent></w:sdt><w:r><w:t>{}</w:t></w:r>"
        )
        body = f"<w:p>{box.format(1, 'Approved ')}{box.format(0, 'Rejected')}</w:p>"
        assert extract(docx(body), WORD).text == "[x] Approved [ ] Rejected\n"

    def test_text_in_an_element_nobody_knows_is_kept(self) -> None:
        shape = f'<v:oval xmlns:v="urn:schemas-microsoft-com:vml"><v:textbox><w:txbxContent>{paragraph("inside")}'
        body = f"<w:p><w:r><w:pict>{shape}</w:txbxContent></v:textbox></v:oval></w:pict></w:r></w:p>"
        body += "<w:p><w:r><w:t>one</w:t><w:cr/><w:t>two</w:t><w:ptab/><w:t>three</w:t></w:r></w:p>"
        text = extract(docx(body), WORD).text
        assert "inside" in text
        assert "one\ntwo three" in text

    @pytest.mark.parametrize(
        ("name", "part"),
        [
            ("word/media/plot.svg", b'<?xml version="1.0"?><!DOCTYPE svg><svg xmlns="http://www.w3.org/2000/svg"/>'),
            ("word/page.html", b"<html><body>one<br>two&nbsp;</body></html>"),
        ],
    )
    def test_a_part_mammoth_never_parses_costs_nothing(self, name: str, part: bytes) -> None:
        assert extract(docx(paragraph("Text"), {name: part}), WORD).text == "Text\n"

    def test_a_link_to_nowhere_keeps_its_words(self) -> None:
        body = '<w:p><w:hyperlink r:id="gone"><w:r><w:t>the words</w:t></w:r></w:hyperlink></w:p>'
        assert extract(docx(body), WORD).text == "the words\n"

    def test_what_was_deleted_stays_deleted(self) -> None:
        gone = "<w:tr><w:trPr><w:del/></w:trPr><w:tc><w:p><w:r><w:t>gone</w:t></w:r></w:p></w:tc></w:tr>"
        kept = f"<w:tr><w:tc>{paragraph('kept')}</w:tc></w:tr>"
        text = extract(docx(f"<w:tbl>{kept}{gone}</w:tbl>"), WORD).text
        assert "kept" in text
        assert "gone" not in text

    @pytest.mark.parametrize("name", ["word/document2.xml", "word/media/x.bin"])
    def test_the_text_part_is_the_one_the_file_names_and_it_is_checked(self, name: str) -> None:
        package = "http://schemas.openxmlformats.org/package/2006/relationships"
        office = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"
        links = (
            f'<Relationships xmlns="{package}"><Relationship Id="r" Type="{office}" Target="{name}"/></Relationships>'
        )
        space = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
        body = f'<w:document xmlns:w="{space}"><w:body>{paragraph("The real text")}</w:body></w:document>'

        def built(text: str) -> bytes:
            return docx(paragraph("decoy"), {"_rels/.rels": links.encode(), name: text.encode()})

        assert extract(built(body), WORD).text == "The real text\n"
        with pytest.raises(DocumentUnreadableError, match="DTD"):
            extract(built(" " * 600 + "<!DOCTYPE x>" + body), WORD)

    def test_a_picture_the_file_does_not_hold_costs_only_itself(self) -> None:
        found = extract(docx(paragraph("Text") + PICTURE.replace('r:embed="i"', 'r:embed="gone"')), WORD)
        assert found.text == "Text\n"
        assert found.omitted == {"picture": 1}

    def test_what_the_view_leaves_out_is_counted(self) -> None:
        math = 'xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math"'
        chart = (
            "<w:p><w:r><w:drawing><wp:inline><a:graphic><a:graphicData>"
            '<c:chart xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart"/>'
            "</a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>"
        )
        equation = f"<w:p {math}><m:oMath><m:r><m:t>x=42</m:t></m:r></m:oMath></w:p>"
        found = extract(docx(paragraph("Total is") + equation + chart + PICTURE), WORD)
        assert found.omitted == {"chart": 1, "equation": 1}
        assert found.count == 1

    def test_a_file_cannot_hide_its_own_paragraphs(self) -> None:
        body = paragraph("Shown by Word", "H2")
        assert (
            "Shown by Word" in extract(docx(body, {"mammoth/style-map": b"p[style-name='heading 2'] => !"}), WORD).text
        )

    def test_more_text_than_memory_allows_is_refused(self) -> None:
        with pytest.raises(DocumentUnreadableError, match="split it"):
            extract(docx(paragraph("x" * (25 << 20))), WORD)

    def test_a_typed_hash_does_not_become_a_heading(self) -> None:
        assert extract(docx(paragraph("# not a heading")), WORD).text == "\\# not a heading\n"

    def test_the_view_of_a_fixed_document_never_moves(self) -> None:
        view = documents.WordMarkdownPipeline().normalize(docx(paragraph("One", "H1") + paragraph("Two") + PICTURE))
        assert hashlib.sha256(view).hexdigest() == "07602844aef099eee86ee22a2ff2261f16ec1bc44fa0fd0c7b040fc173ca4f29"

    def test_an_archive_that_expands_beyond_the_limit_is_refused(self) -> None:
        bomb = docx(paragraph("small"))
        # The central directory declares the size, which is what is added up, so no gigabyte is ever written.
        name = b"word/media/one.png"
        at = bomb.rindex(name) - 46 + 24
        bomb = bomb[:at] + (0x7FFFFFFF).to_bytes(4, "little") + bomb[at + 4 :]
        with pytest.raises(DocumentUnreadableError, match="expands beyond"):
            extract(bomb, WORD)

    def test_a_document_type_declaration_is_refused(self) -> None:
        with pytest.raises(DocumentUnreadableError, match="DTD"):
            extract(docx("", {"word/styles.xml": b'<!DOCTYPE x [<!ENTITY a "b">]><x/>'}), WORD)

    def test_a_declaration_in_another_encoding_is_refused_too(self) -> None:
        with pytest.raises(DocumentUnreadableError, match="DTD"):
            extract(docx("", {"word/styles.xml": '<!DOCTYPE x [<!ENTITY a "b">]><x/>'.encode("utf-16")}), WORD)

    @pytest.mark.parametrize("data", [b"\xd0\xcf\x11\xe0 legacy or encrypted", b"PK\x03\x04 cut short"])
    def test_a_damaged_file_is_refused_with_a_reason(self, data: bytes) -> None:
        with pytest.raises(DocumentUnreadableError, match="damaged or protected"):
            extract(data, WORD)


class TestIsolation:
    def test_a_parser_that_never_ends_is_a_refusal(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def slow(*_args: object, **kwargs: object) -> None:
            raise subprocess.TimeoutExpired("python", 120)

        monkeypatch.setattr(documents.subprocess, "run", slow)
        with pytest.raises(DocumentUnreadableError, match="120 seconds"):
            extract(b"%PDF- never read before", PDF)

    def test_a_parser_that_crashes_is_a_refusal_and_sees_no_secrets(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen = {}

        def crash(*_args: object, **kwargs: dict[str, str]) -> subprocess.CompletedProcess[bytes]:
            seen.update(kwargs["env"])
            return subprocess.CompletedProcess([], -11, b"", b"")

        monkeypatch.setenv("OPENAI_API_KEY", "secret")
        monkeypatch.setattr(documents.subprocess, "run", crash)
        with pytest.raises(DocumentUnreadableError, match="parser fail"):
            extract(b"%PDF- crashes the parser", PDF)
        assert "OPENAI_API_KEY" not in seen


def test_each_format_suggests_the_pipeline_that_reads_it() -> None:
    assert suggest(PDF) == "pdf-markdown"
    assert suggest(WORD) == "docx-markdown"
    assert suggest(documents.LEGACY_WORD) is None
