"""Validate a complete rendition on disk before committing bounded candidate sets."""

from __future__ import annotations

from typing import TYPE_CHECKING, BinaryIO

if TYPE_CHECKING:
    from vitruvio.runtime import BrainService


def commit_rendition(
    service: BrainService,
    source: str,
    stream: BinaryIO,
    *,
    occurred_at: str | None = None,
    reviewed: bool = False,
    batch: int = 8,
) -> dict[str, int]:
    """Keep the original and earlier successful batches intact if a later commit fails."""
    return service.commit_rendition(source, stream, occurred_at=occurred_at, reviewed=reviewed, batch=batch)
