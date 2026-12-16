"""Generate a synthetic mixed PDF, verify page coverage and exercise admission limits."""

from __future__ import annotations

import json
import subprocess
import tempfile
from contextlib import closing
from pathlib import Path

import pypdfium2 as pdfium
from reportlab.pdfgen.canvas import Canvas  # type: ignore[import-untyped]


def native(path: Path, count: int) -> None:
    """Generate deterministic Spanish text on each page."""
    canvas = Canvas(str(path), pagesize=(600, 300), invariant=1)
    for i in range(count):
        canvas.setFont("Helvetica", 21)
        canvas.drawString(35, 180, "El pingüino estudia energía y señales en español.")
        canvas.drawString(35, 135, f"La página número {i + 1} explica la teoría de Fourier.")
        canvas.showPage()
    canvas.save()


def check(directory: Path) -> None:
    """Test native, raster and intentionally blank pages without external documents."""
    run = Path(__file__).with_name("run.sh").resolve()
    source = directory / "native.pdf"
    scan = directory / "scan.png"
    mixed = directory / "mixed.pdf"
    output = directory / "mixed.jsonl"
    native(source, 1)
    with closing(pdfium.PdfDocument(source)) as doc:
        doc[0].render(scale=3).to_pil().save(scan)
    canvas = Canvas(str(mixed), pagesize=(600, 300), invariant=1)
    canvas.setFont("Helvetica", 21)
    canvas.drawString(35, 180, "La información digital conserva la letra eñe.")
    canvas.showPage()
    canvas.drawImage(str(scan), 0, 0, 600, 300)
    canvas.showPage()
    canvas.showPage()
    canvas.save()
    subprocess.run([run, mixed, output], check=True)
    rows = [json.loads(line) for line in output.read_text().splitlines()]
    assert [r["locator"] for r in rows] == ["page=1", "page=2", "page=3"]
    assert "información" in rows[0]["text"]
    assert rows[1]["method"] == "tesseract"
    assert "señales en español" in rows[1]["text"]
    assert rows[1]["review"]
    assert rows[2]["review"]
    assert not rows[2]["text"]
    denied = directory / "denied.jsonl"
    for flag in ("--max-bytes", "--max-pages"):
        assert subprocess.run([run, mixed, denied, flag, "2"], check=False, stderr=subprocess.DEVNULL).returncode != 0
        assert not denied.exists()
    for n in (10, 100, 500):
        native(source, n)
        result = directory / f"pages{n}.jsonl"
        subprocess.run([run, source, result], check=True)
        with result.open() as file:
            for i, line in enumerate(file, 1):
                row = json.loads(line)
                assert row["locator"] == f"page={i}"
                assert "pingüino" in row["text"]
                assert not row["review"]
            assert i == n


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as scratch:
        check(Path(scratch))
