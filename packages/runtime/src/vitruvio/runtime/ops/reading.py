"""Reading with a model the pages a library could not, and keeping what it read as passages.

Outside every write transaction: a model call takes seconds, and nothing it answers changes the original. The passages
cite the canonical block and name the model, so all of them can be found and dropped by producer. See ADR-0034.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Callable, Iterable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from vitruvio.ingest.passages import passage_subject
from vitruvio.runtime.assembly import Capability
from vitruvio.runtime.coerce import block_id
from vitruvio.runtime.coerce import memory_type as coerce_memory_type

if TYPE_CHECKING:
    from vitruvio.ingest.ocr import OcrReader
    from vitruvio.kernel.config import OcrSpec
    from vitruvio.runtime.session import BrainSession

BATCH = 8
"""Pages drawn, read and kept at a time. An interruption costs one batch, and no more than this is held as pictures."""

BEYOND = "over-max-pages"
NO_TEXT_NOW = "Read again, and no text was found"
REMOVED = "removed"
"""Somebody dropped or redacted what was read from the page. Reading it again would bring it back."""


@dataclass(slots=True)
class Allowance:
    """What several documents may spend together on a model, and what they have spent."""

    pages: int
    until: float
    """The :func:`time.monotonic` moment after which nothing more is sent."""
    sent: int = 0
    read: int = 0
    note: Callable[[int], None] | None = None
    """Told how many pages count as sent, before they are. When it raises, they are not."""

    def spend(self, pages: int) -> None:
        """Count pages about to be sent."""
        if self.note:
            self.note(self.sent + pages)
        self.sent += pages


allowance: ContextVar[Allowance | None] = ContextVar("ocr_allowance", default=None)
"""Set by a caller that ingests many documents under one limit, such as a server job. Each document has its own without."""


@dataclass(slots=True)
class Passage:
    """One passage of a document, and whether it still counts."""

    identity: Any
    producer: str | None
    """``None`` when a person supplied it with a collaborator, a record that names no producer."""
    payload: dict[str, Any]
    standing: bool
    dropped: bool
    redacted: bool
    corrected: bool = False
    """Replaced by a block somebody wrote, and not by another reading of the place."""
    emptied: bool = False
    """Demoted because its place was read again and held no text."""
    withdrawn: bool = False
    """Corrected, or demoted by somebody."""

    @property
    def by_model(self) -> bool:
        """Whether a model read it, as opposed to a person supplying it."""
        from vitruvio.ingest.passages import MODEL

        return self.producer is not None and json.loads(self.producer or "{}").get("method") == MODEL

    @property
    def part(self) -> int:
        """Its place in the page."""
        found = re.search(r"part (\d+)", str(self.payload.get("label")))
        return int(found[1]) if found else 0


@dataclass(slots=True)
class Batch:
    """What became of a few pages."""

    texts: dict[int, str] = field(default_factory=dict)
    blank: set[int] = field(default_factory=set)
    """Those with nothing on them, which were never sent. Their text is in ``texts``, empty."""
    failed: dict[int, str] = field(default_factory=dict)
    problem: str | None = None
    sent: int = 0
    """Pictures sent, whether or not they were read. This is what a provider charges for."""


def _originals(brain: Any, source: str) -> tuple[str, list[Any]]:
    """The digest of a document, and every canonical block that holds it: another view of the same file is another."""
    canonical = brain.module(coerce_memory_type("canonical"))
    blob = str(getattr(canonical.get(block_id(source)), "blob", ""))
    readable = (identity for identity in canonical.block_ids if brain.store.is_resolvable(identity))
    return blob, [identity for identity in readable if str(getattr(canonical.get(identity), "blob", "")) == blob]


def _emptied(brain: Any) -> set[Any]:
    """The blocks demoted because their place was read again and held no text."""
    provenance = brain.module(coerce_memory_type("provenance"))
    records = [
        provenance.get(identity).record for identity in provenance.block_ids if brain.store.is_resolvable(identity)
    ]
    return {record.block for record in records if getattr(record, "reason", None) == NO_TEXT_NOW}


def passages_of(session: BrainSession, source: str) -> dict[str, list[Passage]]:
    """Every passage that cites a document, by locator, those no longer in force included."""
    from boltzmann.module.ledger import Ledger

    brain = session.brain(Capability.RETRIEVE)
    modules = brain.modules()
    ledger = Ledger.of(modules)
    blob, originals = _originals(brain, source)
    found: dict[str, list[Passage]] = {}
    for identity in set().union(*(ledger.dependents.get(original, set()) for original in originals)):
        producer = ledger.producers.get(identity)
        redacted = brain.store.has(identity) and not brain.store.is_resolvable(identity)
        module = next((item for item in modules.values() if identity in item), None)
        payload: dict[str, Any] = {}
        if module is not None and not redacted:
            payload = module.get(identity).payload()
        # Whatever was redacted at a place counts, because its content no longer says what it was.
        if producer is not None and producer.id != "vitruvio.passages" and not redacted:
            continue
        # A record with a collaborator names no producer. The subject of a passage is computed from its text and its
        # original, so it says what this is.
        subject = passage_subject(blob, str(payload.get("statement")))
        if producer is None and not redacted and payload.get("subject") != subject:
            continue
        found.setdefault(ledger.locators.get(identity, ""), []).append(
            Passage(
                identity=identity,
                producer=producer.version if producer is not None and producer.id == "vitruvio.passages" else None,
                payload=payload,
                standing=bool(payload) and ledger.is_accessible(identity),
                dropped=module is None and identity in ledger.removed,
                redacted=redacted,
            )
        )
    passages = {item.identity: item for items in found.values() for item in items}
    demoted = passages.keys() & ledger.demoted
    emptied = _emptied(brain) if demoted else set()
    for identity, item in passages.items():
        # What was dropped since replaces nothing. It cannot be told what it was, either.
        successors = {
            found for found in ledger.successors_of(identity) if any(found in held for held in modules.values())
        }
        item.corrected = bool(successors - passages.keys())
        item.emptied = identity in emptied
        item.withdrawn = item.corrected or identity in demoted - emptied
    return found


def relabelled(held: dict[str, list[Passage]], item: dict[str, Any]) -> dict[str, Any]:
    """
    The same passage under a label that lets it be in force.

    A block is its content, and one that lost its precedence never recovers it. Words that come back after another
    reading replaced them, and words a person confirms after a model read them, need a block of their own. Words that
    somebody corrected or demoted stay as that person left them.

    Args:
        held (dict[str, list[Passage]]): From :func:`passages_of`, before anything is committed.
        item (dict[str, Any]): A passage to commit.
    """
    from vitruvio.ingest.passages import MODEL

    payload = item["payload"]
    label = payload.get("label")
    if label is None:
        return item
    by_model = json.loads(item["producer_version"]).get("method") == MODEL
    same = [
        passage
        for passage in held.get(item["locator"], [])
        if passage.payload.get("statement") == payload["statement"]
        and str(passage.payload.get("label")).partition(", reading ")[0] == label
    ]
    for passage in same:
        if passage.standing and (by_model or not passage.by_model):
            return {**item, "payload": {**payload, "label": passage.payload["label"]}}
    # A dropped block no longer says what it held, and these may be its words: its label would not be in force again.
    if not same and not any(passage.dropped for passage in held.get(item["locator"], [])):
        return item
    for passage in same:
        if passage.withdrawn:
            return {**item, "payload": {**payload, "label": passage.payload["label"]}}
    # Counting what was dropped too, so a number is never used twice.
    return {**item, "payload": {**payload, "label": f"{label}, reading {len(held[item['locator']]) + 1}"}}


def _fingerprint(texts: Iterable[str]) -> str:
    """What a reading said, without saying it. Empty when it said nothing."""
    joined = "\n".join(texts)
    return hashlib.sha256(joined.encode()).hexdigest() if joined else ""


def retire(session: BrainSession, source: str, readings: Iterable[tuple[str, str, list[dict[str, Any]]]]) -> int:
    """
    Let new readings take precedence over everything else that was read from the same places.

    Args:
        session (BrainSession): The shared session.
        source (str): The canonical block.
        readings (Iterable[tuple[str, str, list[dict[str, Any]]]]): Locator, memory type and the payloads now in
            force. None of them means that the place holds no text.

    Returns:
        int: How many passages lost their precedence.
    """
    from vitruvio.runtime.ops.retention import RetentionOps

    held = passages_of(session, source)
    retention = RetentionOps(session)
    count = 0
    for locator, kind, payloads in readings:
        items = held.get(locator, [])
        standing = [item for item in items if item.standing]
        current = [item for item in standing if any(payload.items() <= item.payload.items() for payload in payloads)]
        rejected = [
            payload
            for payload in payloads
            if any(item.withdrawn and payload.items() <= item.payload.items() for item in items)
        ]
        # Part of the new reading is not in force itself, and half a page must not replace a whole one. A part that
        # somebody corrected is not missing.
        if len(current) < len(payloads) - len(rejected) or (rejected and not current):
            continue
        for old in standing:
            if old in current:
                continue
            if current:
                successor = next((item for item in current if item.part == old.part), current[-1])
                retention.supersede(
                    str(successor.identity), superseded=str(old.identity), memory_type=kind, reason="Updated rendition"
                )
            else:
                retention.demote(str(old.identity), memory_type=kind, reason=NO_TEXT_NOW)
            count += 1
    return count


class PageReader:
    """One document's unread pages, against one configured model."""

    def __init__(self, session: BrainSession, reader: OcrReader, spec: OcrSpec, *, dry_run: bool = False) -> None:
        """
        Args:
            session (BrainSession): The shared session.
            reader (OcrReader): The model.
            spec (OcrSpec): For the ceiling on pages.
            dry_run (bool): Write nothing.
        """
        self.session = session
        self.reader = reader
        self.spec = spec
        self.dry_run = dry_run

    def account(self) -> dict[str, Any]:
        """The empty report: which model, and what became of each page."""
        return {
            "provider": self.spec.provider,
            "model": self.spec.model,
            "read": [],
            "held": [],
            "pending": [],
            "sent": 0,
            "problem": None,
        }

    def held(self, source: str, unit: str) -> tuple[dict[int, str], set[int]]:
        """
        The pages that need no reading.

        Those a person supplied, those this model already read, and those it found empty or read word for word as an
        earlier one did, neither of which leaves a passage of its own.

        Returns:
            tuple[dict[int, str], set[int]]: The text in force for each of them, and the pages whose reading somebody
            removed, which are not read again.
        """
        seen = self._seen(source)
        places = {
            int(place[1]): items
            for locator, items in passages_of(self.session, source).items()
            if (place := re.fullmatch(rf"{unit}=(\d+)", locator))
        }
        texts: dict[int, str] = {}
        removed: set[int] = set()
        for number in places.keys() | seen.keys():
            items = places.get(number, [])
            standing = sorted((item for item in items if item.standing), key=lambda item: item.part)
            state = self._state(items, standing, seen.get(number))
            if state is None:
                continue
            if state == REMOVED and not standing:
                removed.add(number)
                continue
            supplied = [item for item in standing if not item.by_model]
            text = supplied or self._repaired(standing)
            texts[number] = "\n".join(str(item.payload["statement"]) for item in text)
        return texts, removed

    def _state(self, items: list[Passage], standing: list[Passage], seen: str | None) -> str | None:
        """``held``, ``removed``, or ``None`` for a page this model should read."""
        if any(item.redacted for item in items):
            return REMOVED
        mine = [item for item in items if item.producer == self.reader.producer]
        corrected = any(item.corrected for item in items)
        if mine:
            blank = any(item.emptied for item in items)
            return "held" if standing or corrected or blank else REMOVED
        if corrected or any(not item.by_model for item in standing) or seen == "":
            return "held"
        if seen is None:
            return None
        # The note is shared by the branches of a brain, so it only counts while the words it speaks of are here, in
        # force or not, or were here until somebody dropped them.
        if any(item.dropped for item in items):
            return "held" if standing else REMOVED
        readings: dict[tuple[str | None, str], list[Passage]] = {}
        for item in sorted(items, key=lambda item: item.part):
            reading = str(item.payload.get("label")).partition(", reading ")[2]
            readings.setdefault((item.producer, reading), []).append(item)
        found = [standing, *readings.values()]
        same = any(_fingerprint(str(item.payload["statement"]) for item in items) == seen for items in found)
        return "held" if same else None

    def _repaired(self, standing: list[Passage]) -> list[Passage]:
        """Finish what an interruption left between keeping a reading and retiring the one before it."""
        from vitruvio.runtime.ops.retention import RetentionOps

        mine = {item.part: item for item in standing if item.producer == self.reader.producer}
        kept = []
        for item in standing:
            newer = mine.get(item.part, item)
            if newer is item:
                kept.append(item)
            elif not self.dry_run:
                RetentionOps(self.session).supersede(
                    str(newer.identity),
                    superseded=str(item.identity),
                    memory_type="semantic",
                    reason="Updated rendition",
                )
        return kept

    def plan(self, data: bytes, media_type: str, numbers: list[int], unit: str) -> list[int]:
        """Which of these would be sent. Pictures are drawn to know, because many are icons; a page rarely is one."""
        from vitruvio.ingest import documents

        if unit == "page":
            return numbers[: self.spec.max_pages]
        chosen: list[int] = []
        for start in range(0, len(numbers), BATCH):
            if len(chosen) >= self.spec.max_pages:
                break
            try:
                drawn = documents.pictures(data, media_type, numbers[start : start + BATCH])
            except documents.DocumentUnreadableError:
                break
            chosen += [number for number, item in sorted(drawn.items()) if isinstance(item, bytes)]
        return chosen[: self.spec.max_pages]

    def read(self, data: bytes, media_type: str, numbers: list[int]) -> Iterator[Batch]:
        """Draw and transcribe pages, a batch at a time. The same picture is sent once."""
        from vitruvio.ingest import documents
        from vitruvio.ingest.ocr import BUDGET_SECONDS

        if problem := self.reader.problem():
            yield Batch(problem=problem)
            return
        shared = allowance.get() or Allowance(self.spec.max_pages, time.monotonic() + BUDGET_SECONDS)
        left = min(self.spec.max_pages, shared.pages - shared.sent)
        known: dict[bytes, str] = {}
        deadline = min(shared.until, time.monotonic() + BUDGET_SECONDS)
        for start in range(0, len(numbers), BATCH):
            if left <= 0:
                yield Batch(failed=dict.fromkeys(numbers[start:], BEYOND))
                return
            if time.monotonic() >= deadline:
                yield Batch(failed=dict.fromkeys(numbers[start:], "out-of-time"))
                return
            try:
                drawn = documents.pictures(data, media_type, numbers[start : start + BATCH])
            except documents.DocumentUnreadableError:
                # One page that crashes the drawing costs its batch, not the document.
                yield Batch(failed=dict.fromkeys(numbers[start : start + BATCH], "cannot-be-drawn"))
                continue
            batch, sent = self._transcribed(drawn, known, left, deadline, shared)
            left -= sent
            batch.sent = sent
            shared.read += len(batch.texts.keys() - batch.blank)
            yield batch
            if batch.problem:
                return

    def _transcribed(
        self, drawn: dict[int, bytes | str], known: dict[bytes, str], left: int, deadline: float, shared: Allowance
    ) -> tuple[Batch, int]:
        """Send the pictures of one batch that are new and within the limit, and say how many that was."""
        batch = Batch(blank={number for number, item in drawn.items() if item == "blank"})
        batch.texts.update(dict.fromkeys(batch.blank, ""))
        batch.failed.update({n: item for n, item in drawn.items() if isinstance(item, str) and item != "blank"})
        first: dict[bytes, int] = {}
        for number, item in sorted(drawn.items()):
            if isinstance(item, bytes) and item not in known:
                first.setdefault(item, number)
        chosen = {number: item for item, number in list(first.items())[:left]}
        if chosen:
            shared.spend(len(chosen))
        reading = self.reader.read(chosen, deadline=deadline)
        if unused := len(chosen) - len(reading.asked):
            shared.spend(-unused)
        known.update({chosen[number]: text for number, text in reading.texts.items()})
        for number, item in drawn.items():
            if not isinstance(item, bytes):
                continue
            if item in known:
                batch.texts[number] = known[item]
            elif first[item] not in chosen:
                batch.failed[number] = BEYOND
            elif first[item] in reading.failed:
                batch.failed[number] = reading.failed[first[item]]
        batch.problem = reading.problem
        return batch, len(reading.asked)

    # What the brain cannot say by itself: a page with nothing on it, or read word for word as another model did, leaves
    # no passage that names this model. A digest and never the text, because text kept here would outlive a redaction.

    def _record(self) -> Path:
        return self.session.config.derived / "ocr.json"

    def _all_seen(self) -> dict[str, dict[str, dict[str, str]]]:
        try:
            found = json.loads(self._record().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return found if isinstance(found, dict) else {}

    def _seen(self, source: str) -> dict[int, str]:
        pages = self._all_seen().get(source, {}).get(self.reader.producer, {})
        return {int(number): digest for number, digest in pages.items()}

    def remember(self, source: str, readings: dict[int, list[str]]) -> None:
        """Note what was read from each page, as its passages, so repeating an ingest asks nothing again."""
        import os

        everything = self._all_seen()
        pages = everything.setdefault(source, {}).setdefault(self.reader.producer, {})
        pages.update({str(number): _fingerprint(passages) for number, passages in readings.items()})
        path = self._record()
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_suffix(f".{os.getpid()}.tmp")
        partial.write_text(json.dumps(everything, sort_keys=True), encoding="utf-8")
        partial.replace(path)
