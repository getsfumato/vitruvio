"""The vector index and the embedding layer: tags, travel, chunking, and the refusals that matter."""

from __future__ import annotations

import gzip
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from boltzmann.blocks.memory_type import MemoryType
from boltzmann.blocks.semantic import SemanticBlock
from boltzmann.exceptions import DistributionError
from boltzmann.indices.base import Index, TravellingIndex

from vitruvio.embeddings import (
    EmbedderUnavailableError,
    EmbeddingCache,
    FakeEmbedder,
    HashingEmbedder,
    ImageInput,
    MemoryCache,
    Modality,
    ModelTag,
    TextRole,
    Vector,
    cache_key,
    explain_mismatch,
    resolve,
)
from vitruvio.indices import (
    CHUNKER_ID,
    IndexModelMismatchError,
    MemoryContent,
    VectorIndex,
    VectorQuery,
    chunk,
)
from vitruvio.indices import format as envelope
from vitruvio.indices.precision import as_vector, pack, width
from vitruvio.indices.vector import REFERENCE_TEXTS


def an_index(memory_type: MemoryType = MemoryType.SEMANTIC, home: Path | None = None, **kwargs: object) -> VectorIndex:
    """A vector index over deterministic vectors."""
    return VectorIndex(memory_type, home, embedder=FakeEmbedder(dimensions=32), **kwargs)  # type: ignore[arg-type]


class TestModelTag:
    def test_a_tag_round_trips(self) -> None:
        tag = ModelTag(
            provider="local-st",
            model="intfloat/multilingual-e5-base",
            revision="a1b2c3",
            dimensions=768,
            dtype="f16",
            projection="proj1",
            chunker="chunk1",
        )
        assert ModelTag.parse(tag.render()) == tag

    def test_a_slash_in_the_model_survives(self) -> None:
        """Model names carry slashes and the format uses them as a separator."""
        tag = ModelTag(provider="p", model="org/model", dimensions=8)
        parsed = ModelTag.parse(tag.render())
        assert parsed is not None
        assert parsed.model == "org/model"

    def test_the_chunker_is_part_of_the_tag(self) -> None:
        """A different chunker embeds different strings, so it changes where a vector lands."""
        first = ModelTag(provider="p", model="m", dimensions=8, chunker="a")
        second = ModelTag(provider="p", model="m", dimensions=8, chunker="b")
        assert first.render() != second.render()

    def test_the_projection_is_part_of_the_tag(self) -> None:
        """Same reason: the same model over different text lands somewhere else."""
        first = ModelTag(provider="p", model="m", dimensions=8, projection="a")
        second = ModelTag(provider="p", model="m", dimensions=8, projection="b")
        assert first.render() != second.render()

    def test_a_mismatch_names_the_field(self) -> None:
        """The difference between a usable error and "the tags do not match"."""
        held = ModelTag(provider="p", model="m", revision="old", dimensions=8).render()
        wanted = ModelTag(provider="p", model="m", revision="new", dimensions=8).render()
        assert "revision" in explain_mismatch(held, wanted)

    def test_an_unparseable_tag_is_reported_verbatim(self) -> None:
        """Another implementation's tag, or an older vitruvio's. Still has to produce a message."""
        assert "whatever" in explain_mismatch("whatever", ModelTag(provider="p", model="m").render())

    def test_hashed_features_are_not_semantic_and_say_so(self) -> None:
        """A result ranked by hashed features must not be taken for a semantic one."""
        assert HashingEmbedder().tag.is_semantic is False
        assert FakeEmbedder().tag.is_semantic is False
        assert ModelTag(provider="local-st", model="m").is_semantic is True


