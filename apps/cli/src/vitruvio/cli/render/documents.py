"""What a PDF or Word file did not give up, in words."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

SHOWN = 20
"""How many page numbers a warning lists. The JSON result holds them all."""


def _ranges(numbers: list[int]) -> str:
    """``[1, 2, 3, 7]`` as ``1-3, 7``."""
    runs: list[list[int]] = []
    for number in numbers:
        if runs and number == runs[-1][1] + 1:
            runs[-1][1] = number
        else:
            runs.append([number, number])
    shown = [str(first) if first == last else f"{first}-{last}" for first, last in runs[:SHOWN]]
    return ", ".join(shown) + (", ..." if len(runs) > SHOWN else "")


def _named(unit: str, numbers: list[int]) -> str:
    """``page 7`` or ``pages 1-3, 7``."""
    return f"{unit if len(numbers) == 1 else unit + 's'} {_ranges(numbers)}"


def document_warnings(document: Mapping[str, Any] | None) -> list[str]:
    """
    The warnings one document deserves.

    Args:
        document (Mapping[str, Any] | None): The account a registration returned, ``None`` when it was not a document.

    Returns:
        list[str]: One line per thing to know, usually none.
    """
    if document is None:
        return []
    if document["problem"]:
        return [f"the original was kept, but its text cannot be searched: {document['problem']}"]
    lines = []
    if document["omitted"]:
        kinds = ", ".join(
            f"{item['count']} {item['kind']}{'s' if item['count'] != 1 else ''}" for item in document["omitted"]
        )
        lines.append(f"left out of the searchable text: {kinds}; the original keeps them")
    numbers = [item["number"] for item in document["unread"]]
    ocr = document.get("ocr")
    if ocr and ocr["problem"]:
        lines.append(f"OCR {'stopped' if ocr['read'] else 'did not run'}: {ocr['problem']}")
    if ocr and ocr["read"]:
        lines.append(
            f"{ocr['model']} read {_named(document['unit'], ocr['read'])}; nobody has compared the text with the original"
        )
    if ocr and ocr["pending"]:
        lines.append(f"{_named(document['unit'], ocr['pending'])} would be sent to {ocr['provider']} ({ocr['model']})")
        numbers = [number for number in numbers if number not in ocr["pending"]]
    if not numbers:
        return lines
    left = {item["number"]: item["reason"] for item in document["unread"]}
    # With a model, the reason tells a provider that does not answer from a setting that was not picked up.
    why = f" ({', '.join(dict.fromkeys(left[number] for number in numbers))})" if ocr else ""
    return [
        *lines,
        f"{_named(document['unit'], numbers)} of {document['count']} may hold unread text{why}; the original keeps it",
    ]
