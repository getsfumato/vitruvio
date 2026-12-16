"""Validate a complete rendition on disk before committing bounded candidate sets."""

from __future__ import annotations

import json
import tempfile
from itertools import islice
from typing import TYPE_CHECKING, BinaryIO

from vitruvio.ingest.passages import passages
from vitruvio.kernel import UsageError

if TYPE_CHECKING:
    from vitruvio.runtime import BrainService


def commit_rendition(
    service: BrainService,
    source: str,
    stream: BinaryIO,
    *,
    occurred_at: str | None = None,
    reviewed: bool = False,
    batch: int = 8,
) -> dict[str, int]:
    """Keep the original and earlier successful batches intact if a later commit fails."""
    if not 1 <= batch <= 128:
        raise UsageError("batch must be between 1 and 128")
    block = service.resolve(source)
    if block["memory_type"] != "canonical":
        raise UsageError("a rendition needs a canonical source")
    metadata = block["payload"]
    digest = metadata["blob"]
    media_type = metadata["media_type"]
    source = block["block_id"]
    count = committed = held = 0
    with tempfile.TemporaryFile("w+", encoding="utf8") as spool:
        try:
            for item in passages(
                stream, media_type=media_type, digest=digest, occurred_at=occurred_at, reviewed=reviewed
            ):
                item["evidence"] = [source]
                spool.write(json.dumps(item, ensure_ascii=False) + "\n")
                count += 1
        except (KeyError, TypeError, AttributeError, OverflowError, ValueError) as exc:
            reason = str(exc) if type(exc) is ValueError else "invalid rendition data"
            raise UsageError(reason) from exc
        if not count:
            raise UsageError("rendition has no usable text")
        spool.seek(0)
        while rows := list(islice(spool, batch)):
            candidates = [json.loads(row) for row in rows]
            task = service.define_task(source, allowed=[candidates[0]["memory_type"]])
            result = service.commit_candidates(
                {
                    "task_id": task["task_id"],
                    "producer": {"kind": "pipeline", "id": "vitruvio.passages", "version": "1"},
                    "candidates": candidates,
                },
                task,
            )
            committed += len(result["committed"])
            held += result["already_held"]
    return {"passages": count, "committed": committed, "already_held": held}