class TestEmbedders:
    def test_hashing_needs_no_extras_and_produces_unit_vectors(self) -> None:
        """The default, so a bare install can build, publish and query a vector index."""
        embedder = HashingEmbedder(dimensions=64)
        (vector,) = embedder.embed_text(["una funcion periodica"])
        assert len(vector) == 64
        assert sum(value * value for value in vector) == pytest.approx(1.0)

    def test_hashing_is_deterministic(self) -> None:
        first = HashingEmbedder(dimensions=32).embed_text(["fourier"])
        second = HashingEmbedder(dimensions=32).embed_text(["fourier"])
        assert first == second

    def test_hashing_refuses_images_rather_than_inventing_a_vector(self) -> None:
        """A meaningless vector that ranks is worse than an error."""
        with pytest.raises(EmbedderUnavailableError, match="vision"):
            HashingEmbedder().embed_images([ImageInput(data=b"x", media_type="image/png")])

    def test_folding_is_the_hashing_revision(self) -> None:
        """It decides what a token is, so a change to it moves every vector.

        Folding rather than the whole analyzer id: stemming and the term spaces are above this embedder and change
        nothing about its vectors, so putting them in its revision would invalidate every cached vector for a change
        that did not move any of them.
        """
        from vitruvio.embeddings.folding import FOLDING_VERSION

        assert HashingEmbedder().tag.revision == f"fold{FOLDING_VERSION}"

    def test_the_embedder_claims_no_projection_and_the_index_supplies_one(self) -> None:
        """An embedder does not know what text it will be handed, so the projection is not part of its identity -- but
        it is very much part of the index's, because a different projection embeds different strings."""
        from vitruvio.indices.projection import PROJECTION_ID

        assert HashingEmbedder().tag.projection == "none"
        model_tag = an_index()._tag().render()
        assert PROJECTION_ID.replace("/", "-") in model_tag

    def test_fake_vectors_are_bit_identical_across_instances(self) -> None:
        """Which is what lets a test assert on results rather than on tolerances."""
        assert FakeEmbedder().embed_text(["x"]) == FakeEmbedder().embed_text(["x"])

    def test_fake_can_script_a_neighbourhood(self) -> None:
        """So "these are synonyms" is a fact in a test rather than a hope about a real model."""
        embedder = FakeEmbedder(neighbourhoods={"serie de fourier": "g", "fourier series": "g"})
        first, second = embedder.embed_text(["serie de fourier", "fourier series"])
        assert first == second

    def test_fake_handles_both_modalities(self) -> None:
        assert FakeEmbedder().modalities == {Modality.TEXT, Modality.IMAGE}

    def test_an_unknown_provider_is_refused_rather_than_substituted(self) -> None:
        """A substitute would produce vectors whose tag lies about where they came from."""
        from vitruvio.kernel import EmbedderSpec

        with pytest.raises(EmbedderUnavailableError, match="no embedder provider"):
            resolve(EmbedderSpec(provider="telepathy", model="m"))

    def test_a_missing_extra_names_what_installs_it(self) -> None:
        from vitruvio.kernel import EmbedderSpec

        with pytest.raises(EmbedderUnavailableError, match=r"vitruvio\[local\]"):
            resolve(EmbedderSpec(provider="local-st", model="m"))


class TestCache:
    def test_the_key_is_over_the_embedded_string(self) -> None:
        """Which is what makes an edit to an unprojected field free."""
        first = cache_key("tag", "text", "passage", "hello")
        same = cache_key("tag", "text", "passage", "hello")
        different = cache_key("tag", "text", "passage", "goodbye")
        assert first == same != different

    def test_a_different_model_invalidates(self) -> None:
        assert cache_key("a", "text", "passage", "x") != cache_key("b", "text", "passage", "x")

    def test_a_different_role_invalidates(self) -> None:
        """Some models prefix a query differently from a passage."""
        assert cache_key("a", "text", "query", "x") != cache_key("a", "text", "passage", "x")

    def test_vectors_round_trip_through_sqlite(self, tmp_path: Path) -> None:
        cache = EmbeddingCache(tmp_path / "c.sqlite", "tag")
        key = cache_key("tag", "text", "passage", "x")
        cache.put_many({key: (0.5, -0.5)}, "text")
        assert cache.get_many([key])[key] == pytest.approx((0.5, -0.5))
        cache.close()

    def test_a_reopened_cache_still_holds_its_vectors(self, tmp_path: Path) -> None:
        """The whole reason it is on disk: `build` runs on every open, and re-embedding would be minutes."""
        key = cache_key("tag", "text", "passage", "x")
        first = EmbeddingCache(tmp_path / "c.sqlite", "tag")
        first.put_many({key: (1.0, 0.0)}, "text")
        first.close()

        second = EmbeddingCache(tmp_path / "c.sqlite", "tag")
        assert second.count() == 1
        second.close()

    def test_a_dropped_cache_releases_its_connection(self, tmp_path: Path) -> None:
        """The leak this pins: `close()` existed and nothing ever called it, so every cache held a SQLite connection
        open for the life of the process.

        Asserted here rather than left to the interpreter, because only Python 3.13 complains -- it emits
        ResourceWarning when an unclosed connection is deallocated, which turned into a CI failure on that one version
        while 3.11 and 3.12 leaked silently. A test that only fails on the newest runtime is a test that finds the bug
        last.
        """
        import gc

        cache = EmbeddingCache(tmp_path / "c.sqlite", "tag")
        connection = cache._connection
        del cache
        gc.collect()

        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            connection.execute("SELECT 1")

    def test_closing_twice_is_harmless(self, tmp_path: Path) -> None:
        """`__del__` runs after an explicit close, so close has to be idempotent or teardown raises."""
        cache = EmbeddingCache(tmp_path / "c.sqlite", "tag")
        cache.close()
        cache.close()

    def test_the_cache_works_as_a_context_manager(self, tmp_path: Path) -> None:
        """For a caller that does have a scope and wants the close to be deterministic rather than at collection."""
        key = cache_key("tag", "text", "passage", "x")
        with EmbeddingCache(tmp_path / "c.sqlite", "tag") as cache:
            cache.put_many({key: (1.0, 0.0)}, "text")
            connection = cache._connection
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            connection.execute("SELECT 1")

    def test_one_file_per_model_tag(self, tmp_path: Path) -> None:
        """So switching models does not invalidate the old vectors, and switching back is free."""
        first = EmbeddingCache.for_model(tmp_path, "model-a")
        second = EmbeddingCache.for_model(tmp_path, "model-b")
        assert first.path != second.path
        first.close()
        second.close()

    def test_vacuum_drops_what_is_no_longer_used(self) -> None:
        cache = MemoryCache()
        keep, drop = cache_key("t", "text", "passage", "a"), cache_key("t", "text", "passage", "b")
        cache.put_many({keep: (1.0,), drop: (0.0,)}, "text")
        assert cache.vacuum([keep]) == 1
        assert cache.count() == 1


