"""One query over a brain with a podcast returns the audio, the moment, and what was said to exist there."""

from __future__ import annotations

from typing import Any

import pytest

from vitruvio.ingest.evidence import Evidence
from vitruvio.kernel import UsageError
from vitruvio.runtime import BrainService
from vitruvio.runtime.related_results import same_part


def _commit(service: BrainService, source: str, rows: list[tuple[str, str, str | None]]) -> dict[str, str]:
    """Commit semantic blocks as (kind, label, locator), and return their identities by label."""
    service.commit_candidates(
        {
            "candidates": [
                {
                    "memory_type": "semantic",
                    "payload": {"kind": kind, "label": label, "statement": f"{label} is mentioned."},
                    "evidence": [source],
                    "confidence": "0.9",
                    **({"locator": locator} if locator else {}),
                }
                for kind, label, locator in rows
            ]
        },
        service.define_task(source, allowed=["semantic"]),
    )
    return {row["title"]: row["block_id"] for row in service.blocks("semantic")["rows"]}


@pytest.fixture
def podcast(service: BrainService) -> dict[str, str]:
    audio = service.register(Evidence.from_bytes(b"ID3 audio", origin="test:podcast", media_type="audio/mpeg"))
    note = service.register(Evidence.from_bytes(b"Orbits of comets.", origin="test:note", media_type="text/plain"))
    _commit(service, note["block_id"], [("fact", "Comet orbits", "lines:1-1"), ("concept", "Halley", "lines:1-1")])
    return {
        "audio": audio["block_id"],
        **_commit(
            service,
            audio["block_id"],
            [
                ("fact", "The heat equation was solved", "t=60,90"),
                ("concept", "Fourier", "t=62,64&speaker=A"),
                ("relation", "Fourier wrote to Laplace", "t=85,95"),
                ("concept", "Napoleon", "t=300,310"),
                ("concept", "Unplaced", None),
            ],
        ),
    }


def _match(result: Any, block_id: str) -> dict[str, Any]:
    return next(match for match in result["matches"] if match["block_id"] == block_id)


def test_one_query_returns_the_audio_the_moment_and_what_is_there(
    service: BrainService, podcast: dict[str, str]
) -> None:
    result = service.search("heat equation", include_media=True, include_entities=True, include_relations=True)
    match = _match(result, podcast["The heat equation was solved"])

    (media,) = match["media"]
    assert (media["block_id"], media["media_type"], media["fragment"]) == (podcast["audio"], "audio/mpeg", "#t=60,90")
    assert media["blob"].startswith("sha256:")
    assert [(item["label"], item["locator"]) for item in match["entities"]] == [("Fourier", "t=62,64&speaker=A")]
    assert [item["block_id"] for item in match["relations"]] == [podcast["Fourier wrote to Laplace"]]


def test_a_match_on_the_source_itself_brings_everything_taken_from_it(
    service: BrainService, podcast: dict[str, str]
) -> None:
    match = _match(service.search(podcast["audio"], include_entities=True), podcast["audio"])
    assert {item["label"] for item in match["entities"]} == {"Fourier", "Napoleon", "Unplaced"}
    assert "relations" not in match


def test_a_plain_query_has_none_of_it(service: BrainService, podcast: dict[str, str]) -> None:
    for match in service.search("heat equation")["matches"]:
        assert not {"media", "entities", "relations"} & set(match)


@pytest.mark.parametrize("filters", [{"modalities": ["audio"]}, {"media_types": ["audio/mpeg; codecs=mp3"]}])
def test_the_media_filters_keep_a_source_and_what_cites_it(
    filters: dict[str, Any], service: BrainService, podcast: dict[str, str]
) -> None:
    everything = {match["block_id"] for match in service.search("mentioned orbits", limit=50)["matches"]}
    assert podcast["Halley"] in everything
    found = {match["block_id"] for match in service.search("mentioned orbits", limit=50, **filters)["matches"]}
    assert podcast["Napoleon"] in found
    assert not {podcast["Halley"], podcast["Comet orbits"]} & found
    assert not service.search("mentioned orbits", modalities=["image"])["matches"]
    fields = [item["field"] for item in service.explain("mentioned orbits", **filters)["predicates"]]
    assert next(iter(filters)) in fields


def test_an_unknown_modality_is_refused(service: BrainService) -> None:
    with pytest.raises(UsageError, match="smell"):
        service.search("x", modalities=["smell"])


@pytest.mark.parametrize(
    ("matched", "other", "expected"),
    [
        (None, None, True),
        ("t=1,5", None, False),
        ("t=1,5", "t=5,9", False),
        ("t=1,5&speaker=A", "t=4,9&speaker=B", True),
        ("[page 3]", "page=3", True),
        ("page=3", "page=4", False),
        ("page=3", "page=3&xywh=1,1,5,5", True),
        ("page=3&xywh=1,1,5,5", "page=3&xywh=6,6,2,2", False),
        ("page=3&xywh=1,1,5,5", "page=3&xywh=5,5,2,2", True),
        ("xywh=percent:1,1,5,5", "xywh=1,1,5,5", False),
        ("lines:1-3", "lines:3-9", True),
        ("lines:1-3", "t=1,3", False),
        ("chapter two", "chapter two", True),
        ("chapter two", "t=1,3", False),
    ],
)
def test_two_locators_name_the_same_part_when_they_overlap(
    matched: str | None, other: str | None, expected: bool
) -> None:
    assert same_part(matched, other) is expected
    if matched and other:
        assert same_part(other, matched) is expected


def test_a_demoted_entity_is_left_out_as_a_search_does(service: BrainService, podcast: dict[str, str]) -> None:
    service.demote(podcast["Fourier"], memory_type="semantic", reason="wrong person")

    result = service.search("heat equation", include_entities=True)
    assert _match(result, podcast["The heat equation was solved"])["entities"] == []

    result = service.search("heat equation", include_entities=True, include_superseded=True)
    assert len(_match(result, podcast["The heat equation was solved"])["entities"]) == 1


def test_the_module_is_not_listed_again_for_every_block(
    service: BrainService, podcast: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With thousands of blocks from one source, that made the cost of a request quadratic."""
    from boltzmann.module.composition import Composition

    listed = 0
    listing: Any = vars(Composition)["block_ids"].fget

    def counted(self: Composition) -> Any:
        nonlocal listed
        listed += 1
        return listing(self)

    service.search("heat equation")
    monkeypatch.setattr(Composition, "block_ids", property(counted))
    service.search("heat equation")
    plain, listed = listed, 0
    service.search("heat equation", include_entities=True, include_relations=True)
    assert listed == plain


def test_the_digest_of_a_query_tells_the_media_filters_apart(service: BrainService, podcast: dict[str, str]) -> None:
    asked: list[dict[str, Any]] = [
        {},
        {"modalities": ["audio"]},
        {"modalities": ["text"]},
        {"media_types": ["audio/mpeg"]},
    ]
    assert len({service.explain("heat", **options)["query_digest"] for options in asked}) == 4
