"""Whether two runtimes put a text in the same place, which decides if one may query what the other built. See ADR-0025."""

from __future__ import annotations

from collections.abc import Sequence

from vitruvio.embeddings import Vector

REFERENCE_TEXTS = (
    "Vitruvio embedding space reference: a periodic function and its Fourier coefficients.",
    "Referencia de embeddings Vitruvio: evidencia, procedencia y fechas.",
)
"""Public fixed anchors used to verify a different runtime produces the same vector space."""

ACROSS_PRECISIONS_PROBE = 0.995
"""The cosine every reference probe needs unless both runtimes are known to compute in ``f32``."""

ACROSS_PRECISIONS_MEAN = 0.998
"""The mean cosine stored passages need as well. Two probes alone would say little about real text."""


def vectors_agree(actual: Sequence[Vector], expected: Sequence[Vector], dtype: str = "f32") -> bool:
    """Allow rounding in transport and in storage, but never a different width or a partial provider response."""
    tolerance = {"f32": 1e-4, "f16": 1e-3, "i8": 1e-2}[dtype]
    return len(actual) == len(expected) and all(
        len(left) == len(right) and all(abs(a - b) <= tolerance for a, b in zip(left, right, strict=True))
        for left, right in zip(actual, expected, strict=True)
    )


def cosines(actual: Sequence[Vector], expected: Sequence[Vector]) -> list[float]:
    """The cosine of each pair, or nothing when a response is partial or of another width."""
    import numpy as np

    if len(actual) != len(expected) or any(len(a) != len(b) for a, b in zip(actual, expected, strict=True)):
        return []
    scores = []
    for left, right in zip(actual, expected, strict=True):
        a, b = np.asarray(left, dtype=np.float64), np.asarray(right, dtype=np.float64)
        scale = float(np.linalg.norm(a) * np.linalg.norm(b))
        # A runtime that overflows answers with NaN, which must not agree with anything.
        score = float(a @ b) / scale if scale else 0.0
        scores.append(score if np.isfinite(score) else 0.0)
    return scores


def same_direction(produced: Sequence[Vector], stored: Sequence[Vector], *, exact: bool) -> bool | None:
    """
    Compare reference vectors.

    Args:
        produced (Sequence[Vector]): What this runtime makes of the reference texts.
        stored (Sequence[Vector]): What the index's producer made of them.
        exact (bool): Whether both are known to compute in full precision, where only rounding may differ.

    Returns:
        bool | None: ``True`` when they are the same, ``False`` when they are not, and ``None`` when they are close enough
        to be one model in two precisions.
    """
    if vectors_agree(produced, stored):
        return True
    scores = [] if exact else cosines(produced, stored)
    return None if scores and min(scores) >= ACROSS_PRECISIONS_PROBE else False


__all__ = [
    "ACROSS_PRECISIONS_MEAN",
    "ACROSS_PRECISIONS_PROBE",
    "REFERENCE_TEXTS",
    "cosines",
    "same_direction",
    "vectors_agree",
]
