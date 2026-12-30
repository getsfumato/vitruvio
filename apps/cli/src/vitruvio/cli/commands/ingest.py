"""``vitruvio ingest`` -- the whole path in one command, for when a proposer runs in-process.

`ingest run` is register → define → propose → validate → commit. It exists for the case `vitruvio task` does not
serve: a proposer that vitruvio can call itself, so there is no round trip through a file for a model to fill in.

Prefer `--dry-run` the first time against any new kind of document. It proposes and validates and commits nothing,
which is the cheap way to find out that a media type was guessed wrong or that a model is emitting floats.

The default proposer is `structure`, which uses no model at all: it reads Markdown headings and proposes one
semantic block per section, extractively. That is a real answer for well-structured documents and it is also the
honest baseline — every claim it makes is text that was in the source, so it cannot invent.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

from cyclopts import App, Parameter
from rich.text import Text

from vitruvio.cli import render
from vitruvio.cli.context import current
from vitruvio.cli.render import short
from vitruvio.kernel import ExitCode

app = App(
    name="ingest",
    help="Run a source through registration, proposal, validation and commit.",
    result_action="return_value",
    exit_on_error=False,
)


@app.command(name="run")
def run(
    path: Path,
    *,
    media_type: Annotated[str | None, Parameter(name=["--media-type", "-m"])] = None,
    proposer: Annotated[str, Parameter(name=["--proposer", "-p"])] = "structure",
    allowed: Annotated[list[str] | None, Parameter(name=["--allowed", "-a"], negative=())] = None,
    normalize_with: Annotated[str | None, Parameter(name=["--normalize-with"])] = None,
    subject: str | None = None,
    origin: str | None = None,
    occurred_at: str | None = None,
    dry_run: Annotated[bool, Parameter(name=["--dry-run"])] = False,
) -> ExitCode:
    """Register a source, propose knowledge from it, validate and commit.

    Attribution is stated, not assumed: the actor is the one `vitruvio.toml` declares (`--actor` is refused here),
    and the invocation says who assisted with `--assisted-by ID` from the brain's declared parties, or
    `--empty-assisted-by` when nobody did.

    Exit 7 means the proposal was rejected and nothing was stored — re-run with `--dry-run` to read each code.

    Parameters
    ----------
    path
        The file to ingest.
    media_type
        What the bytes are. Guessed from the extension when omitted, and the guess is recorded in the block, so
        declaring it is always better. It also decides which pipeline applies.
    proposer
        `structure` (deterministic, no model), `anthropic`, or `openai`. A model may follow a colon, as in
        `anthropic:claude-opus-5`.
    allowed
        Which memory types may be proposed. Repeatable. Defaults to episodic, semantic and procedural.
    normalize_with
        A normalization pipeline. Defaults to whichever one suits the media type, exactly as `source register`
        does; pass a name to override, or `none` to register the original with no view.
    subject
        A subject to tag every proposal with. Worth setting: it is what makes a later `--subject` filter select
        this document rather than everything.
    origin
        Where the source came from. Defaults to the path.
    occurred_at
        Recording start with timezone for automatic audio passage indexing. Without this, keep a transcript.
    dry_run
        Propose and validate, commit nothing. Run this first against any new kind of document.
    """
    from vitruvio.cli.commands.source import _read

    console = current().console
    service = current().service()
    from vitruvio.ingest.media import media_type_for
    from vitruvio.kernel import UsageError

    if media_type_for(path, media_type).startswith("audio/"):
        from vitruvio.cli.audio import ingest_audio

        if (
            proposer != "structure"
            or allowed is not None
            or subject is not None
            or normalize_with not in (None, "none")
        ):
            raise UsageError("audio ingestion does not use text proposal or normalization options")
        return ingest_audio(service, path, media_type, origin, occurred_at=occurred_at, dry_run=dry_run)
    if occurred_at is not None:
        raise UsageError("--occurred-at requires audio")
    # `_read` rather than a bare `read_bytes`: `ingest run` used to skip even the missing-file check, so a typo
    # surfaced as an OSError from inside the write transaction rather than as a usage error before it.
    evidence = _read(service, path, media_type, origin=origin, normalize_with=normalize_with)
    resolved = evidence.media_type
    result = service.ingest_run(
        evidence,
        proposer=proposer,
        allowed=allowed,
        subject=subject,
        dry_run=dry_run,
    )

    validation = result["validation"]
    pairs: list[tuple[str, object]] = [
        ("source", Text.assemble((short(result["registration"]["block_id"]), "digest"), f"  ({resolved})")),
        ("pipeline", result["pipeline"] or "(none -- no view applies)"),
        ("proposer", result["proposer"]),
        ("proposed", f"{result['proposed']} candidates"),
        ("committable", render.count(validation["committable"])),
        ("already held", str(result["already_held"])),
    ]
    if result["committed"] is not None:
        pairs += [
            ("committed", Text.assemble((str(len(result["committed"]["committed"])), "count"), " blocks")),
            ("snapshot", render.digest(result["committed"]["snapshot"])),
        ]
    else:
        pairs.append(("committed", Text("nothing (dry run)", style="warn")))

    for entry in validation["results"]:
        if entry["status"] != "validated":
            for issue in entry.get("issues", []):
                console.warn(f"{entry['status']}: {issue['code']}: {issue['detail']}")
    document = result["document"]
    for line in render.document_warnings(document):
        console.warn(line)
    # A file without any text has just been explained.
    if result["proposed"] == 0 and not (document and _without_text(document)):
        console.warn(
            "the proposer found nothing to propose. For `structure` that means the document has no Markdown "
            "headings with content under them; a model proposer would read it differently"
        )
    return console.emit("ingest.run", result, view=render.fields(pairs))


def _without_text(document: dict[str, Any]) -> bool:
    """Whether nothing of a document could be read. A page listed for a picture on it has text besides."""
    unread = [item for item in document["unread"] if item["reason"] != "picture"]
    return bool(document["problem"]) or 0 < document["count"] == len(unread)


@app.command(name="pipelines")
def pipelines() -> ExitCode:
    """List the normalization pipelines this build can run.

    A pipeline turns observed bytes into a deterministic view that is itself citable evidence, so the same input
    and the same pipeline version must produce the same bytes on every machine. That requirement is why there is no
    pipeline for raster images: a re-encode is not reproducible across library versions, and vision embeddings read
    the original blob instead.

    `pdf-text` runs only when named: `pdf-markdown` replaced it.
    """
    console = current().console
    result = current().service().pipelines()
    table = render.table("pipeline", "version", "", "accepts")
    for item in result["pipelines"]:
        table.add_row(
            item["name"],
            Text(item["version"], style="muted"),
            render.verdict(bool(item["available"]), yes="ok", no="---"),
            Text(", ".join(str(entry) for entry in item["accepts"]), style="muted"),
        )
    missing = [item["name"] for item in result["pipelines"] if not item["available"]]
    if missing:
        console.warn(f"unavailable here: {', '.join(missing)} -- install the [vision] extra")
    return console.emit("ingest.pipelines", result, view=table)


@app.command(name="passages")
def passages(
    source: str, path: Path, *, occurred_at: str | None = None, reviewed: bool = False, batch: int = 8
) -> ExitCode:
    """Commit an offline PDF or audio rendition against its registered original.

    Parameters
    ----------
    source
        Canonical block ID from source register.
    path
        Worker JSONL with the original SHA-256.
    occurred_at
        Audio recording start in ISO 8601 with timezone.
    reviewed
        Confirm review of flagged PDF pages.
    batch
        Maximum passages committed per batch.
    """
    from vitruvio.ingest.evidence import contain

    service = current().service()
    with contain(path, max_bytes=256 * 1024 * 1024).open("rb") as stream:
        result = service.commit_rendition(source, stream, occurred_at=occurred_at, reviewed=reviewed, batch=batch)
    return current().console.emit("ingest.passages", result, view=render.fields(list(result.items())))
