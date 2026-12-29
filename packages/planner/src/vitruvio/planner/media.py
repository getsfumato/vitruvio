"""Restricting a query to what is, or was taken from, media of some kind."""

from __future__ import annotations

from collections.abc import Collection
from typing import Literal, get_args

from boltzmann.query.request import QueryFilters

Modality = Literal["audio", "document", "image", "text", "video"]
"""What a source is for a person. A PDF is a document. Anything that is not media counts as text."""

MODALITIES: tuple[str, ...] = get_args(Modality)


def modality_of(media_type: str) -> str:
    """The modality of a media type."""
    kind = essence(media_type)
    family = kind.partition("/")[0]
    if family in {"audio", "image", "video"}:
        return family
    return "document" if kind == "application/pdf" else "text"


def essence(media_type: str) -> str:
    """A media type without its parameters, in lower case."""
    return media_type.partition(";")[0].strip().lower()


class MediaFilters(QueryFilters):
    """
    The protocol's filters, and two about the source.

    A source passes with one of the values of each filter given, and lets through whatever cites it.

    Attributes:
        modalities (list[Modality] | None): Kinds of source wanted.
        media_types (list[str] | None): Media types wanted, such as ``audio/mpeg``.
    """

    modalities: list[Modality] | None = None
    media_types: list[str] | None = None

    def accepts(self, media_type: str) -> bool:
        """Whether a source of this media type passes."""
        return _one_of(modality_of(media_type), self.modalities) and _one_of(
            essence(media_type), [essence(item) for item in self.media_types or ()]
        )


def _one_of(value: str, wanted: Collection[str] | None) -> bool:
    return not wanted or value in wanted


def media_filters(filters: QueryFilters) -> MediaFilters | None:
    """The filters about the source, when the query has any."""
    if isinstance(filters, MediaFilters) and (filters.modalities or filters.media_types):
        return filters
    return None


__all__ = ["MODALITIES", "MediaFilters", "Modality", "essence", "media_filters", "modality_of"]
