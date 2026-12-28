"""The local query runtime must not become the model used for published writes."""

from __future__ import annotations

from pathlib import Path

import pytest
from boltzmann.blocks.canonical import CanonicalBlock
from boltzmann.blocks.memory_type import MemoryType
from boltzmann.indices.base import IndexKind

from vitruvio.embeddings import FakeEmbedder
from vitruvio.indices import VectorIndex
from vitruvio.indices import format as envelope
from vitruvio.ingest.evidence import Evidence
from vitruvio.kernel import EmbedderSpec, ResolvedConfig, UsageError, remember_embedding_choice, resolve
from vitruvio.runtime import BrainService
from vitruvio.runtime.assembly import build_indices
from vitruvio.runtime.capability import Capability
from vitruvio.runtime.indexset import indices_home


def _configured(config: ResolvedConfig, spec: EmbedderSpec) -> ResolvedConfig:
    project = config.project.model_copy(update={"embedding": {"text": spec}})
    return config.model_copy(update={"project": project})


def _vector(config: ResolvedConfig, capability: Capability) -> VectorIndex:
    indices = build_indices(config, capability)
    assert indices is not None
    index = next(item for item in indices[MemoryType.SEMANTIC] if item.kind is IndexKind.VECTOR)
    assert isinstance(index, VectorIndex)
    return index


def _canonical_vector(service: BrainService) -> VectorIndex:
    brain = service.brain(Capability.RETRIEVE)
    return next(index for index in brain.indices[MemoryType.CANONICAL] if isinstance(index, VectorIndex))


def _register(service: BrainService, name: str) -> str:
    result = service.register(
        Evidence.from_bytes(f"# {name}\n\n{name} detail.".encode(), origin=f"test://{name}", media_type="text/markdown")
    )
    return str(result["block_id"])


def test_index_build_refreshes_and_publishes_the_shared_model_after_a_local_hashing_query(
    config: ResolvedConfig, tmp_path: Path
) -> None:
    configured = _configured(config, EmbedderSpec(provider="fake", model="deterministic", dims=32))
    service = BrainService(configured)
    service.init()
    _register(service, "Fourier")
    service.use_embedder("hashing", "bow")
    assert _canonical_vector(service).embedder.tag.is_fallback

    service.index_build(force=True)

    shared_path = indices_home(config) / "canonical.vector.vidx"
    header, _ = envelope.decode(shared_path.read_bytes())
    assert header.model_tag is not None
    assert header.model_tag.startswith("fake/deterministic")
    registry = tmp_path / "registry"
    registry.mkdir()
    service.push("demo/shared", tag="v1", local=registry)
    consumer = BrainService(resolve(brain=tmp_path / "consumer", actor_id="tester@example.com", require_layout=False))
    consumer.init()
    assert consumer.plan_pull("demo/shared", tag="v1", local=registry)["vector_models"]["canonical"] == header.model_tag


def test_local_fallback_refreshes_after_a_commit_without_overwriting_shared_vectors(config: ResolvedConfig) -> None:
    configured = _configured(config, EmbedderSpec(provider="fake", model="deterministic", dims=32))
    service = BrainService(configured)
    service.init()
    _register(service, "Fourier")
    service.use_embedder("hashing", "bow")
    first = _canonical_vector(service)
    first_root = first.bound_root
    assert first.population == 1
    _register(service, "Wavelets")
    canonical_path = indices_home(config) / "canonical.vector.vidx"
    shared = canonical_path.read_bytes()

    refreshed = _canonical_vector(service)

    assert refreshed.population == 2
    assert refreshed.bound_root != first_root
    assert refreshed.bound_root == str(service.brain(Capability.INSPECT).module(MemoryType.CANONICAL).root)
    assert canonical_path.read_bytes() == shared


def test_default_hashing_query_does_not_create_a_canonical_vector_sidecar(service: BrainService) -> None:
    _register(service, "Fourier")
    canonical = indices_home(service.config) / "canonical.vector.vidx"
    canonical.unlink(missing_ok=True)
    service.session.invalidate()

    service.search("Fourier")

    assert not canonical.exists()
    assert not list((indices_home(service.config) / "local").glob("**/*.vidx"))


