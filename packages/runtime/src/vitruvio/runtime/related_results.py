"""Join search hits to the entities and relations taken from the same part of the same source."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from boltzmann.blocks.memory_type import MemoryType
from boltzmann.blocks.semantic import SemanticBlock, SemanticKind
from boltzmann.identity.digest import BlockId
from boltzmann.module.ledger import Ledger
from boltzmann.module.module import Module

from vitruvio.ingest.locators import parse_locator

LIMIT = 50
"""How many of each a match carries. A match on a whole source would otherwise bring everything taken from it."""

KINDS = {"entities": SemanticKind.CONCEPT, "relations": SemanticKind.RELATION}


def with_related(
    evidence: dict[str, Any],
    modules: Mapping[MemoryType, Module],
    ledger: Ledger,
    wanted: tuple[str, ...],
    *,
    include_superseded: bool = False,
) -> dict[str, Any]:
    """
    Add ``entities`` and ``relations`` to each match of a response copy.

    Args:
        evidence (dict[str, Any]): The search result.
        modules (Mapping[MemoryType, Module]): The brain's modules.
        ledger (Ledger): Who cites what, and where.
        wanted (tuple[str, ...]): Which of the two to add.
        include_superseded (bool): Whether to keep superseded and demoted blocks, which a search leaves out.

    Returns:
        dict[str, Any]: The result, each match with the lists asked for. ``related_truncated`` is there when one was cut.
    """
    semantic = modules.get(MemoryType.SEMANTIC)
    taken: dict[str, list[dict[str, Any]]] = {}

    def from_source(source: str) -> list[dict[str, Any]]:
        if source not in taken:
            taken[source] = [
                item
                for identity in sorted(ledger.dependents.get(BlockId.parse(source), ()), key=str)
                if semantic is not None
                and (include_superseded or ledger.is_accessible(identity))
                and (item := _item(semantic, ledger, identity)) is not None
            ]
        return taken[source]

    matches = []
    for hit in evidence["matches"]:
        parts = hit.get("sources") or []
        if hit["memory_type"] == "canonical":
            parts = [{"block_id": hit["block_id"], "locator": None}]
        found = {
            item["block_id"]: item
            for part in parts
            for item in from_source(part["block_id"])
            if item["block_id"] != hit["block_id"] and same_part(part.get("locator"), item["locator"])
        }
        added: dict[str, Any] = {}
        for name in wanted:
            items = [item for item in found.values() if item["kind"] == KINDS[name].value]
            added[name] = items[:LIMIT]
            if len(items) > LIMIT:
                added["related_truncated"] = True
        matches.append({**hit, **added})
    return {**evidence, "matches": matches}


def _item(semantic: Module, ledger: Ledger, identity: BlockId) -> dict[str, Any] | None:
    if identity not in semantic.composition.block_ids or not semantic.store.is_resolvable(identity):
        return None
    block = semantic.get(identity)
    if not isinstance(block, SemanticBlock) or block.kind not in KINDS.values():
        return None
    return {
        "block_id": str(identity),
        "kind": block.kind.value,
        "label": block.label,
        "statement": block.statement,
        "aliases": list(block.aliases or ()),
        "relations": [{"predicate": edge.predicate, "target": str(edge.target)} for edge in block.relations or ()],
        "locator": ledger.locators.get(identity),
    }


def same_part(matched: str | None, other: str | None) -> bool:  # noqa: PLR0911 -- one return per kind of locator
    """
    Whether something taken from ``other`` comes from the part of a source that matched.

    A match on the whole source takes everything. Otherwise the two must overlap, and what does not say where it comes
    from is left out rather than guessed. Speakers are ignored: people talk over each other.
    """
    if matched is None or matched == other:
        return True
    left, right = parse_locator(matched), parse_locator(other) if other else None
    if left is None or right is None:
        return False
    if "page" in left or "page" in right:
        if left.get("page") != right.get("page"):
            return False
        if left["kind"] == "page" or right["kind"] == "page":
            return True
    if left["kind"] != right["kind"]:
        return False
    if left["kind"] == "region":
        return left["unit"] == right["unit"] and _boxes_meet(left["xywh"], right["xywh"])
    if left["kind"] == "time":
        return bool(left["start_ms"] < right["end_ms"] and right["start_ms"] < left["end_ms"])
    return bool(left["start"] <= right["end"] and right["start"] <= left["end"])


def _boxes_meet(one: list[float], two: list[float]) -> bool:
    (ax, ay, aw, ah), (bx, by, bw, bh) = one, two
    return ax < bx + bw and bx < ax + aw and ay < by + bh and by < ay + ah


__all__ = ["same_part", "with_related"]
