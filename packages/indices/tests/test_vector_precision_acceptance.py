"""Which runtimes may query vectors that another one made: the same model in another precision, and no other model."""

from __future__ import annotations

import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
from boltzmann.blocks.memory_type import MemoryType
from boltzmann.blocks.semantic import SemanticBlock, SemanticKind

from vitruvio.embeddings import EmbedderUnavailableError, FakeEmbedder, MemoryCache, ModelTag, Vector
from vitruvio.indices import VectorIndex, VectorQuery
from vitruvio.indices.testing import MemoryContent
from vitruvio.indices.vector import REFERENCE_TEXTS


class Runtime(FakeEmbedder):
    """One model in a precision, whose vectors are turned away from the exact ones by a chosen cosine."""

    def __init__(self, precision: str | None, *, cosine: float = 1.0, passages: float | None = None) -> None:
        super().__init__(dimensions=32)
        self.precision = precision
        self.cosine, self.passages = cosine, cosine if passages is None else passages
        self.asked: list[str] = []

    @property
    def tag(self) -> ModelTag:
        return replace(super().tag, provider="example", model="semantic")

    def embed_text(self, texts, **options) -> list[Vector]:
        self.asked.extend(texts)
        exact = super().embed_text(texts, **options)
        return [
            self._turned(vector, self.cosine if text in REFERENCE_TEXTS else self.passages)
            for text, vector in zip(texts, exact, strict=True)
        ]

    @staticmethod
    def _turned(vector: Vector, cosine: float) -> Vector:
        if cosine == 1.0:
            return vector
        # Swapping pairs with a sign gives a unit vector at a right angle to the original.
        across = [part for a, b in zip(vector[::2], vector[1::2], strict=True) for part in (-b, a)]
        sine = math.sqrt(1 - cosine**2)
        return tuple(cosine * a + sine * b for a, b in zip(vector, across, strict=True))


@pytest.fixture
def built_on_a_gpu(semantic_blocks: list[SemanticBlock], content: MemoryContent) -> bytes:
    index = VectorIndex(MemoryType.SEMANTIC, embedder=Runtime("bf16"))
    index.build(semantic_blocks, content)
    return index.dump()


def reopened(data: bytes, runtime: Runtime, blocks: list[SemanticBlock], content: MemoryContent) -> VectorIndex:
    index = VectorIndex(MemoryType.SEMANTIC, embedder=runtime)
    index.sample_from(lambda: (blocks, content))
    index.load(data)
    return index


def test_another_precision_of_the_model_may_query(
    built_on_a_gpu: bytes, semantic_blocks: list[SemanticBlock], content: MemoryContent
) -> None:
    index = reopened(built_on_a_gpu, Runtime("f32", cosine=0.9985), semantic_blocks, content)

    assert index.capability().state == "ready"
    assert index.producer_precision == "bf16"
    assert index.search(VectorQuery(text="Fourier"))


@pytest.mark.parametrize(
    "runtime",
    [
        pytest.param(Runtime("f32", cosine=0.99), id="the probes are too far"),
        pytest.param(Runtime("f32", cosine=0.999, passages=0.99), id="the passages are too far"),
        pytest.param(Runtime("f32", cosine=math.nan), id="it answers with nothing usable"),
        pytest.param(Runtime(None, cosine=0.0), id="another model that cannot say its precision"),
    ],
)
def test_another_model_may_not(
    built_on_a_gpu: bytes, semantic_blocks: list[SemanticBlock], content: MemoryContent, runtime: Runtime
) -> None:
    index = reopened(built_on_a_gpu, runtime, semantic_blocks, content)

    assert index.capability().state == "model_mismatch"


@pytest.mark.parametrize(("precision", "accepted"), [("f32", False), ("f16", True), (None, True)])
def test_only_two_full_precision_runtimes_are_held_to_the_strict_rule(
    semantic_blocks: list[SemanticBlock], content: MemoryContent, precision: str | None, accepted: bool
) -> None:
    built = VectorIndex(MemoryType.SEMANTIC, embedder=Runtime(precision))
    built.build(semantic_blocks, content)

    index = reopened(built.dump(), Runtime(precision, cosine=0.999), semantic_blocks, content)

    assert index.queryable is accepted


def test_an_exact_runtime_embeds_no_passage_again(
    built_on_a_gpu: bytes, semantic_blocks: list[SemanticBlock], content: MemoryContent
) -> None:
    runtime = Runtime("f32")

    assert reopened(built_on_a_gpu, runtime, semantic_blocks, content).queryable
    assert runtime.asked == list(REFERENCE_TEXTS)


def test_a_runtime_does_not_approve_itself_by_building(
    built_on_a_gpu: bytes, semantic_blocks: list[SemanticBlock], content: MemoryContent
) -> None:
    """A build that changes nothing keeps the reference vectors it was opened with."""
    index = reopened(built_on_a_gpu, Runtime("f32", cosine=0.5), semantic_blocks, content)
    index.build(semantic_blocks, content)

    assert reopened(index.dump(), Runtime("f32", cosine=0.5), semantic_blocks, content).queryable is False
    assert reopened(index.dump(), Runtime("bf16"), semantic_blocks, content).queryable