def test_reindex_after_a_shared_model_change_replaces_the_canonical_sidecar(config: ResolvedConfig) -> None:
    first = BrainService(_configured(config, EmbedderSpec(provider="fake", model="deterministic", dims=32)))
    first.init()
    _register(first, "Fourier")
    first.index_build()
    second = BrainService(_configured(config, EmbedderSpec(provider="fake", model="deterministic", dims=64)))

    second.index_build(force=True)

    header, _ = envelope.decode((indices_home(config) / "canonical.vector.vidx").read_bytes())
    assert header.model_tag is not None
    assert "#d64," in header.model_tag


def test_query_migrates_a_legacy_travelling_layer_without_a_local_sidecar(
    config: ResolvedConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    from vitruvio.embeddings import FakeEmbedder
    from vitruvio.embeddings.registry import _REGISTRY

    class Legacy(FakeEmbedder):
        @property
        def tag(self):
            return replace(super().tag, provider="legacy", model="fake/deterministic")

    monkeypatch.setitem(_REGISTRY, "legacy-test", lambda spec: Legacy())
    producer = BrainService(_configured(config, EmbedderSpec(provider="legacy-test", model="fake/deterministic")))
    producer.init()
    _register(producer, "Fourier")
    producer.index_build()
    registry = tmp_path / "registry"
    registry.mkdir()
    producer.push("demo/legacy", tag="v1", local=registry)
    consumer_config = resolve(brain=tmp_path / "consumer", actor_id="tester@example.com", require_layout=False)
    consumer = BrainService(_configured(consumer_config, EmbedderSpec(provider="fake", model="deterministic", dims=32)))
    consumer.init()
    consumer.pull("demo/legacy", tag="v1", local=registry)
    brain = consumer.brain(Capability.INSPECT)
    reference = brain.snapshot().modules[MemoryType.CANONICAL]
    assert reference.index_digest is not None
    original = brain.store.get_bytes(reference.index_digest)
    assert not (indices_home(consumer.config) / "canonical.vector.vidx").exists()

    restored = _canonical_vector(consumer)

    assert restored.population == 1
    assert restored.queryable
    assert restored.path is not None
    assert restored.path.is_relative_to(indices_home(consumer.config) / "local")
    assert restored.path.exists()
    assert brain.store.get_bytes(reference.index_digest) == original


def test_local_hashing_choice_is_query_only(
    config: ResolvedConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    shared = EmbedderSpec(provider="fake", model="semantic-model", dims=32, revision="v1")
    configured = _configured(config, shared)
    remember_embedding_choice(config.brain, EmbedderSpec(provider="hashing", model="bow", dims=256))

    reader = _vector(configured, Capability.RETRIEVE)
    writer = _vector(configured, Capability.WRITE)

    assert reader.embedder.tag.provider == "hashing"
    assert reader.path is not None
    assert reader.path.is_relative_to(indices_home(config) / "local")
    assert writer.embedder.tag.provider == "fake"
    assert writer.path == indices_home(config) / "semantic.vector.vidx"


def test_unavailable_shared_model_gets_local_hashing_for_queries(
    config: ResolvedConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("VITRUVIO_OPENAI_API_KEY", raising=False)
    shared = EmbedderSpec(provider="openai", model="text-embedding-3-small", dims=1536, revision="v1")
    configured = _configured(config, shared)

    reader = _vector(configured, Capability.RETRIEVE)

    assert reader.embedder.tag.provider == "hashing"
    assert reader.path is not None
    assert reader.path.is_relative_to(indices_home(config) / "local")


def _in_precision(config: ResolvedConfig, dtype: str) -> ResolvedConfig:
    configured = _configured(config, EmbedderSpec(provider="fake", model="deterministic", dims=32))
    indices = [
        spec.model_copy(update={"dtype": dtype}) if spec.kind is IndexKind.VECTOR else spec
        for spec in configured.project.indices
    ]
    return configured.model_copy(update={"project": configured.project.model_copy(update={"index": indices})})


def test_a_version_pulled_in_another_precision_is_published_without_embedding_it_again(
    config: ResolvedConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    from vitruvio.embeddings.base import FakeEmbedder

    registry = tmp_path / "registry"
    registry.mkdir()
    author = BrainService(_in_precision(config, "f32"))
    author.init()
    _register(author, "Fourier")
    author.push("demo/shared", tag="v1", local=registry)
    here = resolve(brain=tmp_path / "copy", actor_id="tester@example.com", require_layout=False)
    copy = BrainService(_in_precision(here, "f32"))
    copy.init()
    copy.pull("demo/shared", tag="v1", local=registry)
    copy.index_build()
    copy = BrainService(_in_precision(here, "f16"))
    author = BrainService(_in_precision(config, "f16"))
    _register(author, "Wavelets")
    author.push("demo/shared", tag="v1", local=registry)
    copy.pull("demo/shared", tag="v1", local=registry)
    shutil.rmtree(copy.config.derived / "embeddings", ignore_errors=True)
    embedded: list[str] = []
    embed = FakeEmbedder.embed_text

    def counted(self: FakeEmbedder, texts: list[str], **options: object) -> object:
        embedded.extend(texts)
        return embed(self, texts, **options)  # type: ignore[arg-type]

    monkeypatch.setattr(FakeEmbedder, "embed_text", counted)

    indices = BrainService(copy.config).brain(Capability.WRITE).indices[MemoryType.CANONICAL]
    vector = next(index for index in indices if isinstance(index, VectorIndex))
    assert vector.dtype == "f16"
    assert vector.population == 2
    BrainService(copy.config).push("demo/shared", tag="v2", local=registry)
    assert embedded == []


def test_modules_in_two_precisions_are_one_model(config: ResolvedConfig) -> None:
    old = BrainService(_in_precision(config, "f32"))
    old.init()
    source = [_register(old, f"Fourier {number}") for number in range(60)][-1]
    old.index_build()
    new = _in_precision(config, "f16")
    planner = new.project.planner.model_copy(update={"objective_lambda": 0.0})
    service = BrainService(new.model_copy(update={"project": new.project.model_copy(update={"planner": planner})}))
    task = service.define_task(source, allowed=["semantic"])
    payload = {"kind": "concept", "label": "Fourier", "statement": "Periodic decomposition."}
    candidate = {"memory_type": "semantic", "payload": payload, "evidence": [source], "locator": "lines:1-3"}
    service.commit_candidates({"candidates": [candidate]}, task)
    stored = {ref.embedding_model for ref in service.brain(Capability.INSPECT).snapshot().modules.values()} - {None}
    assert {str(tag).split(",")[1] for tag in stored} == {"f16", "f32"}

    plan = service.search("Fourier", mode="semantic", memory_types=["canonical"])["plan"]
    assert [tag.split(",")[1] for tag in plan["used_embeddings"]] == ["f32"]
    assert "embedding_fallback" not in {item["kind"] for item in plan["degradations"]}


def test_reading_the_history_opens_no_module(config: ResolvedConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    from boltzmann.brain import Brain

    from vitruvio.runtime.indexset import adopt_published_precision

    service = BrainService(_in_precision(config, "f16"))
    service.init()
    _register(service, "Fourier")
    opened: list[object] = []
    module = Brain.module

    def counted(self: Brain, kind: MemoryType) -> object:
        opened.append(kind)
        return module(self, kind)

    # The SDK itself reads every module of a brain opened for writing, so only this step is counted there.
    writable = BrainService(service.config).brain(Capability.WRITE)
    monkeypatch.setattr(Brain, "module", counted)
    BrainService(service.config).brain(Capability.INSPECT)
    adopt_published_precision(writable)
    assert opened == [], "a whole composition is read only to replace vectors in another precision"


@pytest.mark.parametrize("damage", ["later format", "short", "rows"])
def test_vectors_that_cannot_be_read_leave_the_rest_searchable(
    config: ResolvedConfig, damage: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = BrainService(_in_precision(config, "f16"))
    service.init()
    _register(service, "Fourier")
    decode = envelope.decode

    def damaged(data: bytes) -> object:
        header, body = decode(data)
        if header.kind != "vector":
            return header, body
        if damage == "rows":
            rows = body["rows"]
            unreadable = {key: [] for key in rows} if isinstance(rows, dict) else [[99, "text", 0, None]]
            return header, body | {"rows": unreadable}
        if damage == "short":
            vectors = body["vectors"]
            # Full precision keeps the first format, one entry per vector. The others are one run of bytes.
            return header, body | {"vectors": {} if isinstance(vectors, dict) else vectors[:-1]}
        return header.model_copy(update={"body_version": 3}), body

    monkeypatch.setattr(envelope, "decode", damaged)
    reader = BrainService(service.config)
    assert reader.search("Fourier")["matches"]
    writer = BrainService(_in_precision(config, "f32"))
    _register(writer, "Wavelets")
    assert len(writer.search("detail")["matches"]) == 2


@pytest.mark.parametrize("semantic", [True, False])
def test_a_small_brain_uses_the_vectors_that_carry_meaning(
    config: ResolvedConfig, semantic: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scan of a few blocks is cheaper than one embedding, and it cannot find an answer that shares no word."""
    if semantic:
        monkeypatch.setattr("vitruvio.embeddings.FakeEmbedder.PROVIDER", "example")
    service = BrainService(_configured(config, EmbedderSpec(provider="fake", model="deterministic", dims=32)))
    service.init()
    _register(service, "Fourier")
    _register(service, "Wavelets")

    found = service.search("something worded otherwise")
    consulted = {name for names in found["plan"]["indices_consulted"].values() for name in names}
    assert ("vector" in consulted) is semantic
    assert bool(found["matches"]) is semantic
    asked = service.search("something worded otherwise", mode="semantic")
    assert "vector" in asked["plan"]["indices_consulted"]["canonical"], "semantic mode asks for vectors by name"
    lexical = service.search("Fourier detail", mode="lexical")
    assert "vector" not in lexical["plan"]["indices_consulted"].get("canonical", [])
    assert "inverted" in lexical["plan"]["indices_consulted"].get("canonical", []), "not a scan of every block"
    assert lexical["matches"]


def test_part_of_a_word_is_still_found_when_no_index_matches(service: BrainService) -> None:
    """An index matches whole words. An empty answer from a small brain has to mean that nothing is there."""
    _register(service, "Fourier")
    _register(service, "Wavelets")

    found = service.search("avelet")

    assert len(found["matches"]) == 1
    assert "matched_parts_of_words" in {item["kind"] for item in found["plan"]["degradations"]}
    assert "matched_parts_of_words" not in {item["kind"] for item in service.search("wavelets")["plan"]["degradations"]}
    assert service.search("zzzz")["matches"] == []


def test_a_module_without_an_index_is_still_searched(config: ResolvedConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Vectors in one module say nothing about another one that has none."""
    monkeypatch.setattr("vitruvio.embeddings.FakeEmbedder.PROVIDER", "example")
    configured = _configured(config, EmbedderSpec(provider="fake", model="deterministic", dims=32))
    ranking = {IndexKind.INVERTED, IndexKind.VECTOR}
    kept = [
        spec
        for spec in configured.project.indices
        if spec.memory_type is MemoryType.SEMANTIC or spec.kind not in ranking
    ]
    service = BrainService(
        configured.model_copy(update={"project": configured.project.model_copy(update={"index": kept})})
    )
    service.init()
    source = _register(service, "Tides")
    payload = {"kind": "concept", "label": "Fourier", "statement": "Periodic decomposition."}
    candidate = {"memory_type": "semantic", "payload": payload, "evidence": [source], "locator": "lines:1-3"}
    service.commit_candidates({"candidates": [candidate]}, service.define_task(source, allowed=["semantic"]))

    found = service.search("tides detail")

    assert source in {match["block_id"] for match in found["matches"]}


def test_a_fallback_that_finds_nothing_keeps_the_plan_that_ran(
    config: ResolvedConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vitruvio.planner.execute import Executor

    monkeypatch.setattr("vitruvio.embeddings.FakeEmbedder.PROVIDER", "example")
    service = BrainService(_configured(config, EmbedderSpec(provider="fake", model="deterministic", dims=32)))
    service.init()
    _register(service, "Fourier")
    absent = "sha256:" + "0" * 64
    plan = service.search("Fourier", mode="semantic", evidence=[absent])["plan"]
    assert plan["used_embeddings"], "the vectors were asked, and matched nothing"
    assert "embedding_fallback" not in {item["kind"] for item in plan["degradations"]}

    ran: list[object] = []
    run = Executor.run

    def counted(self: Executor, plan: object) -> object:
        ran.append(plan)
        return run(self, plan)  # type: ignore[arg-type]

    monkeypatch.setattr(Executor, "run", counted)
    assert service.search("Fourier", subject="unknown")["matches"] == []
    assert len(ran) == 1, "an index already showed that the filter admits nothing"


FRENCH = "Le phare fut allumé en 1850 par un vieux marin"


@pytest.mark.parametrize(
    ("text", "ignored"),
    [
        ("when was the lighthouse of the harbour lit", "the query is in 'en' and the brain in 'es'"),
        ("what is the repair for the broken pump", "the query is in 'en' and the brain in 'es'"),
        (FRENCH, None),
        ("Qui est le client de la facture", None),
        ("Quais foram as causas do incêndio", None),
        ("quante persone vivono in Italia", None),
        ("cuando se encendió el faro del puerto", None),
        ("cómo se arregla el ascensor averiado del ayuntamiento", None),
        ("Faro Querandí", None),
        ("The Beatles", None),
        ("The Old Man and the Sea", None),
        ("quién escribió The Old Man and the Sea", None),
        ("warum gibt es keinen Strom", None),
    ],
)
def test_words_are_ignored_only_where_the_brain_does_not_use_them(
    config: ResolvedConfig, monkeypatch: pytest.MonkeyPatch, text: str, ignored: str | None
) -> None:
    """Rank fusion rewards any second opinion, so one accidental word outranked the passage found by meaning."""
    monkeypatch.setattr("vitruvio.embeddings.FakeEmbedder.PROVIDER", "example")
    service = BrainService(_configured(config, EmbedderSpec(provider="fake", model="deterministic", dims=32)))
    service.init()
    for body in (
        "El faro del puerto se encendió en 1850 para que los barcos no se perdieran.",
        "El guardián vivía en la torre con su familia y la cuidaba todas las noches.",
        "The Beatles es el nombre de una banda que nunca tocó en el puerto.",
        "The Old Man and the Sea es una novela que se desarrolla en el mar.",
        "El código E4032 aparece cuando la bomba de agua se queda sin presión.",
    ):
        service.register(Evidence.from_bytes(body.encode(), origin=f"test://{body[:9]}", media_type="text/markdown"))

    explanation = service.explain(text)
    reasons = [item["detail"] for item in explanation["degradations"] if item["kind"] == "words_ignored"]

    assert len(reasons) == (ignored is not None)
    assert not ignored or ignored in reasons[0]
    # What the caller of a search sees.
    found = service.search(text)
    assert [item["detail"] for item in found["plan"]["degradations"] if item["kind"] == "words_ignored"] == reasons


def test_words_still_rank_when_the_vectors_cannot_answer(
    config: ResolvedConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("vitruvio.embeddings.FakeEmbedder.PROVIDER", "example")
    service = BrainService(_configured(config, EmbedderSpec(provider="fake", model="deterministic", dims=32)))
    service.init()
    service.register(
        Evidence.from_bytes(
            "El faro Querandí se encendió para que los barcos no se perdieran.".encode(),
            origin="test://faro",
            media_type="text/markdown",
        )
    )

    def unavailable(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("the model is offline")

    service.search("anything")
    monkeypatch.setattr(VectorIndex, "lookup", unavailable)

    found = service.search("when was the Querandí lighthouse lit")

    kinds = {item["kind"] for item in found["plan"]["degradations"]}
    assert {"words_ignored", "embedder_unavailable"} <= kinds
    assert [match["score"] for match in found["matches"]] == ["1.00"]


def test_words_order_what_a_filter_leaves_of_a_question_in_another_language(
    config: ResolvedConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The vectors found something, and the filter removed it. What is left still has a best match."""
    monkeypatch.setattr("vitruvio.embeddings.FakeEmbedder.PROVIDER", "example")
    service = BrainService(_configured(config, EmbedderSpec(provider="fake", model="deterministic", dims=32)))
    service.init()
    sources = [_register(service, name) for name in ("Uno", "Dos")]

    def commit(source: str, texts: list[str]) -> None:
        candidates = [
            {
                "memory_type": "semantic",
                "payload": {"kind": "fact", "label": f"{source[7:11]} {number}", "statement": text},
                "evidence": [source],
                "locator": "lines:1-1",
            }
            for number, text in enumerate(texts)
        ]
        service.commit_candidates({"candidates": candidates}, service.define_task(source, allowed=["semantic"]))

    commit(sources[0], [f"El barco número {n} de la flota se hundió en el puerto." for n in range(200)])
    commit(sources[1], ["El faro Querandí se encendió en 1922.", *(f"Lugar {n} de la costa, 1922." for n in range(5))])

    found = service.search(
        "when was the Querandí lighthouse lit in 1922", evidence=[sources[1]], memory_types=["semantic"], limit=2
    )

    assert "words_ignored" in {item["kind"] for item in found["plan"]["degradations"]}
    assert "recall_floor_lowered" not in {item["kind"] for item in found["plan"]["degradations"]}
    assert "Querandí" in str(found["matches"][0]["content"])


def test_relations_are_not_followed_from_a_word_match_that_does_not_vote() -> None:
    from vitruvio.planner import fusion
    from vitruvio.planner.execute import seeds_for

    candidates: dict[str, fusion.Candidate] = {}
    fusion.accumulate(candidates, "TermScan", [("word", 1.0), ("both", 0.5)], named=())
    assert seeds_for(candidates.values()) == ("word", "both"), "nothing else was found"

    fusion.accumulate(candidates, "BruteVector", [("both", 0.9), ("meaning", 0.8)])
    assert seeds_for(candidates.values()) == ("both", "meaning")

    fusion.accumulate(candidates, "TermScan", [("named", 1.0)], named={"named"})
    assert seeds_for(candidates.values()) == ("both", "meaning", "named")


SPANISH_BRAIN = [f"El barco número {n} de la flota se hundió en el puerto con su carga." for n in range(40)]
ENGLISH_BRAIN = [f"The ship with number {n} sank in the harbour and was lost with its cargo." for n in range(40)]
PORTUGUESE_BRAIN = [f"O navio número {n} da frota afundou no porto com a sua carga e as velas." for n in range(40)]


@pytest.mark.parametrize(
    ("brain", "answer", "question"),
    [
        (SPANISH_BRAIN, "Para BK-27 hay que pedir la pieza al taller.", "what is the replacement for BK-27"),
        (SPANISH_BRAIN, "El 4012 indica que falta agua en la caldera.", "what is the meaning of 4012 on the display"),
        (SPANISH_BRAIN, "El E4032 indica que falta agua en la caldera.", "what is the repair for the broken E4032"),
        (SPANISH_BRAIN, "La novela The Old Man and the Sea es de 1952.", "quién escribió The Old Man and the Sea"),
        (SPANISH_BRAIN, "El faro Querandí se encendió con su lente.", "when was the Querandí lighthouse lit"),
        (ENGLISH_BRAIN, "Francisco de la Vega can be reached at the desk.", "cuál es el teléfono de Francisco Vega"),
        (ENGLISH_BRAIN, "Francisco de la Vega can be reached at the desk.", "Francisco de la Vega phone"),
        (
            [*ENGLISH_BRAIN, *(f"Juan de la Vega and Ana Cruz sailed on ship {n}." for n in range(4))],
            "Juan de la Cruz can be reached at the desk.",
            "cuál es el teléfono de Juan de la Cruz",
        ),
        (
            [
                *SPANISH_BRAIN,
                *(f"La isla Good tiene un muelle Bad y un faro Ugly, dice el mapa {n}." for n in range(4)),
            ],
            "La película The Good, the Bad and the Ugly es de 1966.",
            "quién dirigió The Good, the Bad and the Ugly",
        ),
        (PORTUGUESE_BRAIN, "As causas do incêndio foram elétricas.", "Quais foram as causas do incêndio"),
    ],
)
def test_a_code_a_title_or_a_name_is_found_from_any_language(
    config: ResolvedConfig, monkeypatch: pytest.MonkeyPatch, brain: list[str], answer: str, question: str
) -> None:
    monkeypatch.setattr("vitruvio.embeddings.FakeEmbedder.PROVIDER", "example")
    service = BrainService(_configured(config, EmbedderSpec(provider="fake", model="deterministic", dims=32)))
    service.init()
    source = _register(service, "Uno")
    task = service.define_task(source, allowed=["semantic"])
    service.commit_candidates(
        {
            "candidates": [
                {
                    "memory_type": "semantic",
                    "payload": {"kind": "fact", "label": f"{number}", "statement": text},
                    "evidence": [source],
                    "locator": "lines:1-1",
                }
                for number, text in enumerate([*brain, answer])
            ]
        },
        task,
    )
    # This embedder orders blocks at random. Every block has to be ranked for the word match to decide.
    found = service.search(question, memory_types=["semantic"], limit=len(brain) + 1)["matches"]
    assert answer in str(found[0]["content"])


def test_a_superseded_block_does_not_count_as_holding_a_name(service: BrainService) -> None:
    from vitruvio.indices import InvertedIndex

    old, new, other = (_register(service, name) for name in ("El faro Querandí", "El nuevo faro Querandí", "El puerto"))
    module = service.brain(Capability.RETRIEVE).module(MemoryType.CANONICAL)
    (index,) = (item for item in module.indices.values() if isinstance(item, InvertedIndex))
    assert index.identified("when was the Querandí lit") == set()
    assert index.identified("when was the Querandí lit", hidden=[old]) == {new}
    assert other not in index.identified("the Querandí", hidden=[old])


def test_a_corrected_fact_is_still_found_by_its_name(config: ResolvedConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("vitruvio.embeddings.FakeEmbedder.PROVIDER", "example")
    service = BrainService(_configured(config, EmbedderSpec(provider="fake", model="deterministic", dims=32)))
    service.init()
    for number in range(20):
        service.register(
            Evidence.from_bytes(
                f"El barco número {number} de la flota se hundió en el puerto con su carga.".encode(),
                origin=f"test://{number}",
                media_type="text/markdown",
            )
        )

    def evidence(year: int) -> Evidence:
        body = f"El faro Querandí se encendió en {year} con su lente."
        return Evidence.from_bytes(body.encode(), origin=f"test://faro-{year}", media_type="text/markdown")

    old = str(service.register(evidence(1921))["block_id"])
    new = str(service.replace(evidence(1922), supersedes=old)["block_id"])

    found = service.search("when was the Querandí lighthouse lit", memory_types=["canonical"], limit=30)
    assert "words_ignored" in {item["kind"] for item in found["plan"]["degradations"]}
    assert found["matches"][0]["block_id"] == new


def test_a_match_says_which_part_of_a_long_document_answers(
    config: ResolvedConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vitruvio.indices import VectorQuery
    from vitruvio.indices.vector import chunk

    monkeypatch.setattr("vitruvio.embeddings.FakeEmbedder.PROVIDER", "example")
    service = BrainService(_configured(config, EmbedderSpec(provider="fake", model="deterministic", dims=32)))
    service.init()
    paragraphs = [
        f"Paragraph {n} is about subject{n}. " + f"It says a little more on topic{n}. " * 20 for n in range(9)
    ]
    # The source and the text that is searched differ: line endings and outer blank lines are normalized away.
    body = "\r\n\r\n".join(["", "# Long", *paragraphs, ""])
    identity = str(
        service.register(Evidence.from_bytes(body.encode(), origin="test://long", media_type="text/markdown"))[
            "block_id"
        ]
    )
    module = service.brain(Capability.RETRIEVE).module(MemoryType.CANONICAL)
    block = next(module.get(item) for item in module.block_ids if str(item) == identity)
    assert isinstance(block, CanonicalBlock)
    assert block.normalized_view is not None
    view = module.store.get_bytes(block.normalized_view.blob).decode().strip()
    pieces = chunk(view)
    assert len(pieces) > 2

    # These vectors only recognise a text they have seen, so ask with one whole chunk.
    _, wanted, _ = pieces[2]
    (index,) = (item for item in module.indices.values() if isinstance(item, VectorIndex))
    assert index.lookup(VectorQuery(text=wanted), 1)[0][1] == pytest.approx(1.0, abs=1e-3)
    (match,) = service.search(wanted)["matches"]

    span = match["span"]
    assert view[span["start"] : span["end"]] == span["excerpt"]
    assert span["excerpt"].strip() == wanted


def test_a_match_found_by_words_alone_carries_no_span(service: BrainService) -> None:
    _register(service, "Fourier")

    (match,) = service.search("Fourier")["matches"]

    assert "span" not in match


def test_verify_reports_how_far_the_runtime_lands_from_the_stored_vectors(
    config: ResolvedConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("vitruvio.embeddings.FakeEmbedder.PROVIDER", "example")
    monkeypatch.setattr(FakeEmbedder, "precision", "bf16", raising=False)
    configured = _configured(config, EmbedderSpec(provider="fake", model="deterministic", dims=32))
    service = BrainService(configured)
    service.init()
    _register(service, "Fourier")
    _register(service, "Laplace")

    assert service.index_verify()["samples"] == []
    (row,) = service.index_verify(sample=5)["samples"]
    assert (row["passages"], row["agrees"]) == (2, True)
    assert (row["built_in"], row["queried_in"]) == ("bf16", "bf16")
    assert row["min"] == pytest.approx(1.0, abs=1e-3)

    monkeypatch.delattr(FakeEmbedder, "precision")
    original = FakeEmbedder._vector
    monkeypatch.setattr(FakeEmbedder, "_vector", lambda self, seed: original(self, "other weights:" + seed))
    (row,) = BrainService(configured).index_verify(sample=1)["samples"]
    assert (row["passages"], row["agrees"]) == (1, False)
    assert (row["built_in"], row["queried_in"]) == ("bf16", None)

    with pytest.raises(UsageError):
        service.index_verify(sample=-1)


def test_verify_does_not_compare_hashed_words_with_themselves(
    config: ResolvedConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("vitruvio.embeddings.FakeEmbedder.PROVIDER", "example")
    configured = _configured(config, EmbedderSpec(provider="fake", model="deterministic", dims=32))
    service = BrainService(configured)
    service.init()
    _register(service, "Fourier")
    monkeypatch.setattr(FakeEmbedder, "available", False)

    (row,) = BrainService(configured).index_verify(sample=5)["samples"]

    assert (row["agrees"], row["passages"], row["mean"]) == (None, 0, None)
    assert "no model" in row["detail"]

    monkeypatch.undo()
    monkeypatch.setattr("vitruvio.embeddings.FakeEmbedder.PROVIDER", "example")
    other = _configured(config, EmbedderSpec(provider="fake", model="deterministic", dims=16))
    (row,) = BrainService(other).index_verify(sample=5)["samples"]
    assert (row["agrees"], row["detail"]) == (None, "there are no vectors of the model this machine queries with")


def test_every_view_checks_stored_passages_as_a_search_does(
    config: ResolvedConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vitruvio.indices.vector import REFERENCE_TEXTS

    monkeypatch.setattr("vitruvio.embeddings.FakeEmbedder.PROVIDER", "example")
    configured = _configured(config, EmbedderSpec(provider="fake", model="deterministic", dims=32))
    service = BrainService(configured)
    service.init()
    _register(service, "Fourier")

    def turned(vector: tuple[float, ...], sine: float) -> tuple[float, ...]:
        across = [part for a, b in zip(vector[::2], vector[1::2], strict=True) for part in (-b, a)]
        return tuple((1 - sine**2) ** 0.5 * a + sine * b for a, b in zip(vector, across, strict=True))

    # Close on the reference texts, and far on real ones.
    embed = FakeEmbedder.embed_text
    monkeypatch.setattr(
        FakeEmbedder,
        "embed_text",
        lambda self, texts, **options: [
            turned(vector, 0.05 if text in REFERENCE_TEXTS else 0.5)
            for text, vector in zip(texts, embed(self, texts, **options), strict=True)
        ],
    )

    opened = BrainService(configured)
    kinds = {item["kind"] for item in opened.search("Fourier")["plan"]["degradations"]}
    assert "model_mismatch" in kinds
    for listed in (opened.index_verify()["capabilities"], opened.index_list()["indices"]):
        (state,) = {row["state"] for row in listed if row["kind"] == "vector" and row["memory_type"] == "canonical"}
        assert state == "model_mismatch"


def test_verify_accepts_a_module_with_no_text_to_embed(config: ResolvedConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("vitruvio.embeddings.FakeEmbedder.PROVIDER", "example")
    configured = _configured(config, EmbedderSpec(provider="fake", model="deterministic", dims=32))
    service = BrainService(configured)
    service.init()
    service.register(Evidence.from_bytes(b"\x89PNG\r\n\x1a\n", origin="test://dot.png", media_type="image/png"))

    assert BrainService(configured).index_verify(sample=5)["samples"] == []


def test_a_local_runtime_of_the_shared_model_inherits_its_prompt(config: ResolvedConfig) -> None:
    """Otherwise the tag would differ from the shared one, and the vectors of the brain would be ignored."""
    shared = EmbedderSpec(provider="ollama", model="qwen/small", dims=32, prompt="qwen3-retrieval-v1")
    service = BrainService(_configured(config, shared))
    service.init()

    service.use_embedder("openai-compatible", "qwen/small", base_url="http://localhost:9/v1")

    assert service.config.text_embedder.provider == "openai-compatible"
    assert service.config.text_embedder.prompt == "qwen3-retrieval-v1"
