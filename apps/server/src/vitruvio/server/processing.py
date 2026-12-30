"""One isolated ingest job from OCI input to a new OCI result tag."""

from __future__ import annotations

import asyncio
import logging
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from vitruvio.kernel import ConfigError, VitruvioError
from vitruvio.runtime import BrainService, evidence_from_bytes
from vitruvio.runtime.ops.reading import Allowance, allowance
from vitruvio.server.auth import publishing
from vitruvio.server.brain import (
    install,
    local_registry,
    make_service,
    require_approved_proposers,
    require_approved_registry,
    resolve_remote,
)
from vitruvio.server.documents import max_document_bytes, read_document
from vitruvio.server.models import CandidateItem, DocumentItem, IngestionRequest

PreparedCallback = Callable[[dict[str, Any], str], None]
logger = logging.getLogger(__name__)

OCR_SECONDS = 1800.0
"""For all the documents of a job. The result is published with a token that lasts an hour, and OCR must not use it up."""

PUSH_WAITS = (2.0, 8.0)
"""Seconds before pushing again what was paid for. Another attempt at the job would have to pay for the pages again."""


async def _publish(service: BrainService, repository: str, tag: str, waits: tuple[float, ...]) -> dict[str, Any]:
    """Push, and once more after each wait while the registry's error may pass."""
    for wait in waits:
        try:
            return await asyncio.to_thread(service.push, repository, tag=tag, local=local_registry())
        except VitruvioError as error:
            if not error.retryable:
                raise
            logger.warning("the push of %s failed; trying again in %s seconds", tag, wait)
        await asyncio.sleep(wait)
    return await asyncio.to_thread(service.push, repository, tag=tag, local=local_registry())


def _error(error: Exception) -> dict[str, Any]:
    if not isinstance(error, VitruvioError):
        logger.exception("unexpected ingest item error", exc_info=error)
        return {"code": "INTERNAL", "message": "internal processing error", "hint": None, "retryable": False}
    return {
        "code": error.code,
        "message": error.message,
        "hint": error.hint,
        "retryable": error.retryable,
    }


async def _process_item(service: BrainService, item: DocumentItem | CandidateItem, limit: int) -> dict[str, Any]:
    if isinstance(item, CandidateItem):
        return service.commit_candidates(item.candidates, item.task)
    content = await read_document(item.uri, limit)
    evidence = evidence_from_bytes(
        content,
        origin=item.origin,
        media_type=item.media_type,
        license=item.license,
        retention_policy=item.retention_policy,
        normalize_with=item.normalize_with,
        max_bytes=limit,
    )
    return service.ingest_run(
        evidence,
        proposer=item.proposer,
        allowed=item.allowed,
        subject=item.subject,
    )


def _pages(reports: list[dict[str, Any]], spent: Allowance) -> dict[str, int]:
    """
    The pages of the job's documents, or their pictures for Word files, and what a model did with them.

    Outside the items, whose data is dropped when Redis is short of memory. ``sent`` counts every attempt at the job,
    and items that failed afterwards. A file that could not be read has no known number of pages.
    """
    documents = [report["data"].get("document") for report in reports if report["ok"]]
    held = [document for document in documents if document]
    return {
        "total": sum(document["count"] or 0 for document in held),
        "unread": sum(len(document["unread"]) for document in held),
        "sent": spent.sent,
        "read": spent.read,
    }


def _check_signers(service: BrainService, fingerprints: list[str]) -> None:
    if not fingerprints:
        raise ConfigError("a governed brain requires sign_with fingerprints before publication")
    keys = {entry["fingerprint"] for entry in service.auth_keys()["keys"]}
    allowed = {entry["fingerprint"] for entry in service.auth_trust_root()["keys"] if entry["active"]}
    for fingerprint in fingerprints:
        if fingerprint not in keys or fingerprint not in allowed:
            raise ConfigError(f"SSH key {fingerprint!r} is not loaded and authorized")


def _sign_governed(service: BrainService, fingerprints: list[str], result: dict[str, Any]) -> None:
    _check_signers(service, fingerprints)
    for fingerprint in fingerprints:
        service.auth_sign(fingerprint)
    authenticity = service.auth_status()
    if authenticity.get("state") != "authorized":
        raise VitruvioError("the governed head does not satisfy the required signature policy")
    attribution = service.auth_attribution()
    result["attribution"] = attribution
    if not attribution["complete"] or not attribution["fully_vouched"]:
        result["warnings"].append("governed head attribution is not fully vouched")


