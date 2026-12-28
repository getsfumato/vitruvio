"""Judged datasets: what a reported number was measured over has to be exactly what was downloaded."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from vitruvio.bench import datasets
from vitruvio.bench.corpus import from_dataset


def squad(*paragraphs: tuple[str, str, dict[str, str]]) -> dict[str, Any]:
    """A reading-comprehension file: title, paragraph, and question by identifier."""
    return {
        "data": [
            {
                "title": title,
                "paragraphs": [{"context": text, "qas": [{"id": key, "question": q} for key, q in asked.items()]}],
            }
            for title, text, asked in paragraphs
        ]
    }


SOURCES = {
    "es": squad(
        ("Faro", "El faro se encendió en 1850.", {"q1": "¿Cuándo se encendió el faro?"}),
        ("Faro", "El guardián vivía en la torre.", {"q2": "¿Dónde vivía el guardián?"}),
        ("Puerto", "El puerto cerró en invierno.", {"only-es": "¿Cuándo cerró el puerto?"}),
    ),
    "en": squad(
        ("Faro", "El faro se encendió en 1850.", {"q1": "When was the lighthouse lit?"}),
        ("Faro", "El guardián vivía en la torre.", {"q2": "Where did the keeper live?"}),
    ),
}


@pytest.fixture
def dataset(tmp_path: Path) -> Path:
    datasets.convert(SOURCES, tmp_path / "small", corpus="es", passages=None, questions=10, seed=1)
    return tmp_path / "small"


def test_the_same_questions_are_asked_in_every_language(dataset: Path) -> None:
    loaded = datasets.load(dataset)

    assert len(loaded.passages) == 3
    assert sorted(question.id for question in loaded.questions) == ["q1-en", "q1-es", "q2-en", "q2-es"]
    texts = {passage.id: passage.text for passage in loaded.passages}
    english = next(question for question in loaded.questions if question.id == "q2-en")
    assert [texts[identity] for identity in english.grades] == ["El guardián vivía en la torre."]


def test_a_smaller_corpus_keeps_the_relevant_passages(tmp_path: Path) -> None:
    datasets.convert(SOURCES, tmp_path / "tiny", corpus="es", passages=1, questions=1, seed=1)

    loaded = datasets.load(tmp_path / "tiny")

    assert len(loaded.passages) == 1
    assert {identity for question in loaded.questions for identity in question.grades} == {loaded.passages[0].id}


def test_conversion_is_reproducible_and_the_digest_follows_the_content(dataset: Path, tmp_path: Path) -> None:
    datasets.convert(SOURCES, tmp_path / "again", corpus="es", passages=None, questions=10, seed=1)
    digest = datasets.load(dataset).digest
    assert datasets.load(tmp_path / "again").digest == digest

    with (dataset / "corpus.jsonl").open("a", encoding="utf-8") as file:
        file.write(json.dumps({"_id": "extra", "text": "Otro texto."}) + "\n")
    assert datasets.load(dataset).digest != digest


def test_passages_that_share_a_title_are_all_written(tmp_path: Path) -> None:
    """Two facts under one label contradict each other, and a brain keeps only the first once it is committed."""
    many = squad(*(("Faro", f"Hecho número {n}.", {f"q{n}": f"¿Qué dice {n}?"}) for n in range(501)))
    datasets.convert({"es": many}, tmp_path / "many", corpus="es", passages=None, questions=3, seed=1)

    corpus = from_dataset(tmp_path / "brain", datasets.load(tmp_path / "many"))

    assert corpus.blocks == 501
    assert {judgement.subject for judgement in corpus.judgements} == {"es->es"}
    assert all(len(judgement.relevant) == 1 for judgement in corpus.judgements)


@pytest.mark.parametrize(
    ("name", "content", "message"),
    [
        ("qrels.tsv", "query-id\tcorpus-id\tscore\nq1-es\tmissing\t1\n", "unknown passage"),
        ("qrels.tsv", "query-id\tcorpus-id\tscore\n", "judges no query"),
        ("corpus.jsonl", "{", "not a dataset"),
        ("queries.jsonl", None, "queries.jsonl cannot be read"),
    ],
)
def test_a_malformed_dataset_is_refused(dataset: Path, name: str, content: str | None, message: str) -> None:
    if content is None:
        (dataset / name).unlink()
    else:
        (dataset / name).write_text(content, encoding="utf-8")

    with pytest.raises(ValueError, match=message):
        datasets.load(dataset)