class TestChunking:
    def test_short_text_is_one_chunk(self) -> None:
        assert len(chunk("a short statement")) == 1

    def test_long_text_is_split(self) -> None:
        pieces = chunk("palabra " * 800)
        assert len(pieces) > 1

    def test_chunks_carry_their_span(self) -> None:
        """Which is the payoff: a citation points at a passage rather than at a whole document."""
        pieces = chunk("frase. " * 500)
        for _, text, span in pieces:
            assert span[1] > span[0]
            assert len(text) <= 1600 + 200

    def test_chunking_is_a_pure_function_of_the_text(self) -> None:
        """Character-based, so boundaries cannot depend on which tokenizer happens to be installed."""
        text = "oracion larga. " * 400
        assert chunk(text) == chunk(text)

    def test_empty_text_is_no_chunks(self) -> None:
        assert chunk("   ") == []


class TestVectorIndex:
    def test_it_satisfies_the_travelling_protocol(self) -> None:
        """Mandatory: a non-rebuildable index that is not travelling makes `pack()` raise."""
        index = an_index()
        assert isinstance(index, Index)
        assert isinstance(index, TravellingIndex)

    def test_it_is_not_rebuildable(self) -> None:
        """Which is why it travels: a consumer cannot regenerate it without a model."""
        assert an_index().REBUILDABLE is False

    def test_it_indexes_and_ranks(self, semantic_blocks: list[SemanticBlock], content: MemoryContent) -> None:
        """That the *right* block comes back is asserted by the scripted-neighbourhood test below.

        It cannot be asserted here: a deterministic embedder is deliberately not semantic, so a bare statement has no
        relationship to the vector of the full projected string it appears in. Testing it here would be testing that
        sha256 happens to be kind.
        """
        index = an_index()
        index.build(semantic_blocks, content)
        assert index.population == 4

        found = index.lookup(VectorQuery(text="cualquier consulta"), limit=2)
        assert len(found) == 2
        assert all(0.0 <= score <= 1.0 for _, score, _, _ in found)
        assert found[0][1] >= found[1][1], "results must be ranked"

    def test_a_scripted_neighbourhood_is_found(
        self, semantic_blocks: list[SemanticBlock], content: MemoryContent
    ) -> None:
        """A hard assertion about semantics, made possible by a deterministic embedder."""
        target = semantic_blocks[0]
        embedded = f"[{target.subject}] {target.label}. {target.statement} (aka: {', '.join(target.aliases or [])})"
        embedder = FakeEmbedder(dimensions=32, neighbourhoods={embedded: "g", "una consulta sin palabras comunes": "g"})
        index = VectorIndex(MemoryType.SEMANTIC, embedder=embedder)
        index.build(semantic_blocks, content)

        found = index.lookup(VectorQuery(text="una consulta sin palabras comunes"), limit=1)
        assert found[0][0] == str(target.block_id)

    def test_population_counts_blocks_not_vectors(
        self, semantic_blocks: list[SemanticBlock], content: MemoryContent
    ) -> None:
        """A chunked document is several vectors and one block, and the planner reasons about blocks."""
        index = an_index()
        index.build(semantic_blocks, content)
        assert index.population == len(semantic_blocks)

    def test_an_empty_index_has_no_travelling_model_tag(self) -> None:
        assert an_index().model_tag is None

    def test_the_tag_folds_in_the_chunker(self, semantic_blocks: list[SemanticBlock], content: MemoryContent) -> None:
        index = an_index()
        index.build(semantic_blocks, content)
        assert CHUNKER_ID.replace("/", "-") in (index.model_tag or "")

    def test_a_mask_is_honoured(self, semantic_blocks: list[SemanticBlock], content: MemoryContent) -> None:
        index = an_index()
        index.build(semantic_blocks, content)
        everything = index.lookup(VectorQuery(text="fourier"), limit=10)
        masked = index.lookup(VectorQuery(text="fourier", allow=frozenset({0})), limit=10)
        assert len(masked) < len(everything)

    def test_exact_search_ranks_the_allowed_domain_before_truncating(self) -> None:
        index = an_index()
        identities = [f"sha256:{position:064x}" for position in range(5)]
        scores = [1.0, 0.9, 0.8, 0.7, 0.6]
        index._rows = {key: (identity, "text", 0, None, b"") for key, identity in enumerate(identities)}
        index._vectors = {
            key: pack((score, (1.0 - score * score) ** 0.5), index.dtype) for key, score in enumerate(scores)
        }
        index._table = type(index._table)(identities)
        allow = index.ordinals_for([identities[-1]])

        found = index.lookup(VectorQuery(vector=(1.0, 0.0), exact=True, allow=allow), limit=1)

        assert [identity for identity, *_ in found] == [identities[-1]]

    def test_exact_search_groups_chunks_before_block_top_k(self) -> None:
        index = an_index()
        identities = [f"sha256:{position:064x}" for position in range(3)]
        owners = [identities[0]] * 8 + identities[1:]
        scores = [1.0 - position * 0.04 for position in range(len(owners))]
        index._rows = {key: (identity, "text", key, None, b"") for key, identity in enumerate(owners)}
        index._vectors = {
            key: pack((score, (1.0 - score * score) ** 0.5), index.dtype) for key, score in enumerate(scores)
        }
        index._table = type(index._table)(identities)

        found = index.lookup(VectorQuery(vector=(1.0, 0.0), exact=True), limit=3)

        assert [identity for identity, *_ in found] == identities

    def test_similarities_scores_every_block_as_lookup_does(
        self, semantic_blocks: list[SemanticBlock], content: MemoryContent
    ) -> None:
        """The threshold path and the ranking path must agree on every score, or a threshold chosen by looking at
        one would mean something else in the other."""
        index = an_index()
        index.build(semantic_blocks, content)
        scored = index.similarities("fourier")
        ranked = index.lookup(VectorQuery(text="fourier", exact=True), limit=len(semantic_blocks))
        assert set(scored) == {str(block.block_id) for block in semantic_blocks}
        for identity, score, *_ in ranked:
            assert scored[identity] == pytest.approx(score, abs=1e-6)

    def test_similarities_takes_the_best_chunk_and_floors_at_zero(self, monkeypatch: pytest.MonkeyPatch) -> None:
        index = an_index()
        owners = ["sha256:" + "a" * 64, "sha256:" + "a" * 64, "sha256:" + "b" * 64]
        index._rows = {key: (identity, "text", key, None, b"") for key, identity in enumerate(owners)}
        index._vectors = {
            key: pack(vector, index.dtype)
            for key, vector in enumerate([(0.2, 0.9797958971), (0.9, 0.4358898944), (-1.0, 0.0)])
        }
        monkeypatch.setattr(index.embedder, "embed_text", lambda texts, role=None: [(1.0, 0.0)])
        assert index.similarities("x") == pytest.approx({owners[0]: 0.9, owners[2]: 0.0}, abs=1e-3)

    def test_similarities_over_nothing_embeds_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        index = an_index()

        def refuse(texts: object, role: object = None) -> list[tuple[float, ...]]:
            raise AssertionError("nothing to score needs no probe")

        monkeypatch.setattr(index.embedder, "embed_text", refuse)
        assert index.similarities("fourier") == {}

    def test_an_empty_mask_returns_before_embedding(self) -> None:
        class Exploding(FakeEmbedder):
            def embed_text(self, texts, *, role=None):
                raise AssertionError("an empty domain needs no probe")

        index = VectorIndex(MemoryType.SEMANTIC, embedder=Exploding(dimensions=2))
        assert index.lookup(VectorQuery(text="fourier", allow=frozenset()), limit=10) == []

    def test_approximate_search_expands_until_distinct_allowed_blocks_survive(self) -> None:
        from types import SimpleNamespace

        index = an_index()
        identities = [f"sha256:{position:064x}" for position in range(3)]
        owners = [identities[0]] * 8 + identities[1:]
        scores = [1.0 - position * 0.04 for position in range(len(owners))]
        index._rows = {key: (identity, "text", key, None, b"") for key, identity in enumerate(owners)}
        index._vectors = {
            key: pack((score, (1.0 - score * score) ** 0.5), index.dtype) for key, score in enumerate(scores)
        }
        index._table = type(index._table)(identities)
        probes: list[int] = []

        class Engine:
            def search(self, _probe: Any, limit: int) -> Any:
                probes.append(limit)
                return SimpleNamespace(keys=list(range(min(limit, len(owners)))))

        index._engines = {"text": Engine()}
        allow = index.ordinals_for(identities[1:])

        found = index.lookup(VectorQuery(vector=(1.0, 0.0), allow=allow), limit=2)

        assert [identity for identity, *_ in found] == identities[1:]
        assert probes == [8, 10]

    def test_exact_and_approximate_agree_on_a_small_space(
        self, semantic_blocks: list[SemanticBlock], content: MemoryContent
    ) -> None:
        """Below a few dozen vectors HNSW visits everything, so a disagreement would mean a bug."""
        index = an_index()
        index.build(semantic_blocks, content)
        exact = index.lookup(VectorQuery(text="fourier", exact=True), limit=4)
        approximate = index.lookup(VectorQuery(text="fourier"), limit=4)
        assert {block for block, _, _, _ in exact} == {block for block, _, _, _ in approximate}

    def test_a_locator_points_at_a_chunk(self) -> None:
        assert an_index().locator_for("sha256:aa", 3, (1600, 3200)) == "chunk:3#1600-3200"

    def test_the_statistics_carry_a_measured_recall_curve(
        self, semantic_blocks: list[SemanticBlock], content: MemoryContent
    ) -> None:
        """Without it, recall in the cost objective would be a made-up number."""
        index = an_index()
        index.build(semantic_blocks, content)
        stats = index.fragment().vectors["text"]
        assert stats.recall_curve
        assert 0.0 < stats.recall_at(64) <= 1.0

    def test_query_results_can_be_projected_for_an_honest_two_dimensional_view(
        self, semantic_blocks: list[SemanticBlock], content: MemoryContent
    ) -> None:
        index = an_index()
        index.build(semantic_blocks, content)
        identities = [str(block.block_id) for block in semantic_blocks[:3]]
        projected = index.project_2d("fourier", identities)
        assert projected["dimensions"] == 32
        assert projected["points"][0]["role"] == "query"
        assert [point["block_id"] for point in projected["points"][1:]] == identities
        assert all(-1.0 <= point[axis] <= 1.0 for point in projected["points"] for axis in ("x", "y"))


