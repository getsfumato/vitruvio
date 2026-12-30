"""The task lifecycle: define, propose, validate, commit -- and who is allowed to do which.

The boundary this enforces is the protocol's: a proposer suggests, the gate decides, and only what the gate passes
is committed. So `validate_candidates` and `commit_candidates` are separate operations rather than one call with a
flag, because an agent that could commit its own proposal is an agent whose proposals were never validated.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from typing import TYPE_CHECKING, Any, BinaryIO, TextIO

from vitruvio.ingest.evidence import Evidence
from vitruvio.kernel import ResolvedConfig
from vitruvio.runtime import wire
from vitruvio.runtime.assembly import Capability
from vitruvio.runtime.attribution import require_attribution
from vitruvio.runtime.coerce import block_id
from vitruvio.runtime.coerce import memory_type as coerce_memory_type
from vitruvio.runtime.mapping import translated
from vitruvio.runtime.session import BrainSession

if TYPE_CHECKING:
    from vitruvio.runtime.ops.reading import PageReader


class _Lines:
    """JSON lines on disk, read from the start every time, so a long rendition is never held in memory."""

    def __init__(self, spool: TextIO) -> None:
        self.spool = spool

    def __iter__(self) -> Iterator[dict[str, Any]]:
        self.spool.seek(0)
        return map(json.loads, self.spool)


class TaskOps:
    """The task lifecycle, as operations."""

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

    # Five steps, and they are separate commands on purpose: define, schema, propose, validate, commit. An agent
    # driving this needs to see the schema before it writes candidates and needs to read the gate's verdict before it
    # commits, so collapsing them into one call would remove the two places where it can be corrected. `ingest run`
    # exists for when a proposer is available in-process and none of that is needed.

    @staticmethod
    def _parse_candidates(document: dict[str, Any]) -> Any:
        """
        Parse a candidate set, turning a shape failure into a rejection rather than an internal error.

        This exists because of what the exit code means to whatever is driving. A candidate document with a float
        where the protocol wants a decimal string is *the caller's document being wrong* -- exit 7, repair and come
        back -- and letting pydantic's exception escape reported it as exit 1, a bug in vitruvio. That is the one
        distinction the exit-code contract exists to make, and it was inverted.

        The issues are reported as ``field: problem`` lines rather than as pydantic's rendering, because an agent
        repairing a payload needs the path and the rule, not a link to a validation library's documentation.

        Args:
            document (dict[str, Any]): The ``boltzmann.candidates/v1`` document.

        Returns:
            Any: The parsed ``CandidateSet``.

        Raises:
            CandidatesRejectedError: If the document does not have the shape of a candidate set.
        """
        from boltzmann.ingest.proposer import CandidateSet
        from pydantic import ValidationError

        from vitruvio.kernel import CandidatesRejectedError

        try:
            return CandidateSet.model_validate(document)
        except ValidationError as error:
            issues = "; ".join(
                f"{'.'.join(str(part) for part in item['loc'])}: {item['msg']}" for item in error.errors()
            )
            raise CandidatesRejectedError(
                f"the candidate set does not match boltzmann.candidates/v1 -- {issues}",
                hint=(
                    'the two that catch everyone: `confidence` is a decimal *string* ("0.85", never 0.85, because '
                    "these documents get hashed and a float does not hash reproducibly), and `evidence` is never "
                    "empty. Run `vitruvio task schema --task task.json` for the exact shape"
                ),
            ) from error

    def define_task(
        self,
        source: str,
        *,
        allowed: Iterable[str] | None = None,
        requirements: Iterable[str] | None = None,
        instructions: str | None = None,
        task_id: str | None = None,
        replacing: str | None = None,
    ) -> dict[str, Any]:
        """
        Define what an external model is being asked to do with one canonical block.

        Args:
            source (str): The canonical block to interpret. Must be installed -- otherwise the model would be asked
                to interpret evidence the brain does not hold.
            allowed (Iterable[str] | None): Which memory types may be proposed. Canonical and provenance never can.
            requirements (Iterable[str] | None): Constraints the proposal must respect.
            instructions (str | None): Free-form guidance.
            task_id (str | None): The identifier the resulting provenance records cite, so a batch is nameable
                afterwards.
            replacing (str | None): A derived block this is re-deriving. Turns the task into a rederivation, which
                records the supersession rather than leaving two competing interpretations installed.

        Returns:
            dict[str, Any]: The task document.
        """
        # RETRIEVE, not WRITE: defining a task writes nothing. Requiring an actor here would mean a reader could not
        # even ask what a task over someone else's brain would look like.
        brain = self.session.brain(Capability.RETRIEVE)
        types = [coerce_memory_type(item) for item in allowed] if allowed else None
        with translated():
            if replacing is not None:
                value = brain.define_rederivation(block_id(source), block_id(replacing), allowed=types)
            else:
                value = brain.define_task(
                    block_id(source),
                    allowed=types,
                    requirements=list(requirements) if requirements else None,
                    instructions=instructions,
                    task_id=task_id,
                )
            return wire.task(value)

    def task_schema(self, task: dict[str, Any]) -> dict[str, Any]:
        """
        The JSON Schema a proposal for this task must satisfy.

        Generated from the same block classes the gate validates against, and narrowed to the types this task
        allows -- so a proposal the gate would reject on shape is not even expressible.

        Args:
            task (dict[str, Any]): The task document, as :meth:`define_task` returned it.

        Returns:
            dict[str, Any]: A self-contained JSON Schema.
        """
        from boltzmann.ingest.task import ProcessingTask

        brain = self.session.brain(Capability.RETRIEVE)
        with translated():
            return brain.candidates_schema(ProcessingTask.model_validate(task))

    def validate_candidates(self, candidates: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
        """
        Run the validation gate over a candidate set, without committing anything.

        The separation is the point: a model reads the per-candidate codes, repairs what it can and comes back. A
        gate that committed what passed and discarded what did not would throw away the half that is repairable.

        Args:
            candidates (dict[str, Any]): The ``boltzmann.candidates/v1`` document.
            task (dict[str, Any]): The task it answers.

        Returns:
            dict[str, Any]: The report, with a count per status and ``is_clean``.
        """
        from boltzmann.ingest.task import ProcessingTask

        parsed = self._parse_candidates(candidates)
        with self.session.write() as brain, translated():
            return wire.validation(brain.validate(parsed, ProcessingTask.model_validate(task)))

    DUPLICATE = "duplicate"
    """The one rejection code that is not a defect in the proposal.

    It means the brain already holds that block, which is the *correct* outcome of re-submitting a set after
    repairing one member of it -- and refusing on it turned an idempotent retry into a permanent exit 7."""

    @classmethod
    def _triage(cls, report: Any) -> tuple[int, int]:
        """
        Split the non-committable candidates into "already held" and "worth fixing".

        Args:
            report (Any): The validation report.

        Returns:
            tuple[int, int]: Duplicates, then blocking rejections.
        """
        duplicates = blocking = 0
        for result in report.results:
            if result.is_committable:
                continue
            if result.issues and all(issue.code == cls.DUPLICATE for issue in result.issues):
                duplicates += 1
            else:
                blocking += 1
        return duplicates, blocking

    def commit_candidates(self, candidates: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
        """
        Validate and commit in one step, refusing if anything was rejected for a reason worth fixing.

        Stricter than the SDK's commit, with one exemption. Strict because a partial commit leaves the brain holding
        half an interpretation with no record that the other half was refused, and ``task validate`` already exists
        to find that out beforehand. The exemption is a **duplicate**: it says the brain already holds the block, so
        nothing is lost by proceeding, and refusing on it makes the repair-one-and-resubmit loop -- which is exactly
        how an agent is meant to work -- fail forever after the first partial success.

        Args:
            candidates (dict[str, Any]): The candidate set.
            task (dict[str, Any]): The task it answers.

        Returns:
            dict[str, Any]: What was committed, the report that authorised it, and how many were already held.

        Raises:
            CandidatesRejectedError: If any candidate was rejected for anything other than being a duplicate.
            ActorNotDeclaredError: If the file does not declare the actor this commit would be attributed to.
            CollaboratorRequiredError: If the invocation did not say who assisted.
        """
        from boltzmann.ingest.task import ProcessingTask

        from vitruvio.kernel import CandidatesRejectedError

        require_attribution(self.config)
        parsed = self._parse_candidates(candidates)
        with self.session.write() as brain, translated():
            report = brain.validate(parsed, ProcessingTask.model_validate(task))
            payload = wire.validation(report)

            duplicates, blocking = self._triage(report)
            if blocking:
                raise CandidatesRejectedError(
                    f"{blocking} of {len(report.results)} candidates were rejected, so nothing was committed",
                    hint="run `vitruvio task validate` to see each code, repair the payloads, and commit again",
                )
            return {**wire.commit(brain.commit(report)), "validation": payload, "already_held": duplicates}

    def ingest_run(
        self,
        evidence: Evidence,
        *,
        proposer: str = "structure",
        allowed: Iterable[str] | None = None,
        subject: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """
        The whole path in one call: register, define, propose, validate, commit.

        Args:
            evidence (Evidence): The bytes to ingest, what they are, and where they came from. The media type is
                what pipeline dispatch and projection both read, so a Markdown file filed as
                ``application/octet-stream`` is a file nothing will normalise.
            proposer (str): Which proposer, optionally with a model after a colon.
            allowed (Iterable[str] | None): Which memory types may be proposed.
            subject (str | None): A subject to tag proposals with, which is what makes a subject filter useful later.
            dry_run (bool): Propose and validate, commit nothing. What to run before letting a model write.

        Returns:
            dict[str, Any]: The registration, the task, the validation report and -- unless this was a dry run --
                the commit.
        """
        from boltzmann.ingest.task import ProcessingTask

        from vitruvio.ingest import StructureProposer
        from vitruvio.ingest import resolve as resolve_proposer
        from vitruvio.ingest.documents import has_text, is_readable_text
        from vitruvio.kernel import CandidatesRejectedError
        from vitruvio.runtime.ops.registration import requested

        require_attribution(self.config)
        bounded, request, document = requested(evidence, self.config)
        structural = proposer.startswith("structure")
        engine = resolve_proposer(proposer, **({"subject": subject} if structural else {}))
        types = [coerce_memory_type(item) for item in allowed] if allowed else None
        pipeline = request.normalize_with

        with self.session.write() as brain, translated():
            data = bounded.data
            registration = brain.register(data, request)

        source_id = str(registration.block_id)
        transcribed = self._read_unread(source_id, data, bounded.media_type, document, dry_run=dry_run)

        with self.session.write() as brain, translated():
            task = brain.define_task(registration.block_id, allowed=types)

            # The normalized view when there is one, and this is not a preference. The view is what the pipeline
            # produced *for reading*; handing a proposer the original PDF bytes would ask a text model to read a
            # binary container.
            source = data
            block = brain.module(coerce_memory_type("canonical")).get(registration.block_id)
            view = getattr(block, "normalized_view", None)
            if view is not None:
                source = brain.store.get_bytes(view.blob)
                if transcribed and not structural:
                    # A model proposer reads the whole document. `structure` copies what it reads into blocks, and
                    # the transcription is in blocks of its own already.
                    source += transcribed.encode()
                if document is not None and not has_text(source):
                    engine, proposer = StructureProposer(), "structure"  # A model would be paid to read page numbers.
            elif not is_readable_text(data, bounded.media_type):
                # Nothing to read, so nothing to propose. Never the bytes of a container as if they were prose.
                engine, source, proposer = StructureProposer(), b"", "structure"

            candidates = engine(task, source)
            report = brain.validate(candidates, ProcessingTask.model_validate(task.model_dump()))
            duplicates, blocking = self._triage(report)
            result: dict[str, Any] = {
                "registration": wire.registration(registration),
                "task": wire.task(task),
                "pipeline": pipeline,
                "document": document,
                "proposer": proposer,
                "proposed": len(candidates),
                "validation": wire.validation(report),
                # Re-ingesting an unchanged document is the normal case, not a failure: the registration
                # short-circuits and every candidate comes back a duplicate. Counted so the caller can say
                # "nothing new" rather than reporting a commit of zero blocks as if something went wrong.
                "already_held": duplicates,
                "committed": None,
                "dry_run": dry_run,
            }
            if dry_run:
                return result
            if blocking:
                raise CandidatesRejectedError(
                    f"{blocking} of {len(report.results)} candidates were rejected, so nothing was committed",
                    hint="re-run with --dry-run to read each code, or use `task define`/`validate` to repair by hand",
                )
            result["committed"] = wire.commit(brain.commit(report))
            return result

    def _read_unread(
        self, source: str, data: bytes, media_type: str, document: dict[str, Any] | None, *, dry_run: bool
    ) -> str:
        """
        Have the configured model read what the library could not, and commit it as passages.

        Before the proposer runs, so what a paid call read is kept even when the proposal is refused.

        Args:
            source (str): The canonical block.
            data (bytes): The original.
            media_type (str): Its type.
            document (dict[str, Any] | None): The account of the document, completed here: ``ocr`` says what the model
                did and ``unread`` keeps only what is still unread.
            dry_run (bool): Only say which pages would be sent.

        Returns:
            str: The transcriptions, labelled, for a proposer that reads the whole document.
        """
        if document is None:
            return ""
        document["ocr"] = None
        spec = self.config.project.ingest.ocr
        if not spec.enabled or not document["unread"]:
            return ""
        from vitruvio.ingest.ocr import OcrReader
        from vitruvio.runtime.ops.reading import REMOVED, PageReader

        unit = document["unit"]
        reader = OcrReader(spec)
        pages = PageReader(self.session, reader, spec, dry_run=dry_run)
        unread = {item["number"]: item["reason"] for item in document["unread"]}
        held, removed = pages.held(source, unit)
        known = {number: text for number, text in held.items() if number in unread}
        unread.update({number: REMOVED for number in removed if number in unread})
        wanted = [number for number in unread if number not in known and number not in removed]
        account = document["ocr"] = pages.account()
        account["held"] = sorted(known)
        texts: dict[int, str] = {}
        if dry_run:
            account["pending"] = pages.plan(data, media_type, wanted, unit)
            account["problem"] = reader.problem()
        elif wanted:
            for batch in pages.read(data, media_type, wanted):
                self._keep_reading(source, unit, batch.texts, pages)
                texts.update(batch.texts)
                unread.update(batch.failed)
                account["read"] += sorted(batch.texts.keys() - batch.blank)
                account["sent"] += batch.sent
                account["problem"] = batch.problem
        document["unread"] = [
            {"number": number, "reason": reason}
            for number, reason in unread.items()
            if number not in known and number not in texts
        ]
        return "".join(
            f"\n\n[{unit} {number}, read by a model]\n{text}"
            for number, text in sorted({**known, **texts}.items())
            if text
        )

    def _keep_reading(self, source: str, unit: str, texts: dict[int, str], pages: PageReader) -> None:
        """Commit what a model read from a few pages, all of it at once: a page is never kept in part."""
        from vitruvio.ingest.passages import ocr_passages
        from vitruvio.kernel import CandidatesRejectedError
        from vitruvio.runtime.ops.reading import passages_of, relabelled, retire

        if not texts:
            return
        producer = pages.reader.producer
        before = passages_of(self.session, source)
        read = ocr_passages(texts, digest=self._blob(source), unit=unit, producer=producer)
        items = [relabelled(before, item) for item in read]
        if items:
            with self.session.write() as brain, translated():
                task = brain.define_task(block_id(source), allowed=[coerce_memory_type("semantic")])
                candidates = self._parse_candidates(
                    {
                        "task_id": str(task.task_id),
                        "producer": {"kind": "pipeline", "id": "vitruvio.passages", "version": producer},
                        "candidates": [
                            {
                                **{key: value for key, value in item.items() if key != "producer_version"},
                                "evidence": [source],
                            }
                            for item in items
                        ],
                    }
                )
                # Nobody assisted in this: a model read it, and a record that names collaborators cannot name the model.
                assisting, brain.assisted_by = brain.assisted_by, []
                try:
                    report = brain.validate(candidates, task)
                    if self._triage(report)[1]:
                        raise CandidatesRejectedError("the transcription was rejected, so none of it was committed")
                    brain.commit(report)
                finally:
                    brain.assisted_by = assisting
        now: dict[str, list[dict[str, Any]]] = {f"{unit}={number}": [] for number in texts}
        for item in items:
            now[item["locator"]].append(item["payload"])
        pages.remember(
            source, {number: [payload["statement"] for payload in now[f"{unit}={number}"]] for number in texts}
        )
        retire(self.session, source, ((locator, "semantic", payloads) for locator, payloads in now.items()))

    def _blob(self, source: str) -> str:
        """The digest of the original a canonical block names."""
        from vitruvio.runtime.ops.inspection import InspectionOps

        return str(InspectionOps(self.session).resolve(source)["payload"]["blob"])

    def _commit_items(self, source: str, items: Iterable[dict[str, Any]], *, batch: int) -> tuple[int, int, int]:
        """
        Commit passages in batches, then let each take precedence over an older reading of the same place.

        Args:
            source (str): The canonical block they cite.
            items (Iterable[dict[str, Any]]): Passages with their ``evidence``. Read twice, so it must be re-iterable.
            batch (int): Candidates per commit.

        Returns:
            tuple[int, int, int]: Committed, already held, and superseded.
        """
        from itertools import groupby, islice

        from vitruvio.kernel import UsageError
        from vitruvio.runtime.ops.reading import passages_of, relabelled, retire

        before = passages_of(self.session, source)
        committed = held = 0
        for version, group in groupby(
            (relabelled(before, item) for item in items), key=lambda item: item["producer_version"]
        ):
            rows = ({key: value for key, value in item.items() if key != "producer_version"} for item in group)
            while candidates := list(islice(rows, batch)):
                try:
                    result = self._commit_passages(source, version, candidates)
                except UsageError as exc:
                    raise UsageError(f"{committed} passages committed before the failing batch: {exc}") from exc
                committed += len(result["committed"])
                held += result["already_held"]
        readings = (
            (locator, kind, [item["payload"] for item in group])
            for (locator, kind), group in groupby(
                (relabelled(before, item) for item in items), key=lambda item: (item["locator"], item["memory_type"])
            )
        )
        return committed, held, retire(self.session, source, readings)

    def pipelines(self) -> dict[str, Any]:
        """
        Every normalization pipeline this build can run.

        Reported rather than assumed because one of them is behind an extra: ``pdf-text`` is listed as unavailable
        rather than absent, so "why did my PDF not get a view" has an answer that names the install.

        Returns:
            dict[str, Any]: The pipelines, and which are available.
        """
        from vitruvio.ingest import describe

        records = describe()
        return {"pipelines": records, "available": [item["name"] for item in records if item["available"]]}

    def commit_rendition(
        self,
        source: str,
        stream: BinaryIO,
        *,
        occurred_at: str | None = None,
        reviewed: bool = False,
        batch: int = 8,
    ) -> dict[str, Any]:
        """Validate an entire rendition before committing evidence-linked passages in batches."""
        import tempfile

        from vitruvio.ingest.passages import passages
        from vitruvio.kernel import UsageError
        from vitruvio.runtime.ops.inspection import InspectionOps
        from vitruvio.runtime.ops.reading import retire

        if not 1 <= batch <= 128:
            raise UsageError("batch must be between 1 and 128")
        block = InspectionOps(self.session).resolve(source)
        if block["memory_type"] != "canonical":
            raise UsageError("a rendition needs a canonical source")
        metadata = block["payload"]
        digest = metadata["blob"]
        media_type = metadata["media_type"]
        source = block["block_id"]
        count = 0
        empty: list[int] = []
        with tempfile.TemporaryFile("w+", encoding="utf8") as spool:
            try:
                for item in passages(
                    stream, media_type=media_type, digest=digest, occurred_at=occurred_at, reviewed=reviewed
                ):
                    if "empty_page" in item:
                        empty.append(item["empty_page"])
                        continue
                    item["evidence"] = [source]
                    spool.write(json.dumps(item, ensure_ascii=False) + "\n")
                    count += 1
            except (KeyError, TypeError, AttributeError, OverflowError, ValueError) as exc:
                reason = str(exc) if type(exc) is ValueError else "invalid rendition data"
                raise UsageError(reason) from exc
            if not count:
                raise UsageError("rendition has no usable text")
            committed, held, replaced = self._commit_items(source, _Lines(spool), batch=batch)
        replaced += retire(self.session, source, ((f"page={number}", "semantic", []) for number in empty))
        return {
            "passages": count,
            "committed": committed,
            "already_held": held,
            "empty_pages": len(empty),
            "superseded": replaced,
        }

    def _commit_passages(self, source: str, version: str, candidates: list[dict[str, Any]]) -> dict[str, Any]:
        from vitruvio.kernel import CandidatesRejectedError, UsageError

        task = self.define_task(source, allowed=[candidates[0]["memory_type"]])
        try:
            return self.commit_candidates(
                {
                    "task_id": task["task_id"],
                    "producer": {"kind": "pipeline", "id": "vitruvio.passages", "version": version},
                    "candidates": candidates,
                },
                task,
            )
        except CandidatesRejectedError as exc:
            raise UsageError("candidate validation failed") from exc
