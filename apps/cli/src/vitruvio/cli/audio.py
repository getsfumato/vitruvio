"""Audio file adapter for ingest run."""

from __future__ import annotations

import os
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from vitruvio.cli import render
from vitruvio.cli.commands.source import _cancel_staging
from vitruvio.cli.context import current
from vitruvio.ingest.audio import transcribe
from vitruvio.ingest.staging import MediaLimits, stage_path
from vitruvio.kernel import ExitCode, UsageError
from vitruvio.runtime import BrainService
from vitruvio.runtime.attribution import require_attribution


def ingest_audio(
    service: BrainService,
    path: Path,
    media_type: str | None,
    origin: str | None,
    *,
    occurred_at: str | None,
    dry_run: bool,
) -> ExitCode:
    """Register the immutable input first. Re-ingesting it can retry recognition."""
    policy = service.config.project.ingest
    spec = policy.audio
    console = current().console
    if occurred_at is not None:
        try:
            start = datetime.fromisoformat(occurred_at)
        except ValueError as exc:
            raise UsageError("--occurred-at requires an ISO 8601 recording start with timezone") from exc
        if start.tzinfo is None:
            raise UsageError("--occurred-at requires a timezone")
        if not spec.enabled:
            raise UsageError("enable ingest.audio before using --occurred-at")
        # Committing the passages checks this too, but only once the whole recording has been transcribed.
        require_attribution(service.config)

    commit = getattr(service, "commit_rendition", None)
    index = occurred_at is not None and commit is not None
    output = path.with_name(path.name + ".transcript.jsonl")
    result: dict[str, Any] = {"enabled": spec.enabled, "dry_run": dry_run, "indexed": False}
    staging = stage_path(
        path, media_type=media_type, origin=origin, max_bytes=policy.max_bytes, limits=MediaLimits.configured(policy)
    )
    with _cancel_staging(), staging as snapshot:
        result["media_type"] = snapshot.media_type
        if not dry_run:
            registration = service.register(replace(snapshot, normalize_with="none"))
            result.update(source=registration["block_id"], duplicate=registration["duplicate"])
            if spec.enabled:
                if not index and os.path.lexists(output):
                    raise UsageError(
                        f"original registered as {result['source']}; move the existing transcript before exporting again: {output}"
                    )
                try:
                    with TemporaryDirectory(dir=None if index else path.parent) as tmp:
                        transcript = Path(tmp) / "transcript.jsonl"
                        transcribe(snapshot, transcript, spec)
                        if index and commit is not None:
                            with transcript.open("rb") as stream:
                                result.update(commit(result["source"], stream, occurred_at=occurred_at))
                            service.index_build()
                            result["indexed"] = True
                        else:
                            os.link(transcript, output)
                            result["transcript"] = str(output)
                            result["index_pending"] = (
                                "missing recording time" if occurred_at is None else "passage importer unavailable"
                            )
                except (OSError, UsageError) as exc:
                    raise UsageError(
                        f"original registered as {result['source']}; audio processing incomplete: {exc}"
                    ) from exc
    return console.emit("ingest.run", result, view=render.fields([(k, str(v)) for k, v in result.items()]))
