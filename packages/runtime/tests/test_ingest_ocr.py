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
from vitruvio.runtime.ops.reading import passages_of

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

    def build(model: str | None = "first", *, assisted_by: Any = (), **extra: Any) -> BrainService:
        config = tmp_path / "vitruvio.toml"
        lines = [
            "[actor]",
            'id = "user@example.org"',
            "[policy]",
            'redactable_media_types = ["application/json"]',
            "[[assisted_by]]",
            'id = "agent@example.org"',
            'kind = "agent"',
        ]
        if model:
            values = {"enabled": True, "provider": "ollama", "model": model, **extra}
            lines += ["[ingest.ocr]", *(f"{key} = {json.dumps(value)}" for key, value in values.items())]
        config.write_text("\n".join(lines) + "\n", encoding="utf-8")
        opened = BrainService(
            resolve(brain=tmp_path / "brain", config=config, assisted_by=list(assisted_by), require_layout=False)
        )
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


@pytest.fixture
def pictured(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """A document whose unread pages are drawn as told: bytes to send, or why not."""
    from vitruvio.ingest import documents

    def build(*drawn: bytes | str) -> None:
        found = tuple(documents.Unread(number, "scanned") for number in range(1, len(drawn) + 1))
        pages = documents.Extraction("image", len(drawn), "", found, {})
        monkeypatch.setattr(documents, "extract", lambda *_: pages)
        monkeypatch.setattr(documents, "pictures", lambda _data, _kind, numbers: {n: drawn[n - 1] for n in numbers})

    return build


def test_only_so_many_pages_are_sent(
    service: Callable[..., BrainService], provider: Provider, pictured: Callable[..., None]
) -> None:
    """Icons, blanks and a repeated picture do not count."""
    pictured("small-picture", "blank", b"a", b"a", b"b", b"c")
    assert service(max_pages=2).ingest_run(evidence(), dry_run=True)["document"]["ocr"]["pending"] == [3, 4]
    document = service(max_pages=2).ingest_run(evidence())["document"]
    assert provider.calls == 2
    assert document["ocr"]["read"] == [3, 4, 5]
    assert document["unread"] == [
        {"number": 1, "reason": "small-picture"},
        {"number": 6, "reason": "over-max-pages"},
    ]
    assert service(max_pages=2).ingest_run(evidence())["document"]["ocr"]["read"] == [6]
    assert provider.calls == 3


def test_an_interrupted_reading_keeps_what_was_paid(
    service: Callable[..., BrainService],
    provider: Provider,
    pictured: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vitruvio.ingest import documents

    pictured(*(bytes([number]) for number in range(12)))
    draw = documents.pictures

    def stopped(data: bytes, kind: str, numbers: Any) -> Any:
        if 9 in numbers:
            raise KeyboardInterrupt
        return draw(data, kind, numbers)

    brain = service()
    with monkeypatch.context() as patch:
        patch.setattr(documents, "pictures", stopped)
        with pytest.raises(KeyboardInterrupt):
            brain.ingest_run(evidence())
    assert provider.calls == 8
    assert service().ingest_run(evidence())["document"]["ocr"]["read"] == [9, 10, 11, 12]
    assert provider.calls == 12


def test_a_collaborator_does_not_hide_the_model(service: Callable[..., BrainService], provider: Provider) -> None:
    assisted = ["agent@example.org"]
    for _ in range(2):
        service("first", assisted_by=assisted).ingest_run(evidence())
    assert provider.calls == 1
    provider.text = "zanzibar, second reading"
    brain = service("second", assisted_by=assisted)
    brain.ingest_run(evidence())
    assert ocr_blocks(brain) == ["page=2"]
    [hit] = brain.search("zanzibar", mode="lexical")["matches"]
    held = {str(item.identity): item for item in passages_of(brain.session, hit["sources"][0]["block_id"])["page=2"]}
    assert '"model":"second"' in str(held[hit["block_id"]].producer)


@pytest.mark.parametrize("answer", ["zanzibar, short", ocr.EMPTY])
def test_a_shorter_reading_replaces_every_part_of_a_longer_one(
    service: Callable[..., BrainService], provider: Provider, answer: str
) -> None:
    provider.text = "zanzibar word " * 900
    brain = service("first")
    brain.ingest_run(evidence())
    assert len(ocr_blocks(brain)) > 1
    provider.text = answer
    brain = service("second")
    brain.ingest_run(evidence())
    assert len(ocr_blocks(brain)) == (0 if answer == ocr.EMPTY else 1)


def test_going_back_to_an_earlier_model_pays_nothing(service: Callable[..., BrainService], provider: Provider) -> None:
    service("first").ingest_run(evidence())
    provider.text = "zanzibar, second reading"
    service("second").ingest_run(evidence())
    brain = service("first")
    (brain.config.derived / "ocr.json").unlink()
    assert brain.ingest_run(evidence())["document"]["ocr"]["held"] == [2]
    assert provider.calls == 2
    assert ocr_blocks(brain) == ["page=2"]


@pytest.mark.parametrize("how", ["drop", "redact"])
def test_a_reading_somebody_removed_does_not_come_back(
    service: Callable[..., BrainService], provider: Provider, how: str
) -> None:
    brain = service("first")
    brain.ingest_run(evidence())
    brain.index_build()
    [hit] = brain.search("zanzibar", mode="lexical")["matches"]
    if how == "drop":
        brain.drop([hit["block_id"]], memory_type="semantic", reason="misread")
    else:
        brain.redact(hit["block_id"], memory_type="semantic", reason="personal data")
    document = service("first").ingest_run(evidence())["document"]
    assert document["unread"] == [{"number": 2, "reason": "removed"}]
    assert provider.calls == 1
    service("second").ingest_run(evidence())
    assert provider.calls == (2 if how == "drop" else 1), "another model may try again, unless the text was redacted"


def supply(brain: BrainService, source: str, text: str) -> None:
    """Commit a rendition of the document whose second page says this."""
    row = {"source_blob": brain.resolve(source)["payload"]["blob"], "pages": 3, "review": False}
    rows = [{**row, "locator": f"page={n}", "text": text if n == 2 else "other"} for n in (1, 2, 3)]
    brain.commit_rendition(source, BytesIO(b"".join(json.dumps(item).encode() + b"\n" for item in rows)))


def test_a_model_that_found_nothing_does_not_undo_a_later_reading(
    service: Callable[..., BrainService], provider: Provider
) -> None:
    provider.text = ocr.EMPTY
    service("first").ingest_run(evidence())
    provider.text = "zanzibar"
    service("second").ingest_run(evidence())
    brain = service("first")
    assert brain.ingest_run(evidence())["document"]["ocr"]["held"] == [2]
    assert ocr_blocks(brain) == ["page=2"]


def test_words_that_come_back_are_in_force_again(service: Callable[..., BrainService], provider: Provider) -> None:
    brain = service(None)
    source = brain.ingest_run(evidence())["registration"]["block_id"]
    for text in ("zanzibar", "", "zanzibar", "something else", "zanzibar", "zanzibar"):
        supply(brain, source, text)
        assert ocr_blocks(brain) == (["page=2"] if text == "zanzibar" else [])
    for model, text in (("first", "a zanzibar"), ("second", "b zanzibar"), ("third", "a zanzibar")):
        provider.text = text
        reader = service(model)
        reader.ingest_run(Evidence.from_bytes((DOCUMENTS / "scan.pdf").read_bytes(), origin="test", media_type=PDF))
        reader.index_build()
        [hit] = [hit for hit in reader.search("zanzibar", mode="lexical")["matches"] if "page=1" in str(hit)]
        assert text in str(hit)


def correct(brain: BrainService) -> str:
    """Replace the only passage about zanzibar with a block of one's own."""
    brain.index_build()
    [hit] = brain.search("zanzibar", mode="lexical")["matches"]
    note = Evidence.from_bytes(b"# Debt\n\nThe page says 700.\n", origin="note", media_type="text/markdown")
    brain.ingest_run(note, proposer="structure")
    brain.index_build()
    fixed = next(hit for hit in brain.search("700", mode="lexical")["matches"] if hit["memory_type"] == "semantic")
    brain.supersede(fixed["block_id"], superseded=hit["block_id"], memory_type="semantic")
    return str(fixed["block_id"])


@pytest.mark.parametrize("supplied", [True, False])
def test_a_page_somebody_corrected_is_not_sent(
    service: Callable[..., BrainService], provider: Provider, supplied: bool
) -> None:
    brain = service(None if supplied else "first")
    source = brain.ingest_run(evidence())["registration"]["block_id"]
    if supplied:
        supply(brain, source, "zanzibar owes 100")
    correct(brain)
    before = provider.calls
    provider.text = "zanzibar owes 100."
    brain = service("second")
    assert brain.ingest_run(evidence())["document"]["unread"] == []
    assert provider.calls == before
    assert ocr_blocks(brain) == []


@pytest.mark.parametrize("dropped", ["another rendition", "the correction"])
@pytest.mark.parametrize("assisted_by", [[], ["agent@example.org"]])
def test_supplying_a_text_again_recovers_it_after_a_drop(
    service: Callable[..., BrainService], provider: Provider, dropped: str, assisted_by: list[str]
) -> None:
    brain = service(None, assisted_by=assisted_by)
    source = brain.ingest_run(evidence())["registration"]["block_id"]
    supply(brain, source, "zanzibar")
    if dropped == "the correction":
        wrong = correct(brain)
    else:
        supply(brain, source, "nonsense")
        [current] = [item for item in passages_of(brain.session, source)["page=2"] if item.standing]
        wrong = str(current.identity)
    brain.drop([wrong], memory_type="semantic", reason="mistaken")
    supply(brain, source, "zanzibar")
    assert ocr_blocks(brain) == ["page=2"]


def test_words_whose_old_block_was_dropped_can_be_supplied_again(
    service: Callable[..., BrainService], provider: Provider
) -> None:
    brain = service(None)
    source = brain.ingest_run(evidence())["registration"]["block_id"]
    supply(brain, source, "zanzibar")
    [old] = passages_of(brain.session, source)["page=2"]
    supply(brain, source, "nonsense")
    brain.drop([str(old.identity)], memory_type="semantic", reason="tidying")
    supply(brain, source, "zanzibar")
    assert ocr_blocks(brain) == ["page=2"]
    [current] = [item for item in passages_of(brain.session, source)["page=2"] if item.standing]
    assert current.payload["statement"] == "zanzibar"


def test_a_corrected_part_does_not_keep_the_old_version_of_another(
    service: Callable[..., BrainService], provider: Provider
) -> None:
    brain = service(None)
    source = brain.ingest_run(evidence())["registration"]["block_id"]
    first, second = "zanzibar " + "word " * 1500, "tail " * 700
    supply(brain, source, first + second)
    parts = sorted(passages_of(brain.session, source)["page=2"], key=lambda item: item.part)
    assert len(parts) > 1
    brain.demote(str(parts[0].identity), memory_type="semantic", reason="misread")
    supply(brain, source, first + second + "and a new end")
    standing = [item for item in passages_of(brain.session, source)["page=2"] if item.standing]
    assert len({item.part for item in standing}) == len(standing)
    assert any("a new end" in item.payload["statement"] for item in standing)


def test_a_page_with_nothing_in_force_is_not_called_held(
    service: Callable[..., BrainService], provider: Provider
) -> None:
    brain = service("first", assisted_by=["agent@example.org"])
    source = brain.ingest_run(evidence())["registration"]["block_id"]
    supply(brain, source, "nonsense")
    [current] = [item for item in passages_of(brain.session, source)["page=2"] if item.standing]
    brain.drop([str(current.identity)], memory_type="semantic", reason="mistaken")
    assert service("first").ingest_run(evidence())["document"]["unread"] == [{"number": 2, "reason": "removed"}]


@pytest.mark.parametrize("how", ["demote", "supersede"])
def test_repeating_a_rendition_keeps_a_persons_correction(
    service: Callable[..., BrainService], provider: Provider, how: str
) -> None:
    brain = service(None)
    source = brain.ingest_run(evidence())["registration"]["block_id"]
    supply(brain, source, "zanzibar owes 100")
    if how == "supersede":
        correct(brain)
    else:
        brain.index_build()
        [hit] = brain.search("zanzibar", mode="lexical")["matches"]
        brain.demote(hit["block_id"], memory_type="semantic", reason="misread")
    supply(brain, source, "zanzibar owes 100")
    assert ocr_blocks(brain) == []


@pytest.mark.parametrize("redacted", [False, True])
def test_a_page_supplied_for_another_view_of_the_file_is_not_sent(
    service: Callable[..., BrainService], provider: Provider, redacted: bool
) -> None:
    brain = service(None)
    data = (DOCUMENTS / "mixed.pdf").read_bytes()
    older = Evidence.from_bytes(data, origin="test", media_type=PDF, normalize_with="none")
    source = brain.register(older)["block_id"]
    supply(brain, source, "zanzibar by hand")
    brain.index_build()
    if redacted:
        [hit] = brain.search("zanzibar", mode="lexical")["matches"]
        brain.redact(hit["block_id"], memory_type="semantic", reason="personal data")
    result = service().ingest_run(evidence())
    assert result["registration"]["block_id"] != source
    assert result["document"]["unread"] == ([{"number": 2, "reason": "removed"}] if redacted else [])
    assert provider.calls == 0


def test_returning_to_a_model_that_agreed_with_another_pays_nothing(
    service: Callable[..., BrainService], provider: Provider
) -> None:
    service("first").ingest_run(evidence())
    service("second").ingest_run(evidence())
    provider.text = "zanzibar, third reading"
    service("third").ingest_run(evidence())
    assert service("second").ingest_run(evidence())["document"]["ocr"]["held"] == [2]
    assert provider.calls == 3


def test_a_part_somebody_dropped_stays_out(service: Callable[..., BrainService], provider: Provider) -> None:
    provider.text = "zanzibar word " * 900
    service("first").ingest_run(evidence())
    brain = service("second")
    source = brain.ingest_run(evidence())["registration"]["block_id"]
    parts = passages_of(brain.session, source)["page=2"]
    assert len(parts) > 1
    brain.drop([str(parts[0].identity)], memory_type="semantic", reason="misread")
    service("second").ingest_run(evidence())
    assert provider.calls == 2


def test_the_number_of_a_reading_is_not_used_twice(service: Callable[..., BrainService], provider: Provider) -> None:
    brain = service(None)
    source = brain.ingest_run(evidence())["registration"]["block_id"]
    for text in ("zanzibar a", "zanzibar b", "zanzibar a"):
        supply(brain, source, text)
    [current] = [item for item in passages_of(brain.session, source)["page=2"] if item.standing]
    brain.drop([str(current.identity)], memory_type="semantic", reason="misread")
    for text in ("zanzibar b", "zanzibar a"):
        supply(brain, source, text)
    [current] = [item for item in passages_of(brain.session, source)["page=2"] if item.standing]
    assert current.payload["statement"] == "zanzibar a"


def test_words_a_person_confirms_are_no_longer_the_models(
    service: Callable[..., BrainService], provider: Provider
) -> None:
    brain = service("first")
    source = brain.ingest_run(evidence())["registration"]["block_id"]
    supply(brain, source, provider.text)
    assert ocr_blocks(brain) == ["page=2"]
    service("second").ingest_run(evidence())
    assert provider.calls == 1


def test_a_redacted_page_supplied_with_a_collaborator_is_not_sent(
    service: Callable[..., BrainService], provider: Provider
) -> None:
    brain = service(None, assisted_by=["agent@example.org"])
    source = brain.ingest_run(evidence())["registration"]["block_id"]
    supply(brain, source, "zanzibar")
    brain.index_build()
    [hit] = brain.search("zanzibar", mode="lexical")["matches"]
    brain.redact(hit["block_id"], memory_type="semantic", reason="personal data")
    assert service().ingest_run(evidence())["document"]["unread"] == [{"number": 2, "reason": "removed"}]
    assert provider.calls == 0


def test_a_page_read_on_another_branch_is_not_called_removed(
    service: Callable[..., BrainService], provider: Provider, tmp_path: Path
) -> None:
    brain = service()
    source = brain.ingest_run(evidence())["registration"]["block_id"]
    note = (brain.config.derived / "ocr.json").read_text()
    other = BrainService(
        resolve(brain=tmp_path / "other", config=tmp_path / "vitruvio.toml", assisted_by=[], require_layout=False)
    )
    other.init(write_config=False)
    other.config.derived.mkdir(parents=True, exist_ok=True)
    (other.config.derived / "ocr.json").write_text(note)
    result = other.ingest_run(evidence())
    assert result["registration"]["block_id"] == source
    assert result["document"]["ocr"]["read"] == [2]


def test_a_supplied_rendition_replaces_a_model_and_is_not_sent_again(
    service: Callable[..., BrainService], provider: Provider
) -> None:
    provider.text = "zanzibar word " * 900
    brain = service(assisted_by=["agent@example.org"])
    source = brain.ingest_run(evidence())["registration"]["block_id"]
    row = {"source_blob": brain.resolve(source)["payload"]["blob"], "pages": 3, "review": False}
    rows = [{**row, "locator": f"page={n}", "text": "zanzibar by hand" if n == 2 else ""} for n in (1, 2, 3)]
    brain.commit_rendition(source, BytesIO(b"".join(json.dumps(item).encode() + b"\n" for item in rows)))
    assert ocr_blocks(brain) == ["page=2"]
    service("second").ingest_run(evidence())
    assert provider.calls == 1
