"""The vector index: usearch HNSW, and the only index that travels.

Every other index is a deterministic function of the blocks, so any client can rebuild it. This one cannot be rebuilt
without a model, which is why the protocol packs it into the published artifact and refuses a pull whose model tag does
not match. Three consequences shape everything here.

**Keys are explicit, never truncated.** usearch keys are ``uint64`` and a ``BlockId`` is 256 bits. Truncating would be
silent -- a collision produces a wrong neighbour, not an error -- so an explicit table maps keys to rows, and it travels
inside the *same bytes* as the graph. Keys are therefore never compared across files, and a fresh build assigning
different numbers is harmless.

**``dump()`` returns exactly the file body.** The local sidecar and the published layer are the same bytes, so it is
impossible to publish something this process does not hold. The protocol is explicit that an artifact claiming a vector
index and carrying none is worse than one that omits it, because a consumer can detect absence and cannot detect
emptiness.

**A mismatched tag is refused, not degraded.** Vectors from a different model are not lower quality, they are
*unrelated*: the cosines between them are noise that would silently poison fusion. Refusing is better than ranking on
noise, and the refusal names which field differs.

Chunking is by **characters**, not tokens. A token-based chunker would depend on which tokenizer happens to be
installed, so chunk boundaries -- and therefore cache keys and vector identity -- would differ between a
``[vision]``-only install and a full one.
"""

from __future__ import annotations

import ctypes
import platform
import sys
import threading
from collections.abc import Callable, Iterable, Sequence
from contextlib import suppress
from importlib.util import find_spec
from pathlib import Path
from typing import Any, ClassVar

from boltzmann.blocks.base import Block
from boltzmann.blocks.memory_type import MemoryType
from boltzmann.exceptions import DistributionError
from boltzmann.identity.time import utc_timestamp
from boltzmann.indices.base import ContentReader, IndexKind

from vitruvio.embeddings import (
    Embedder,
    EmbedderUnavailableError,
    MemoryCache,
    ModelTag,
    TextRole,
    Vector,
    cache_key,
    explain_mismatch,
)
from vitruvio.embeddings.tag import SEPARATOR
from vitruvio.indices import format as envelope
from vitruvio.indices.agreement import (
    ACROSS_PRECISIONS_MEAN,
    REFERENCE_TEXTS,
    cosines,
    same_direction,
    vectors_agree,
)
from vitruvio.indices.base import VitruvioIndex
from vitruvio.indices.images import ImageSpace
from vitruvio.indices.precision import PRECISIONS, as_vector, pack, unpack, width
from vitruvio.indices.projection import Projection, project
from vitruvio.indices.queries import Capability, VectorQuery
from vitruvio.stats import VectorStats

CHUNKER_ID = "vitruvio-chunker/1"
"""Bumped when chunk boundaries change. Inside the model tag, because different chunks are different embedded strings."""

MAX_CHARS = 1600
"""Characters per chunk. Roughly 380 tokens, comfortably inside every model's window."""

OVERLAP = 200
"""Characters of overlap, so a sentence spanning a boundary is intact in at least one chunk."""

BOUNDARIES = ("\n\n", ". ", "\n", " ")
"""Where to prefer breaking, best first. Searched backwards within the overlap window."""

OVERSAMPLE = 4
"""Probe multiplier, so grouping multi-chunk hits back to blocks still fills the requested limit."""

SPACE_TEXT = "text"
"""The text embedding space."""

SPACE_MULTIMODAL = "multimodal"
"""Where image vectors live. Separate because a caption-trained text tower degrades pure-text retrieval."""

PASSAGE_SAMPLE = 8
"""How many stored passages that check embeds again. It runs once for each index opened."""


class IndexModelMismatchError(DistributionError):
    """A vector index was built by a different model than the one configured.

    Subclasses ``DistributionError`` deliberately: ``Brain._restore_travelling`` catches that, so a brain with a
    mismatched index still *opens* -- degraded, with the vector generator excluded -- rather than becoming unopenable.
    A brain you cannot open is worse than a brain you cannot search semantically.
    """


def chunk(text: str, *, max_chars: int = MAX_CHARS, overlap: int = OVERLAP) -> list[tuple[int, str, tuple[int, int]]]:
    """
    Split long text at preferred boundaries.

    Character-based on purpose. A token-based chunker depends on which tokenizer is installed, which would make chunk
    boundaries -- and therefore cache keys and vector identity -- vary between installs. Characters are a pure function
    of the text and stable forever.

    Args:
        text (str): The text to split.
        max_chars (int): Maximum chunk length.
        overlap (int): How far back to look for a boundary, and how much to overlap.

    Returns:
        list[tuple[int, str, tuple[int, int]]]: Chunk index, text, and the character span it came from -- the span is
        what lets a citation point at a passage rather than at a whole document.
    """
    stripped = text.strip()
    if not stripped:
        return []
    if len(stripped) <= max_chars:
        return [(0, stripped, (0, len(stripped)))]

    chunks: list[tuple[int, str, tuple[int, int]]] = []
    start = 0
    position = 0
    while start < len(stripped):
        end = min(start + max_chars, len(stripped))
        if end < len(stripped):
            window = stripped[max(start, end - overlap) : end]
            for boundary in BOUNDARIES:
                cut = window.rfind(boundary)
                if cut > 0:
                    end = max(start, end - overlap) + cut + len(boundary)
                    break
        piece = stripped[start:end].strip()
        if piece:
            chunks.append((position, piece, (start, end)))
            position += 1
        if end <= start:
            break
        start = max(end - overlap, end) if end >= len(stripped) else end - overlap
        if start >= len(stripped):
            break
    return chunks


Rows = dict[int, tuple[str, str, int, tuple[int, int] | None, bytes]]
"""Key to block, space, chunk number, character span and embedding cache key."""


