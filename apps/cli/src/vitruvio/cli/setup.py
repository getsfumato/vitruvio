"""What guided setup decides and writes, with no interface in it.

The screens in :mod:`vitruvio.cli.tui.setup` collect a :class:`Draft`. Everything that follows from one -- what is
wrong with it, which keys of ``vitruvio.toml`` it changes, how the brain is made -- is here, where it can be tested
without a terminal.

Setup is another way to reach operations that already exist. The brain is created by ``BrainService.init``, joined to
a project by ``add_brain``, and its settings are the same dotted keys ``vitruvio config set`` writes. Only what differs
from the file is written, so accepting every default leaves a file as short as ``brain init`` would.
"""

from __future__ import annotations

import math
import os
import re
import shutil
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pydantic import ValidationError

from vitruvio.kernel import (
    CONFIG_FILE,
    DEFAULT_TEXT_EMBEDDER,
    CollaboratorSpec,
    EmbedderSpec,
    NamedBrainSpec,
    ProjectConfig,
    ProjectSpec,
    ResolvedConfig,
    VitruvioError,
    default_indices,
    forget_embedding_choice,
    is_actor_id,
    known_projects,
    load_project,
    register_project,
    remember_brain,
    selection_key,
    update_config_values,
)
from vitruvio.kernel import (
    resolve as resolve_config,
)
from vitruvio.kernel.config import OcrSpec

MIB = 1 << 20
LONGEST_NAME = 64
NAME_RULE = "Use up to 64 lowercase letters, digits and single dashes, such as lecture-notes."
QUOTED = re.compile(r'"""[\s\S]*?"""|' + r"'''[\s\S]*?'''" + r'|"(?:\\.|[^"\\\n])*"' + r"|'[^'\n]*'")
"""A TOML string in any of its four forms."""


class Target(StrEnum):
    """What setup is about to make, or change."""

    ADD = "add"
    PROJECT = "project"
    STANDALONE = "standalone"
    SETTINGS = "settings"


class Kind(StrEnum):
    """How one setting is asked for."""

    TEXT = "text"
    INTEGER = "integer"
    DECIMAL = "decimal"
    MEBIBYTES = "mebibytes"
    SWITCH = "switch"
    CHOICE = "choice"


@dataclass(frozen=True, slots=True)
class Setting:
    """
    One value of ``vitruvio.toml`` that setup asks for.

    Attributes:
        key (str): The dotted key, as ``vitruvio config set`` takes it.
        step (str): Which step shows it.
        label (str): What it is called there.
        help (str): What changing it does.
        kind (Kind): How it is asked for.
        choices (tuple[tuple[str, str], ...]): Label and value, for a choice.
        optional (bool): Whether leaving it empty means "not set".
        advanced (bool): Whether it starts folded away.
    """

    key: str
    step: str
    label: str
    help: str
    kind: Kind = Kind.TEXT
    choices: tuple[tuple[str, str], ...] = ()
    optional: bool = False
    advanced: bool = False


OCR_PROVIDERS = {
    "openrouter": "OpenRouter",
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "ollama": "Ollama",
    "openai-compatible": "Another server",
}
"""Who can read a scanned page, and the name a person knows them by."""

