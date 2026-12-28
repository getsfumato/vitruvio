"""How a vector is stored: the bytes one takes in memory, on disk and in a published layer.

The three are the same bytes, so writing out an index that was only read reproduces it exactly, and what a query holds
in memory is what it costs on disk. A vector is widened again only while it is being scored.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from vitruvio.embeddings import Vector

if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import NDArray

PRECISIONS = ("f32", "f16", "i8")
"""Every precision this build reads.

``f32`` is exact and is what brains were written in before the choice existed. ``f16`` halves it. ``i8`` halves it again
and moves a cosine by up to about 0.01, so it is only used where a configuration asks for it.
"""


def pack(vector: Sequence[float], dtype: str) -> bytes:
    """
    Encode one vector.

    Args:
        vector (Sequence[float]): The components.
        dtype (str): One of :data:`PRECISIONS`.

    Returns:
        bytes: Little-endian components. ``i8`` is preceded by the ``f32`` that one step is worth.
    """
    import numpy as np

    values = np.asarray(vector, dtype="<f4")
    if dtype == "f32":
        return values.tobytes()
    if dtype == "f16":
        return values.astype("<f2").tobytes()
    if dtype == "i8":
        step = np.float32(np.max(np.abs(values), initial=0.0) / 127) or np.float32(1)
        return np.asarray(step, dtype="<f4").tobytes() + np.rint(values / step).astype("i1").tobytes()
    raise ValueError(f"unknown vector precision {dtype!r}")


def unpack(packed: bytes, dtype: str) -> NDArray[np.float64]:
    """
    Decode one vector, widened so that a score does not lose more than storage already did.

    Args:
        packed (bytes): What :func:`pack` returned.
        dtype (str): The precision it was packed in.

    Returns:
        NDArray[np.float64]: The components.
    """
    import numpy as np

    if dtype == "f32":
        return np.frombuffer(packed, dtype="<f4").astype(np.float64)
    if dtype == "f16":
        return np.frombuffer(packed, dtype="<f2").astype(np.float64)
    if dtype == "i8":
        return np.frombuffer(packed, dtype="i1", offset=4) * np.float64(np.frombuffer(packed, dtype="<f4", count=1)[0])
    raise ValueError(f"unknown vector precision {dtype!r}")


def width(dimensions: int, dtype: str) -> int:
    """How many bytes one packed vector takes."""
    return {"f32": 4 * dimensions, "f16": 2 * dimensions, "i8": 4 + dimensions}[dtype]


def as_vector(packed: bytes, dtype: str) -> Vector:
    """One vector as the plain tuple an embedder speaks."""
    return tuple(unpack(packed, dtype).tolist())


__all__ = ["PRECISIONS", "as_vector", "pack", "unpack", "width"]
