"""Searching the brain, and explaining what the planner decided.

The two halves of one operation. `search` runs the plan and returns the evidence; `explain` runs the planner and
returns the plan without executing it, which is what makes a cost model auditable rather than merely fast.

Nothing here writes prose. The bundle is evidence with scores and provenance, and the caller decides what to say
about it -- which is the sentence the whole service layer exists to keep true.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date
from typing import Any, cast

from boltzmann.query.request import Query, RetrievalMode

from vitruvio.kernel import ResolvedConfig, UsageError, VitruvioError
from vitruvio.runtime import wire
from vitruvio.runtime.assembly import Capability
from vitruvio.runtime.coerce import block_id
from vitruvio.runtime.coerce import memory_type as coerce_memory_type
from vitruvio.runtime.mapping import translated
from vitruvio.runtime.retrieval_result import (
    DegradationResult,
    ExplanationResult,
    OperatorResult,
    SearchPlanResult,
    SearchResult,
)
from vitruvio.runtime.session import BrainSession


def _retrieval_mode(value: str | None, default: RetrievalMode) -> RetrievalMode:
    """
    The retrieval mode a caller asked for, or the configured default.

    An unknown name is a usage error and says so. ``RetrievalMode(value)`` raises ``ValueError``, which crossed the
    translation boundary as ``INTERNAL`` -- exit 1, "a bug in vitruvio" -- for what is a mistyped flag, and an agent
    reading that code is told to report a bug rather than to rephrase.

    Args:
        value (str | None): What ``--mode`` said, if anything.
        default (RetrievalMode): What an unqualified query means, from the configuration.

    Returns:
        RetrievalMode: The mode to plan with.

    Raises:
        UsageError: When ``value`` names no mode; the hint lists the ones that exist.
    """
    if not value:
        return default
    try:
        return RetrievalMode(value)
    except ValueError:
        accepted = ", ".join(mode.value for mode in RetrievalMode)
        raise UsageError(f"{value!r} is not a retrieval mode", hint=f"one of: {accepted}") from None


def _date_bound(value: str | None, *, upper: bool) -> str | None:
    """Expand a calendar date to the inclusive UTC bounds accepted by the protocol."""
    if value is None or len(value) != 10:
        return value
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return value
    if parsed.isoformat() != value:
        return value
    return f"{value}T{'23:59:59' if upper else '00:00:00'}Z"


class RetrievalOps:
    """Retrieval, as operations."""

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

    def _build_query(
        self,
        text: str,
        *,
        memory_types: Iterable[str] | None,
        subject: str | None,
        since: str | None,
        until: str | None,
        tags: Iterable[str] | None,
        classes: Iterable[str] | None,
        evidence: Iterable[str] | None,
        include_superseded: bool,
        mode: str | None,
        limit: int,
        expand_depth: int,
        modalities: Iterable[str] | None,
        media_types: Iterable[str] | None,
    ) -> Query:
        """
        Build the declarative query.

        One place, so ``search`` and ``explain`` cannot drift on what a filter means -- an explanation of a different
        query than the one that ran would be worse than no explanation.

        Returns:
            Query: The query. It names no index, by protocol: which to consult is the planner's decision.
        """
        from boltzmann.catalog import Catalog
        from boltzmann.query.request import QueryHints

        from vitruvio.planner.media import MODALITIES, MediaFilters

        since = _date_bound(since, upper=False)
        until = _date_bound(until, upper=True)
        if since and until and since > until:
            raise UsageError("since must be before or equal to until")
        kinds = list(modalities or ())
        if unknown := sorted(set(kinds) - set(MODALITIES)):
            raise UsageError(f"unknown modality {unknown[0]!r}", hint=f"use {', '.join(MODALITIES)}")
        brain = self.session.brain(Capability.RETRIEVE)
        with translated():
            catalog = Catalog(brain.modules()) if classes else None
            class_ids = []
            for reference in classes or ():
                scheme, separator, label = reference.partition("/")
                if not separator or not scheme or not label:
                    raise UsageError(
                        f"catalog class {reference!r} is not a scheme/label reference",
                        hint="use the exact case-sensitive scheme and label",
                    )
                assert catalog is not None
                class_ids.append(catalog.class_id(scheme, label))

            return Query(
                text=text,
                filters=MediaFilters(
                    memory_types=[coerce_memory_type(item) for item in memory_types] if memory_types else None,
                    subject=subject,
                    since=since,
                    until=until,
                    tags=list(tags) if tags else None,
                    classes=class_ids or None,
                    evidence=[block_id(item) for item in evidence] if evidence else None,
                    include_superseded=include_superseded,
                    modalities=cast(Any, kinds) or None,
                    media_types=list(media_types or ()) or None,
                ),
                hints=QueryHints(
                    mode=_retrieval_mode(mode, self.config.project.planner.mode_default),
                    limit=limit,
                    expand_depth=expand_depth,
                ),
            )

    def search(
        self,
        text: str = "",
        *,
        memory_types: Iterable[str] | None = None,
        subject: str | None = None,
        since: str | None = None,
        until: str | None = None,
        tags: Iterable[str] | None = None,
        classes: Iterable[str] | None = None,
        evidence: Iterable[str] | None = None,
        include_superseded: bool = False,
        mode: str | None = None,
        limit: int = 10,
        expand_depth: int = 0,
        diagnostics: bool = False,
        include_media: bool = False,
        include_entities: bool = False,
        include_relations: bool = False,
        modalities: Iterable[str] | None = None,
        media_types: Iterable[str] | None = None,
    ) -> SearchResult:
        """
        Retrieve evidence.

        The query names no index. Which indices to consult, and how to combine them, is the planner's decision
        -- that is the protocol's rule, not an implementation convenience.

        Args:
            text (str): What to look for.
            memory_types (Iterable[str] | None): Restrict to these modules. This is the filter that stops
                "what happened in May" from competing with "define a Fourier series".
            subject (str | None): Restrict to one subject.
            since (str | None): RFC3339 lower bound on ``occurred_at``.
            until (str | None): RFC3339 upper bound.
            tags (Iterable[str] | None): Require these tags.
            classes (Iterable[str] | None): Require canonical evidence in every ``scheme/label`` class.
            evidence (Iterable[str] | None): Require citation of these canonical blocks.
            include_superseded (bool): Include blocks a newer one has superseded.
            mode (str | None): A retrieval hint. It restricts the plans considered; it does not choose one.
            limit (int): How many matches to return.
            expand_depth (int): How far to expand along graph edges.
            include_media (bool): Resolve original media references for returned matches.
            include_entities (bool): Add the concepts taken from the same part of the same source to each match.
            include_relations (bool): Add the relations taken from there.
            modalities (Iterable[str] | None): Restrict to sources of these kinds and what cites them: ``audio``,
                ``document``, ``image``, ``text`` or ``video``.
            media_types (Iterable[str] | None): Restrict to sources of these media types and what cites them.
            diagnostics (bool): Include query-scoped visual data for a human interface. Ordinary API calls leave it
                off because projecting embeddings has a cost and is not part of an Evidence Bundle.

        Returns:
            SearchResult: An Evidence Bundle. Blocks, provenance and scores -- never prose.
        """
        query = self._build_query(
            text,
            memory_types=memory_types,
            subject=subject,
            since=since,
            until=until,
            tags=tags,
            classes=classes,
            evidence=evidence,
            include_superseded=include_superseded,
            mode=mode,
            limit=limit,
            expand_depth=expand_depth,
            modalities=modalities,
            media_types=media_types,
        )
        brain = self.session.brain(Capability.RETRIEVE)
        with translated():
            bundle = brain.search(query)
            payload = wire.evidence(bundle)

        planner = getattr(brain, "planner", None)
        spans = getattr(planner, "last_spans", {})
        for match in payload["matches"]:
            if span := spans.get(match["block_id"]):
                match["span"] = {"start": span[0], "end": span[1], "excerpt": span[2]}
        explanation = getattr(planner, "last_explanation", None)
        if explanation is not None:
            plan: SearchPlanResult = {
                "signature": explanation.chosen.signature,
                "intent": explanation.intent.kind,
                "indices_consulted": {scope: list(kinds) for scope, kinds in explanation.indices_consulted.items()},
                "indices_available": {scope: list(kinds) for scope, kinds in explanation.indices_available.items()},
                "operators": [
                    cast(OperatorResult, item.model_dump(mode="json")) for item in explanation.chosen.operators
                ],
                "est_cost_us": explanation.chosen.total_est_cost_us,
                "est_recall": explanation.chosen.est_recall,
                "degradations": [
                    cast(DegradationResult, item.model_dump(mode="json")) for item in explanation.degradations
                ],
            }
            from vitruvio.embeddings.tag import without_precision
            from vitruvio.indices import VectorIndex

            declared = self.config.project.text_embedder
            plan["declared_embedding"] = (
                f"{declared.provider}/{declared.model_id or declared.model}@{declared.revision or 'unpinned'}"
            )
            used = [
                index
                for scope, indices in brain.indices.items()
                if "vector" in plan["indices_consulted"].get(str(scope), [])
                for index in indices
                if isinstance(index, VectorIndex) and index.population
            ]
            plan["used_embeddings"] = sorted({index.expected_model_tag for index in used})
            stored_tags = (
                {
                    without_precision(ref.embedding_model)
                    for ref in brain.snapshot().modules.values()
                    if ref.embedding_model and ref.index_digest
                }
                if mode == "semantic"
                else set()
            )
            hashing = any(index.embedder.tag.is_fallback for index in used)
            missing = mode == "semantic" and not used
            changed = stored_tags and not stored_tags.issubset(
                {without_precision(tag) for tag in plan["used_embeddings"]}
            )
            if missing or changed or (hashing and (not declared.is_fallback or mode == "semantic")):
                plan["degradations"].append(
                    {
                        "kind": "embedding_fallback",
                        "detail": (
                            "Semantic search used no vector index."
                            if missing
                            else "Local hashing was used for this query."
                            if hashing
                            else "The query model differs from the stored embedding model."
                        ),
                        "recall_before": None,
                        "recall_after": None,
                    }
                )
            payload["plan"] = plan
            if diagnostics:
                from vitruvio.runtime.query_diagnostics import query_diagnostics

                visual = query_diagnostics(brain, text, list(payload["matches"]), explanation)
                payload["diagnostics"] = visual
                # GraphExpand executes over a federated view, so its operator scope is not the complete set of graph
                # indices touched. The human plan view names the actual scopes from the diagnostic pass.
                for scope in visual["graph"]["scopes"]:
                    kinds = plan["indices_consulted"].setdefault(scope, [])
                    if "graph" not in kinds:
                        kinds.append("graph")
                        kinds.sort()
        related = tuple(
            name for name, asked in (("entities", include_entities), ("relations", include_relations)) if asked
        )
        if related:
            from boltzmann.module.ledger import Ledger

            from vitruvio.runtime.related_results import with_related

            modules = brain.modules()
            ledger = planner.ledger_for(modules)[0] if planner is not None else Ledger.of(modules)
            payload = cast(
                SearchResult,
                with_related(
                    cast(dict[str, Any], payload), modules, ledger, related, include_superseded=include_superseded
                ),
            )
        if not include_media:
            return payload
        from vitruvio.runtime.media_results import with_media
        from vitruvio.runtime.ops.inspection import InspectionOps

        return cast(SearchResult, with_media(InspectionOps(self.session), cast(dict[str, Any], payload)))

    def explain(
        self,
        text: str = "",
        *,
        memory_types: Iterable[str] | None = None,
        subject: str | None = None,
        since: str | None = None,
        until: str | None = None,
        tags: Iterable[str] | None = None,
        classes: Iterable[str] | None = None,
        evidence: Iterable[str] | None = None,
        include_superseded: bool = False,
        mode: str | None = None,
        limit: int = 10,
        expand_depth: int = 0,
        modalities: Iterable[str] | None = None,
        media_types: Iterable[str] | None = None,
        analyze: bool = False,
    ) -> ExplanationResult:
        """
        Report how a query would be answered, or was.

        Args:
            analyze (bool): Execute and record actuals, so the estimates can be checked against them. Without it,
                nothing runs and only the estimates are reported.

        Returns:
            ExplanationResult: The full explanation: the chosen plan, the alternatives with their costs, each
            predicate's disposition, and which indices were available but not chosen.
        """
        query = self._build_query(
            text,
            memory_types=memory_types,
            subject=subject,
            since=since,
            until=until,
            tags=tags,
            classes=classes,
            evidence=evidence,
            include_superseded=include_superseded,
            mode=mode,
            limit=limit,
            expand_depth=expand_depth,
            modalities=modalities,
            media_types=media_types,
        )
        brain = self.session.brain(Capability.RETRIEVE)
        planner = getattr(brain, "planner", None)
        if planner is None or not hasattr(planner, "explain"):
            raise VitruvioError(
                "no cost-based planner is configured, so there is no plan to explain",
                hint="the SDK's linear scan has no plan; register indices with `vitruvio index build`",
            )

        with translated():
            modules = brain.modules()
            if analyze:
                _, explanation = planner.analyze(query, modules)
            else:
                explanation = planner.explain(query, modules)
        return cast(ExplanationResult, explanation.model_dump(mode="json"))