class TestTravel:
    @pytest.mark.parametrize("matching_runtime", [True, False])
    def test_legacy_runtime_tag_is_migrated_only_after_vector_probe(
        self, semantic_blocks: list[SemanticBlock], content: MemoryContent, tmp_path: Path, matching_runtime: bool
    ) -> None:
        built = VectorIndex(MemoryType.SEMANTIC, tmp_path, embedder=FakeEmbedder(dimensions=32))
        built.build(semantic_blocks, content)
        original = built.path
        assert original is not None
        found = envelope.read(original)
        assert found is not None
        header, body = found
        old = replace(built._tag(), provider="legacy", model="fake/deterministic").render()
        envelope.write(original, header.model_copy(update={"model_tag": old}), {**body, "model_tag": old})
        published = original.read_bytes()

        class DifferentRuntime(FakeEmbedder):
            def _vector(self, seed: str):
                return super()._vector("different-weights:" + seed)

        runtime = FakeEmbedder(dimensions=32) if matching_runtime else DifferentRuntime(dimensions=32)
        reopened = VectorIndex(MemoryType.SEMANTIC, tmp_path / "query", embedder=runtime)
        assert reopened.restore_legacy(published, semantic_blocks, content) is matching_runtime
        assert reopened.path is not None
        assert reopened.path.exists() is matching_runtime
        assert original.read_bytes() == published
        assert reopened.capability().state == ("ready" if matching_runtime else "empty")

    def test_pre_reference_semantic_layer_remains_queryable_after_a_noop_build(
        self, semantic_blocks: list[SemanticBlock], content: MemoryContent, tmp_path: Path
    ) -> None:
        class SemanticFake(FakeEmbedder):
            PROVIDER = "semantic-example"

        original = VectorIndex(MemoryType.SEMANTIC, embedder=SemanticFake())
        original.build(semantic_blocks, content)
        header, body = envelope.decode(original.dump())
        body.pop("references")
        data = envelope.encode(header, body)
        restored = VectorIndex(MemoryType.SEMANTIC, tmp_path, embedder=SemanticFake())
        restored.load(data)
        restored.build(semantic_blocks, content)
        assert restored.queryable
        assert restored.search(VectorQuery(text="Fourier"))
        assert envelope.decode(restored.dump())[1]["references"]

    def test_offline_runtime_is_reported_as_unavailable_instead_of_a_model_mismatch(
        self, semantic_blocks: list[SemanticBlock], content: MemoryContent
    ) -> None:
        class Offline(FakeEmbedder):
            @property
            def available(self) -> bool:
                return False

        built = an_index()
        built.build(semantic_blocks, content)
        restored = VectorIndex(MemoryType.SEMANTIC, embedder=Offline())
        restored.load(built.dump())
        assert restored.capability().state == "embedder_unavailable"

    def test_reference_vectors_refuse_a_different_runtime_with_the_same_tag(
        self, semantic_blocks: list[SemanticBlock], content: MemoryContent, tmp_path: Path
    ) -> None:
        class SemanticFake(FakeEmbedder):
            @property
            def tag(self) -> ModelTag:
                return replace(super().tag, provider="example", model="semantic")

        built = VectorIndex(MemoryType.SEMANTIC, tmp_path, embedder=SemanticFake())
        built.build(semantic_blocks, content)
        different = SemanticFake(neighbourhoods={REFERENCE_TEXTS[0]: "changed"})
        reopened = VectorIndex(MemoryType.SEMANTIC, tmp_path, embedder=different)
        assert reopened.queryable is False

    def test_dump_and_load_round_trip(self, semantic_blocks: list[SemanticBlock], content: MemoryContent) -> None:
        first = an_index()
        first.build(semantic_blocks, content)
        first.bind("sha256:" + "ab" * 32)

        second = an_index()
        second.load(first.dump())
        assert second.population == first.population
        assert second.bound_root == first.bound_root

        query = VectorQuery(text=semantic_blocks[0].statement)
        assert [entry[0] for entry in second.lookup(query, 3)] == [entry[0] for entry in first.lookup(query, 3)]

    def test_a_build_that_changes_membership_forgets_the_old_binding(
        self, semantic_blocks: list[SemanticBlock], content: MemoryContent
    ) -> None:
        """The SDK's commit path builds and then dumps without binding, so a kept root would be a false header.

        The dump lands in the signed snapshot, and a reopened brain restores it: a header naming the previous
        composition then makes `dist push` refuse an index that is in fact current.
        """
        index = an_index()
        index.build(semantic_blocks[:-1], content)
        index.bind("sha256:" + "ab" * 32)

        index.build(semantic_blocks, content)

        assert index.bound_root is None
        restored = an_index()
        restored.load(index.dump())
        assert restored.bound_root is None

    def test_a_build_that_changes_nothing_keeps_its_binding(
        self, semantic_blocks: list[SemanticBlock], content: MemoryContent
    ) -> None:
        index = an_index()
        index.build(semantic_blocks, content)
        index.bind("sha256:" + "ab" * 32)

        index.build(semantic_blocks, content)

        assert index.bound_root == "sha256:" + "ab" * 32

    def test_dump_is_exactly_the_bytes_on_disk(
        self, tmp_path: Path, semantic_blocks: list[SemanticBlock], content: MemoryContent
    ) -> None:
        """So it is impossible to publish something this process does not hold."""
        index = an_index(home=tmp_path)
        index.build(semantic_blocks, content)
        path = tmp_path / "semantic.vector.vidx"
        assert path.read_bytes() == index.dump()

    def test_an_empty_index_refuses_to_be_published(self, content: MemoryContent) -> None:
        """A layer claiming a vector index and carrying none is worse than an absent layer: absence is detectable."""
        index = an_index()
        index.build([], content)
        with pytest.raises(DistributionError, match="worse than an absent one"):
            index.dump()

    def test_a_mismatched_model_tag_is_refused(
        self, semantic_blocks: list[SemanticBlock], content: MemoryContent
    ) -> None:
        """Not degraded. The two spaces are unrelated, so the cosines between them are noise."""
        built = VectorIndex(MemoryType.SEMANTIC, embedder=FakeEmbedder(dimensions=32))
        built.build(semantic_blocks, content)
        travelled = built.dump()

        other = VectorIndex(MemoryType.SEMANTIC, embedder=FakeEmbedder(dimensions=64))
        with pytest.raises(IndexModelMismatchError):
            other.load(travelled)

    def test_the_refusal_is_a_distribution_error(self) -> None:
        """Which is what the SDK catches, so a brain with a mismatched index still *opens*, degraded."""
        assert issubclass(IndexModelMismatchError, DistributionError)

    def test_a_refused_sidecar_reports_model_mismatch_not_empty(
        self, semantic_blocks: list[SemanticBlock], content: MemoryContent, tmp_path: Path
    ) -> None:
        """The refusal used to be swallowed into population zero, so `index list`, `index verify` and doctor all called
        a mismatched sidecar `empty` -- the one state that says nothing is wrong except that nothing was built."""
        built = VectorIndex(MemoryType.SEMANTIC, tmp_path, embedder=FakeEmbedder(dimensions=32))
        built.build(semantic_blocks, content)
        built.flush()

        reopened = VectorIndex(MemoryType.SEMANTIC, tmp_path, embedder=FakeEmbedder(dimensions=64))
        refused = reopened.capability()
        assert refused.state == "model_mismatch"
        assert "dimensions" in (refused.detail or "")

        reopened.build(semantic_blocks, content)
        assert reopened.capability().state == "ready", "a rebuild under the configured embedder clears the refusal"

    def test_a_reloaded_sidecar_answers_identically(
        self, tmp_path: Path, semantic_blocks: list[SemanticBlock], content: MemoryContent
    ) -> None:
        first = an_index(home=tmp_path)
        first.build(semantic_blocks, content)

        second = an_index(home=tmp_path)
        query = VectorQuery(text="fourier")
        assert [entry[0] for entry in second.lookup(query, 4)] == [entry[0] for entry in first.lookup(query, 4)]

    def test_a_cached_vector_is_not_re_embedded(
        self, semantic_blocks: list[SemanticBlock], content: MemoryContent
    ) -> None:
        """The reason the cache is not optional: `build` runs on every commit and every open."""

        class Counting(FakeEmbedder):
            calls = 0

            def embed_text(self, texts, *, role=None):
                Counting.calls += len(texts)
                return super().embed_text(texts)

        cache = MemoryCache()
        embedder = Counting(dimensions=32)
        first = VectorIndex(MemoryType.SEMANTIC, embedder=embedder, cache=cache)
        first.build(semantic_blocks, content)
        after_first = Counting.calls

        second = VectorIndex(MemoryType.SEMANTIC, embedder=embedder, cache=cache)
        second.build(semantic_blocks, content)
        assert Counting.calls == after_first, "the second build re-embedded what the cache already held"