SETTINGS = (
    Setting(
        "ingest.ocr.enabled",
        "documents",
        "Read scans with a model",
        "Off keeps scanned pages and pictures, and lists the ones search cannot read.",
        Kind.SWITCH,
    ),
    Setting(
        "ingest.ocr.provider",
        "documents",
        "Who runs it",
        "",
        Kind.CHOICE,
        tuple((label, provider) for provider, label in OCR_PROVIDERS.items()),
    ),
    Setting(
        "ingest.ocr.model", "documents", "Model", "As the provider names it. It must accept images.", optional=True
    ),
    Setting(
        "ingest.ocr.base_url",
        "documents",
        "Address",
        "Only for Ollama elsewhere, or another server. Ends in /v1.",
        optional=True,
    ),
    Setting(
        "ingest.ocr.max_pages",
        "documents",
        "Most pages per file",
        "A page beyond this one is not sent.",
        Kind.INTEGER,
        advanced=True,
    ),
    Setting(
        "ingest.audio.enabled",
        "audio",
        "Transcribe recordings",
        "Off keeps the recording and does not make its words searchable.",
        Kind.SWITCH,
    ),
    Setting("ingest.audio.model", "audio", "Whisper model", "The name of the weights you supply, such as base."),
    Setting("ingest.audio.language", "audio", "Language", "auto, or a code such as es or en."),
    Setting("ingest.audio.max_seconds", "audio", "Longest recording", "In seconds. Four hours at most.", Kind.INTEGER),
    Setting(
        "policy.profile",
        "rules",
        "What may be deleted",
        "Replacing a block with a newer one is always allowed.",
        Kind.CHOICE,
        (
            ("All but the originals", "conservative"),
            ("Anything", "permissive"),
            ("Nothing", "archival"),
        ),
    ),
    Setting(
        "authenticity.unsigned",
        "rules",
        "Unsigned versions",
        "What to do with a version nobody signed.",
        Kind.CHOICE,
        (("Accept, with a warning", "warn"), ("Accept", "permit"), ("Refuse", "refuse")),
    ),
    Setting(
        "registry.namespace",
        "rules",
        "Publish under",
        "Host and account, such as docker.io/you. Empty uses your registry login.",
        optional=True,
    ),
    Setting("registry.tag", "rules", "Tag", "The tag to publish and pull when you name none.", advanced=True),
    Setting(
        "registry.insecure",
        "rules",
        "Plain HTTP",
        "Only for a registry on your own machine.",
        Kind.SWITCH,
        advanced=True,
    ),
    Setting(
        "authenticity.required_signatures",
        "rules",
        "Signatures needed",
        "How many authorized signatures a signed version must carry.",
        Kind.INTEGER,
        advanced=True,
    ),
    Setting(
        "policy.cascade_review_threshold",
        "rules",
        "Ask before deleting more than",
        "Blocks that would go with one deletion. Empty follows the choice above.",
        Kind.INTEGER,
        optional=True,
        advanced=True,
    ),
    Setting(
        "policy.retained_roots",
        "rules",
        "Versions to keep",
        "Older ones become eligible for pruning. Empty uses the protocol's number.",
        Kind.INTEGER,
        optional=True,
        advanced=True,
    ),
    Setting(
        "ingest.max_bytes",
        "rules",
        "Largest file",
        "In MiB, for any type. Empty means no limit.",
        Kind.MEBIBYTES,
        optional=True,
        advanced=True,
    ),
    Setting("ingest.pdf_max_bytes", "rules", "Largest PDF", "In MiB.", Kind.MEBIBYTES, advanced=True),
    Setting("ingest.image_max_bytes", "rules", "Largest image", "In MiB.", Kind.MEBIBYTES, advanced=True),
    Setting("ingest.audio_max_bytes", "rules", "Largest recording", "In MiB.", Kind.MEBIBYTES, advanced=True),
    Setting(
        "planner.mode_default",
        "search",
        "How to search",
        "What a query means when it names no mode.",
        Kind.CHOICE,
        (
            ("Decide per question", "auto"),
            ("By the words", "lexical"),
            ("By meaning", "semantic"),
            ("By following relations", "associative"),
            ("By exact identity", "exact"),
        ),
    ),
    Setting(
        "planner.graph_expand_max", "search", "Relations to follow", "The most steps one query may take.", Kind.INTEGER
    ),
    Setting(
        "planner.overfetch",
        "search",
        "Candidates per result",
        "More finds more and takes longer.",
        Kind.INTEGER,
        advanced=True,
    ),
    Setting(
        "planner.rrf_k",
        "search",
        "Rank fusion constant",
        "Higher flattens the difference between first places.",
        Kind.INTEGER,
        advanced=True,
    ),
    Setting(
        "planner.brute_threshold",
        "search",
        "Exact scan below",
        "Vectors left by a filter before the approximate index is used.",
        Kind.INTEGER,
        advanced=True,
    ),
    Setting(
        "planner.objective_lambda",
        "search",
        "Weight of a missed answer",
        "Zero looks only at speed.",
        Kind.DECIMAL,
        advanced=True,
    ),
    Setting(
        "planner.miss_cost_us",
        "search",
        "Cost of a missed answer",
        "In microseconds of waiting it is worth.",
        Kind.INTEGER,
        advanced=True,
    ),
    Setting(
        "planner.plan_cache_size",
        "search",
        "Remembered plans",
        "Query plans kept in memory.",
        Kind.INTEGER,
        advanced=True,
    ),
    Setting(
        "planner.strict",
        "search",
        "Fail instead of degrading",
        "For automated checks. A search that cannot use its best index becomes an error.",
        Kind.SWITCH,
        advanced=True,
    ),
)
"""Every plain setting, in the order it is shown. The models, the index precision and the people are asked for apart."""