def _rows_and_vectors(body: dict[str, Any], tag: ModelTag) -> tuple[Rows, dict[int, bytes]]:
    """
    Read the key table and the packed vectors out of either body format.

    Args:
        body (dict[str, Any]): The decoded body.
        tag (ModelTag): The tag it was written under, for the precision and the width.

    Returns:
        tuple[Rows, dict[int, bytes]]: Both, by key. The second format does not carry cache keys.

    Raises:
        DistributionError: If the vectors do not have the size the tag promises.
    """
    rows: Rows = {}
    size = width(tag.dimensions, tag.dtype)
    if isinstance(body.get("rows"), dict):
        for key, (block_id, space, position, span, key_hex) in body["rows"].items():
            rows[int(key)] = (block_id, space, int(position), tuple(span) if span else None, bytes.fromhex(key_hex))
        vectors = {int(key): bytes.fromhex(packed) for key, packed in body.get("vectors", {}).items()}
        if any(len(vectors.get(key, b"")) != size for key in rows):
            raise DistributionError("the vector index does not hold one vector of the declared width for each row")
        return rows, vectors

    keys, blocks, packed = body.get("keys", []), body.get("blocks", []), body.get("vectors", b"")
    if len(packed) != size * len(keys) or len(body.get("rows", [])) != len(keys):
        raise DistributionError("the vector index does not hold one vector of the declared width for each row")
    for key, (block, space, position, span) in zip(keys, body["rows"], strict=True):
        rows[key] = (blocks[block], space, position, tuple(span) if span else None, b"")
    return rows, {key: packed[index * size : (index + 1) * size] for index, key in enumerate(keys)}


def _share_threads_with_torch() -> None:
    """
    Load torch's OpenMP runtime before usearch loads its own.

    On macOS each brings a copy, and a process that loads usearch's first dies with a segmentation fault as soon as
    torch computes on the CPU. torch itself is not imported, so this costs under a millisecond.
    """
    if platform.system() != "Darwin" or "torch" in sys.modules:
        return
    torch = find_spec("torch")
    if torch is None or torch.origin is None:
        return
    runtime = Path(torch.origin).parent / "lib" / "libomp.dylib"
    if runtime.is_file():
        with suppress(OSError):
            ctypes.CDLL(str(runtime))


