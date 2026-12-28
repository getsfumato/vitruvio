"""Judged retrieval datasets: where relevance was decided by people, not by the generator of the corpus.

A dataset is a directory of three files, in the layout the BEIR benchmarks use:

* ``corpus.jsonl`` -- ``{"_id", "title", "text", "language"}``, one passage per line;
* ``queries.jsonl`` -- ``{"_id", "text", "language"}``;
* ``qrels.tsv`` -- a header, then query id, passage id and a grade from 1 to 3.

Nothing linguistic lives in this repository (ADR-0030), so the public datasets are downloaded and converted on demand,
and pinned by digest so that two people who report a number measured the same thing::

    python -m vitruvio.bench.datasets mlqa /tmp/mlqa-es --corpus es --queries es en
    vitruvio bench --dataset /tmp/mlqa-es
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

XQUAD = "https://raw.githubusercontent.com/google-deepmind/xquad/7d30520c717524000f0d9d2f9c10a069acd9d285"
MLQA = "https://dl.fbaipublicfiles.com/MLQA/MLQA_V1.zip"
MLQA_SHA256 = "246e8089933d13007fe80684d5c5c0713d6834cf8b3b4a0ec7c66f0a0d2baac8"


@dataclass(frozen=True, slots=True)
class Passage:
    """One document of a dataset."""

    id: str
    title: str
    text: str
    language: str


@dataclass(frozen=True, slots=True)
class Question:
    """One query, and the passages that answer it by grade."""

    id: str
    text: str
    language: str
    grades: dict[str, int]


@dataclass(frozen=True, slots=True)
class Dataset:
    """
    A judged corpus.

    Attributes:
        name (str): The directory's name.
        digest (str): SHA-256 over the three files, which is what makes two reports comparable.
        passages (list[Passage]): Every document, relevant or not.
        questions (list[Question]): Every query with at least one relevant document.
    """

    name: str
    digest: str
    passages: list[Passage]
    questions: list[Question]


def load(path: Path) -> Dataset:
    """
    Read a dataset directory.

    Args:
        path (Path): The directory.

    Returns:
        Dataset: The passages and the judged queries.

    Raises:
        ValueError: If a file is missing or malformed, or a judgement names something that does not exist.
    """
    digest = hashlib.sha256()
    texts: dict[str, str] = {}
    for name in ("corpus.jsonl", "queries.jsonl", "qrels.tsv"):
        try:
            data = (path / name).read_bytes()
        except OSError as error:
            raise ValueError(f"{path} is not a dataset: {name} cannot be read") from error
        digest.update(hashlib.sha256(data).digest())
        texts[name] = data.decode("utf-8")
    try:
        passages = [
            Passage(row["_id"], row.get("title", ""), row["text"], row.get("language", "und"))
            for row in _rows(texts, "corpus.jsonl", "text")
        ]
        known = {passage.id for passage in passages}
        grades: dict[str, dict[str, int]] = {}
        for number, line in _lines(texts["qrels.tsv"]):
            if number == 1:
                continue
            question, passage, grade = _judgement(number, line)
            if passage not in known:
                raise ValueError(f"a judgement names the unknown passage {passage!r}")
            if grade:
                grades.setdefault(question, {})[passage] = grade
        questions = [
            Question(row["_id"], row["text"], row.get("language", "und"), grades[row["_id"]])
            for row in _rows(texts, "queries.jsonl", "text")
            if row["_id"] in grades
        ]
    except (AttributeError, KeyError, TypeError, json.JSONDecodeError) as error:
        raise ValueError(f"{path} is not a dataset: {error!r}") from error
    if not questions:
        raise ValueError(f"{path} judges no query")
    return Dataset(path.name, digest.hexdigest(), passages, questions)


def _lines(text: str) -> Iterator[tuple[int, str]]:
    """The numbered lines that hold something. Only a newline ends one: `splitlines` also cuts inside a passage."""
    return ((number, line) for number, line in enumerate(text.split("\n"), 1) if line.strip())


def _rows(texts: dict[str, str], name: str, required: str) -> Iterator[dict[str, Any]]:
    for number, line in _lines(texts[name]):
        row = json.loads(line)
        if not row[required].strip():
            raise ValueError(f"{name} line {number} has an empty {required}")
        yield row


def _judgement(number: int, line: str) -> tuple[str, str, int]:
    fields = line.rstrip("\r").split("\t")
    if len(fields) != 3 or fields[2] not in {"0", "1", "2", "3"}:
        raise ValueError(f"qrels.tsv line {number} is not a query, a passage and a grade from 0 to 3")
    return fields[0], fields[1], int(fields[2])


def convert(
    sources: dict[str, Any], target: Path, *, corpus: str, passages: int | None, questions: int, seed: int
) -> None:
    """
    Turn parallel reading-comprehension files into a retrieval dataset.

    Every question was written by a person about one paragraph, so that paragraph is its relevant passage. The same
    questions are kept in every language, which is what makes the languages comparable with each other.

    Args:
        sources (dict[str, Any]): Query language to a decoded SQuAD document whose paragraphs are in ``corpus``.
        target (Path): The directory to write.
        corpus (str): The language of the paragraphs.
        passages (int | None): How many to keep, always including the relevant ones. ``None`` keeps all.
        questions (int): How many questions, per language.
        seed (int): Makes the selection reproducible.
    """
    texts: dict[str, tuple[str, str]] = {}
    asked: dict[str, dict[str, tuple[str, str]]] = {}
    for language, document in sources.items():
        for article in document["data"]:
            for paragraph in article["paragraphs"]:
                context = paragraph["context"]
                identity = hashlib.sha256(context.encode()).hexdigest()[:16]
                texts[identity] = (article.get("title", "").replace("_", " "), context)
                for item in paragraph["qas"]:
                    asked.setdefault(item["id"], {})[language] = (item["question"].strip(), identity)

    parallel = sorted(key for key, versions in asked.items() if len(versions) == len(sources))
    rng = random.Random(seed)
    chosen = sorted(rng.sample(parallel, min(questions, len(parallel))))
    relevant = {identity for key in chosen for _, identity in asked[key].values()}
    others = sorted(set(texts) - relevant)
    if passages is not None:
        others = rng.sample(others, min(len(others), max(0, passages - len(relevant))))

    target.mkdir(parents=True, exist_ok=True)
    _write(
        target / "corpus.jsonl",
        (
            {"_id": key, "title": texts[key][0], "text": texts[key][1], "language": corpus}
            for key in sorted(relevant | set(others))
        ),
    )
    _write(
        target / "queries.jsonl",
        (
            {"_id": f"{key}-{language}", "text": asked[key][language][0], "language": language}
            for language in sources
            for key in chosen
        ),
    )
    judged = "".join(f"{key}-{language}\t{asked[key][language][1]}\t1\n" for language in sources for key in chosen)
    (target / "qrels.tsv").write_text(f"query-id\tcorpus-id\tscore\n{judged}", encoding="utf-8")


def _write(path: Path, rows: Iterator[dict[str, Any]]) -> None:
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")


def _xquad(corpus: str, queries: Sequence[str]) -> dict[str, Any]:
    """XQuAD, whose paragraphs and questions are both translated: pair one language's questions with another's text."""
    import urllib.request

    def fetch(language: str) -> Any:
        with urllib.request.urlopen(f"{XQUAD}/xquad.{language}.json", timeout=60) as response:
            return json.load(response)

    text = fetch(corpus)
    paired: dict[str, Any] = {}
    for language in queries:
        worded = {
            item["id"]: item["question"]
            for article in fetch(language)["data"]
            for paragraph in article["paragraphs"]
            for item in paragraph["qas"]
        }
        paired[language] = {
            "data": [
                {
                    # Not the title: XQuAD leaves it in English, which would hand an English question the answer.
                    "paragraphs": [
                        {
                            "context": paragraph["context"],
                            "qas": [{"id": item["id"], "question": worded[item["id"]]} for item in paragraph["qas"]],
                        }
                        for paragraph in article["paragraphs"]
                    ],
                }
                for article in text["data"]
            ]
        }
    return paired


def _mlqa(corpus: str, queries: Sequence[str]) -> dict[str, Any]:
    """MLQA, whose paragraphs were written in their own language and whose questions are translated."""
    import io
    import urllib.request
    import zipfile

    with urllib.request.urlopen(MLQA, timeout=300) as response:
        data = response.read()
    if hashlib.sha256(data).hexdigest() != MLQA_SHA256:
        raise ValueError("the MLQA archive is not the one this converter was written against")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return {
            language: json.loads(archive.read(f"MLQA_V1/test/test-context-{corpus}-question-{language}.json"))
            for language in queries
        }


def main(arguments: Sequence[str] | None = None) -> None:
    """Download a public dataset and write it in the layout :func:`load` reads."""
    parser = argparse.ArgumentParser(prog="python -m vitruvio.bench.datasets", description=main.__doc__)
    parser.add_argument("source", choices=("xquad", "mlqa"))
    parser.add_argument("target", type=Path)
    parser.add_argument("--corpus", required=True, help="language of the passages, as the source names it")
    parser.add_argument("--queries", required=True, nargs="+", help="languages of the questions")
    parser.add_argument("--passages", type=int, default=None, help="passages to keep (default: all)")
    parser.add_argument("--questions", type=int, default=150, help="questions per language")
    parser.add_argument("--seed", type=int, default=1234)
    given = parser.parse_args(arguments)
    read = {"xquad": _xquad, "mlqa": _mlqa}[given.source]
    convert(
        read(given.corpus, given.queries),
        given.target,
        corpus=given.corpus,
        passages=given.passages,
        questions=given.questions,
        seed=given.seed,
    )
    found = load(given.target)
    print(f"{len(found.passages)} passages, {len(found.questions)} questions, sha256:{found.digest}")


if __name__ == "__main__":
    main()
