"""The task lifecycle: define, propose, validate, commit -- and who is allowed to do which.

The boundary this enforces is the protocol's: a proposer suggests, the gate decides, and only what the gate passes
is committed. So `validate_candidates` and `commit_candidates` are separate operations rather than one call with a
flag, because an agent that could commit its own proposal is an agent whose proposals were never validated.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, BinaryIO

from vitruvio.ingest.evidence import Evidence
from vitruvio.kernel import Origin, ResolvedConfig
from vitruvio.runtime import wire
from vitruvio.runtime.assembly import Capability
from vitruvio.runtime.coerce import block_id
from vitruvio.runtime.coerce import memory_type as coerce_memory_type
from vitruvio.runtime.mapping import translated
from vitruvio.runtime.session import BrainSession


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

    def _attributed(self) -> None:
        """
        Refuse an ingest whose attribution is assumed rather than stated.

        Ingest is where a model writes, so it is where the two attribution facts are checked: the actor is the one
        ``vitruvio.toml`` declares for this brain -- a flag or the environment cannot supply or replace it here --
        and the invocation says who assisted, by selecting among the declared parties or by saying nobody did.
        Checked before the brain is opened, so a refusal costs nothing and commits nothing.

        Raises:
            ActorNotDeclaredError: If the file declares no actor for this brain, or a layer above it named another.
            CollaboratorRequiredError: If the invocation did not say who assisted.
        """
        from vitruvio.kernel import ActorNotDeclaredError, CollaboratorRequiredError, load_project, select_config_file

        config = self.config
        # The file as it is now, found the way a fresh invocation would find it: a service built before `init`
        # wrote the file carries no `config_file`, and the declaration it wrote is still the one that governs.
        source = config.config_file or select_config_file(brain=config.brain)
        declared_file = load_project(source) if source is not None else None
        declared = declared_file.declared_actor(config.brain_name).id if declared_file is not None else None
        if declared_file is None or not declared:
            raise ActorNotDeclaredError(
                "ingest attributes every block to the actor vitruvio.toml declares, and none is declared",
                hint="declare it once with `vitruvio config set actor.id you@example.com`; ingest does not take --actor",
            )
        if config.project.actor.id != declared:
            raise ActorNotDeclaredError(
                f"ingest attributes to the declared actor {declared!r}, not to {config.project.actor.id!r} named by a "
                "flag or the environment",
                hint="drop --actor and VITRUVIO_ACTOR_ID; if the declaration is wrong, change it in vitruvio.toml",
            )
        if config.collaborators_origin not in (Origin.FLAG, Origin.ENVIRONMENT):
            parties = ", ".join(spec.id for spec in declared_file.declared_collaborators(config.brain_name)) or "nobody"
            raise CollaboratorRequiredError(
                "ingest records who assisted it, and this invocation did not say",
                hint=(
                    f"pass --assisted-by ID for each assisting agent (declared for this brain: {parties}), or "
                    "--empty-assisted-by if nobody did"
                ),
            )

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

        self._attributed()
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

        from vitruvio.ingest import resolve as resolve_proposer
        from vitruvio.kernel import CandidatesRejectedError
        from vitruvio.runtime.ops.registration import requested

        self._attributed()
        bounded, request = requested(evidence, self.config)
        engine = resolve_proposer(proposer, **({"subject": subject} if proposer.startswith("structure") else {}))
        types = [coerce_memory_type(item) for item in allowed] if allowed else None
        pipeline = request.normalize_with

        with self.session.write() as brain, translated():
            data = bounded.data
            registration = brain.register(data, request)
            task = brain.define_task(registration.block_id, allowed=types)

            # The normalized view when there is one, and this is not a preference. The view is what the pipeline
            # produced *for reading*; handing a proposer the original PDF bytes would ask a text model to read a
            # binary container.
            source = data
            block = brain.module(coerce_memory_type("canonical")).get(registration.block_id)
            view = getattr(block, "normalized_view", None)
            if view is not None:
                source = brain.store.get_bytes(view.blob)

            candidates = engine(task, source)
            report = brain.validate(candidates, ProcessingTask.model_validate(task.model_dump()))
            duplicates, blocking = self._triage(report)
            result: dict[str, Any] = {
                "registration": wire.registration(registration),
                "task": wire.task(task),
                "pipeline": pipeline,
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
        import json
        import tempfile
        from itertools import groupby, islice

        from vitruvio.ingest.passages import passages
        from vitruvio.kernel import UsageError
        from vitruvio.runtime.ops.inspection import InspectionOps

        if not 1 <= batch <= 128:
            raise UsageError("batch must be between 1 and 128")
        block = InspectionOps(self.session).resolve(source)
        if block["memory_type"] != "canonical":
            raise UsageError("a rendition needs a canonical source")
        metadata = block["payload"]
        digest = metadata["blob"]
        media_type = metadata["media_type"]
        source = block["block_id"]
        count = committed = held = empty = 0
        with tempfile.TemporaryFile("w+", encoding="utf8") as spool:
            try:
                for item in passages(
                    stream, media_type=media_type, digest=digest, occurred_at=occurred_at, reviewed=reviewed
                ):
                    if "empty_page" in item:
                        empty += 1
                        continue
                    item["evidence"] = [source]
                    spool.write(json.dumps(item, ensure_ascii=False) + "\n")
                    count += 1
            except (KeyError, TypeError, AttributeError, OverflowError, ValueError) as exc:
                reason = str(exc) if type(exc) is ValueError else "invalid rendition data"
                raise UsageError(reason) from exc
            if not count:
                raise UsageError("rendition has no usable text")
            spool.seek(0)
            for version, group in groupby(map(json.loads, spool), key=lambda item: item.pop("producer_version")):
                while candidates := list(islice(group, batch)):
                    try:
                        result = self._commit_passages(source, version, candidates)
                    except UsageError as exc:
                        raise UsageError(f"{committed} passages committed before the failing batch: {exc}") from exc
                    committed += len(result["committed"])
                    held += result["already_held"]
            spool.seek(0)
            replaced = self._supersede_passages(source, map(json.loads, spool))
        return {
            "passages": count,
            "committed": committed,
            "already_held": held,
            "empty_pages": empty,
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

    def _supersede_passages(self, source: str, passages: Iterable[dict[str, Any]]) -> int:
        """Repair interrupted supersessions on retry. Never replace a different producer or source."""
        from boltzmann.module.ledger import Ledger

        from vitruvio.runtime.ops.retention import RetentionOps

        brain = self.session.brain(Capability.RETRIEVE)
        ledger = Ledger.of(brain.modules())
        originals = ledger.dependents.get(block_id(source), set())
        by_locator: dict[str, list[Any]] = {}
        for identity in originals:
            producer = ledger.producers.get(identity)
            if producer and producer.id == "vitruvio.passages" and ledger.is_accessible(identity):
                by_locator.setdefault(ledger.locators.get(identity, ""), []).append(identity)
        replaced = 0
        for item in passages:
            candidates = by_locator.get(item["locator"], [])
            if len(candidates) < 2:
                continue
            kind = item["memory_type"]
            module = brain.module(coerce_memory_type(kind))
            expected = item["payload"]
            current, previous = None, []
            for identity in candidates:
                payload = module.get(identity).payload()
                if expected.get("label") != payload.get("label"):
                    continue
                if all(payload.get(k) == v for k, v in expected.items()):
                    current = identity
                else:
                    previous.append(identity)
            if current is not None:
                for old in previous:
                    RetentionOps(self.session).supersede(
                        str(current), superseded=str(old), memory_type=kind, reason="Updated rendition"
                    )
                    replaced += 1
        return replaced
