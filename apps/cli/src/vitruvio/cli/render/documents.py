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
    numbers = [item["number"] for item in document["unread"]]
    if not numbers:
        return []
    noun = document["unit"] if len(numbers) == 1 else f"{document['unit']}s"
    return [f"no readable text in {noun} {_ranges(numbers)} of {document['count']}; the original keeps them"]
