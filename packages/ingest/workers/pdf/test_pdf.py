"""Offline structural coverage for the optional PDF worker."""

from contextlib import closing
from pathlib import Path

import pytest

pdfium = pytest.importorskip("pypdfium2")
pytest.importorskip("reportlab")


def test_native_regions_and_ocr_policy(tmp_path: Path) -> None:
    from packages.ingest.workers.pdf.check import native
    from packages.ingest.workers.pdf.pages import extract, native_regions

    path = tmp_path / "fixture.pdf"
    native(path, 1)
    with closing(pdfium.PdfDocument(path)) as pdf:
        page = pdf[0]
        text, method = extract(page, None)
        assert method == "pdfium"
        assert "ABC-0123456789" in text
        regions = native_regions(page)
        assert regions
        assert all(0 <= v <= 1 for rect in regions for v in rect)
    with closing(pdfium.PdfDocument.new()) as pdf:
        blank = pdf.new_page(300, 300)
        with pytest.raises(ValueError, match="language"):
            extract(blank, None)