async def _process_items(
    service: BrainService,
    request: IngestionRequest,
    progress: Callable[[int, dict[str, Any]], None],
    sent: int,
    spending: Callable[[int], None] | None,
) -> tuple[list[dict[str, Any]], Allowance]:
    """Every item in turn. One that fails is reported and the rest go on."""
    reports: list[dict[str, Any]] = []
    limit = max_document_bytes(service.config.project.ingest.max_bytes)

    # One limit for the job: a caller that may spend so many pages must not have to send one document at a time.
    unrecorded: list[Exception] = []

    def note(total: int) -> None:
        try:
            if spending:
                spending(total)
        except Exception as error:
            unrecorded.append(error)
            raise

    pages = service.config.project.ingest.ocr.max_pages
    spent = Allowance(pages, time.monotonic() + OCR_SECONDS, sent=sent, note=note)
    for index, item in enumerate(request.items):
        before_item = service.state()["snapshot"]["digest"]
        scope = allowance.set(spent)
        try:
            value = await _process_item(service, item, limit)
            report: dict[str, Any] = {"index": index, "kind": item.kind, "ok": True, "data": value}
        except Exception as error:
            report = {"index": index, "kind": item.kind, "ok": False, "error": _error(error)}
        finally:
            allowance.reset(scope)
        if unrecorded:
            # The attempt is what failed, not the document.
            raise unrecorded[0]
        after_item = service.state()["snapshot"]["digest"]
        report["changed"] = before_item != after_item
        reports.append(report)
        progress(index, report)
    return reports, spent


async def process_job(
    request: IngestionRequest,
    job_id: str,
    prepared: PreparedCallback,
    progress: Callable[[int, dict[str, Any]], None],
    *,
    sent: int = 0,
    spending: Callable[[int], None] | None = None,
) -> dict[str, Any]:
    """
    Run every item and publish the result.

    ``sent`` is how many pages earlier attempts at this job sent to a model, and ``spending`` records the new total
    before more are sent.
    """
    if request.config.actor is None:
        raise ConfigError("ingestion requires a declared actor in config.actor")
    require_approved_proposers(request.items)
    if request.output:
        require_approved_registry(request.output_repository, field="output.repository")

    with tempfile.TemporaryDirectory(prefix="vitruvio-ingest-") as work:
        service = make_service(Path(work), request.brain, request.config, assisted_by=request.assisted_by)
        remote = await asyncio.to_thread(resolve_remote, request.brain)
        installed = await asyncio.to_thread(install, service, request.brain, remote.digest)
        governed = bool(installed.authenticity.get("trust_root"))
        draft = request.publish == "draft"
        if governed and not draft and not request.sign_with:
            raise ConfigError("a governed brain requires sign_with fingerprints before ingestion")
        if not governed and request.sign_with:
            raise ConfigError("sign_with was supplied for an ungoverned brain")
        if governed and not draft:
            # Before anything is paid for.
            _check_signers(service, request.sign_with)
        before_job = service.state()["snapshot"]["digest"]
        reports, spent = await _process_items(service, request, progress, sent, spending)
        changed = service.state()["snapshot"]["digest"] != before_job
        failed = sum(1 for item in reports if not item["ok"])
        result: dict[str, Any] = {
            "job_id": job_id,
            "input": {"repository": request.brain.repository, "tag": request.brain.tag, **installed.metadata()},
            "items": reports,
            "succeeded": len(reports) - failed,
            "failed": failed,
            "changed": changed,
            "pages": _pages(reports, spent),
            "warnings": installed.warnings,
            "output": None,
        }
        if not changed:
            result["status"] = "partial" if failed else "completed"
            return result

        if draft:
            result["authenticity"] = service.auth_status()["state"]
        elif service.auth_status().get("trust_root"):
            _sign_governed(service, request.sign_with, result)

        output_tag = f"ingest-{job_id}"
        packed = service.pack(tag=output_tag)
        # Persist this exact artifact identity before pushing. A reclaimed job can recognize a push that
        # succeeded immediately before its worker died, without proposing a second time. The callback is also the
        # gate: it is refused when this attempt no longer owns the job, and then nothing is published.
        repository = request.output_repository
        result["output"] = {"repository": repository, "tag": output_tag, "digest": packed["digest"]}
        prepared(result, packed["digest"])
        with publishing(repository):
            published = await _publish(service, repository, output_tag, PUSH_WAITS if spent.sent else ())
        result["output"] = {
            "repository": repository,
            "tag": output_tag,
            "digest": published["digest"],
            "publish": published,
        }
        result["status"] = "partial" if failed else "completed"
        return result