class TestCosineNeedsUnitVectors:
    """The score is a dot product, which is cosine only if every vector has length one."""

    def _embedder(self, normalization: str) -> Any:
        """A hashing embedder whose tag declares a normalization.

        Wrapped rather than mutated: `tag` is a property that builds a fresh frozen `ModelTag` per call, so
        assigning to the one it returns changes nothing -- which is itself worth knowing when writing these.
        """
        from dataclasses import replace

        from vitruvio.embeddings import HashingEmbedder

        class Declaring(HashingEmbedder):
            @property
            def tag(self) -> Any:
                return replace(super().tag, normalization=normalization)

        return Declaring(dimensions=8)

    def test_an_embedder_that_does_not_normalize_cannot_serve_the_index(self) -> None:
        """Nothing vitruvio ships declares `none`, but `ModelTag.normalization` parses it and providers are plugins.

        Ranked by dot product the longest vector wins rather than the closest one -- and the result looks exactly as
        plausible as a correct ranking, which is why this degrades instead of scoring.
        """
        from boltzmann.blocks.memory_type import MemoryType

        from vitruvio.indices import VectorIndex

        assert VectorIndex(MemoryType.SEMANTIC, embedder=self._embedder("l2")).queryable is True
        assert VectorIndex(MemoryType.SEMANTIC, embedder=self._embedder("none")).queryable is False

    def test_a_width_mismatch_is_loud_rather_than_truncated(self) -> None:
        """`zip(..., strict=False)` scored against a prefix of the embedding and still called it cosine.

        It cannot happen while the tag check holds -- probe and stored vectors come from one model -- so a mismatch
        is a broken invariant, and padding over it silently is the one response that hides the breakage.
        """
        from boltzmann.blocks.memory_type import MemoryType

        from vitruvio.indices import VectorIndex

        index = VectorIndex(MemoryType.SEMANTIC, embedder=self._embedder("l2"))
        index._vectors = {0: pack((1.0, 0.0, 0.0), index.dtype)}
        index._rows = {0: ("sha256:aa", "text", 0, None, b"")}

        with pytest.raises(ValueError, match="2 dimensions"):
            index._exact_search("text", (1.0, 0.0), 5)


