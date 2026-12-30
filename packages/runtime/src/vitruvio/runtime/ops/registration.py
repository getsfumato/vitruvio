"""Registering canonical evidence: the original bytes, and what supersedes them.

Every operation here opens at ``WRITE``, because each one commits. What they do *not* do is decide anything about
content -- the bytes arrive already chosen, and a canonical block names the original it describes rather than
interpreting it. That is why they take :class:`~vitruvio.ingest.evidence.Evidence` rather than a path: the caller
has already decided what the bytes are and where they came from, and whether it read them from a file, an upload
or a stream is not this layer's business. See ADR-0021.
"""

from __future__ import annotations

from typing import Any, TypeVar

from vitruvio.ingest.evidence import Evidence
from vitruvio.ingest.staging import MIB, MediaLimits, StagedEvidence
from vitruvio.kernel import EvidenceRefusedError, ResolvedConfig
from vitruvio.runtime import wire
from vitruvio.runtime.coerce import pipeline as coerce_pipeline
from vitruvio.runtime.mapping import translated
from vitruvio.runtime.session import BrainSession

_Input = TypeVar("_Input", Evidence, StagedEvidence)


def _document(evidence: _Input, pipeline: str | None) -> tuple[str | None, dict[str, Any] | None]:
    """
    What a PDF or Word file holds that its view will not, and the pipeline left once that is known.

    A document no library can read is still evidence, so a pipeline nobody named gives way to registering the
    original alone. One that was named is an instruction, and its failure is the caller's to see.

    Returns:
        tuple[str | None, dict[str, Any] | None]: The pipeline to run, and the account of the document, ``None``
        for anything that is not one.
    """
    from vitruvio.ingest import documents

    kind = documents.base_type(evidence.media_type)
    if kind not in {documents.PDF, documents.WORD, documents.LEGACY_WORD}:
        return pipeline, None
    if kind == documents.LEGACY_WORD:
        return pipeline, documents.unread_account(documents.LEGACY_WORD_PROBLEM)
    if pipeline not in documents.PIPELINES:
        return pipeline, None
    try:
        data = evidence.path.read_bytes() if isinstance(evidence, StagedEvidence) else evidence.data
        return pipeline, documents.extract(data, kind).report()
    except documents.DocumentUnreadableError as error:
        if evidence.normalize_with is not None:
            raise
        return None, documents.unread_account(error.message)


def requested(evidence: _Input, config: ResolvedConfig) -> tuple[_Input, Any, dict[str, Any] | None]:
    """
    Bound the evidence and turn it into a registration request.

    One conversion, because three callers had written their own and they had already diverged: ``replace``
    dropped the retention policy and ``ingest_run`` dropped that and the licence too. Silently, on an input that
    accepts all of them -- so the same evidence registered two ways produced two different provenance records.

    Args:
        evidence (Evidence): What to register.
        config (ResolvedConfig): For the actor, and for the declared size ceiling.

    Returns:
        tuple[Evidence, Any, dict[str, Any] | None]: The bounded evidence, the ``RegistrationRequest`` describing
        it, and the account of a PDF or Word file. The pipeline that will run is the request's ``normalize_with``.
    """
    from boltzmann.ingest.register import RegistrationRequest

    policy = config.project.ingest
    bound = MediaLimits.configured(policy).ceiling(evidence.media_type, policy.max_bytes)
    bounded = evidence.bounded(bound)
    pipeline = coerce_pipeline(bounded.normalize_with, bounded.media_type)
    if isinstance(bounded, StagedEvidence) and bounded.size > 16 * MIB and pipeline:
        if bounded.normalize_with is not None:
            raise EvidenceRefusedError("explicit normalization exceeds 16 MiB; register the original with none")
        from vitruvio.ingest import documents

        document = (
            documents.unread_account("no text is extracted here from a file over 16 MiB; `ingest run` does it")
            if pipeline in documents.PIPELINES
            else None
        )
        pipeline = None
    else:
        pipeline, document = _document(bounded, pipeline)
    request = RegistrationRequest(
        media_type=bounded.media_type,
        actor=config.actor(),
        origin=bounded.origin,
        license=bounded.license,
        retention_policy=bounded.retention_policy,
        normalize_with=pipeline,
    )
    return bounded, request, document


