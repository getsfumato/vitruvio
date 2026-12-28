"""Pictures are found by describing them, beside the text and never at its expense."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from vitruvio.embeddings import (
    EmbedderUnavailableError,
    FakeEmbedder,
    ImageInput,
    ModelTag,
    TextRole,
    Vector,
    registry,
)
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
    calls = 0
    memory_free = True

    def __init__(self, spec: EmbedderSpec) -> None:
        self.broken = spec.model == "broken"
        captions = {"a box of eggs": EGG_CARTON, "a cat": CAT}
        super().__init__(spec.dims or 32, {text: hashlib.sha256(data).hexdigest() for text, data in captions.items()})

    @property
    def tag(self) -> ModelTag:
        model = "broken" if self.broken else "pictures"
        return ModelTag(provider="seeing", model=model, revision="1", dimensions=self.dimensions)

    def embed_text(self, texts: Sequence[str], *, role: TextRole = TextRole.PASSAGE) -> list[Vector]:
        type(self).calls += 1
        if not self.memory_free:
            raise RuntimeError("out of memory")
        return super().embed_text(texts, role=role)

    def embed_images(self, images: Sequence[ImageInput]) -> list[Vector]:
        type(self).calls += 1
        if self.broken:
            raise EmbedderUnavailableError("the weights do not load")
        if not self.memory_free:
            raise RuntimeError("out of memory")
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


def test_a_drawing_found_by_its_words_is_text(config: ResolvedConfig) -> None:
    """Otherwise the scan for parts of words runs as well, and wheat takes the place of heat."""
    service = _service(config, None)
    service.init()
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"><text>heat exchanger inlet valve</text></svg>'
    drawing = _add(service, svg, "image/svg+xml")
    for number in range(4):
        _add(service, f"The wheat harvest of field {number}.".encode(), "text/plain")

    assert _found(service, "heat", limit=3) == [drawing]


def test_a_brain_of_pictures_alone_fills_the_answer(config: ResolvedConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(SeeingEmbedder, "relevance_floor", -1.0)
    service = _service(config, SEEING)
    service.init()
    for number in range(8):
        _add(service, b"\x89PNG %d" % number, "image/png")

    assert len(_found(service, "a box of eggs", limit=6)) == 6
    _add(service, b"Fourier wrote about heat.", "text/plain")
    assert len(_found(service, "a box of eggs", limit=6)) <= 4


@pytest.mark.parametrize("vision", [None, EmbedderSpec(provider="seeing", model="broken")])
def test_a_model_that_cannot_run_never_costs_the_vectors_held(
    config: ResolvedConfig, vision: EmbedderSpec | None
) -> None:
    service = _service(config, SEEING)
    service.init()
    eggs = _add(service, EGG_CARTON, "image/png")
    service.index_build(force=True)
    tag = _model_tag(service.config)

    other = _service(config, vision)
    _add(other, b"Fourier wrote about heat.", "text/plain")
    assert _model_tag(other.config) == tag
    other.index_build(force=True)
    assert _model_tag(other.config) == tag
    assert eggs in _found(_service(config, SEEING), "a box of eggs")


def test_a_removed_picture_takes_its_vector_along() -> None:
    from types import SimpleNamespace

    from boltzmann.blocks.canonical import CanonicalBlock

    space = ImageSpace(SeeingEmbedder(SEEING), dtype="f16")
    block = CanonicalBlock.model_construct(blob="sha256:eggs", media_type="image/png")
    content = SimpleNamespace(get_bytes=lambda _blob: EGG_CARTON)
    assert space.update([block], content)
    assert not space.update([block], content)
    assert space.update([], content)
    assert not space.rows


def test_the_picture_model_runs_only_when_it_is_needed(config: ResolvedConfig) -> None:
    service = _service(config, SEEING)
    service.init()
    _add(service, EGG_CARTON, "image/png")
    _add(service, DAMAGED, "image/png")

    again = _service(config, SEEING)
    SeeingEmbedder.calls = 0
    _add(again, b"Fourier wrote about heat.", "text/plain")
    again.search("heat", mode="lexical", diagnostics=True)
    again.search("heat", memory_types=["semantic"])
    assert SeeingEmbedder.calls == 0, "a damaged picture is tried once, and words need no picture model"
    again.search("a box of eggs")
    assert SeeingEmbedder.calls > 0


def test_an_error_that_passes_costs_nothing(config: ResolvedConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    service = _service(config, SEEING)
    service.init()
    note = _add(service, b"Fourier wrote about heat.", "text/plain")
    eggs = _add(service, EGG_CARTON, "image/png")

    monkeypatch.setattr(SeeingEmbedder, "memory_free", False)
    cat = _add(service, CAT, "image/png")
    wider = _service(config, EmbedderSpec(provider="seeing", model="pictures", dims=64))
    wider.index_build()
    assert note in _found(_service(config, SEEING), "Fourier heat"), "text is searched without the pictures"

    monkeypatch.setattr(SeeingEmbedder, "memory_free", True)
    later = _service(config, SEEING)
    assert eggs in _found(later, "a box of eggs")
    later.index_build()
    assert cat in _found(later, "a cat"), "a picture is unreadable only when it is the picture that fails"


def test_another_text_model_keeps_the_pictures_where_theirs_cannot_run(config: ResolvedConfig) -> None:
    service = _service(config, SEEING)
    service.init()
    eggs = _add(service, EGG_CARTON, "image/png")
    _add(service, b"Fourier wrote about heat.", "text/plain")
    service.index_build(force=True)

    spec = EmbedderSpec(provider="fake", model="deterministic", dims=48)
    for vision, force in ((None, True), (SEEING, False)):
        embedding = {"text": spec, **({"vision": vision} if vision else {})}
        project = config.project.model_copy(update={"embedding": embedding})
        other = BrainService(config.model_copy(update={"project": project}))
        if force:
            other.index_build(force=True)
        assert "|seeing/pictures" in _model_tag(other.config)
    assert eggs in _found(other, "a box of eggs")


def test_a_model_that_keeps_failing_is_not_tried_for_every_picture(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from boltzmann.blocks.canonical import CanonicalBlock

    data = {f"sha256:{n}": b"\x89PNG %d" % n for n in range(40)}
    blocks = [CanonicalBlock.model_construct(blob=blob, media_type="image/png", origin=blob) for blob in data]
    content = SimpleNamespace(get_bytes=lambda blob: data[str(blob)])
    space = ImageSpace(SeeingEmbedder(SEEING), dtype="f16")
    space.update(blocks, content)
    assert len(space.rows) == 40

    real = SeeingEmbedder.embed_images

    def after_the_first_batch(self: SeeingEmbedder, images: Sequence[ImageInput]) -> list[Vector]:
        if SeeingEmbedder.calls:
            SeeingEmbedder.calls += 1
            raise RuntimeError("out of memory")
        return real(self, images)

    monkeypatch.setattr(SeeingEmbedder, "embed_images", after_the_first_batch)
    SeeingEmbedder.calls = 0
    space.update([], content)
    space.update(blocks, content)
    assert SeeingEmbedder.calls < 8
    assert len(space.rows) == 40, "a rebuild that stops halfway keeps the rest"
