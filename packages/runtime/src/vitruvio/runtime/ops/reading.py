"""Reading with a model the pages a library could not, and keeping what it read as passages.

Outside every write transaction: a model call takes seconds, and nothing it answers changes the original. The passages
cite the canonical block and name the model, so all of them can be found and dropped by producer. See ADR-0034.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from vitruvio.runtime.assembly import Capability
from vitruvio.runtime.coerce import block_id
from vitruvio.runtime.coerce import memory_type as coerce_memory_type

if TYPE_CHECKING:
    from vitruvio.ingest.ocr import OcrReader
    from vitruvio.kernel.config import OcrSpec
    from vitruvio.runtime.session import BrainSession

BATCH = 8
"""Pages drawn at a time, so a long document is never held as pictures all at once."""


class PageReader:
    """One document's unread pages, against one configured model."""

    def __init__(self, session: BrainSession, reader: OcrReader, spec: OcrSpec) -> None:
        """
        Args:
            session (BrainSession): The shared session.
            reader (OcrReader): The model.
            spec (OcrSpec): For the ceiling on pages.
        """
        self.session = session
        self.reader = reader
        self.spec = spec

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

    def held(self, source: str, unit: str) -> dict[int, str]:
        """
        The pages that need no reading, with the text the brain holds for them.

        Those this model already read, those a person supplied through ``ingest passages``, and those the model found
        empty or read word for word as an earlier one did, neither of which leaves a passage of its own.
        """
        from boltzmann.module.ledger import Ledger

        from vitruvio.ingest.passages import MODEL

        brain = self.session.brain(Capability.RETRIEVE)
        ledger = Ledger.of(brain.modules())
        seen = self._seen(source)
        parts: dict[int, list[tuple[int, str]]] = {}
        settled: set[int] = {number for number, empty in seen.items() if empty}
        for identity in ledger.dependents.get(block_id(source), set()):
            producer = ledger.producers.get(identity)
            place = re.fullmatch(rf"{unit}=(\d+)", ledger.locators.get(identity, ""))
            if not (producer and place and producer.id == "vitruvio.passages" and ledger.is_accessible(identity)):
                continue
            number = int(place[1])
            payload = brain.module(coerce_memory_type("semantic")).get(identity).payload()
            order = re.search(r"part (\d+)$", str(payload.get("label")))
            parts.setdefault(number, []).append((int(order[1]) if order else 0, str(payload.get("statement"))))
            supplied = json.loads(producer.version or "{}").get("method") != MODEL
            if supplied or producer.version == self.reader.producer or number in seen:
                settled.add(number)
        return {number: "\n".join(text for _, text in sorted(parts.get(number, []))) for number in settled}

    def read(
        self, data: bytes, media_type: str, numbers: list[int]
    ) -> tuple[dict[int, str], dict[int, str], str | None]:
        """
        Draw and transcribe pages.

        Returns:
            tuple[dict[int, str], dict[int, str], str | None]: The text of each page read, why each of the others
            failed, and what stopped the whole reading, if anything did.
        """
        from vitruvio.ingest import documents
        from vitruvio.ingest.ocr import BUDGET_SECONDS

        texts: dict[int, str] = {}
        failed: dict[int, str] = {}
        problem = self.reader.problem()
        deadline = time.monotonic() + BUDGET_SECONDS
        for start in range(0, len(numbers), BATCH):
            if problem or time.monotonic() >= deadline:
                break
            try:
                drawn = documents.pictures(data, media_type, numbers[start : start + BATCH])
            except documents.DocumentUnreadableError as error:
                problem = error.message
                break
            texts.update({number: "" for number, item in drawn.items() if item == "blank"})
            failed.update({number: item for number, item in drawn.items() if isinstance(item, str) and item != "blank"})
            images = {number: item for number, item in drawn.items() if isinstance(item, bytes)}
            reading = self.reader.read(images, deadline=deadline)
            texts.update(reading.texts)
            failed.update(reading.failed)
            problem = reading.problem
        return texts, failed, problem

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
