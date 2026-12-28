"""``bench`` over a judged dataset, down to what each row of it measures."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from vitruvio.kernel import EmbedderSpec, ResolvedConfig, UsageError
from vitruvio.runtime import BrainService


@pytest.fixture
def dataset(tmp_path: Path) -> Path:
    target = tmp_path / "judged"
    target.mkdir()
    passages = [{"_id": f"p{n}", "title": "", "text": f"passage {n} apple{n}", "language": "en"} for n in range(12)]
    questions = [
        {"_id": "word", "text": "apple3", "language": "en"},
        {"_id": "phrase", "text": "passage 4 apple4", "language": "xx"},
    ]
    (target / "corpus.jsonl").write_text("".join(json.dumps(row) + "\n" for row in passages), encoding="utf-8")
    (target / "queries.jsonl").write_text("".join(json.dumps(row) + "\n" for row in questions), encoding="utf-8")
    (target / "qrels.tsv").write_text("q\tp\tscore\nword\tp3\t1\nphrase\tp4\t1\n", encoding="utf-8")
    return target


def test_a_judged_dataset_is_reported_by_language_and_by_digest(config: ResolvedConfig, dataset: Path) -> None:
    result = BrainService(config).bench(dataset=dataset)

    assert result["dataset"]["name"] == "judged"
    assert len(result["dataset"]["sha256"]) == 64
    assert (result["blocks"], result["queries"]) == (12, 2)
    planner = next(row for row in result["measurements"] if row["configuration"] == "planner")
    assert [row["subject"] for row in planner["subjects"]] == ["en->en", "xx->en"]
    assert planner["mrr"] == 1.0


def test_the_vector_row_measures_the_vectors_alone(config: ResolvedConfig, dataset: Path) -> None:
    """A planner plan also reads words, which would credit an embedding model for what it did not find."""
    embedding = {"text": EmbedderSpec(provider="fake", model="deterministic", dims=32)}
    project = config.project.model_copy(update={"embedding": embedding})
    from boltzmann.brain import Brain

    planned: list[object] = []
    search = Brain.search
    with pytest.MonkeyPatch.context() as patch:

        def record(self: Brain, query: object) -> object:
            planned.append(query)
            return search(self, query)  # type: ignore[arg-type]

        patch.setattr(Brain, "search", record)
        result = BrainService(config.model_copy(update={"project": project})).bench(dataset=dataset)

    scores = {row["configuration"]: row["mrr"] for row in result["measurements"]}
    assert len(planned) == 4, "two questions, planned for the lexical row and for the planner's own"
    # These vectors carry no meaning, so only the words can have found the answers that the planner returns.
    assert scores["vector"] < scores["planner"] == 1.0


def test_a_directory_that_is_not_a_dataset_is_a_usage_error(config: ResolvedConfig, tmp_path: Path) -> None:
    with pytest.raises(UsageError, match="not a dataset"):
        BrainService(config).bench(dataset=tmp_path)
