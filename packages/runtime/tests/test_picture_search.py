"""Pictures are found by describing them, beside the text and never at its expense."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from vitruvio.embeddings import FakeEmbedder, ImageInput, ModelTag, Vector, registry
from vitruvio.indices import format as envelope
from vitruvio.indices.images import ImageSpace
from vitruvio.ingest.evidence import Evidence
from vitruvio.kernel import EmbedderSpec, ResolvedConfig, resolve
from vitruvio.runtime import BrainService
from vitruvio.runtime.indexset import indices_home

TEXT = EmbedderSpec(provider="fake", model="deterministic", dims=32)
EGG_CARTON, CAT = b"\x89PNG egg carton", b"\x89PNG cat"
DAMAGED = b"\x89PNG damaged"


class SeeingEmbedder(FakeEmbedder):
    """Puts a caption where its picture is, and everything else far from any picture."""

    PROVIDER = "seeing"
    relevance_floor = 0.9

    def __init__(self, spec: EmbedderSpec) -> None:
        captions = {"a box of eggs": EGG_CARTON, "a cat": CAT}
        super().__init__(spec.dims or 32, {text: hashlib.sha256(data).hexdigest() for text, data in captions.items()})

    @property
    def tag(self) -> ModelTag:
        return ModelTag(provider="seeing", model="pictures", revision="1", dimensions=self.dimensions)

    def embed_images(self, images: Sequence[ImageInput]) -> list[Vector]:
        if any(image.data == DAMAGED for image in images):
            raise ValueError("not a readable picture")
        return [self._vector(hashlib.sha256(image.data).hexdigest()) for image in images]


@pytest.fixture(autouse=True)
def seeing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(registry._REGISTRY, "seeing", SeeingEmbedder)


def _service(config: ResolvedConfig, vision: EmbedderSpec | None) -> BrainService:
    embedding = {"text": TEXT, **({"vision": vision} if vision else {})}
    return BrainService(
        config.model_copy(update={"project": config.project.model_copy(update={"embedding": embedding})})
    )


SEEING = EmbedderSpec(provider="seeing", model="pictures")


def _add(service: BrainService, data: bytes, media_type: str) -> str:
    evidence = Evidence.from_bytes(data, origin=f"test://{hashlib.sha256(data).hexdigest()}", media_type=media_type)
    return str(service.register(evidence)["block_id"])


def _found(service: BrainService, text: str, **options: Any) -> list[str]:
    return [match["block_id"] for match in service.search(text, **options)["matches"]]


def _model_tag(config: ResolvedConfig) -> str:
    header, _ = envelope.decode((indices_home(config) / "canonical.vector.vidx").read_bytes())
    return str(header.model_tag)


def test_a_picture_is_found_by_describing_it(config: ResolvedConfig) -> None:
    service = _service(config, SEEING)
    service.init()
    note = _add(service, b"Fourier wrote about heat.", "text/plain")
    eggs, cat = _add(service, EGG_CARTON, "image/png"), _add(service, CAT, "image/png")

    assert eggs in _found(service, "a box of eggs")[:2]
    assert cat not in _found(service, "a box of eggs")
    about_heat = _found(service, "Fourier heat")
    assert about_heat[0] == note
    assert not {eggs, cat} & set(about_heat), "nothing under the relevance floor is returned"
    assert eggs not in _found(service, "a box of eggs", mode="lexical")
    assert "|seeing/pictures" in _model_tag(service.config)


def test_a_brain_without_pictures_keeps_its_bytes(config: ResolvedConfig, tmp_path: Path) -> None:
    other = resolve(brain=tmp_path / "plain", actor_id="tester@example.com", require_layout=False)
    stored = []
    for service in (_service(config, SEEING), _service(other, None)):
        service.init()
        _add(service, b"Fourier wrote about heat.", "text/plain")
        service.index_build(force=True)
        assert "|" not in _model_tag(service.config)
        assert not any("ImageSearch" in str(step) for step in service.search("heat")["plan"]["operators"])
        stored.append(envelope.decode((indices_home(service.config) / "canonical.vector.vidx").read_bytes())[1])
    assert stored[0] == stored[1]


def test_a_damaged_picture_costs_only_its_own_vector(config: ResolvedConfig) -> None:
    service = _service(config, SEEING)
    service.init()
    damaged, eggs = _add(service, DAMAGED, "image/png"), _add(service, EGG_CARTON, "image/png")
    service.index_build(force=True)

    found = _found(service, "a box of eggs")
    assert eggs in found
    assert damaged not in found


def test_a_machine_without_the_model_keeps_the_pictures_and_says_so(config: ResolvedConfig) -> None:
    service = _service(config, SEEING)
    service.init()
    eggs = _add(service, EGG_CARTON, "image/png")
    service.index_build(force=True)
    tag = _model_tag(service.config)

    without = _service(config, None)
    note = _add(without, b"Fourier wrote about heat.", "text/plain")
    result = without.search("a box of eggs")
    assert eggs not in [match["block_id"] for match in result["matches"]]
    assert "embedder_unavailable" in [item["kind"] for item in result["plan"]["degradations"]]
    assert note in _found(without, "Fourier heat")
    without.index_build()
    assert _model_tag(without.config) == tag

    assert eggs in _found(_service(config, SEEING), "a box of eggs")


def test_a_forced_build_with_another_picture_model_embeds_them_again(config: ResolvedConfig) -> None:
    service = _service(config, SEEING)
    service.init()
    eggs = _add(service, EGG_CARTON, "image/png")
    service.index_build(force=True)

    wider = _service(config, EmbedderSpec(provider="seeing", model="pictures", dims=64))
    wider.index_build(force=True)
    assert "#d64" in _model_tag(wider.config).split("|")[1]
    assert eggs in _found(wider, "a box of eggs")


def test_pictures_survive_the_trip_through_a_layer_and_refuse_another_model() -> None:
    from types import SimpleNamespace

    from boltzmann.blocks.canonical import CanonicalBlock

    made = ImageSpace(SeeingEmbedder(SEEING), dtype="f16")
    block = CanonicalBlock.model_construct(blob="sha256:eggs", media_type="image/png")
    made.update([block], SimpleNamespace(get_bytes=lambda _blob: EGG_CARTON))
    held = made.dump()

    read = ImageSpace(SeeingEmbedder(SEEING), dtype="f16")
    read.load(held)
    assert read.available
    assert read.search("a box of eggs", 5) == made.search("a box of eggs", 5) != []

    other = ImageSpace(FakeEmbedder(64), dtype="f16")
    other.load(held)
    assert not other.available
    assert other.failure == "model_mismatch"
    assert other.dump()["vectors"] == held["vectors"]