class RegistrationOps:
    """Canonical registration, as operations."""

    def __init__(self, session: BrainSession) -> None:
        """
        Args:
            session (BrainSession): The shared session.
        """
        self.session = session

    @property
    def config(self) -> ResolvedConfig:
        """The resolved configuration, read through the session that owns it."""
        return self.session.config

    def register(self, evidence: Evidence | StagedEvidence) -> dict[str, Any]:
        """
        Register evidence as canonical.

        Registering does not declare the source *true*. The canonical module asserts that evidence was
        incorporated and preserved; every interpretation of it is a separate, cited block.

        Args:
            evidence (Evidence): The bytes, what they are, and where they came from. Its ``normalize_with``
                follows the usual policy: ``None`` applies the pipeline suggested for the media type, ``none``
                registers the bytes with no view. The view is part of the block's identity, so the same bytes
                under a different pipeline are a different block.

        Returns:
            dict[str, Any]: The block's identity, whether it was a duplicate, the new version, and the pipeline that
            ran -- ``None`` when no view was produced.
        """
        if isinstance(evidence, StagedEvidence):
            snapshot, request, document = requested(evidence, self.config)
            with self.session.write() as brain, translated(), snapshot.open_verified() as source:
                register_stream = getattr(brain, "register_stream", None)
                if register_stream is not None:
                    registered = register_stream(source, request, max_bytes=snapshot.size)
                elif snapshot.size <= 16 * MIB:
                    data = source.read(snapshot.size + 1)
                    if len(data) != snapshot.size:
                        raise EvidenceRefusedError("staged evidence size changed")
                    registered = brain.register(data, request)
                else:
                    raise EvidenceRefusedError("large evidence requires an SDK with register_stream")
        else:
            bounded, request, document = requested(evidence, self.config)
            with self.session.write() as brain, translated():
                registered = brain.register(bounded.data, request)
        return {**wire.registration(registered), "pipeline": request.normalize_with, "document": document}

    def replace(self, evidence: Evidence, *, supersedes: str) -> dict[str, Any]:
        """
        Register a newer edition of a source, and record that it supersedes the old one.

        There is no in-place edit of evidence: a new edition is a new block, and the precedence between them is
        a provenance edge rather than a field of either.

        Args:
            evidence (Evidence): The new edition. Its ``normalize_with`` follows the same policy as
                :meth:`register`; a newer edition without a view while the old one had one would be a regression
                of the very thing the view exists for.
            supersedes (str): The block the new edition takes precedence over.

        Returns:
            dict[str, Any]: The new block's identity, the version this produced, and the pipeline that ran.
        """
        from boltzmann.identity.digest import BlockId

        bounded, request, document = requested(evidence, self.config)
        with self.session.write() as brain, translated():
            result = brain.replace(bounded.data, request, BlockId.parse(supersedes))
        return {
            **wire.registration(result),
            "supersedes": supersedes,
            "pipeline": request.normalize_with,
            "document": document,
        }

    def put_content(self, evidence: Evidence) -> dict[str, Any]:
        """
        Store bytes addressably without registering a canonical block.

        For content a block will *reference* -- a normalized view produced elsewhere, an image a canonical
        block points at -- rather than content that is itself evidence. Nothing is committed, so the only fields
        read are the bytes and the media type: the origin, the licence and the retention policy describe a
        registration, and this makes none.

        Args:
            evidence (Evidence): The bytes and what they are.

        Returns:
            dict[str, Any]: The content reference.
        """
        bounded = evidence.bounded(self.config.project.ingest.max_bytes)
        with self.session.write() as brain, translated():
            reference = brain.put_content(bounded.data, bounded.media_type)
            return reference.model_dump(mode="json")
