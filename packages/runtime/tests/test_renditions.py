"""Exercise the real canonical/derived boundary, including offline retries."""

from __future__ import annotations

import hashlib
import json
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest

from vitruvio.ingest.evidence import Evidence
from vitruvio.kernel import UsageError, resolve
from vitruvio.runtime import BrainService
from vitruvio.runtime.media import commit_rendition


def records(*rows: dict[str, Any]) -> BytesIO:
    return BytesIO(b"".join(json.dumps(row).encode() + b"\n" for row in rows))


def original(tmp_path: Path, kind: str) -> tuple[BrainService, str, str]:
    brain = tmp_path / "brain"
    service = BrainService(
        resolve(brain=brain, actor_id="user@example.org", assisted_by=[], require_layout=False, declaring=True)
    )
    service.init()
    source = service.register(
        Evidence.from_bytes(b"fixture", origin="synthetic", media_type=kind, normalize_with="none")
    )
    return service, source["block_id"], "sha256:" + hashlib.sha256(b"fixture").hexdigest()


def test_pdf_passages(tmp_path: Path) -> None:
    service, source, digest = original(tmp_path, "application/pdf")
    before = service.verify()["block_count"]
    page = {
        "source_blob": digest,
        "locator": "page=1",
        "pages": 1,
        "review": False,
        "text": "calorimetría " + "a" * 3990 + " sensibilidad",
    }
    for bad in ({"source_blob": "wrong"}, {"pages": 2}, {"review": True}, {"locator": "page=2"}):
        with pytest.raises(UsageError):
            commit_rendition(service, source, records({**page, **bad}))
    assert service.verify()["block_count"] == before
    assert commit_rendition(service, source, records(page), batch=1)["committed"] == 2
    assert commit_rendition(service, source, records(page))["already_held"] == 2
    service.index_build()
    hit = service.search("calorimetría", mode="lexical")["matches"][0]
    assert hit["media"][0]["fragment"] == "#page=1"
    assert hit["sources"] == [{"block_id": source, "locator": "page=1"}]


def test_audio_passages(tmp_path: Path) -> None:
    service, source, digest = original(tmp_path, "audio/mpeg")
    header = {"source_blob": digest, "duration": 40}
    segment = {"words": [{"start": 1, "end": 3.5, "text": "gravitación"}]}
    with pytest.raises(UsageError, match="occurred-at"):
        commit_rendition(service, source, records(header, segment))
    result = commit_rendition(service, source, records(header, segment), occurred_at="2026-01-01T12:00:00Z")
    assert result["committed"] == 1
    service.index_build()
    response = service.search("gravitación", mode="semantic", memory_types=["episodic"])
    assert response["plan"]["used_embeddings"]
    hit = response["matches"][0]
    assert hit["memory_type"] == "episodic"
    assert hit["content"]["occurred_at"] == "2026-01-01T12:00:01Z"
    assert hit["media"][0]["fragment"] == "#t=1,3.5"


def test_restore_vector_and_locator_without_reingestion(tmp_path: Path) -> None:
    service, source, digest = original(tmp_path, "application/pdf")
    page = {"source_blob": digest, "locator": "page=1", "pages": 1, "review": False, "text": "La señal térmica."}
    commit_rendition(service, source, records(page))
    service.index_build()
    registry = tmp_path / "registry"
    registry.mkdir()
    published = service.push("test/brain", tag="v1", local=registry)
    assert published["vouched"]["semantic"] == "vouched"
    restored = BrainService(
        resolve(brain=tmp_path / "other" / "brain", actor_id="reader@example.org", require_layout=False, declaring=True)
    )
    restored.init()
    pulled = restored.pull("test/brain", tag="v1", local=registry)
    assert not pulled["discarded"]
    assert restored.verify()["verified"]
    result = restored.search("térmica", mode="semantic", memory_types=["semantic"])
    assert "vector" in result["plan"]["indices_consulted"]["semantic"]
    assert result["matches"][0]["media"][0]["block_id"] == source
    assert result["matches"][0]["media"][0]["fragment"] == "#page=1"


def test_page_identity_is_scoped_to_each_original(tmp_path: Path) -> None:
    service, first, digest = original(tmp_path, "application/pdf")
    other = service.register(
        Evidence.from_bytes(b"another", origin="other", media_type="application/pdf", normalize_with="none")
    )["block_id"]
    page = {"locator": "page=1", "pages": 1, "review": False}
    for source, blob, text in (
        (first, digest, "El glaciar acumula hielo en la montaña."),
        (other, "sha256:" + hashlib.sha256(b"another").hexdigest(), "El faro ilumina el puerto."),
    ):
        row = {**page, "source_blob": blob, "text": text}
        assert commit_rendition(service, source, records(row))["committed"] == 1
        assert commit_rendition(service, source, records(row))["already_held"] == 1
    service.index_build()
    for term, expected in (("glaciar", first), ("puerto", other)):
        hit = service.search(term, mode="lexical")["matches"][0]
        assert hit["sources"] == [{"block_id": expected, "locator": "page=1"}]
