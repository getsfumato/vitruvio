"""Reading with a model the pages a library could not, and keeping what it read as passages.

Outside every write transaction: a model call takes seconds, and nothing it answers changes the original. The passages
cite the canonical block and name the model, so all of them can be found and dropped by producer. See ADR-0034.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Iterable, Iterator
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
REMOVED = "removed"
"""Somebody dropped or redacted what was read from the page. Reading it again would bring it back."""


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

    @property
    def by_model(self) -> bool:
        """Whether a model read it, as opposed to a person supplying it."""
        from vitruvio.ingest.passages import MODEL

        return self.producer is not None and json.loads(self.producer or "{}").get("method") == MODEL

    @property
    def part(self) -> int:
        """Its place in the page."""
        found = re.search(r"part (\d+)$", str(self.payload.get("label")))
        return int(found[1]) if found else 0


@dataclass(slots=True)
class Batch:
    """What became of a few pages."""

    texts: dict[int, str] = field(default_factory=dict)
    blank: set[int] = field(default_factory=set)
    """Those with nothing on them, which were never sent. Their text is in ``texts``, empty."""
    failed: dict[int, str] = field(default_factory=dict)
    problem: str | None = None


def passages_of(session: BrainSession, source: str) -> dict[str, list[Passage]]:
    """Every passage that cites a document, by locator, those no longer in force included."""
    from boltzmann.module.ledger import Ledger

    brain = session.brain(Capability.RETRIEVE)
    modules = brain.modules()
    ledger = Ledger.of(modules)
    blob = ""
    found: dict[str, list[Passage]] = {}
    for identity in ledger.dependents.get(block_id(source), set()):
        producer = ledger.producers.get(identity)
        if producer is not None and producer.id != "vitruvio.passages":
            continue
        module = next((item for item in modules.values() if identity in item), None)
        payload: dict[str, Any] = {}
        if module is not None and brain.store.is_resolvable(identity):
            payload = module.get(identity).payload()
        if producer is None:
            # A record with a collaborator names no producer. The subject of a passage is computed from its text and
            # its original, so it says what this is.
            blob = blob or str(getattr(brain.module(coerce_memory_type("canonical")).get(block_id(source)), "blob", ""))
            if payload.get("subject") != passage_subject(blob, str(payload.get("statement"))):
                continue
        found.setdefault(ledger.locators.get(identity, ""), []).append(
            Passage(
                identity=identity,
                producer=None if producer is None else producer.version,
                payload=payload,
                standing=bool(payload) and ledger.is_accessible(identity),
                dropped=module is None and identity in ledger.removed,
                redacted=brain.store.has(identity) and not brain.store.is_resolvable(identity),
            )
        )
    return found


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
        standing = [item for item in held.get(locator, []) if item.standing]
        current = [item for item in standing if any(payload.items() <= item.payload.items() for payload in payloads)]
        if len(current) < len(payloads):
            continue  # Part of the new reading is not in force itself, and half a page must not replace a whole one.
        for old in standing:
            if old in current:
                continue
            if current:
                successor = next((item for item in current if item.part == old.part), current[-1])
                retention.supersede(
                    str(successor.identity), superseded=str(old.identity), memory_type=kind, reason="Updated rendition"
                )
            else:
                retention.demote(str(old.identity), memory_type=kind, reason="Read again, and no text was found")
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
            standing = [item for item in items if item.standing]
            supplied = [item for item in standing if not item.by_model]
            mine = [item for item in items if item.producer == self.reader.producer]
            redacted = any(item.redacted for item in items)
            if not (redacted or supplied or mine or number in seen):
                continue
            gone = redacted or (all(item.dropped for item in mine) if mine else not seen.get(number, True))
            if gone and not standing:
                removed.add(number)
                continue
            text = supplied or self._repaired(standing, empty=seen.get(number, False))
            texts[number] = "\n".join(str(item.payload["statement"]) for item in sorted(text, key=lambda i: i.part))
        return texts, removed

    def _repaired(self, standing: list[Passage], *, empty: bool) -> list[Passage]:
        """Finish what an interruption left between keeping a reading and retiring the one before it."""
        from vitruvio.runtime.ops.retention import RetentionOps

        retention = RetentionOps(self.session)
        mine = {item.part: item for item in standing if item.producer == self.reader.producer}
        kept = []
        for item in standing:
            newer = mine.get(item.part)
            if newer is item or (newer is None and not empty):
                kept.append(item)
            elif self.dry_run:
                continue
            elif newer is None:
                retention.demote(str(item.identity), memory_type="semantic", reason="Read again, and no text was found")
            else:
                retention.supersede(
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
        left = self.spec.max_pages
        known: dict[bytes, str] = {}
        deadline = time.monotonic() + BUDGET_SECONDS
        for start in range(0, len(numbers), BATCH):
            if left <= 0:
                yield Batch(failed=dict.fromkeys(numbers[start:], BEYOND))
                return
            if time.monotonic() >= deadline:
                yield Batch(failed=dict.fromkeys(numbers[start:], "out-of-time"))
                return
            try:
                drawn = documents.pictures(data, media_type, numbers[start : start + BATCH])
            except documents.DocumentUnreadableError as error:
                yield Batch(problem=error.message)
                return
            batch, sent = self._transcribed(drawn, known, left, deadline)
            left -= sent
            yield batch
            if batch.problem:
                return

    def _transcribed(
        self, drawn: dict[int, bytes | str], known: dict[bytes, str], left: int, deadline: float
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
        reading = self.reader.read(chosen, deadline=deadline)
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
        return batch, len(chosen)

    # What the brain cannot say by itself: a page with nothing on it leaves no passage. Page numbers only, never text,
    # because text kept here would outlive a redaction.

    def _record(self) -> Path:
        return self.session.config.derived / "ocr.json"

    def _all_seen(self) -> dict[str, dict[str, dict[str, bool]]]:
        try:
            found = json.loads(self._record().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return found if isinstance(found, dict) else {}

    def _seen(self, source: str) -> dict[int, bool]:
        pages = self._all_seen().get(source, {}).get(self.reader.producer, {})
        return {int(number): empty for number, empty in pages.items()}

    def remember(self, source: str, texts: dict[int, str]) -> None:
        """Note which pages were read, and which had no text, so repeating an ingest asks nothing again."""
        import os

        everything = self._all_seen()
        pages = everything.setdefault(source, {}).setdefault(self.reader.producer, {})
        pages.update({str(number): not text for number, text in texts.items()})
        path = self._record()
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_suffix(f".{os.getpid()}.tmp")
        partial.write_text(json.dumps(everything, sort_keys=True), encoding="utf-8")
        partial.replace(path)
