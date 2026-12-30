"""Deterministic, evidence-linked passages from offline worker JSONL."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any, BinaryIO

from vitruvio.ingest.locators import validate_locator

MAX_TEXT = 4000

MODEL = "model"
"""The ``method`` of a passage a model read, as opposed to one that came from an offline rendition."""


def _records(stream: BinaryIO) -> Iterator[dict[str, Any]]:
    total = 0
    while raw := stream.readline(8 * 1024 * 1024 + 1):
        total += len(raw)
        if len(raw) > 8 * 1024 * 1024 or total > 256 * 1024 * 1024:
            raise ValueError("rendition exceeds the input limit")
        row = json.loads(raw)
        if not isinstance(row, dict):
            raise TypeError("expected a rendition record")
        yield row


def _producer(row: dict[str, Any]) -> str:
    """Keep worker provenance outside the text used by retrieval."""
    keys = (
        "method",
        "review",
        "language",
        "pdfium",
        "ocr",
        "provider",
        "prompt",
        "model",
        "revision",
        "precision",
        "runtime",
    )
    details = {k: row[k] for k in keys if k in row}
    if any(not isinstance(v, (str, bool, type(None))) or len(str(v)) > 512 for v in details.values()):
        raise ValueError("invalid producer metadata")
    return json.dumps({"schema": 1, **details}, sort_keys=True, separators=(",", ":"))


def passage_subject(digest: str, text: str) -> str:
    """What identifies a passage: its original and its words."""
    return hashlib.sha256((digest + text).encode()).hexdigest()


def _parts(text: str, digest: str, locator: str, name: str, producer: str) -> Iterator[dict[str, Any]]:
    """One text as passages of at most :data:`MAX_TEXT` characters, cut at white space."""
    number = 0
    start = 0
    while start < len(text):
        end = min(start + MAX_TEXT, len(text))
        if end < len(text) and not text[end].isspace():
            cut = max((m.end() for m in re.finditer(r"\s+", text[start:end])), default=MAX_TEXT)
            end = start + cut
        part = text[start:end].strip()
        start = end
        number += 1
        if part:
            yield {
                "producer_version": producer,
                "memory_type": "semantic",
                "locator": locator,
                "payload": {
                    "kind": "fact",
                    "label": f"{name}, part {number}",
                    "subject": passage_subject(digest, part),
                    "statement": part,
                },
            }


def ocr_producer(provider: str, model: str, prompt: str) -> str:
    """How a passage a model read says so. ``review`` is true because no person has compared it with the original."""
    return _producer({"method": MODEL, "review": True, "provider": provider, "model": model, "prompt": prompt})


def ocr_passages(texts: dict[int, str], *, digest: str, unit: str, producer: str) -> Iterator[dict[str, Any]]:
    """
    What a model read from some pages of a document. Unlike a rendition, it need not cover them all.

    Args:
        texts (dict[int, str]): The transcription of each page or picture.
        digest (str): The original's blob digest.
        unit (str): ``page`` or ``image``.
        producer (str): From :func:`ocr_producer`.
    """
    for number, text in sorted(texts.items()):
        yield from _parts(text, digest, f"{unit}={number}", f"{unit.capitalize()} {number}", producer)


def _pages(rows: Iterator[dict[str, Any]], digest: str, reviewed: bool) -> Iterator[dict[str, Any]]:
    pages = index = 0
    for index, row in enumerate(rows, 1):
        if index == 1:
            pages = int(row["pages"])
        if row["source_blob"] != digest or row["pages"] != pages or not 1 <= pages <= 2048:
            raise ValueError("PDF source or page count mismatch")
        locator = row["locator"]
        if validate_locator(locator, pages=pages)["page"] != index:
            raise ValueError("missing or unordered page")
        if row["review"] is not False and not reviewed:
            raise ValueError("review flagged pages before committing this rendition")
        text = row["text"]
        if not isinstance(text, str):
            raise TypeError("expected page text")
        if not text.strip():
            yield {"empty_page": index}
            continue
        yield from _parts(text, digest, locator, f"Page {index}", _producer(row))
    if not pages or index != pages:
        raise ValueError("incomplete PDF coverage")


def _verified_segments(rows: Iterator[dict[str, Any]], digest: str, duration: float) -> Iterator[dict[str, Any]]:
    checksum = hashlib.sha256()
    for count, row in enumerate(rows):
        if row.get("source_blob") != digest:
            raise ValueError("segment source mismatch")
        if row.get("end_of_stream") is True:
            if (
                row.get("segments") != count
                or row.get("duration") != duration
                or row.get("sha256") != checksum.hexdigest()
                or next(rows, None) is not None
            ):
                raise ValueError("invalid transcript completion record")
            break
        checksum.update(json.dumps(row, sort_keys=True, allow_nan=False).encode() + b"\n")
        yield row
    else:
        raise ValueError("missing transcript completion record")


def _episodes(rows: Iterator[dict[str, Any]], digest: str, occurred_at: str | None) -> Iterator[dict[str, Any]]:
    if not occurred_at:
        raise ValueError("audio requires --occurred-at with a timezone")
    date = datetime.fromisoformat(occurred_at)
    if date.tzinfo is None:
        raise ValueError("audio start time needs a timezone")
    header = next(rows, {})
    if header.get("source_blob") != digest:
        raise ValueError("audio source mismatch")
    duration = float(header["duration"])
    if not 0 < duration <= 14400:
        raise ValueError("invalid recording duration")
    parts: list[str] = []
    first = last = 0.0
    length = 0

    def episode() -> dict[str, Any]:
        locator = f"t={first:.3f},{last:.3f}"
        span = validate_locator(locator, duration_ms=round(duration * 1000))
        moment = date.astimezone(UTC) + timedelta(milliseconds=span["start_ms"])
        return {
            "producer_version": _producer(header),
            "memory_type": "episodic",
            "locator": locator,
            "payload": {
                "summary": " ".join(parts),
                "occurred_at": moment.isoformat(timespec="seconds").replace("+00:00", "Z"),
            },
        }

    for row in _verified_segments(rows, digest, duration):
        for word in row["words"]:
            start, end = float(word["start"]), float(word["end"])
            text = word["text"].strip()
            if not (last <= start < end <= duration + 0.0005 and math.isfinite(end) and 0 < len(text) <= MAX_TEXT):
                raise ValueError("invalid word or timestamp")
            if end - start > 60:
                raise ValueError("word exceeds maximum window")
            if parts and (
                end - first > 60
                or start - last > 5
                or length + 1 + len(text) > MAX_TEXT
                or (last - first >= 30 and parts[-1].endswith((".", "!", "?")))
            ):
                yield episode()
                parts.clear()
                length = 0
            if not parts:
                first = start
            length += len(text) + bool(parts)
            parts.append(text)
            last = end
    if parts:
        yield episode()


def passages(
    stream: BinaryIO, *, media_type: str, digest: str, occurred_at: str | None = None, reviewed: bool = False
) -> Iterator[dict[str, Any]]:
    """Consume a single rendition and validate its binding to an existing canonical blob."""
    if media_type == "application/pdf":
        yield from _pages(_records(stream), digest, reviewed)
    elif media_type.startswith("audio/"):
        yield from _episodes(_records(stream), digest, occurred_at)
    else:
        raise ValueError("expected a PDF or audio canonical block")