class VectorIndex(VitruvioIndex):
    """
    Similarity search over usearch HNSW, with an explicit key table that travels.

    Attributes:
        memory_type (MemoryType): Which module this indexes.
        embedder (Embedder): What produces the vectors, and whose tag gates compatibility.
    """

    _references: list[Vector]
    _producer: str | None
    _reference_pending: bool
    _reference_valid: bool

    KIND: ClassVar[IndexKind] = IndexKind.VECTOR
    REBUILDABLE: ClassVar[bool] = False
    BODY_VERSION: ClassVar[int] = 2
    READABLE_VERSIONS: ClassVar[frozenset[int]] = frozenset({1, 2})
    ENGINE: ClassVar[str] = "usearch"

    def __init__(
        self,
        memory_type: MemoryType,
        home: Path | None = None,
        *,
        embedder: Embedder,
        cache: Any | None = None,
        connectivity: int = 16,
        expansion_add: int = 128,
        expansion_search: int = 64,
        dtype: str = "f16",
        vision: Embedder | None = None,
        autoload: bool = True,
    ) -> None:
        """
        Build the index.

        Args:
            memory_type (MemoryType): Which module.
            home (Path | None): Where the sidecar lives.
            embedder (Embedder): The model.
            cache (Any | None): An embedding cache. Defaults to in-memory, which is the wrong choice for a real brain
                and the right one for a test -- the runtime passes a persistent one.
            connectivity (int): HNSW graph degree.
            expansion_add (int): Build-time effort.
            expansion_search (int): Query-time effort. Recorded in the header so a reader knows what it received.
            dtype (str): Precision to build in. An index that is loaded keeps the precision it was stored in until the
                next build, so a brain written before this choice existed goes on working and keeps its digest.
            vision (Embedder | None): The model for pictures. The canonical module holds their vectors beside those of
                its text, in a space of their own. Without a model, the ones a layer brought are kept and not searched.
            autoload (bool): Read an existing sidecar.
        """
        self.embedder = embedder
        self.cache = cache if cache is not None else MemoryCache(embedder.tag.render())
        self.connectivity = connectivity
        self.expansion_add = expansion_add
        self.expansion_search = expansion_search
        if dtype not in PRECISIONS:
            raise ValueError(f"unknown vector precision {dtype!r}; choose one of {', '.join(PRECISIONS)}")
        self.build_dtype = dtype
        self.dtype = dtype
        self.images = ImageSpace(vision, dtype=dtype)
        self._passages: Callable[[], tuple[Sequence[Block], ContentReader]] | None = None
        self._checking = threading.Lock()
        self._checks = 0
        super().__init__(memory_type, home, autoload=autoload)

    # --- Identity -------------------------------------------------------------

    @property
    def expected_model_tag(self) -> str:
        """Expose the expected space even when no vectors could be loaded, for runtime compatibility decisions."""
        return self._full_tag()

    @property
    def model_tag(self) -> str | None:
        """The tag every vector here was produced under, including the chunker.

        An empty index has no travelling representation.  pyboltzmann 0.9 asks for the
        binding while composing each module reference, before Vitruvio's publication
        guard gets a chance to omit empty sidecars.  Returning ``None`` is the protocol
        signal for "there is no layer" and prevents an empty index from being vouched or
        serialized.
        """
        return self._full_tag() if self.population else None

    def _full_tag(self) -> str:
        """The tag of each space that holds something. Text comes first, and stands alone for a brain without pictures."""
        text = self._tag().render()
        return f"{text}{SEPARATOR}{self.images.tag.render()}" if self.images.rows and self.images.tag else text

    def _tag(self) -> ModelTag:
        """The embedder's tag, with this index's dtype, projection and chunker folded in.

        ``dtype`` is the precision of the vectors held, which is what the tag has to say. It does not decide
        compatibility: see :meth:`_adopted`.

        All three belong in the tag: a different dtype quantises differently, and a different projection or chunker
        embeds different *strings*, so any of them changes where a vector lands. They are composed here rather than
        claimed by the embedder because they are decisions of the thing calling the embedder -- an embedder does not
        know what text it will be handed.
        """
        from dataclasses import replace

        from vitruvio.indices.projection import PROJECTION_ID

        return replace(
            self.embedder.tag,
            dtype=self.dtype,
            projection=PROJECTION_ID.replace("/", "-"),
            chunker=CHUNKER_ID.replace("/", "-"),
        )

    def _adopted(self, stored: str) -> ModelTag | None:
        """
        This index's tag in the precision of a stored one, or ``None`` when more than the precision differs.

        Precision is how a vector was written down, not which space it is in: a probe in full precision scores against
        either. Everything else in the tag moves the vector, so everything else still has to match exactly.
        """
        from dataclasses import replace

        text = stored.split(SEPARATOR, maxsplit=1)[0]
        parsed = ModelTag.parse(text)
        if parsed is None or parsed.dtype not in PRECISIONS:
            return None
        adopted = replace(self._tag(), dtype=parsed.dtype)
        return adopted if adopted.render() == text else None

    def differs_only_in_precision(self, tag: str | None) -> bool:
        """Whether a layer with this tag holds the same space as this index, written down in another precision."""
        return tag is not None and tag != self._tag().render() and self._adopted(tag) is not None

    def _cache_key(self, text: str) -> bytes:
        """Where a passage's vector is cached. The cache holds what the model returned, whatever is stored from it."""
        from dataclasses import replace

        return cache_key(replace(self._tag(), dtype="f32").render(), SPACE_TEXT, TextRole.PASSAGE.value, text)

    @property
    def queryable(self) -> bool:
        """
        Whether a probe can be made *and* scored. False degrades rather than fails: nothing is embedded and no
        query runs, so the planner simply has no vector generator to choose.

        Two reasons, and the second is not obvious. Scoring here is a dot product, which equals cosine only for
        unit vectors. ``ModelTag.normalization`` is a parsed field whose other legal value is ``none``, and
        providers arrive through a plugin registry -- so an embedder declaring ``none`` would be ranked by dot
        product, which favours whichever passage happens to have the longest vector, and reported as cosine. Every
        embedder vitruvio ships declares ``l2``, so this never fires today; it is here because ranking wrong looks
        exactly as plausible as ranking right.
        """
        self._runtime_unavailable = not self.embedder.available
        if self._runtime_unavailable or self.embedder.tag.normalization != "l2":
            return False
        seen = self._checks
        with self._checking:
            # Others wait. Answering them meanwhile would let a query use vectors that are about to be refused. They then
            # take the answer they waited for, a failure included: asking a dead endpoint in turn would add up its waits.
            if self._reference_pending and self._checks == seen:
                try:
                    self._check_references()
                finally:
                    self._checks += 1
            return self._reference_valid and not self._reference_pending

    def _check_references(self) -> None:
        """Compare this runtime with the stored reference vectors, once for each index opened."""
        try:
            produced = self.embedder.embed_text(REFERENCE_TEXTS, role=TextRole.PASSAGE)
            # Before reference probes existed the exact model tag was the compatibility contract. Preserve
            # that contract for an unchanged tag and establish anchors for its next serialization.
            if not self._references:
                self._references = produced
                self._producer = self.runtime_precision
            self._reference_valid = len(produced) == len(REFERENCE_TEXTS) and self._same_space(produced)
            self._reference_pending = False
        except EmbedderUnavailableError:
            self._reference_valid = False
            self._runtime_unavailable = True

    @property
    def producer_precision(self) -> str | None:
        """The precision the model ran in when it made these vectors, when that is known."""
        return self._producer

    @property
    def runtime_precision(self) -> str | None:
        """The precision this machine's model runs in, when it can tell. Not the one vectors are stored in."""
        return getattr(self.embedder, "precision", None)

    def _same_space(self, produced: Sequence[Vector]) -> bool:
        """
        Whether this runtime's reference vectors, and its passages, land where the stored ones did.

        One model computed in two precisions moves every component by more than rounding does, and moves the direction
        hardly at all. Sharing a reduced precision is not enough to avoid it: one ``f16`` model differs by 2e-4 between
        a CPU and a GPU. So only two runtimes known to compute in ``f32`` are held to the strict rule. Otherwise the
        direction decides, together with passages the index already holds.
        """
        same = same_direction(produced, self._references, exact=self.runtime_precision == self._producer == "f32")
        if same is not None:
            return same
        if self._passages is None:
            return True
        scores = self.compare(*self._passages(), limit=PASSAGE_SAMPLE)
        return not scores or sum(scores) / len(scores) >= ACROSS_PRECISIONS_MEAN

    def sample_from(self, passages: Callable[[], tuple[Sequence[Block], ContentReader]]) -> None:
        """
        Say where the text behind the stored vectors can be read, for the check across precisions.

        The index holds vectors and not text, and reads this only when the reference probes leave room for doubt.

        Args:
            passages (Callable[[], tuple[Sequence[Block], ContentReader]]): The module's blocks and their content.
        """
        self._passages = passages
        self._reference_pending = self._reference_pending or (bool(self._references) and self.embedder.tag.is_semantic)

    def compare(self, blocks: Sequence[Block], content: ContentReader, *, limit: int) -> list[float]:
        """
        Embed stored passages again and compare them with their vectors.

        Args:
            blocks (Sequence[Block]): The module's blocks.
            content (ContentReader): Where their text is read.
            limit (int): How many passages, taken evenly across the index.

        Returns:
            list[float]: One cosine per passage, empty when no stored vector has readable text.

        Raises:
            EmbedderUnavailableError: If the runtime cannot answer.
        """
        samples = self._samples((self._rows, self._vectors), self.dtype, blocks, content, limit)
        if not samples:
            return []
        computed = self.embedder.embed_text([text for text, _ in samples], role=TextRole.PASSAGE)
        # A short answer is a failure of the runtime, and never an index with nothing to compare.
        return cosines(computed, [vector for _, vector in samples]) or [0.0]

    @property
    def query_failure(self) -> str:
        """An offline runtime needs credentials or connectivity, whereas a failed comparison needs the right model."""
        return "embedder_unavailable" if self._runtime_unavailable else "model_mismatch"

    def capability(self, *, root: str | None = None, model_tag: str | None = None) -> Capability:
        """Report an invalid reference probe as a model mismatch, never as a ready index."""
        from dataclasses import replace

        result = super().capability(root=root, model_tag=model_tag)
        if result.state == "ready" and not self.queryable:
            return replace(
                result, state=self.query_failure, detail="embedding runtime could not validate the reference probe"
            )
        return result

    # --- Build ----------------------------------------------------------------

    def restore_legacy(  # noqa: PLR0911 -- one return for each reason to refuse
        self, data: bytes, blocks: Sequence[Block], content: ContentReader
    ) -> bool:
        """Import a renamed runtime tag only after three stored passage vectors agree within 1e-4.

        Metadata alone cannot prove two providers serve the same weights. Comparing original passage vectors
        bounds the probe cost while rejecting a different runtime; an ambiguous identity is left untouched.
        The caller chooses the destination, so retrieval can persist a local copy without replacing the source.
        """
        from dataclasses import replace

        try:
            header, body = envelope.decode(data)
        except envelope.IndexFormatError:
            return False
        old = ModelTag.parse(header.model_tag or "")
        if old is None or old.dtype not in PRECISIONS:
            return False
        new = replace(self._tag(), dtype=old.dtype)
        if (
            old.model != f"{new.provider}/{new.model}"
            or replace(old, provider=new.provider, model=new.model) != new
            or body.get("model_tag") != header.model_tag
            or header.memory_type != self.memory_type.value
            or header.kind != self.KIND.value
            or header.body_version not in self.READABLE_VERSIONS
        ):
            return False
        samples = self._samples(_rows_and_vectors(body, new), new.dtype, blocks, content, 3)
        if not samples or not self.embedder.available:
            return False
        try:
            computed = self.embedder.embed_text([text for text, _ in samples], role=TextRole.PASSAGE)
            anchors = self.embedder.embed_text(REFERENCE_TEXTS, role=TextRole.PASSAGE)
        except EmbedderUnavailableError:
            return False
        stored = [as_vector(pack(vector, new.dtype), new.dtype) for vector in computed]
        if not vectors_agree(stored, [vector for _, vector in samples], new.dtype):
            return False
        self._load_body({**body, "model_tag": new.render()})
        self._table = type(self._table)(body.get("identities", []))
        self._bound_root = header.merkle_root
        self._built_at = header.built_at
        self._refused_tag = None
        self._references = anchors
        self._producer = self.runtime_precision
        self._reference_pending = False
        self.flush()
        return True

    @staticmethod
    def _samples(
        stored: tuple[Rows, dict[int, bytes]], dtype: str, blocks: Sequence[Block], content: ContentReader, limit: int
    ) -> list[tuple[str, Vector]]:
        """Recover original chunk texts with their vectors, evenly spread so that one document does not fill it."""
        rows, vectors = stored
        by_id = {str(block.block_id): block for block in blocks}
        samples: list[tuple[str, Vector]] = []
        ordered = sorted(rows.items())
        # The others follow, for a chosen one whose text is not here.
        chosen = [at * len(ordered) // limit for at in range(limit)] if ordered else []
        for key, row in (ordered[at] for at in dict.fromkeys([*chosen, *range(len(ordered))])):
            block = by_id.get(row[0])
            if block is None or key not in vectors:
                continue
            pieces = chunk(project(block, content).embed_text or "")
            text = next((text for position, text, _ in pieces if position == row[2]), None)
            if text is not None:
                samples.append((text, as_vector(vectors[key], dtype)))
            if len(samples) == limit:
                break
        return samples

    def build(self, blocks: Iterable[Block], content: ContentReader) -> None:
        """Index the pictures as well as the text of a block set, applying only what changed."""
        held = list(blocks)
        changed = self.memory_type is MemoryType.CANONICAL and self.images.update(held, content)
        before = self._built_at
        super().build(held, content)
        if changed and self._built_at == before:
            # The text had nothing to do, so nothing was written.
            self._built_at = utc_timestamp()
            self.flush()

    def _reset(self) -> None:
        """Discard every vector of text and the key table. Pictures are kept: see :meth:`ImageSpace.update`."""
        # key -> (block_id, space, chunk_index, span, cache_key). Keys come from a monotone counter and are never
        # recycled: a recycled key would let a new vector inherit an old one's neighbour references.
        self._rows: Rows = {}
        self._next_key = 0
        # Packed, in `self.dtype`. As tuples of floats, a 1024-dimension vector took 32 KB; packed in f16 it takes 2.
        self._vectors: dict[int, bytes] = {}
        self.dtype = self.build_dtype
        self._engines: dict[str, Any] = {}
        self._removed = 0
        self._references = []
        self._producer = None
        self._reference_pending = False
        self._reference_valid = True
        self._runtime_unavailable = False

    def _apply(self, projection: Projection) -> None:
        """Embed this block's projected text, in chunks, reusing anything the cache already holds."""
        if projection.embed_text is None or not self.queryable:
            return

        pieces = chunk(projection.embed_text)
        if not pieces:
            return

        wanted: list[tuple[int, str, tuple[int, int], bytes]] = []
        for position, text, span in pieces:
            wanted.append((position, text, span, self._cache_key(text)))

        cached = self.cache.get_many([key for _, _, _, key in wanted])
        missing = [(text, key) for _, text, _, key in wanted if key not in cached]

        if missing:
            try:
                produced = self.embedder.embed_text([text for text, _ in missing], role=TextRole.PASSAGE)
            except EmbedderUnavailableError:
                # The index is fine; we cannot make vectors right now. Leaving the block unindexed is honest, and the
                # capability probe will report the index as short rather than pretending it is complete.
                return
            fresh = {key: vector for (_, key), vector in zip(missing, produced, strict=True)}
            self.cache.put_many(fresh, SPACE_TEXT)
            cached = {**cached, **fresh}

        for position, _text, span, key in wanted:
            vector = cached.get(key)
            if vector is None:
                continue
            self._rows[self._next_key] = (projection.block_id, SPACE_TEXT, position, span, key)
            self._vectors[self._next_key] = pack(vector, self.dtype)
            self._next_key += 1

    def _on_build_end(self, delta: Any) -> None:
        """Construct the HNSW graph once, from every vector collected."""
        if self._rows and self.embedder.available:
            try:
                keys = [self._cache_key(text) for text in REFERENCE_TEXTS]
                cached = self.cache.get_many(keys)
                missing = [(text, key) for text, key in zip(REFERENCE_TEXTS, keys, strict=True) if key not in cached]
                if missing:
                    produced = self.embedder.embed_text([text for text, _ in missing], role=TextRole.PASSAGE)
                    fresh = {key: vector for (_, key), vector in zip(missing, produced, strict=True)}
                    self.cache.put_many(fresh, SPACE_TEXT)
                    cached = {**cached, **fresh}
                self._references = [tuple(cached[key]) for key in keys]
                self._producer = self._precision_of(self._references, fresh=len(missing) == len(keys))
            except EmbedderUnavailableError:
                self._references = []
        self._engines = {}
        self._build_engine(SPACE_TEXT)

    def _precision_of(self, references: Sequence[Vector], *, fresh: bool) -> str | None:
        """
        This runtime's precision if it made the reference vectors, and ``None`` when that is not known.

        The cache is shared by every runtime of a model, so vectors found there may come from another precision, and so
        may the passages beside them. Naming this one would hold them to a rule they do not meet.
        """
        precision = self.runtime_precision
        if precision is None or fresh:
            return precision
        try:
            produced = self.embedder.embed_text(REFERENCE_TEXTS, role=TextRole.PASSAGE)
        except EmbedderUnavailableError:
            return None
        return precision if vectors_agree(produced, references) else None

    def _build_engine(self, space: str) -> None:
        """
        Build one space's HNSW graph, or fall back to exact search.

        usearch is a declared dependency, but a platform without a wheel must still be able to *use* a brain: an exact
        scan is slower and perfectly accurate, so the fallback costs latency rather than correctness. Which engine ran
        is recorded in the header, so a file is never ambiguous.
        """
        keys = [key for key, row in self._rows.items() if row[1] == space]
        if not keys:
            return
        _share_threads_with_torch()
        try:
            from usearch.index import Index as Usearch
        except ModuleNotFoundError:  # pragma: no cover - a declared dependency
            return

        import numpy as np

        matrix = np.asarray([unpack(self._vectors[key], self.dtype) for key in keys], dtype=np.float32)
        engine = Usearch(
            ndim=matrix.shape[1],
            metric="cos",
            dtype=self.dtype,
            connectivity=self.connectivity,
            expansion_add=self.expansion_add,
            expansion_search=self.expansion_search,
        )
        # numpy only at this edge. The Embedder Protocol speaks plain tuples so that a provider is not forced to depend
        # on numpy, and usearch wants arrays -- so the conversion happens here, once, and nowhere else.
        engine.add(np.asarray(keys, dtype=np.uint64), matrix)
        self._engines[space] = engine

    # --- Reporting ------------------------------------------------------------

    @property
    def population(self) -> int:
        """
        How many **blocks** are represented, not how many vectors.

        The distinction matters: a chunked document contributes several vectors and is one block, and the planner's
        cardinality reasoning is about blocks.
        """
        return len({row[0] for row in self._rows.values()} | self.images.rows.keys())

    @property
    def text_population(self) -> int:
        """How many blocks have a vector of their text, which is what the text generators can find."""
        return len({row[0] for row in self._rows.values()})

    def _capability_extra(self) -> dict[str, Any]:
        """Which embedding spaces hold anything."""
        return {"spaces": tuple(self._spaces())}

    def _spaces(self) -> list[str]:
        return sorted({row[1] for row in self._rows.values()} | ({SPACE_MULTIMODAL} if self.images.rows else set()))

    def _fragment_extra(self) -> dict[str, Any]:
        """
        Per-space vector statistics, including a **measured** recall curve.

        The curve is measured against exact search over a sample, which is what lets the planner treat recall as an
        estimated quantity with an empirical basis. Without it, "recall" in the cost objective would be a made-up
        number, and the planner's central trade-off would be arithmetic over a guess.
        """
        spaces: dict[str, VectorStats] = {}
        for space in {row[1] for row in self._rows.values()}:
            keys = [key for key, row in self._rows.items() if row[1] == space]
            if not keys:
                continue
            spaces[space] = VectorStats(
                vectors=len(keys),
                blocks=len({self._rows[key][0] for key in keys}),
                dimensions=len(unpack(self._vectors[keys[0]], self.dtype)),
                metric="cos",
                model_tag=self._tag().render(),
                removed_fraction=self._removed / max(1, len(keys) + self._removed),
                recall_curve=self._measure_recall(space, keys),
            )
        if self.images.rows and self.images.tag:
            spaces[SPACE_MULTIMODAL] = VectorStats(
                vectors=len(self.images.rows),
                blocks=len(self.images.rows),
                dimensions=self.images.tag.dimensions,
                metric="cos",
                model_tag=self.images.tag.render(),
            )
        return {"vectors": spaces}

    def _measure_recall(self, space: str, keys: Sequence[int]) -> tuple[tuple[int, float], ...]:
        """
        Measure recall@10 against exact search, at a few effort levels.

        Sampled, and skipped entirely on a small space where the approximate and exact answers cannot differ. Measuring
        is cheap and turns the planner's recall term from a guess into arithmetic.
        """
        engine = self._engines.get(space)
        if engine is None or len(keys) < 64:
            # Below a few dozen vectors HNSW visits everything anyway, so a measurement here would report 1.0 and mean
            # nothing. Reported as 1.0 explicitly rather than left empty, which the planner reads pessimistically.
            return ((self.expansion_search, 1.0),)

        sample = [as_vector(self._vectors[key], self.dtype) for key in list(keys)[:: max(1, len(keys) // 32)]][:32]
        curve: list[tuple[int, float]] = []
        for effort in (32, 64, 128):
            hits = 0
            total = 0
            for probe in sample:
                exact = self._exact_search(space, probe, 10)
                approximate = self._approximate_search(space, probe, 10, effort)
                hits += len(set(exact) & set(approximate))
                total += len(exact)
            curve.append((effort, hits / total if total else 1.0))
        return tuple(curve)

    def _header_extra(self) -> dict[str, Any]:
        """The HNSW parameters and the chunker, so a reader knows exactly what it received."""
        return {
            "connectivity": self.connectivity,
            "expansion_add": self.expansion_add,
            "expansion_search": self.expansion_search,
            "dtype": self.dtype,
            "vectors": len(self._rows) + len(self.images.rows),
            "spaces": self._spaces(),
            "engine_backed": sorted(self._engines),
        }

    def header(self) -> envelope.Header:
        """The base header, with the chunker recorded where a reader looks for it."""
        return (
            super()
            .header()
            .model_copy(
                update={"chunker_id": CHUNKER_ID, "body_version": 1 if self.dtype == "f32" else self.BODY_VERSION}
            )
        )

    # --- Persistence and travel ----------------------------------------------

    def _dump_state(self) -> dict[str, Any]:
        """
        The key table and the raw vectors.

        The **vectors** are serialized, not usearch's graph buffers. usearch's own serialization is not promised to be
        byte-stable across versions or platforms, and a travelling layer whose digest changes for no semantic reason
        would break incremental distribution -- the whole point of which is that an unchanged module reuses its digest.
        Rebuilding the graph on load costs a little time; publishability is worth more than load speed for the one
        artifact that has to travel.
        """
        common: dict[str, Any] = {"next_key": self._next_key, "removed": self._removed, "model_tag": self._full_tag()}
        if self.images.rows:
            common["images"] = self.images.dump()
        if self._producer is not None:
            # Beside the tag and not in it: it says how the vectors were computed, not which space they are in.
            common["producer_precision"] = self._producer
        if self.dtype == "f32":
            # Full precision keeps the first body format. Older releases read it, and a layer that was only loaded
            # writes back the bytes it came from. They refuse any other precision by its tag, before the body.
            return {
                "rows": {
                    str(key): [row[0], row[1], row[2], list(row[3]) if row[3] else None, row[4].hex()]
                    for key, row in sorted(self._rows.items())
                },
                "vectors": {str(key): packed.hex() for key, packed in sorted(self._vectors.items())},
                **common,
                "references": [pack(vector, "f32").hex() for vector in self._references],
            }
        keys = sorted(self._rows)
        blocks = sorted({row[0] for row in self._rows.values()})
        position = {block_id: index for index, block_id in enumerate(blocks)}
        return {
            "blocks": blocks,
            "keys": keys,
            "rows": [
                [position[row[0]], row[1], row[2], list(row[3]) if row[3] else None]
                for row in (self._rows[key] for key in keys)
            ],
            "vectors": b"".join(self._vectors[key] for key in keys),
            **common,
            # In full precision whatever the vectors use: they decide whether a runtime is trusted, and there are two.
            "references": [pack(vector, "f32") for vector in self._references],
        }

    def _expected_model_tag(self) -> str | None:
        """The tag this embedder produces, which a sidecar must carry to be loaded rather than refused."""
        return self._full_tag()

    def _load_body(self, body: dict[str, Any]) -> None:
        """
        Restore the vectors, refusing a tag that does not match.

        Raises:
            IndexModelMismatchError: If the stored tag differs from the configured embedder's. Refused rather than
                degraded: the two spaces are unrelated, so the cosines between them are noise, and ranking on noise is
                worse than having no vector index at all.
        """
        self._reset()
        stored = str(body.get("model_tag", ""))
        adopted = self._adopted(stored) if stored else self._tag()
        if adopted is None:
            current = self._tag().render()
            self.images.set_aside(body.get("images"))
            raise IndexModelMismatchError(
                f"the vector index for {self.memory_type.value} cannot be used: {explain_mismatch(stored, current)}"
            )
        self._rows, self._vectors = _rows_and_vectors(body, adopted)
        self.dtype = adopted.dtype
        self._next_key = int(body.get("next_key", len(self._rows)))
        self._removed = int(body.get("removed", 0))
        self._references = [
            as_vector(bytes.fromhex(value) if isinstance(value, str) else value, "f32")
            for value in body.get("references", [])
            if value
        ]
        self._producer = body.get("producer_precision")
        self._reference_pending = self.embedder.tag.is_semantic
        self._build_engine(SPACE_TEXT)
        self.images.load(body.get("images"))

    def dump(self) -> bytes:
        """
        The bytes that travel, which are exactly the bytes on disk.

        Returns:
            bytes: The complete file body.

        Raises:
            DistributionError: If the index holds nothing. The protocol is explicit that publishing a layer that claims
                a vector index and carries none is worse than omitting it -- a consumer can detect absence and cannot
                detect emptiness.
        """
        if not self.population:
            raise DistributionError(
                f"the vector index for {self.memory_type.value} holds nothing, and an empty travelling layer is worse "
                f"than an absent one: a consumer can detect absence and cannot detect emptiness"
            )
        from vitruvio.indices import format as fmt

        return fmt.encode(self.header(), self._dump_body())

    def load(self, data: bytes) -> None:
        """
        Restore from bytes that travelled.

        Args:
            data (bytes): What ``dump`` produced.

        Raises:
            IndexFormatError: If the bytes are not a vitruvio index.
            IndexModelMismatchError: If the model tag does not match.
            DistributionError: If the body is damaged, or in a format this release cannot read.
        """
        from vitruvio.indices import format as fmt

        header, body = fmt.decode(data)
        if header.kind != self.KIND.value:
            from vitruvio.indices.format import IndexFormatError

            raise IndexFormatError(f"expected a vector index, got {header.kind}")
        if header.body_version not in self.READABLE_VERSIONS:
            # Of a kind the SDK expects from a layer, so the brain still opens, without this index.
            raise DistributionError(
                f"the vector index for {self.memory_type.value} uses layer format {header.body_version}, which this "
                f"release cannot read; upgrade vitruvio"
            )
        try:
            self._load_body(body)
        except (IndexModelMismatchError, DistributionError):
            raise
        except (IndexError, KeyError, TypeError, ValueError) as error:
            self._reset()
            raise DistributionError(f"the vector index for {self.memory_type.value} is damaged: {error}") from error
        self._table = type(self._table)(sorted({row[0] for row in self._rows.values()} | self.images.rows.keys()))
        self._bound_root = header.merkle_root
        self._built_at = header.built_at

    # --- Query ----------------------------------------------------------------

    def _scorer(self, probe: Vector) -> Callable[[int], float]:
        """
        Score stored vectors against one probe, a vector at a time.

        One at a time rather than as a matrix product: equal vectors must score equal to the last bit, because ties are
        broken by identity, and a matrix product may round two equal rows differently depending on where they fall.
        """
        import numpy as np

        wide = np.asarray(probe, dtype=np.float64)

        def score(key: int) -> float:
            vector = unpack(self._vectors[key], self.dtype)
            if vector.shape != wide.shape:
                raise ValueError(f"probe has {wide.shape[0]} dimensions and the stored vectors {vector.shape[0]}")
            return float(np.dot(wide, vector))

        return score

    def _exact_search(self, space: str, probe: Vector, limit: int) -> list[int]:
        """
        Brute-force cosine over one space. Exact, and the fallback when no graph was built.

        A dot product, which is cosine **only because every vector here is L2-normalized** -- the tag says so, and
        :meth:`_load_body` refuses an index whose tag differs from the configured embedder's, so the probe and the
        stored vectors always come from the same model. :attr:`queryable` asserts the half of that the tag check
        cannot: that the model in question normalizes at all.

        The scorer refuses a probe of another width for the same reason. The widths cannot differ once the tag matches,
        so a mismatch is a broken invariant, and scoring a prefix of the embedding would still call itself cosine.
        """
        score = self._scorer(probe)
        scored = [(key, score(key)) for key in self._vectors if self._rows[key][1] == space]
        scored.sort(key=lambda pair: (-pair[1], pair[0]))
        return [key for key, _ in scored[:limit]]

    def _approximate_search(self, space: str, probe: Vector, limit: int, effort: int) -> list[int]:
        """One HNSW probe, falling back to exact when no graph exists."""
        engine = self._engines.get(space)
        if engine is None:
            return self._exact_search(space, probe, limit)
        import numpy as np

        matches = engine.search(np.asarray(probe, dtype=np.float32), limit)
        return [int(key) for key in matches.keys]

    def lookup(self, query: VectorQuery, limit: int = 10) -> list[tuple[str, float, int, tuple[int, int] | None]]:
        """
        Search one space and group multi-chunk hits back to blocks.

        A block's score is the **max** over its chunks. Not the sum, which favours a long document -- a 200-chunk PDF
        would beat a perfect one-liner -- and not the mean, which punishes one. Max answers the question actually being
        asked: does this block contain a passage that matches?

        Args:
            query (VectorQuery): Text or a pre-computed probe, the space, the effort, and an optional mask.
            limit (int): How many blocks to return.

        Returns:
            list[tuple[str, float, int, tuple[int, int] | None]]: Block identity, score, which chunk matched, and its
            character span -- the span is what lets a citation point at a passage.

        Raises:
            EmbedderUnavailableError: If a probe vector is needed and cannot be made.
        """
        if limit <= 0 or query.allow == frozenset():
            return []

        probe: Vector
        if query.vector is not None:
            probe = query.vector
        elif query.text:
            probe = self.embedder.embed_text([query.text], role=TextRole.QUERY)[0]
        else:
            return []

        allowed = set(query.allow) if query.allow is not None else None
        best: dict[str, tuple[float, int, tuple[int, int] | None]] = {}

        similarity = self._scorer(probe)

        def collect(keys: Sequence[int]) -> None:
            """Fold candidate chunks into their owning block, after applying the block mask."""
            for key in keys:
                row = self._rows.get(key)
                if row is None:
                    continue
                block_id, _, position, span, _ = row
                if allowed is not None and (self._table.ordinal(block_id) not in allowed):
                    continue
                score = max(0.0, similarity(key))
                held = best.get(block_id)
                if held is None or score > held[0]:
                    best[block_id] = (score, position, span)

        engine = self._engines.get(query.space)
        if query.exact or engine is None:
            # Exact means exact over the *allowed block domain*. Truncating chunks first loses masked blocks and lets
            # many passages from one document consume slots that belong to distinct results.
            collect([key for key, row in self._rows.items() if row[1] == query.space])
        elif self._rows:
            # An HNSW mask is not available through usearch's public search surface, so grow the candidate pool until
            # enough distinct allowed blocks survive or the whole vector space has been considered. This keeps the
            # common probe small while making selective masks and multi-chunk documents complete up to ``limit``.
            # The total row count is a cheap upper bound when more than one space exists. The engine returning fewer
            # keys than requested is the exact exhaustion signal, so no O(n) pass is added to the approximate path.
            ceiling = len(self._rows)
            pool = min(ceiling, max(limit * OVERSAMPLE, limit))
            seen: set[int] = set()
            while True:
                keys = self._approximate_search(query.space, probe, pool, query.effort)
                fresh = [key for key in keys if key not in seen]
                seen.update(fresh)
                collect(fresh)
                if len(best) >= limit or pool >= ceiling or len(keys) < pool:
                    break
                pool = min(ceiling, pool * 2)

        ordered = sorted(best.items(), key=lambda item: (-item[1][0], item[0]))
        return [(block_id, score, position, span) for block_id, (score, position, span) in ordered[:limit]]

    def similarities(self, text: str, *, space: str = SPACE_TEXT) -> dict[str, float]:
        """
        Every block's similarity to a text: the whole population, scored exactly, with no limit.

        What a threshold needs and :meth:`lookup` cannot give. A lookup answers "the best k", and its approximate path
        may miss a block a threshold should admit; a count taken over it would be a count of whatever the graph
        happened to visit. This walks every chunk, so the set of blocks at or above a score is the same set on every
        run over the same vectors.

        The score is the one :meth:`lookup` computes -- the max over a block's chunks of the dot product, floored at
        zero. It is *not* the score a search reports, which is agreement between retrieval strategies after fusion.

        Args:
            text (str): What to compare against, embedded as a query.
            space (str): Which embedding space to score in.

        Returns:
            dict[str, float]: Block identity to score, for every block with a vector in ``space``.

        Raises:
            EmbedderUnavailableError: If the probe cannot be embedded.
        """
        keys = [key for key, row in self._rows.items() if row[1] == space]
        if not keys or not text:
            return {}
        import numpy as np

        probe = np.asarray(self.embedder.embed_text([text], role=TextRole.QUERY)[0], dtype=np.float64)
        matrix = np.asarray([unpack(self._vectors[key], self.dtype) for key in keys])
        if matrix.shape[1] != probe.shape[0]:
            raise ValueError(f"probe has {probe.shape[0]} dimensions and the stored vectors {matrix.shape[1]}")
        scores = np.maximum(matrix @ probe, 0.0)
        best: dict[str, float] = {}
        for key, score in zip(keys, scores.tolist(), strict=True):
            block_id = self._rows[key][0]
            if score > best.get(block_id, -1.0):
                best[block_id] = float(score)
        return best

    def search(self, query: Any, limit: int = 10) -> list[tuple[Any, float]]:
        """
        The SDK's entry point.

        Args:
            query (Any): A :class:`~vitruvio.indices.queries.VectorQuery`, or a bare query string.
            limit (int): How many to return.

        Returns:
            list[tuple[Any, float]]: Block identities and scores.
        """
        from boltzmann.identity.digest import BlockId

        if isinstance(query, str):
            query = VectorQuery(text=query)
        if not isinstance(query, VectorQuery):
            return []
        return [(BlockId.parse(block_id), score) for block_id, score, _, _ in self.lookup(query, limit)]

    def project_2d(self, text: str, identities: Sequence[str], *, limit: int = 20) -> dict[str, Any]:
        """Project the query and representative result vectors into two dimensions.

        Each result contributes the chunk whose cosine is highest against the query, matching the max-over-chunks
        rule used by :meth:`lookup`. PCA is only a view over those real embeddings; coordinates are normalized for a
        terminal canvas and must not be read as scores.

        Returns:
            dict[str, Any]: Source dimensionality, projection method and normalized query/result points.
        """
        if not text.strip() or not self.queryable:
            return {"dimensions": 0, "method": "pca", "points": []}

        probe = tuple(self.embedder.embed_text([text], role=TextRole.QUERY)[0])
        wanted = list(dict.fromkeys(str(identity) for identity in identities))[: max(0, limit)]
        wanted_set = set(wanted)
        similarity = self._scorer(probe)
        best_by_identity: dict[str, tuple[float, int, tuple[float, ...]]] = {}
        # One pass over the vector table, not one pass per result. Diagnostics must stay bounded on the million-vector
        # spaces where a terminal view is most useful.
        for key, row in self._rows.items():
            identity = row[0]
            if identity not in wanted_set or row[1] != SPACE_TEXT:
                continue
            score = similarity(key)
            held = best_by_identity.get(identity)
            if held is None or score > held[0]:
                best_by_identity[identity] = (score, row[2], as_vector(self._vectors[key], self.dtype))
        representatives = [
            (identity, best_by_identity[identity][2], best_by_identity[identity][1])
            for identity in wanted
            if identity in best_by_identity
        ]

        vectors = [probe, *(vector for _, vector, _ in representatives)]
        if not vectors:
            return {"dimensions": 0, "method": "pca", "points": []}

        import numpy as np

        matrix = np.asarray(vectors, dtype=np.float64)
        dimensions = int(matrix.shape[1]) if matrix.ndim == 2 else 0
        centred = matrix - matrix.mean(axis=0, keepdims=True)
        if len(vectors) == 1 or not np.any(centred):
            coordinates = np.zeros((len(vectors), 2), dtype=np.float64)
        else:
            _left, _singular, axes = np.linalg.svd(centred, full_matrices=False)
            projected = centred @ axes[: min(2, len(axes))].T
            coordinates = np.zeros((len(vectors), 2), dtype=np.float64)
            coordinates[:, : projected.shape[1]] = projected
            # SVD axes have arbitrary signs. Fix each sign from the first largest-magnitude point so repeated views
            # of unchanged vectors do not mirror themselves.
            for axis in range(2):
                pivot = int(np.argmax(np.abs(coordinates[:, axis])))
                if coordinates[pivot, axis] < 0:
                    coordinates[:, axis] *= -1
            span = np.max(np.abs(coordinates), axis=0)
            span[span == 0] = 1.0
            coordinates /= span

        points: list[dict[str, Any]] = [
            {
                "role": "query",
                "block_id": None,
                "chunk": None,
                "x": float(coordinates[0, 0]),
                "y": float(coordinates[0, 1]),
            }
        ]
        for position, (identity, _vector, chunk_position) in enumerate(representatives, start=1):
            points.append(
                {
                    "role": "result",
                    "block_id": identity,
                    "chunk": chunk_position,
                    "x": float(coordinates[position, 0]),
                    "y": float(coordinates[position, 1]),
                }
            )
        return {"dimensions": dimensions, "method": "pca", "points": points}

    def locator_for(self, block_id: str, position: int, span: tuple[int, int] | None) -> str:
        """
        A citation string for one chunk.

        Plain text, which is exactly what ``SourceRef.locator`` and ``DerivationRecord.locator`` are -- so the payoff of
        chunking reaches the Evidence Bundle without inventing a new type: a citation points at a passage rather than at
        a whole document.

        Args:
            block_id (str): Which block.
            position (int): Which chunk.
            span (tuple[int, int] | None): Its character range.

        Returns:
            str: e.g. ``chunk:3#1600-3200``.
        """
        if span is None:
            return f"chunk:{position}"
        return f"chunk:{position}#{span[0]}-{span[1]}"
