"""Bounded PDFium and OCR worker. Input is an original PDF on stdin."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import resource
import subprocess
import sys
import tempfile
import unicodedata
from pathlib import Path
from typing import Any

import pypdfium2 as pdfium


def native_regions(page: Any) -> list[list[float]]:
    """PDFium text rectangles as normalized top-left coordinates."""
    width, height = page.get_size()
    if min(width, height) <= 0:
        return []
    text = page.get_textpage()
    try:
        regions = []
        for index in range(min(text.count_rects(), 8192)):
            left, bottom, right, top = text.get_rect(index)
            box = (left / width, 1 - top / height, right / width, 1 - bottom / height)
            regions.append([max(0.0, min(1.0, value)) for value in box])
        return regions
    finally:
        text.close()


def extract(page: Any, language: str | None) -> tuple[str, str]:
    """Prefer native text. OCR only a limited raster when coverage is low."""
    text_page = page.get_textpage()
    try:
        if text_page.count_chars() > 1_000_000:
            return "", "excessive-text"
        native = unicodedata.normalize("NFC", text_page.get_text_bounded().strip())
        height = page.get_height()
        # A header alone says little about the image underneath.
        body = text_page.get_text_bounded(bottom=height * 0.10, top=height * 0.90)
    finally:
        text_page.close()
    if sum(c.isalnum() for c in body) >= 20 and "\ufffd" not in native:
        return native, "pdfium"
    width, height = page.get_size()
    if not min(width, height) > 0 or not math.isfinite(max(width, height)):
        return native, "invalid-size"
    if not language:
        raise ValueError("OCR requires --language and installed Tesseract data")
    scale = min(300 / 72, 6000 / max(width, height), math.sqrt(16_000_000 / (width * height)))
    bitmap = page.render(scale=scale)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            raster = Path(tmp) / "page.png"
            bitmap.to_pil().save(raster)
            try:
                result = subprocess.run(
                    ["tesseract", str(raster), "stdout", "-l", language, "--dpi", str(max(1, round(scale * 72)))],
                    capture_output=True,
                    timeout=60,
                    check=True,
                )
            except (subprocess.SubprocessError, OSError):
                return native, "ocr-failed"
            text = unicodedata.normalize("NFC", result.stdout.decode("utf-8").strip())
            if len(text) > len(native):
                return text, "tesseract"
            return native, "pdfium-short"
    finally:
        bitmap.close()


def main() -> None:
    """Emit one JSON record per page, including pages requiring review."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--max-pages", type=int, default=2048)
    parser.add_argument("--max-bytes", type=int, default=200 * 1024 * 1024)
    parser.add_argument("--language", help="Installed Tesseract pack or combination, required for OCR")
    args = parser.parse_args()
    if args.language:
        installed = subprocess.check_output(["tesseract", "--list-langs"], timeout=10).decode().splitlines()[1:]
        if not set(args.language.split("+")).issubset(installed):
            parser.error("requested OCR data is unavailable")
    digest = hashlib.sha256()
    with tempfile.TemporaryDirectory() as tmp:
        original = Path(tmp) / "original.pdf"
        size = 0
        with original.open("xb") as destination:
            while chunk := sys.stdin.buffer.read(1024 * 1024):
                if not size and b"%PDF-" not in chunk[:1024]:
                    raise ValueError("expected PDF input")
                size += len(chunk)
                if size > args.max_bytes:
                    raise ValueError("PDF byte limit exceeded")
                digest.update(chunk)
                destination.write(chunk)
        ocr = subprocess.check_output(["tesseract", "--version"], timeout=10).decode().splitlines()[0]
        doc = pdfium.PdfDocument(original)
        try:
            if not 0 < len(doc) <= args.max_pages:
                raise ValueError("PDF page limit exceeded")
            for i in range(len(doc)):
                page = doc[i]
                try:
                    text, method = extract(page, args.language)
                    review = method != "pdfium" or sum(c.isalnum() for c in text) < 20
                    print(
                        json.dumps(
                            {
                                "source_blob": "sha256:" + digest.hexdigest(),
                                "locator": f"page={i + 1}",
                                "region": [0, 0, 1, 1],
                                "text_regions": native_regions(page) if method == "pdfium" else [],
                                "schema_version": 1,
                                "order": i,
                                "pages": len(doc),
                                "text": text,
                                "method": method,
                                "review": review,
                                "pdfium": str(pdfium.PDFIUM_INFO),
                                "ocr": ocr,
                                "language": args.language if method == "tesseract" else None,
                            },
                            ensure_ascii=False,
                            allow_nan=False,
                        )
                    )
                finally:
                    page.close()
        finally:
            doc.close()
    print(
        json.dumps(
            {
                "pages": i + 1,
                "worker_peak_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                "ocr_peak_kib": resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss,
            }
        ),
        file=sys.stderr,
    )


if __name__ == "__main__":
    main()
