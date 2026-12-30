"""`ingest_run` with a model configured, from the unread page to the passage that cites it."""

from __future__ import annotations

import json
from collections.abc import Callable
from io import BytesIO
from pathlib import Path
from typing import Any

import httpx
import pytest

from vitruvio.ingest import ocr
from vitruvio.ingest.documents import PDF
from vitruvio.ingest.evidence import Evidence
from vitruvio.kernel import resolve
from vitruvio.runtime import BrainService

DOCUMENTS = Path(__file__).parents[3] / "tests" / "fixtures" / "documents"


class Provider:
    """Answers with a fixed transcription and counts what it was asked."""

    def __init__(self) -> None:
        self.calls = 0
        self.text = "zanzibar invoice"
        self.status = 200

    def __call__(self, _request: httpx.Request) -> httpx.Response:
        self.calls += 1
        body = {"choices": [{"finish_reason": "stop", "message": {"content": self.text}}]}
        return httpx.Response(self.status, json=body)


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> Provider:
    fake = Provider()
    build = ocr.OcrReader.__init__

    def patched(self: ocr.OcrReader, spec: Any, **_: Any) -> None:
        build(self, spec, transport=httpx.MockTransport(fake))

    monkeypatch.setattr(ocr.OcrReader, "__init__", patched)
    monkeypatch.setattr(ocr, "ATTEMPTS", 1)
    return fake


@pytest.fixture
def service(tmp_path: Path) -> Callable[..., BrainService]:
    """The same brain, opened with one model or another."""

    def build(model: str | None = "first", **extra: Any) -> BrainService:
        config = tmp_path / "vitruvio.toml"
        lines = ["[actor]", 'id = "user@example.org"']
        if model:
            values = {"enabled": True, "provider": "ollama", "model": model, **extra}
            lines += ["[ingest.ocr]", *(f"{key} = {json.dumps(value)}" for key, value in values.items())]
        config.write_text("\n".join(lines) + "\n", encoding="utf-8")
        opened = BrainService(resolve(brain=tmp_path / "brain", config=config, assisted_by=[], require_layout=False))
        if not (tmp_path / "brain" / "oci-layout").exists():
            opened.init(write_config=False)
        return opened

    return build


def evidence(name: str = "mixed.pdf") -> Evidence:
    return Evidence.from_bytes((DOCUMENTS / name).read_bytes(), origin="test", media_type=PDF)


def ocr_blocks(service: BrainService) -> list[str | None]:
    service.index_build()
    return [hit["sources"][0]["locator"] for hit in service.search("zanzibar", mode="lexical")["matches"]]


def test_the_unread_page_becomes_a_cited_passage(service: Callable[..., BrainService], provider: Provider) -> None:
    brain = service()
    document = brain.ingest_run(evidence())["document"]
    assert provider.calls == 1, "only the page the library could not read"
    assert document["unread"] == []
    assert document["ocr"]["read"] == [2]
    assert ocr_blocks(brain) == ["page=2"]


def test_repeating_an_ingest_asks_nothing(service: Callable[..., BrainService], provider: Provider) -> None:
    service().ingest_run(evidence())
    again = service().ingest_run(evidence())["document"]
    assert provider.calls == 1
    assert (again["ocr"]["held"], again["ocr"]["read"], again["unread"]) == ([2], [], [])


@pytest.mark.parametrize("text", ["[no text]", "zanzibar invoice"])
def test_a_page_that_leaves_no_new_passage_is_not_paid_twice(
    service: Callable[..., BrainService], provider: Provider, text: str
) -> None:
    """Empty, or the same words an earlier model read: neither leaves a passage that names this model."""
    service("first").ingest_run(evidence())
    provider.text = text
    for _ in range(2):
        service("second").ingest_run(evidence())
    assert provider.calls == 2


def test_another_model_takes_precedence(service: Callable[..., BrainService], provider: Provider) -> None:
    service("first").ingest_run(evidence())
    provider.text = "zanzibar invoice, corrected"
    brain = service("second")
    brain.ingest_run(evidence())
    assert provider.calls == 2
    assert ocr_blocks(brain) == ["page=2"], "the earlier reading is superseded"