def test_an_index_whose_producer_could_not_say_is_written_as_before(
    semantic_blocks: list[SemanticBlock], content: MemoryContent
) -> None:
    from vitruvio.indices import format as envelope

    index = VectorIndex(MemoryType.SEMANTIC, embedder=Runtime(None))
    index.build(semantic_blocks, content)

    assert "producer_precision" not in envelope.decode(index.dump())[1]


def test_a_write_from_another_precision_keeps_the_index_usable(
    semantic_blocks: list[SemanticBlock], content: MemoryContent
) -> None:
    """The cache is shared, so the passages stay those of the first runtime whoever builds next."""
    cache = MemoryCache()
    built = VectorIndex(MemoryType.SEMANTIC, embedder=Runtime("bf16"), cache=cache)
    built.build(semantic_blocks[:-1], content)
    here = Runtime("f32", cosine=0.9985)

    grown = VectorIndex(MemoryType.SEMANTIC, embedder=here, cache=cache)
    grown.load(built.dump())
    grown.build(semantic_blocks, content)

    assert grown.producer_precision is None, "neither runtime made all of these vectors"
    for runtime in (here, Runtime("bf16")):
        assert reopened(grown.dump(), runtime, semantic_blocks, content).queryable
    assert not reopened(grown.dump(), Runtime("f32", cosine=0.9), semantic_blocks, content).queryable


def test_the_same_runtime_keeps_its_precision_when_the_cache_has_everything(
    semantic_blocks: list[SemanticBlock], content: MemoryContent
) -> None:
    cache = MemoryCache()
    first = VectorIndex(MemoryType.SEMANTIC, embedder=Runtime("f32"), cache=cache)
    first.build(semantic_blocks, content)
    second = VectorIndex(MemoryType.SEMANTIC, embedder=Runtime("f32"), cache=cache)
    second.build(semantic_blocks, content)

    assert second.producer_precision == "f32"


@pytest.mark.parametrize(("held", "limit"), [(99, 50), (15, 8), (3, 8), (0, 8)])
def test_a_sample_is_spread_over_the_whole_index(content: MemoryContent, held: int, limit: int) -> None:
    blocks = [SemanticBlock(kind=SemanticKind.FACT, label=f"Fact {n}", statement=f"No {n}.") for n in range(held)]
    runtime = Runtime("f32")
    index = VectorIndex(MemoryType.SEMANTIC, embedder=runtime)
    index.build(blocks, content)
    runtime.asked.clear()

    assert len(index.compare(blocks, content, limit=limit)) == min(held, limit)
    order = [row[4] for _, row in sorted(index._rows.items())]
    places = [order.index(index._cache_key(text)) for text in runtime.asked]
    assert len(set(places)) == len(places)
    assert max(places, default=0) >= held - 1 - held // limit


def test_nobody_queries_while_the_runtime_is_being_checked(
    built_on_a_gpu: bytes, semantic_blocks: list[SemanticBlock], content: MemoryContent
) -> None:
    started, go_on = threading.Event(), threading.Event()

    class Slow(Runtime):
        def embed_text(self, texts, **options) -> list[Vector]:
            started.set()
            assert go_on.wait(5)
            return super().embed_text(texts, **options)

    index = reopened(built_on_a_gpu, Slow("f32", cosine=0.1), semantic_blocks, content)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(lambda: index.queryable)
        assert started.wait(5)
        second = pool.submit(lambda: index.queryable)
        with pytest.raises(TimeoutError):
            second.result(timeout=0.2)
        go_on.set()
        assert (first.result(5), second.result(5)) == (False, False)


def test_those_who_wait_for_a_check_share_its_failure(
    built_on_a_gpu: bytes, semantic_blocks: list[SemanticBlock], content: MemoryContent
) -> None:
    """Asking a dead endpoint one after another made the last of six searches wait six times as long."""
    started, go_on, requests = threading.Event(), threading.Event(), []

    class Dead(Runtime):
        def embed_text(self, texts, **options) -> list[Vector]:
            requests.append(texts)
            started.set()
            assert go_on.wait(5)
            raise EmbedderUnavailableError("the endpoint refused the connection")

    index = reopened(built_on_a_gpu, Dead("f32"), semantic_blocks, content)
    with ThreadPoolExecutor(6) as pool:
        waiting = [pool.submit(lambda: index.queryable)]
        assert started.wait(5)
        waiting += [pool.submit(lambda: index.queryable) for _ in range(5)]
        time.sleep(0.2)
        go_on.set()
        assert [item.result(5) for item in waiting] == [False] * 6
    assert len(requests) == 1

    assert index.queryable is False
    assert len(requests) == 2, "a later query tries again"


def test_a_failed_request_during_a_build_keeps_the_reference_vectors(
    semantic_blocks: list[SemanticBlock], content: MemoryContent
) -> None:
    class Failing(Runtime):
        def embed_text(self, texts, **options) -> list[Vector]:
            raise EmbedderUnavailableError("it went away")

    cache = MemoryCache()
    VectorIndex(MemoryType.SEMANTIC, embedder=Runtime("f32"), cache=cache).build(semantic_blocks, content)
    index = VectorIndex(MemoryType.SEMANTIC, embedder=Failing("f32"), cache=cache)
    index.build(semantic_blocks[:-1], content)

    assert index.producer_precision is None
    assert not reopened(index.dump(), Runtime("f32", cosine=0.1), semantic_blocks, content).queryable
