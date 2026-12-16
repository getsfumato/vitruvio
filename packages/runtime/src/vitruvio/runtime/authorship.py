"""Join provenance, snapshot history, and SSH authentication into one audit projection.

Blocks are immutable but they are not signed one by one.  A creation claim lives in provenance, the provenance
record enters through a snapshot, and the snapshot is what detached SSH signatures authorize.  Keeping that join
here gives the CLI, TUI, and future protocol adapters one honest answer instead of three approximations.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from boltzmann.blocks.memory_type import MemoryType
from boltzmann.brain import Brain
from boltzmann.identity.digest import BlockId
from boltzmann.module.composition import Composition
from boltzmann.module.module import Module
from boltzmann.module.snapshot import Snapshot

from vitruvio.runtime.provenance import ProvenanceRead, decode_record

CREATION_RECORDS = frozenset({"registration", "derivation"})


@dataclass(frozen=True, slots=True)
class Membership:
    """A provenance composition membership together with any reason it cannot support attribution."""

    members: frozenset[str]
    evidence_gaps: tuple[str, ...] = ()


class AuthorshipAudit:
    """A request-scoped audit cache over one opened brain."""

    def __init__(self, brain: Brain, *, policy: Any) -> None:
        self.brain = brain
        self.policy = policy
        self._snapshots: dict[str, Snapshot] | None = None
        self._members: dict[str, Membership] = {}
        self._introductions: dict[str, Membership] = {}
        self._introduced_by: dict[str, list[str]] | None = None
        self._reports: dict[str, dict[str, Any]] = {}
        self._integrity: dict[str, bool] = {}
        self._intact_modules: dict[tuple[Any, ...], bool] = {}
        self._intact_blocks: dict[BlockId, bool] = {}

    def claims(self, read: ProvenanceRead) -> dict[str, dict[str, Any]]:
        """Project creation records returned for a set of block subjects, grouped by subject."""
        grouped: dict[str, list[dict[str, Any]]] = {}
        for provenance_id, record in read.records:
            if record.get("record_type") not in CREATION_RECORDS:
                continue
            subject = record.get("block")
            actor = record.get("actor")
            if not isinstance(subject, str) or not isinstance(actor, dict):
                continue
            grouped.setdefault(subject, []).append(self._claim(provenance_id, record))

        return {
            block_id: {
                "applicable": True,
                "complete": read.complete and all(claim["complete"] for claim in claims),
                "provenance": read.metadata(),
                "claims": claims,
            }
            for block_id, claims in grouped.items()
        }

    def empty(self, read: ProvenanceRead) -> dict[str, Any]:
        """The explicit no-claim shape, preserving whether the lookup was complete."""
        return {"applicable": True, "complete": read.complete, "provenance": read.metadata(), "claims": []}

    def participants(self, snapshot: Snapshot) -> dict[str, Any]:
        """Actors and assisting parties introduced by one snapshot relative to its first parent."""
        introduced = self._introduced(snapshot)
        actors: dict[str, dict[str, Any]] = {}
        assisted: dict[str, dict[str, Any]] = {}
        gaps = list(introduced.evidence_gaps)
        for identity in sorted(introduced.members):
            parsed = BlockId.parse(identity)
            if not self.brain.store.is_resolvable(parsed):
                gaps.append(f"provenance record {identity} is not resolvable")
                continue
            try:
                record = decode_record(self.brain.store.get_block(parsed))
            except Exception:
                record = None
            if record is None:
                gaps.append(f"provenance record {identity} is unreadable")
                continue
            actor = record.get("actor")
            if isinstance(actor, dict) and isinstance(actor.get("id"), str):
                actors[actor["id"]] = actor
            for collaborator in record.get("assisted_by") or ():
                if isinstance(collaborator, dict) and isinstance(collaborator.get("id"), str):
                    assisted[collaborator["id"]] = collaborator
        return {
            "actors": [actors[key] for key in sorted(actors)],
            "assisted_by": [assisted[key] for key in sorted(assisted)],
            "complete": not gaps,
            "evidence_gaps": gaps,
        }

    def authenticate(self, snapshot: Snapshot) -> dict[str, Any]:
        """Authenticate one historical snapshot without rehashing every module it references.

        Signatures and trust policy answer whether the snapshot was authorized. Merkle integrity is a separate,
        whole-brain operation and is deliberately reserved for lifecycle history/status calls; a browse page must
        not hash an entire historical brain once per introducing snapshot merely to display its creator.
        """
        key = str(snapshot.digest)
        if key in self._reports:
            return self._reports[key]
        report = self.brain.authenticate(snapshot.digest, policy=self.policy)
        payload = report.model_dump(mode="json")
        payload["state"] = report.state.value
        self._reports[key] = payload
        return payload

    def integrity(self, snapshot: Snapshot) -> bool:
        """Whether one historical brain verifies, sharing across snapshots what content addressing makes shareable.

        This asserts what ``Brain.verify()`` asserts for the brain as it stood at ``snapshot``: every installed
        module's stored composition reproduces the root the snapshot files it under, every membership proof
        recomputes against that root, and every resolvable block that is not tombstoned hashes to the identity it
        is filed under. What changes is how often the same bytes are read. Histories overlap almost completely --
        consecutive snapshots share every module a write did not touch and nearly every block of the one it did --
        and a block's bytes either hash to its identity or they do not, whichever snapshot is asking. So one audit
        hashes a block once and proves a module version once, and a history of ``n`` snapshots costs about one
        whole-brain verification plus the Merkle work of each distinct version, not ``n`` whole-brain
        verifications.

        That rests on the store not changing underneath one audit, which is the same assumption the request-scoped
        report cache already makes.
        """
        key = str(snapshot.digest)
        if key not in self._integrity:
            historical = Brain(
                self.brain.store,
                actor=self.brain.actor,
                snapshot=snapshot,
                assisted_by=self.brain.assisted_by,
                policy=self.brain.policy,
            )
            self._integrity[key] = all(self._module_intact(historical, kind) for kind in snapshot.installed)
        return self._integrity[key]

    def _module_intact(self, historical: Brain, kind: MemoryType) -> bool:
        """One module version of one historical brain, proved once per audit.

        A version is named by everything the check reads: the composition document, the root it must reproduce
        and the tombstones that excuse a block from being hashed. Two snapshots that file the same three are
        asking the same question, so the second is answered from the first.
        """
        reference = historical.snapshot().modules[kind]
        version = (
            kind,
            str(reference.root),
            str(reference.composition),
            frozenset(reference.tombstones or ()),
        )
        if version not in self._intact_modules:
            # `Brain.module` is where the SDK refuses a composition that does not reproduce its recorded root. It
            # raises, and that is left to raise: a version that gave no answer is not remembered, so every
            # snapshot naming it meets the same refusal the SDK would give it.
            module = historical.module(kind)
            self._intact_modules[version] = module.composition.verify() and self._blocks_intact(module)
        return self._intact_modules[version]

    def _blocks_intact(self, module: Module) -> bool:
        """Every block a module version still answers for hashes to the identity it is filed under.

        The verdict on a block is kept, not the fact that it was looked at: bytes that do not hash to their
        identity fail every version that still commits to them and pass one that tombstoned them, exactly as the
        SDK decides. A block with a verdict was resolvable when it got one, so it is not asked for again.
        """
        store = self.brain.store
        for identity in module.composition:
            if identity in module.tombstones:
                continue
            intact = self._intact_blocks.get(identity)
            if intact is None:
                if not store.is_resolvable(identity):
                    continue
                intact = self._intact_blocks[identity] = store.get_block(identity).block_id == identity
            if not intact:
                return False
        return True

    def snapshots(self) -> dict[str, Snapshot]:
        """Every resolvable retained or reachable snapshot, including discarded branches."""
        if self._snapshots is not None:
            return self._snapshots
        found: dict[str, Snapshot] = {}
        # Retention and ancestry are different dimensions. A deliberate rollback moves HEAD to an ancestor while
        # retaining the snapshot that held the discarded local work, so reachable_history() alone would erase the
        # very audit row that makes the rollback recoverable. Start from the SDK's ordered retained roots, then add
        # every merged-in ancestor reachable from the current head.
        for snapshot in self.brain.history():
            found[str(snapshot.digest)] = snapshot
        reachable = self.brain.reachable_history()
        if not reachable:
            self._snapshots = found
            return found
        current = self.brain.snapshot()
        found[str(current.digest)] = current
        for digest in reachable:
            key = str(digest)
            if key in found or not self.brain.store.is_resolvable(digest):
                continue
            try:
                found[key] = Snapshot.from_document(self.brain.store.get_bytes(digest))
            except Exception:
                continue
        self._snapshots = found
        return found

    def unresolved_history(self) -> list[str]:
        """Reachable snapshot digests whose documents are not readable."""
        resolved = self.snapshots()
        return sorted(str(digest) for digest in self.brain.reachable_history() if str(digest) not in resolved)

    def _claim(self, provenance_id: str, record: dict[str, Any]) -> dict[str, Any]:
        candidates = (self._introduction_map()).get(provenance_id, [])
        snapshot = self._oldest(candidates)
        actor = record.get("actor") or {}
        actor_id = actor.get("id") if isinstance(actor, dict) else None
        result: dict[str, Any] = {
            "actor": actor,
            "assisted_by": record.get("assisted_by") or [],
            "record_type": record.get("record_type"),
            "provenance": provenance_id,
            "snapshot": str(snapshot.digest) if snapshot else None,
            "actor_verified": None,
            "snapshot_authenticity": None,
            "snapshot_authorized": None,
            "signature_subjects": [],
            "trust_root": None,
            "pinned": False,
            "complete": snapshot is not None,
        }
        if snapshot is None:
            return result

        try:
            report = self.authenticate(snapshot)
        except Exception:
            result["complete"] = False
            return result
        attribution = report.get("attribution") or {}
        if actor_id in attribution.get("verified", []):
            result["actor_verified"] = True
        elif actor_id in attribution.get("asserted", []):
            result["actor_verified"] = False
        result.update(
            snapshot_authenticity=report.get("state"),
            snapshot_authorized=report.get("state") == "authorized",
            signature_subjects=sorted(
                {
                    verdict["subject"]
                    for verdict in report.get("signatures", [])
                    if verdict.get("subject") and verdict.get("outcome") in {"valid", "valid_as_proposal"}
                }
            ),
            trust_root=report.get("trust_root"),
            pinned=bool(report.get("pinned")),
            complete=result["complete"] and not attribution.get("evidence_gaps"),
        )
        return result

    def _oldest(self, digests: Iterable[str]) -> Snapshot | None:
        snapshots = self.snapshots()
        candidates = [snapshots[digest] for digest in digests if digest in snapshots]
        return min(candidates, key=lambda item: (str(item.created_at), str(item.digest)), default=None)

    def _introduction_map(self) -> dict[str, list[str]]:
        if self._introduced_by is not None:
            return self._introduced_by
        found: dict[str, list[str]] = {}
        for digest, snapshot in self.snapshots().items():
            for identity in self._introduced(snapshot).members:
                found.setdefault(identity, []).append(digest)
        self._introduced_by = found
        return found

    def _introduced(self, snapshot: Snapshot) -> Membership:
        key = str(snapshot.digest)
        if key in self._introductions:
            return self._introductions[key]
        current = self._membership(snapshot)
        if current.evidence_gaps:
            self._introductions[key] = current
            return current
        if snapshot.first_parent is None:
            self._introductions[key] = current
            return current
        parent = self.snapshots().get(str(snapshot.first_parent))
        if parent is None:
            result = Membership(
                frozenset(),
                (f"parent snapshot {snapshot.first_parent} is not resolvable; introductions are unknown",),
            )
            self._introductions[key] = result
            return result
        inherited = self._membership(parent)
        if inherited.evidence_gaps:
            result = Membership(frozenset(), inherited.evidence_gaps)
            self._introductions[key] = result
            return result
        result = Membership(current.members - inherited.members)
        self._introductions[key] = result
        return result

    def _membership(self, snapshot: Snapshot) -> Membership:
        key = str(snapshot.digest)
        if key in self._members:
            return self._members[key]
        reference = snapshot.modules.get(MemoryType.PROVENANCE)
        if reference is None:
            result = Membership(frozenset())
            self._members[key] = result
            return result
        try:
            composition = Composition.from_document(self.brain.store.get_bytes(reference.composition))
        except Exception as error:
            result = Membership(
                frozenset(),
                (
                    (
                        f"snapshot {key} provenance composition {reference.composition} is unreadable: "
                        f"{type(error).__name__}: {error}"
                    ),
                ),
            )
            self._members[key] = result
            return result
        result = Membership(frozenset(str(identity) for identity in composition.block_ids))
        self._members[key] = result
        return result


__all__ = ["CREATION_RECORDS", "AuthorshipAudit"]