def test_a_page_a_person_supplied_is_left_alone(service: Callable[..., BrainService], provider: Provider) -> None:
    brain = service(None)
    source = brain.ingest_run(evidence())["registration"]["block_id"]
    digest = brain.resolve(source)["payload"]["blob"]
    rows = [
        {"source_blob": digest, "locator": f"page={n}", "pages": 3, "review": False, "text": f"zanzibar {n}"}
        for n in (1, 2, 3)
    ]
    brain.commit_rendition(source, BytesIO(b"".join(json.dumps(row).encode() + b"\n" for row in rows)))
    assert service().ingest_run(evidence())["document"]["ocr"]["held"] == [2]
    assert provider.calls == 0


def test_a_dry_run_only_says_what_it_would_send(service: Callable[..., BrainService], provider: Provider) -> None:
    document = service().ingest_run(evidence(), dry_run=True)["document"]
    assert provider.calls == 0
    assert document["ocr"]["pending"] == [2]


def test_a_failed_page_stays_unread_and_the_ingest_goes_on(
    service: Callable[..., BrainService], provider: Provider
) -> None:
    provider.status = 500
    result = service().ingest_run(evidence())
    assert result["document"]["unread"] == [{"number": 2, "reason": "status-500"}]
    assert result["committed"]["committed"]


def test_a_refused_key_is_a_problem_and_not_a_failure(service: Callable[..., BrainService], provider: Provider) -> None:
    provider.status = 401
    document = service().ingest_run(evidence())["document"]
    assert "status 401" in document["ocr"]["problem"]
    assert document["unread"] == [{"number": 2, "reason": "no-text"}]


def test_without_ocr_nothing_is_asked(service: Callable[..., BrainService], provider: Provider) -> None:
    document = service(None).ingest_run(evidence())["document"]
    assert provider.calls == 0
    assert document["ocr"] is None
    assert document["unread"][0]["number"] == 2


def test_a_model_proposer_reads_the_transcription_too(
    service: Callable[..., BrainService], provider: Provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    from boltzmann.blocks.provenance import Producer, ProducerKind
    from boltzmann.ingest.proposer import CandidateSet

    seen: list[str] = []

    def proposer(task: Any, source: bytes) -> CandidateSet:
        seen.append(source.decode())
        producer = Producer(kind=ProducerKind.MODEL, id="fake", version="1")
        return CandidateSet(task_id=task.task_id, producer=producer, candidates=[])

    monkeypatch.setattr("vitruvio.ingest.resolve", lambda *_args, **_kwargs: proposer)
    for _ in range(2):
        service().ingest_run(evidence(), proposer="anthropic:x")
    assert provider.calls == 1
    assert all("zanzibar invoice" in text for text in seen), "also when the page was already read"


def test_a_picture_in_a_word_file_is_cited_by_its_number(
    service: Callable[..., BrainService], provider: Provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vitruvio.ingest import documents

    monkeypatch.setattr(documents, "pictures", lambda _data, _kind, numbers: dict.fromkeys(numbers, b"jpeg"))
    data = (DOCUMENTS / "plan.docx").read_bytes()
    brain = service()
    document = brain.ingest_run(Evidence.from_bytes(data, origin="test", media_type=documents.WORD))["document"]
    assert document["ocr"]["read"] == [1]
    assert ocr_blocks(brain) == ["image=1"]


def test_only_so_many_pages_are_sent(
    service: Callable[..., BrainService], provider: Provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vitruvio.ingest import documents

    pages = documents.Extraction("page", 3, "", tuple(documents.Unread(n, "scanned") for n in (1, 2, 3)), {})
    monkeypatch.setattr(documents, "extract", lambda *_: pages)
    monkeypatch.setattr(documents, "pictures", lambda _data, _kind, numbers: dict.fromkeys(numbers, b"jpeg"))
    document = service(max_pages=2).ingest_run(evidence())["document"]
    assert provider.calls == 2
    assert document["unread"] == [{"number": 3, "reason": "over-max-pages"}]
