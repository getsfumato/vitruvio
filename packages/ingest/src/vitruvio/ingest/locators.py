"""Parse media fragments without rewriting signed source references."""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any

_NUMBER = r"[0-9]{1,12}(?:\.[0-9]{1,3})?"
_INDEX = r"[0-9]{1,12}"


def parse_locator(raw: str) -> dict[str, Any] | None:
    """Return a structured segment or None for unknown and invalid fragments."""
    value = raw.removeprefix("#")
    if match := re.fullmatch(rf"t=({_NUMBER}),({_NUMBER})(?:&speaker=([\w.-]+))?", value):
        start, end = (int(Decimal(v) * 1000) for v in match.group(1, 2))
        if start >= end:
            return None
        result = {"kind": "time", "start_ms": start, "end_ms": end}
        if match[3]:
            result["speaker"] = match[3]
        return result
    if match := re.fullmatch(rf"\[page ({_INDEX})\]", value):
        value = f"page={match[1]}"
    if match := re.fullmatch(rf"lines:({_INDEX})-({_INDEX})", value):
        value = f"line={match[1]},{match[2]}"
    if match := re.fullmatch(rf"(line|char)=({_INDEX}),({_INDEX})", value):
        start, end = int(match[2]), int(match[3])
        return {"kind": match[1], "start": start, "end": end} if start <= end else None
    if match := re.fullmatch(rf"page=({_INDEX})", value):
        return {"kind": "page", "page": int(match[1])} if int(match[1]) else None
    return _region(value)


def _region(value: str) -> dict[str, Any] | None:
    region = re.fullmatch(
        rf"(?:page=({_INDEX})&)?xywh=(?:(percent|pixel):)?({_NUMBER},(?:{_NUMBER},){{2}}{_NUMBER})", value
    )
    if not region:
        return None
    unit = region[2] or "pixel"
    coords = region[3].split(",")
    if unit == "pixel" and any("." in v for v in coords):
        return None
    x, y, w, h = map(Decimal, coords)
    if not w or not h or (unit == "percent" and (x + w > 100 or y + h > 100)):
        return None
    box: dict[str, Any] = {
        "kind": "region",
        "unit": unit,
        "xywh": [float(v) if unit == "percent" else int(v) for v in coords],
    }
    if region[1]:
        if not int(region[1]):
            return None
        box["page"] = int(region[1])
    return box


def validate_locator(raw: str, *, duration_ms: int | None = None, pages: int | None = None) -> dict[str, Any]:
    """Reject malformed or out-of-bounds media citations before committing a candidate."""
    segment = parse_locator(raw)
    if segment is None:
        raise ValueError(f"invalid media locator: {raw}")
    if duration_ms is not None and (segment["kind"] != "time" or segment["end_ms"] > duration_ms):
        raise ValueError("invalid audio interval")
    if pages is not None and not 1 <= segment.get("page", 0) <= pages:
        raise ValueError("invalid document page")
    return segment


def display_locator(raw: str) -> str:
    """Keep the original locator visible alongside its time or page label."""
    segment = parse_locator(raw)
    label = "#" + raw.removeprefix("#")
    if segment and segment["kind"] == "time":
        minutes, seconds = divmod(segment["start_ms"] // 1000, 60)
        return f"{label} ({minutes}:{seconds:02d})"
    if segment and "page" in segment:
        return f"{label} (p. {segment['page']})"
    return label