class TestPrecision:
    """How vectors are stored, and what happens to the ones stored before there was a choice."""

    V0_37_5 = Path(__file__).parent / "data" / "vector-v0.37.5.vidx"
    """Written by the v0.37.5 release from the `semantic_blocks` fixture."""

    @pytest.mark.parametrize(("dtype", "error"), [("f32", 1e-7), ("f16", 3e-4), ("i8", 5e-3)])
    def test_a_vector_survives_storage_and_is_written_back_unchanged(self, dtype: str, error: float) -> None:
        vector = FakeEmbedder(dimensions=64).embed_text(["one"], role=TextRole.PASSAGE)[0]
        packed = pack(vector, dtype)
        assert len(packed) == width(64, dtype)
        assert as_vector(packed, dtype) == pytest.approx(vector, abs=error)
        assert pack([0.0] * 64, dtype)[-64:] == bytes(64), "no direction is not a division by zero"

    @pytest.mark.parametrize("dtype", ["f16", "i8"])
    def test_a_compact_index_travels_and_ranks_like_the_exact_one(
        self, dtype: str, semantic_blocks: list[SemanticBlock], content: MemoryContent
    ) -> None:
        exact = VectorIndex(MemoryType.SEMANTIC, embedder=FakeEmbedder(dimensions=256), dtype="f32")
        compact = VectorIndex(MemoryType.SEMANTIC, embedder=FakeEmbedder(dimensions=256), dtype=dtype)
        for index in (exact, compact):
            index.build(semantic_blocks, content)
        received = VectorIndex(MemoryType.SEMANTIC, embedder=FakeEmbedder(dimensions=256))
        received.load(compact.dump())
        assert received.dtype == dtype
        assert received.dump() == compact.dump(), "an index that was only read publishes the same digest"
        query = VectorQuery(text="fourier")
        found, expected = received.lookup(query, 4), exact.lookup(query, 4)
        assert [hit[0] for hit in found] == [hit[0] for hit in expected]
        assert [hit[1] for hit in found] == pytest.approx([hit[1] for hit in expected], abs=0.01)
        assert found == compact.lookup(query, 4)
        assert len(gzip.compress(compact.dump())) < 0.65 * len(gzip.compress(exact.dump()))

    def test_an_index_from_before_the_choice_loads_and_keeps_its_bytes(
        self, semantic_blocks: list[SemanticBlock], content: MemoryContent, tmp_path: Path
    ) -> None:
        old = self.V0_37_5.read_bytes()
        layer = an_index()
        layer.load(old)
        sidecar = tmp_path / "semantic.vector.vidx"
        sidecar.write_bytes(old)
        for index in (layer, an_index(home=tmp_path)):
            index.build(semantic_blocks, content)  # The SDK does this on every open; the blocks are the same.
            assert index.dtype == "f32"
            assert index.capability(model_tag=index.expected_model_tag).state == "ready"
            assert index.dump() == old
        fresh = VectorIndex(MemoryType.SEMANTIC, embedder=FakeEmbedder(dimensions=32), dtype="f32")
        fresh.build(semantic_blocks, content)
        assert layer.lookup(VectorQuery(text="fourier"), 4) == fresh.lookup(VectorQuery(text="fourier"), 4)

    def test_a_new_build_converts_an_old_index_without_embedding_it_again(
        self, semantic_blocks: list[SemanticBlock], content: MemoryContent, tmp_path: Path
    ) -> None:
        class Counting(FakeEmbedder):
            embedded = 0

            def embed_text(self, texts: Sequence[str], *, role: TextRole = TextRole.PASSAGE) -> list[Vector]:
                type(self).embedded += len(texts)
                return super().embed_text(texts, role=role)

        cache = MemoryCache()
        old = VectorIndex(MemoryType.SEMANTIC, tmp_path, embedder=Counting(dimensions=32), cache=cache, dtype="f32")
        old.build(semantic_blocks, content)
        paid = Counting.embedded
        index = VectorIndex(MemoryType.SEMANTIC, tmp_path, embedder=Counting(dimensions=32), cache=cache)
        assert index.dtype == "f32"
        index.build(semantic_blocks[:-1], content)
        assert index.dtype == "f16"
        assert ",f16," in (index.model_tag or "")
        assert Counting.embedded == paid

    def test_only_precision_is_forgiven(self, semantic_blocks: list[SemanticBlock], content: MemoryContent) -> None:
        index = an_index()
        index.build(semantic_blocks, content)
        header, body = envelope.decode(index.dump())
        for changed in ({"revision": "other"}, {"dtype": "f8"}, {"prompts": "other"}):
            tag = replace(index._tag(), **changed).render()  # type: ignore[arg-type]
            data = envelope.encode(header.model_copy(update={"model_tag": tag}), {**body, "model_tag": tag})
            with pytest.raises(IndexModelMismatchError, match=next(iter(changed))):
                an_index().load(data)

    @pytest.mark.parametrize("damage", ["short", "future"])
    def test_a_layer_it_cannot_read_is_refused_and_not_misread(
        self, damage: str, semantic_blocks: list[SemanticBlock], content: MemoryContent
    ) -> None:
        """As the SDK's own error, which leaves the brain usable without this index."""
        index = an_index()
        index.build(semantic_blocks, content)
        header, body = envelope.decode(index.dump())
        if damage == "short":
            body["vectors"] = body["vectors"][:-1]
        else:
            header = header.model_copy(update={"body_version": 3})
        with pytest.raises(DistributionError):
            an_index().load(envelope.encode(header, body))


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_torch_threads_are_loaded_before_the_engine_on_macos(
    platform: str,
    semantic_blocks: list[SemanticBlock],
    content: MemoryContent,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the engine's OpenMP first, torch on the CPU ends the process with a segmentation fault."""
    runtime = tmp_path / "torch" / "lib" / "libomp.dylib"
    runtime.parent.mkdir(parents=True)
    runtime.touch()
    (tmp_path / "torch" / "__init__.py").touch()
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "torch", raising=False)
    loaded: list[str] = []
    monkeypatch.setattr("vitruvio.indices.vector.ctypes", SimpleNamespace(CDLL=loaded.append))
    monkeypatch.setattr("vitruvio.indices.vector.sys", SimpleNamespace(platform=platform, modules=sys.modules))

    VectorIndex(MemoryType.SEMANTIC, embedder=FakeEmbedder(dimensions=8)).build(semantic_blocks, content)

    assert loaded == ([str(runtime)] if platform == "darwin" else [])
    assert "torch" not in sys.modules