ELSEWHERE = {
    "project.name": "asked in the brain step",
    "project.description": "a label nothing reads; `config set`",
    "brain": "asked in the brain step, or declared per brain in the file",
    "brains": "asked in the brain step, or declared per brain in the file",
    "actor.id": "asked in the brain step",
    "actor.kind": "setup is run by a person; an agent declares itself with --actor-kind",
    "actor.name": "a label nothing reads; `config set`",
    "assisted_by": "asked in the rules step",
    "authenticity.allow_propose_head": "weakens what an authorized head means, so it is edited by hand",
    "policy.canonical_drop_allowed": "the deletion choice answers it",
    "policy.redactable_media_types": "allows destroying bytes for good, so it is edited by hand",
    "embedding": "asked in the text and images steps",
    "index": "asked in the search step, as the precision",
    "registry.reference": "names one repository by hand; the namespace derives it",
    "ingest.default_pipeline": "chosen per media type; naming one applies it to every file",
    "ingest.proposer": "one value ships",
    "ingest.allowed_memory_types": "narrowed per task",
    "ingest.audio.backend": "one value ships",
    "ingest.audio.device": "one value ships",
    "source": "not a key of the file",
}
"""Every key setup does not list above, and why. A test holds this and :data:`SETTINGS` against the schema, so a new
setting cannot be left out of setup without somebody saying so."""

PRECISIONS = (("Half (f16)", "f16"), ("Full (f32)", "f32"), ("8-bit (i8)", "i8"))


def read(project: ProjectConfig, key: str) -> Any:
    """
    One value of a configuration by dotted key, as the plain value the file would hold.

    Args:
        project (ProjectConfig): The configuration.
        key (str): The dotted key.

    Returns:
        Any: The value, with an enum reduced to its string.
    """
    value: Any = project
    for part in key.split("."):
        value = getattr(value, part)
    return value.value if isinstance(value, StrEnum) else value


def precision(project: ProjectConfig) -> str:
    """The precision this project's vector indices are built in."""
    return next((spec.dtype for spec in project.indices if spec.kind.value == "vector"), "f16")


