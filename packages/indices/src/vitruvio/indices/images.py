"""Pictures, in a space of their own beside the text of the same module.

A text query is embedded by the picture model's text tower and compared with the pictures. The scores mean nothing next to
those of the text model, so the planner fuses the two by rank. The protocol has one vector layer per module, which is why
this is a part of :class:`~vitruvio.indices.vector.VectorIndex` and not an index.

The search is exact. A brain holds far fewer pictures than passages, and one product over the whole matrix is quick.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Sequence
from contextlib import suppress
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from boltzmann.blocks.base import Block
from boltzmann.blocks.canonical import CanonicalBlock
from boltzmann.indices.base import ContentReader

from vitruvio.embeddings import Embedder, EmbedderUnavailableError, ImageInput, ModelTag, TextRole, Vector
from vitruvio.indices.agreement import REFERENCE_TEXTS, same_direction
from vitruvio.indices.precision import as_vector, pack, unpack, width

if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import NDArray

logger = logging.getLogger(__name__)

MEDIA_TYPES = frozenset({"image/png", "image/jpeg", "image/webp", "image/gif", "image/bmp", "image/tiff"})
"""What the picture model can read. A vector drawing is markup, and would need rendering first."""

BATCH = 16

GIVE_UP_AFTER = 3
"""Failures in a row, not the fault of a picture, that end a build. Each may have loaded the model again."""


class ImageSpace:
    """
    One vector per picture, with the tag and the reference vectors of the model that made them.

    Attributes:
        embedder (Embedder | None): The configured picture model.
        rows (dict[str, tuple[str, bytes]]): Block identity to the digest of its picture and the packed vector.
        tag (ModelTag | None): The model the rows belong to.
        unreadable (frozenset[str]): Digests of pictures the model could not read, so that each is tried once.
    """

    def __init__(self, embedder: Embedder | None, *, dtype: str) -> None:
        """
        Args:
            embedder (Embedder | None): The picture model, or ``None`` on a machine that has none.
            dtype (str): Precision to store new vectors in.
        """
        self.embedder = embedder
        self.dtype = dtype
        self.unreadable: frozenset[str] = frozenset()
        self._before: dict[str, Any] | None = None
        self._failures = 0
        self._discard()

    def _discard(self) -> None:
        self.rows: dict[str, tuple[str, bytes]] = {}
        self.tag = replace(self.embedder.tag, dtype=self.dtype) if self.embedder else None
        self._references: list[Vector] = []
        self._producer: str | None = None
        self._floor = 0.0
        self._valid: bool | None = None
        self._matrix: tuple[list[str], NDArray[np.float32]] | None = None

    # --- Build ----------------------------------------------------------------

    def update(self, blocks: Sequence[Block], content: ContentReader) -> bool:
        """
        Embed the pictures that have no vector yet, and drop those whose block is gone.

        Vectors of the configured model are never computed again, and those of another are kept until the configured one
        has made its own. A machine that cannot run the picture model can therefore add text to a brain, or rebuild it,
        and publish it with its pictures still searchable.

        Args:
            blocks (Sequence[Block]): The module's blocks.
            content (ContentReader): Where the pictures are read.

        Returns:
            bool: Whether anything changed.
        """
        pictures = {
            str(block.block_id): str(block.blob)
            for block in blocks
            if isinstance(block, CanonicalBlock) and block.media_type.split(";")[0].strip().lower() in MEDIA_TYPES
        }
        before = dict(self.__dict__) if self.rows else self._before
        rows_before, tag_before = self.rows, self.tag
        kept = {identity: row for identity, row in self.rows.items() if pictures.get(identity) == row[0]}
        replacement = self.embedder.tag if self.embedder and self.embedder.available else self.tag
        if replacement and self.tag and replace(replacement, dtype=self.tag.dtype) != self.tag:
            # A build with another model replaces the vectors, as it does for text.
            kept = {}
            self.unreadable = frozenset()
        if not kept:
            # Nothing is left of an earlier model, so the configured one starts over.
            self._discard()
        self.rows = dict(kept)
        # An empty build is how a rebuild starts, and it tries everything again.
        self.unreadable &= frozenset(pictures.values())
        failed_before = self.unreadable
        missing = [name for name, digest in pictures.items() if name not in kept and digest not in self.unreadable]
        if missing and self.embedder is not None and self.available:
            wanted = {str(block.block_id): block for block in blocks if isinstance(block, CanonicalBlock)}
            self._failures = 0
            for start in range(0, len(missing), BATCH):
                if self._failures >= GIVE_UP_AFTER:
                    logger.warning("%d pictures were left for a later build", len(missing) - start)
                    break
                window = missing[start : start + BATCH]
                images = {name: self._read(wanted[name], content) for name in window}
                for identity, vector in self._embed({k: v for k, v in images.items() if v is not None}).items():
                    self.rows[identity] = (pictures[identity], pack(vector, self._stored_in))
            if self.rows and not self._references:
                try:
                    self._references = self.embedder.embed_text(REFERENCE_TEXTS, role=TextRole.QUERY)
                    self._producer = getattr(self.embedder, "precision", None)
                    self._floor = float(getattr(self.embedder, "relevance_floor", 0.0))
                    self._valid = True
                except Exception as error:
                    logger.warning("pictures were not embedded: %s", error)
                    self.rows = {}
        if not self.rows and before is not None:
            self._restore(before, pictures)
        elif before is not None and before["tag"] == self.tag:
            # The same space, so what a rebuild could not make again is still good.
            for name, row in before["rows"].items():
                if pictures.get(name) == row[0] and row[0] not in self.unreadable:
                    self.rows.setdefault(name, row)
        self._before = None if self.rows else before
        self._matrix = None
        return (self.rows, self.tag) != (rows_before, tag_before) or bool(
            self.rows and self.unreadable != failed_before
        )

    def set_aside(self, held: dict[str, Any] | None) -> None:
        """Remember the pictures of a layer whose text is refused, for a build that cannot make them again."""
        other = ImageSpace(self.embedder, dtype=self.dtype)
        with suppress(KeyError, TypeError, ValueError):
            other.load(held)
        self._before = dict(other.__dict__) if other.rows else None

    def _restore(self, before: dict[str, Any], pictures: dict[str, str]) -> None:
        """Go back to the vectors held before, for the pictures still there, when no model could replace them."""
        rows = {name: row for name, row in before["rows"].items() if pictures.get(name) == row[0]}
        if not rows or self.unreadable.issuperset(digest for digest, _ in rows.values()):
            return
        self.__dict__.update({**before, "rows": rows, "unreadable": self.unreadable})
        configured = replace(self.embedder.tag, dtype=self._stored_in) if self.embedder else self.tag
        self._valid = None if configured == self.tag else False

    @property
    def _stored_in(self) -> str:
        return self.tag.dtype if self.tag else self.dtype

    @staticmethod
    def _read(block: CanonicalBlock, content: ContentReader) -> ImageInput | None:
        try:
            data = content.get_bytes(block.blob)
        except Exception as error:
            logger.warning("the picture of %s could not be read: %s", block.block_id, error)
            return None
        return ImageInput(data=data, media_type=block.media_type, digest=str(block.blob))

    def _embed(self, images: dict[str, ImageInput]) -> dict[str, Vector]:
        """Embed a batch, and one at a time when it fails, so that a damaged picture costs only its own vector."""
        assert self.embedder is not None
        if not images or self._failures >= GIVE_UP_AFTER:
            return {}
        try:
            vectors = dict(zip(images, self.embedder.embed_images(list(images.values())), strict=True))
        except EmbedderUnavailableError as error:
            logger.warning("pictures were not embedded: %s", error)
            self._failures = GIVE_UP_AFTER
            return {}
        except Exception as error:
            if len(images) == 1:
                ((name, image),) = images.items()
                logger.warning("the picture of %s could not be embedded: %s", name, error)
                if isinstance(error, ValueError):
                    # The picture is at fault. Anything else may pass, such as a device without free memory.
                    self.unreadable |= {str(image.digest)}
                else:
                    self._failures += 1
                return {}
        else:
            self._failures = 0
            return vectors
        return {name: vector for one in images for name, vector in self._embed({one: images[one]}).items()}

    # --- Query ----------------------------------------------------------------

    @property
    def available(self) -> bool:
        """Whether the configured model may be used with the vectors held. False leaves the text search as it was."""
        if self.embedder is None or not self.embedder.available:
            return False
        if self._valid is None and self.rows:
            try:
                produced = self.embedder.embed_text(REFERENCE_TEXTS, role=TextRole.QUERY)
            except Exception as error:
                # Not remembered: the next search asks again.
                logger.warning("the picture model could not run: %s", error)
                return False
            exact = getattr(self.embedder, "precision", None) == self._producer == "f32"
            self._valid = same_direction(produced, self._references, exact=exact) is not False
        return self._valid is not False

    @property
    def failure(self) -> str:
        """Why pictures are held and cannot be searched, in the planner's words."""
        return "model_mismatch" if self._valid is False else "embedder_unavailable"

    def search(self, text: str, limit: int, *, allow: Collection[str] | None = None) -> list[tuple[str, float]]:
        """
        The pictures a text describes best.

        Args:
            text (str): What to look for.
            limit (int): How many to return.
            allow (Collection[str] | None): Restrict to these blocks.

        Returns:
            list[tuple[str, float]]: Block identity and cosine, best first. A picture under the model's relevance floor
            is left out: every text has a nearest picture, and below the floor that is all it is.

        Raises:
            EmbedderUnavailableError: If the text cannot be embedded.
        """
        if not self.rows or not text.strip() or limit <= 0 or self.embedder is None:
            return []
        import numpy as np

        if self._matrix is None:
            names = sorted(self.rows)
            vectors = np.stack([unpack(self.rows[name][1], self._stored_in) for name in names])
            lengths = np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-12)
            self._matrix = names, np.asarray(vectors / lengths, dtype=np.float32)
        names, matrix = self._matrix
        probe = np.asarray(self.embedder.embed_text([text], role=TextRole.QUERY)[0], dtype=np.float32)
        scored = [
            (name, score)
            for name, score in zip(names, (matrix @ probe).tolist(), strict=True)
            if score >= self._floor and (allow is None or name in allow)
        ]
        scored.sort(key=lambda pair: (-pair[1], pair[0]))
        return scored[:limit]

    # --- Travel ---------------------------------------------------------------

    def dump(self) -> dict[str, Any]:
        """The part of the layer that holds the pictures."""
        assert self.tag is not None
        names = sorted(self.rows)
        return {
            "model_tag": self.tag.render(),
            "blocks": names,
            "digests": [self.rows[name][0] for name in names],
            "vectors": b"".join(self.rows[name][1] for name in names),
            "references": [pack(vector, "f32") for vector in self._references],
            "relevance_floor": self._floor,
            **({"producer_precision": self._producer} if self._producer else {}),
            **({"unreadable": sorted(self.unreadable)} if self.unreadable else {}),
        }

    def load(self, held: dict[str, Any] | None) -> None:
        """Restore from a layer. Vectors of a model that is not the configured one are kept, and not searched."""
        self._discard()
        self._before = None
        self.unreadable = frozenset(held.get("unreadable", ())) if held else frozenset()
        stored = ModelTag.parse(str(held["model_tag"])) if held else None
        if held is None or stored is None:
            return
        size = width(stored.dimensions, stored.dtype)
        names, digests, packed = held["blocks"], held["digests"], held["vectors"]
        if len(packed) != size * len(names):
            raise ValueError("the picture vectors do not hold one vector of the declared width for each block")
        self.rows = {
            name: (digest, packed[at * size : (at + 1) * size])
            for at, (name, digest) in enumerate(zip(names, digests, strict=True))
        }
        configured = replace(self.tag, dtype=stored.dtype) if self.tag else None
        self.tag = stored
        self._references = [as_vector(value, "f32") for value in held["references"]]
        self._producer = held.get("producer_precision")
        self._floor = float(held.get("relevance_floor", 0.0))
        if configured is not None and configured != stored:
            self._valid = False


__all__ = ["MEDIA_TYPES", "ImageSpace"]