def guess_actor() -> str:
    """
    Who is probably setting this up: the environment's actor, or git's address. Shown to the person, never assumed.

    Returns:
        str: An address, or an empty string.
    """
    if declared := os.environ.get("VITRUVIO_ACTOR_ID", "").strip():
        return declared
    git = shutil.which("git")
    if git is None:
        return ""
    try:
        answer = subprocess.run([git, "config", "user.email"], capture_output=True, text=True, timeout=2, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return answer.stdout.strip().lower()


@dataclass
class Draft:
    """
    Every answer given so far.

    Attributes:
        target (Target): What is being made or changed.
        config_file (Path | None): The existing file, when adding to a project or changing settings.
        base (ProjectConfig): What that file says now, or the defaults.
        parent (Path): Where a new folder goes.
        project (str): A new project's name.
        brain (str): The new brain's name.
        description (str): What it holds.
        actor (str): Who writes into it.
        governed (bool | None): Whether its versions are signed. ``None`` until somebody says, because it cannot be
            changed later and vitruvio does not choose it.
        signing_key (str | None): Which ``ssh-agent`` key signs the first version.
        collaborators (list[str]): Agents that may be recorded as assisting.
        text (EmbedderSpec): The text model.
        vision (EmbedderSpec | None): The picture model.
        dtype (str): Precision of the vector indices.
        values (dict[str, Any]): The answers to :data:`SETTINGS`, by key.
        layout (Path | None): The brain whose settings these are, when there is one open.
    """

    target: Target
    config_file: Path | None
    base: ProjectConfig
    parent: Path
    project: str = ""
    brain: str = ""
    description: str = ""
    actor: str = ""
    governed: bool | None = None
    signing_key: str | None = None
    collaborators: list[str] = field(default_factory=list)
    text: EmbedderSpec = DEFAULT_TEXT_EMBEDDER
    vision: EmbedderSpec | None = None
    dtype: str = "f16"
    values: dict[str, Any] = field(default_factory=dict)
    layout: Path | None = None
    started_text: EmbedderSpec = DEFAULT_TEXT_EMBEDDER

    @property
    def creating(self) -> bool:
        """Whether there will be a new brain at the end."""
        return self.target is not Target.SETTINGS

    @property
    def folder(self) -> Path:
        """The directory that holds, or will hold, ``vitruvio.toml``."""
        if self.config_file is not None and self.target in {Target.ADD, Target.SETTINGS}:
            return self.config_file.parent
        return self.parent / (self.project if self.target is Target.PROJECT else self.brain)

    @property
    def destination(self) -> Path:
        """The file this writes."""
        if self.config_file is not None and self.target in {Target.ADD, Target.SETTINGS}:
            return self.config_file
        return self.folder / CONFIG_FILE

    @property
    def new_layout(self) -> Path:
        """Where the new brain goes."""
        return self.folder / ("brain" if self.target is Target.STANDALONE else f"brains/{self.brain}")


@dataclass(frozen=True, slots=True)
class Outcome:
    """
    What setup did.

    Attributes:
        config_file (Path): The configuration file.
        brain (str | None): The brain's name in its project, when it has one.
        layout (Path | None): Where the brain is.
        created (bool): Whether it is new.
        written (tuple[str, ...]): The keys that were changed.
        reindex (bool): Whether the brain's index was built with a model or precision that is no longer the declared one.
        open (bool): Whether to open it next.
        notes (tuple[str, ...]): What was left undone after everything that matters was written.
    """

    config_file: Path
    brain: str | None
    layout: Path | None
    created: bool
    written: tuple[str, ...]
    reindex: bool = False
    open: bool = False
    notes: tuple[str, ...] = ()


def start(target: Target, config_file: Path | None, *, parent: Path | None = None, layout: Path | None = None) -> Draft:
    """
    A draft that already holds what the file, or the defaults, say.

    Args:
        target (Target): What to make or change.
        config_file (Path | None): The existing file, for :attr:`Target.ADD` and :attr:`Target.SETTINGS`.
        parent (Path | None): Where a new folder goes. Defaults to the working directory.
        layout (Path | None): The open brain, whose local model choice is what a search uses today.

    Returns:
        Draft: The draft.
    """
    existing = config_file if target in {Target.ADD, Target.SETTINGS} else None
    base = load_project(existing)
    text = base.text_embedder
    if layout is not None:
        from vitruvio.kernel import embedding_choice

        text = embedding_choice(layout) or text
    return Draft(
        target=target,
        config_file=existing,
        base=base,
        parent=parent or Path.cwd(),
        actor=base.actor.id or guess_actor(),
        collaborators=[item.id for item in base.assisted_by],
        text=text,
        started_text=text,
        vision=base.vision_embedder,
        dtype=precision(base),
        values={setting.key: read(base, setting.key) for setting in SETTINGS},
        layout=layout,
    )


def _message(error: ValidationError) -> str:
    """The first thing a schema refused, without pydantic's preamble."""
    return str(error.errors()[0]["msg"]).removeprefix("Value error, ")


def model_problem(spec: EmbedderSpec) -> str | None:
    """
    What stops a model from being usable, short of trying it.

    Args:
        spec (EmbedderSpec): The model.

    Returns:
        str | None: The problem, or ``None``.
    """
    from vitruvio.embeddings import EmbedderUnavailableError
    from vitruvio.embeddings.openai_api import known_dimensions
    from vitruvio.embeddings.registry import validate_spec

    if not spec.model.strip():
        return "Name the model."
    if spec.base_url:
        try:
            address = urlsplit(spec.base_url)
        except ValueError:
            return "That address is not one a server can have."
        if address.username or address.password or address.query or address.fragment:
            # The file is shared and committed. A key belongs in the environment, where every provider reads it.
            return "Leave passwords, keys and parameters out of the address. The file is shared."
    try:
        validate_spec(spec)
    except EmbedderUnavailableError as error:
        return str(error)
    # `local-st` reads its width from the weights. Everybody else needs it before the first request, for the tag.
    if spec.dims is None and spec.provider not in {"hashing", "fake", "local-st"} and not known_dimensions(spec.model):
        return "Set the vector width under Model details. The model's own page gives it."
    return None


def _name_problems(draft: Draft) -> dict[str, str]:
    """What is wrong with the names of a new brain and its project."""
    found: dict[str, str] = {}
    if not draft.brain:
        found["brain"] = "Name the brain."
    elif draft.target is Target.ADD and draft.brain in draft.base.brains:
        found["brain"] = f"This project already has a brain called {draft.brain}."
    elif "." in draft.brain or len(draft.brain) > LONGEST_NAME:
        # A dotted name would be read as two keys where the file is written by dotted key.
        found["brain"] = NAME_RULE
    else:
        try:
            ProjectConfig(brains={draft.brain: NamedBrainSpec(path="./brain")})
        except ValidationError:
            found["brain"] = NAME_RULE
    if draft.target is not Target.PROJECT:
        return found
    if not draft.project:
        return {**found, "project": "Name the project."}
    if len(draft.project) > LONGEST_NAME:
        return {**found, "project": NAME_RULE}
    try:
        ProjectSpec(name=draft.project)
    except ValidationError:
        return {**found, "project": NAME_RULE}
    registered = known_projects().get(draft.project)
    if registered is not None and registered.is_file() and registered.resolve() != draft.destination.resolve():
        found["project"] = f"Another project is called {draft.project}, at {registered.parent}."
    return found


def _place_problems(draft: Draft) -> dict[str, str]:
    """What is wrong with where a new brain would go. Asked once the names are good, because they are in the path."""
    if draft.target is not Target.ADD:
        if draft.destination.exists():
            return {"parent": f"{draft.destination} already exists. Choose another folder or name."}
        if draft.folder.is_file():
            return {"parent": f"{draft.folder} is a file."}
    if draft.new_layout.exists():
        return {"brain": f"{draft.new_layout} already exists."}
    return {}


def _brain_problems(draft: Draft) -> dict[str, str]:
    """What is wrong with the answers of the brain step."""
    try:
        found = _name_problems(draft) or _place_problems(draft)
    except OSError as error:
        # Asked on every keystroke, so a folder nobody may look into is an answer to correct and not a failure.
        found = {"parent": f"This folder cannot be used: {error.strerror or error}."}
    if not draft.actor:
        found["actor"] = "Say who writes into this brain."
    elif not is_actor_id(draft.actor):
        found["actor"] = "Use a lowercase address such as you@example.com."
    if draft.governed is None:
        found["governed"] = "Choose one. This cannot be changed later."
    elif draft.governed and not draft.signing_key:
        found["governed"] = (
            "Choose the key that signs. Add one with `ssh-add` in another terminal, then come back to this step."
        )
    return found


def _ocr_problems(draft: Draft) -> dict[str, str]:
    """What is wrong with the reading model. Its answers depend on each other, so they are checked together."""
    prefix = "ingest.ocr."
    values = {key.removeprefix(prefix): value for key, value in draft.values.items() if key.startswith(prefix)}
    if values["enabled"] and not values["model"]:
        return {prefix + "model": "Name the model."}
    if values["enabled"] and values["provider"] == "openai-compatible" and not values["base_url"]:
        return {prefix + "base_url": "Give the server's address."}
    try:
        OcrSpec(**values)
    except ValidationError as error:
        at, message = error.errors()[0]["loc"], _message(error)
        name = str(at[0]) if at else "base_url"
        return {prefix + name: message}
    return {}


def problems(draft: Draft) -> dict[str, str]:
    """
    Everything that stops this draft from being written, by the field to fix.

    Args:
        draft (Draft): The answers so far.

    Returns:
        dict[str, str]: Field to message. A setting is named by its key, and the models by ``text`` and ``vision``.
    """
    found = _brain_problems(draft) if draft.creating else {}
    if message := model_problem(draft.text):
        found["text"] = message
    if draft.vision is not None and (message := model_problem(draft.vision)):
        found["vision"] = message
    for identity in draft.collaborators:
        if not is_actor_id(identity):
            found["assisted_by"] = f"{identity} is not an agent's name. Use a form such as anthropic/claude-code."
    found |= _ocr_problems(draft)
    for setting in SETTINGS:
        if setting.key.startswith("ingest.ocr."):
            continue
        changed: dict[str, Any] = {}
        cursor = changed
        *parents, leaf = setting.key.split(".")
        for part in parents:
            cursor = cursor.setdefault(part, {})
        cursor[leaf] = draft.values[setting.key]
        try:
            ProjectConfig(**changed)
        except ValidationError as error:
            found[setting.key] = _message(error)
    return found


def _table(spec: EmbedderSpec) -> dict[str, Any]:
    """A model as the file states it: only what was said."""
    return spec.model_dump(mode="json", exclude_defaults=True, exclude_none=True)


def changes(draft: Draft) -> dict[str, Any]:
    """
    The keys of ``vitruvio.toml`` this draft changes, and what each becomes.

    Args:
        draft (Draft): The answers.

    Returns:
        dict[str, Any]: Dotted key to value; ``None`` removes the key. Empty when nothing differs.
    """
    written: dict[str, Any] = {}
    if draft.target is Target.PROJECT:
        written["project.name"] = draft.project
    if draft.target is Target.STANDALONE:
        written["brain.path"] = "./brain"
    if draft.creating and draft.base.actor.id is None:
        written["actor.id"] = draft.actor
        written["actor.kind"] = "human"
    if draft.collaborators != [item.id for item in draft.base.assisted_by]:
        # A declared party may carry a name and a model that setup never asks about. Those stay.
        known = {item.id: item for item in draft.base.assisted_by}
        written["assisted_by"] = [
            known.get(identity, CollaboratorSpec(id=identity)).model_dump(mode="json", exclude_none=True)
            for identity in draft.collaborators
        ]
    if draft.text != draft.started_text:
        written["embedding.text"] = None if draft.text == DEFAULT_TEXT_EMBEDDER else _table(draft.text)
        if written["embedding.text"] is None and "text" not in draft.base.embedding:
            del written["embedding.text"]
    if draft.vision != draft.base.vision_embedder:
        written["embedding.vision"] = None if draft.vision is None else _table(draft.vision)
    if draft.dtype != precision(draft.base):
        written["index"] = [
            {
                **spec.model_dump(mode="json", exclude_defaults=True, exclude_none=True),
                **({"dtype": draft.dtype} if spec.kind.value == "vector" else {}),
            }
            for spec in (draft.base.index or default_indices())
        ]
    for setting in SETTINGS:
        if draft.values[setting.key] != read(draft.base, setting.key):
            written[setting.key] = draft.values[setting.key]
    return written


def unsaved(draft: Draft) -> bool:
    """
    Whether saving would do anything.

    More than whether the file changes: going back to what the file says, on a computer that chose another model for
    itself, changes no key and still has that choice to clear.
    """
    return draft.creating or bool(changes(draft)) or draft.text != draft.started_text


def loses_comments(draft: Draft) -> bool:
    """Whether writing would drop comments somebody put in the file."""
    if not draft.destination.is_file() or (draft.target is Target.SETTINGS and not changes(draft)):
        return False
    # A `#` inside quotes is part of a value. Everywhere else it begins a comment, at the end of a line as well.
    return "#" in QUOTED.sub("", draft.destination.read_text(encoding="utf-8"))


def _indexed(layout: Path | None) -> bool:
    """Whether a brain has indices that a change of model would leave behind."""
    from vitruvio.kernel import derived_dir

    return layout is not None and (derived_dir(layout) / "indices").is_dir()


def _create(draft: Draft) -> ResolvedConfig:
    """Make the layout, and declare it in its project."""
    from vitruvio.runtime import BrainService

    # Said outright, because the environment outranks the file: a shell that names another actor would otherwise put
    # that one in the trust root of a governed brain, while the file and the person name this one.
    actor = draft.base.actor.id or draft.actor
    kind = draft.base.actor.kind if draft.base.actor.id else "human"
    config = resolve_config(
        brain=draft.new_layout,
        config=draft.destination,
        actor_id=actor,
        actor_kind=kind,
        require_layout=False,
        declaring=True,
    )
    BrainService(config).init(
        governed=bool(draft.governed),
        sign_with=(draft.signing_key,) if draft.governed and draft.signing_key else (),
        write_config=False,
    )
    if draft.target is not Target.STANDALONE:
        project = resolve_config(
            config=draft.destination, actor_id=actor, actor_kind=kind, require_brain=False, declaring=True
        )
        BrainService(project).add_brain(
            draft.brain, path=f"./brains/{draft.brain}", description=draft.description or None, create=False
        )
    return config


def _undo(draft: Draft, before: bytes | None, *, had_folder: bool) -> None:
    """
    Put the disk back as it was.

    Removes only what this attempt made: the layout did not exist when it began, which :func:`problems` checked, and a
    folder goes only if it was new and is empty.
    """
    shutil.rmtree(draft.new_layout, ignore_errors=True)
    if before is None:
        draft.destination.unlink(missing_ok=True)
    else:
        draft.destination.write_bytes(before)
    if not had_folder:
        for directory in (draft.new_layout.parent, draft.folder):
            if directory.is_dir() and not any(directory.iterdir()):
                directory.rmdir()


def apply(draft: Draft) -> Outcome:
    """
    Write the settings, and make the brain when there is one to make.

    All or nothing for a new brain: when signing fails, or the disk refuses, the file and the folder go back to what
    they were, so trying again is not refused for finding half of the first try.

    Args:
        draft (Draft): The answers. :func:`problems` must be empty.

    Returns:
        Outcome: What was done.

    Raises:
        VitruvioError: If the brain could not be made or the file could not be written.
    """
    written = changes(draft)
    destination = draft.destination
    if not draft.creating:
        if written:
            update_config_values(destination, written)
        moved = draft.text != draft.started_text or bool({"embedding.vision", "index"} & set(written))
        notes: tuple[str, ...] = ()
        if draft.layout is not None and draft.text != draft.started_text:
            # A choice made for this machine alone would keep answering in place of the model just declared.
            try:
                forget_embedding_choice(draft.layout)
            except (OSError, VitruvioError) as error:
                notes = (f"This computer still uses the text model it had chosen for itself: {error}",)
        name = next(
            (name for name in draft.base.brains if draft.base.brain_path(name) == draft.layout and draft.layout), None
        )
        return Outcome(
            destination, name, draft.layout, False, tuple(written), moved and _indexed(draft.layout), notes=notes
        )

    if draft.new_layout.exists():
        # Undoing a failure deletes the new layout, so one that was already there must never get that far.
        raise VitruvioError(f"{draft.new_layout} already exists", hint="choose another name for the brain")
    before = destination.read_bytes() if destination.is_file() else None
    had_folder = draft.folder.exists()
    try:
        if written:
            update_config_values(destination, written)
        _create(draft)
    except BaseException:
        _undo(draft, before, had_folder=had_folder)
        raise

    named = None if draft.target is Target.STANDALONE else draft.brain
    left: tuple[str, ...] = ()
    try:
        document = load_project(destination)
        if document.project.name:
            register_project(document.project.name, destination)
        remember_brain(draft.new_layout, project=selection_key(document), name=named)
    except (OSError, VitruvioError) as error:
        # The brain is complete, and may be signed. Not finding it by name later is no reason to delete it.
        left = (f"This computer could not remember where it is, so name it with --brain: {error}",)
    return Outcome(destination, named, draft.new_layout, True, tuple(written), notes=left)


def siblings(draft: Draft) -> list[str]:
    """The other brains that share the settings being changed."""
    if draft.target is Target.ADD:
        return sorted(draft.base.brains)
    if draft.target is Target.SETTINGS:
        return sorted(name for name in draft.base.brains if draft.base.brain_path(name) != draft.layout)
    return []


def parse(setting: Setting, typed: str, *, current: Any = None) -> Any:
    """
    Turn what somebody typed into the value the file holds.

    Args:
        setting (Setting): The setting.
        typed (str): The text of its field.
        current (Any): The value the field was filled from. Text nobody edited gives it back exactly, so a size that
            is not a round number of MiB does not change by being looked at.

    Returns:
        Any: The value.

    Raises:
        ValueError: If a number was expected, with a message to show.
    """
    text = typed.strip()
    if current is not None and text == show(setting, current):
        return current
    if not text:
        if setting.optional:
            return None
        raise ValueError("This needs a value.")
    if setting.kind is Kind.TEXT:
        return text
    try:
        number = int(text) if setting.kind is Kind.INTEGER else float(text)
    except ValueError:
        raise ValueError("This needs a number.") from None
    if not math.isfinite(number):
        raise ValueError("This needs a number.")
    if number < 0:
        raise ValueError("This cannot be below zero.")
    return round(number * MIB) if setting.kind is Kind.MEBIBYTES else number


def show(setting: Setting, value: Any) -> str:
    """The text of a setting's field for one value: the inverse of :func:`parse`."""
    if value is None:
        return ""
    if setting.kind is Kind.MEBIBYTES:
        return f"{value / MIB:g}"
    return f"{value:g}" if isinstance(value, float) else str(value)


def described(values: Mapping[str, Any]) -> list[tuple[str, str]]:
    """
    Changes as a person reads them: the setting's name and its new value in the words the step used.

    Args:
        values (Mapping[str, Any]): What :func:`changes` returned.

    Returns:
        list[tuple[str, str]]: Label and value, in the order of :data:`SETTINGS`.
    """
    rows: list[tuple[str, str]] = []
    for setting in SETTINGS:
        if setting.key not in values:
            continue
        value = values[setting.key]
        words = {chosen: label for label, chosen in setting.choices}
        if setting.kind is Kind.SWITCH:
            text = "On" if value else "Off"
        elif setting.kind is Kind.MEBIBYTES and value is not None:
            text = f"{show(setting, value)} MiB"
        else:
            text = words.get(value) or show(setting, value) or "Not set"
        rows.append((setting.label, text))
    return rows


__all__ = [
    "ELSEWHERE",
    "OCR_PROVIDERS",
    "PRECISIONS",
    "SETTINGS",
    "Draft",
    "Kind",
    "Outcome",
    "Setting",
    "Target",
    "apply",
    "changes",
    "described",
    "guess_actor",
    "loses_comments",
    "model_problem",
    "parse",
    "precision",
    "problems",
    "read",
    "show",
    "siblings",
    "start",
    "unsaved",
]
