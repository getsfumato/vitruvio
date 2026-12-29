"""The form controls setup is built from: one setting, and one model.

Both keep their own error under the control it belongs to. A message at the top of a long form names a field the reader
then has to go and find.
"""

from __future__ import annotations

from typing import Any, cast

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.widget import Widget
from textual.widgets import Button, Collapsible, Input, Label, RadioButton, RadioSet, Select, Static, Switch

from vitruvio.cli.setup import Kind, Setting, parse, show
from vitruvio.embeddings.catalog import SuggestedModel, suggested
from vitruvio.kernel import DEFAULT_TEXT_EMBEDDER, EmbedderSpec
from vitruvio.kernel.config import PromptName
from vitruvio.runtime.readiness import ProviderStatus, State

OTHER = "(other)"
NONE = "none"

TEXT_PROVIDERS = {
    "hashing": ("Words only", "Finds the words you type and not their synonyms. Nothing to install."),
    "ollama": ("Ollama", "Finds by meaning. Runs on this computer."),
    "local-st": ("Sentence Transformers", "Finds by meaning. Runs on this computer and downloads the model once."),
    "openai": ("OpenAI", "Finds by meaning. Sends the text of your files to OpenAI."),
    "openrouter": ("OpenRouter", "Finds by meaning. Sends the text of your files to OpenRouter."),
    "cohere": ("Cohere", "Finds by meaning. Sends the text of your files to Cohere."),
    "voyage": ("Voyage", "Finds by meaning. Sends the text of your files to Voyage."),
    "openai-compatible": ("Another server", "Finds by meaning. Sends the text of your files to the address you give."),
}
"""Provider to its name and what choosing it means. Where the text goes is part of that, so it is always said."""

IMAGE_PROVIDERS = {
    NONE: ("Do not search images", "Images are kept, and found only by their name and the text around them."),
    "local-siglip": (
        "SigLIP 2",
        "Finds images by describing them. Runs on this computer and downloads the model once.",
    ),
}

LOCAL = frozenset({"ollama", "local-st", "local-siglip"})
"""Providers that run here unless somebody gives them another address."""

STATE_WORDS = {
    State.READY: ("ready", "ok"),
    State.NO_KEY: ("needs a key", "warn"),
    State.NOT_INSTALLED: ("not installed", "warn"),
    State.NOT_RUNNING: ("not running", "warn"),
}

PROMPTS = (
    ("Not set", ""),
    ("None needed", "none"),
    ("E5", "e5-qp"),
    ("Nomic", "nomic-qp"),
    ("Qwen3", "qwen3-retrieval-v1"),
    ("Harrier", "harrier-websearch"),
    ("Cohere", "cohere-input-type"),
    ("Jina", "jina-task"),
)

FORM_CSS = """
.row { height: auto; margin-bottom: 1; }
.row > .name { width: 27; padding-right: 1; }
.row > .control { width: 34; }
.row > .control.-short { width: 14; }
.row > .help { width: 1fr; min-width: 16; padding-left: 2; color: $text-muted; }
.problem { display: none; height: auto; margin: 0 0 1 27; color: $error; }
.problem.-shown { display: block; }
Collapsible { background: $background; border: none; padding: 0; margin-top: 1; }
Collapsible > Contents { padding: 1 0 0 2; }
CollapsibleTitle { padding: 0; color: $accent; }

.row Input { border: none; height: 1; padding: 0 1; background: $foreground 12%; }
.row Input:focus { background: $primary 40%; }
.row Switch { border: none; height: 1; padding: 0; background: $foreground 12%; }
.row Switch:focus { background: $primary 40%; }
.row Switch .switch--slider { color: $foreground 45%; background: $foreground 12%; }
.row Switch.-on .switch--slider { color: $success; }
.row SelectCurrent { padding: 0 1; background: $foreground 12%; }
.row Select:focus > SelectCurrent { background: $primary 40%; }

RadioSet { border: none; padding: 0; background: $background; width: 100%; }
RadioSet:focus { border: none; background-tint: $background 0%; }
RadioButton { width: 100%; padding: 0; background: $background; }
RadioSet > RadioButton > .toggle--button { color: $foreground 25%; background: $background; }
RadioSet > RadioButton.-on > .toggle--button { color: $primary; background: $background; }
RadioSet > RadioButton.-selected { background: $background; }
RadioSet > RadioButton.-selected > .toggle--label { background: $background; color: $foreground; }
RadioSet > RadioButton.-on > .toggle--label { text-style: bold; }
RadioSet:focus > RadioButton.-selected > .toggle--label { background: $primary 40%; color: $foreground; }

ModelForm { height: auto; }
.about { height: auto; margin: 1 0; color: $text-muted; }
.picked { height: auto; }
.try { height: auto; margin-top: 1; }
.tried { width: 1fr; height: auto; padding: 1 0 0 2; }
"""


def row(label: str, control: Widget, help_text: str = "", *, short: bool = False) -> Horizontal:
    """One labelled control with what it does beside it."""
    control.add_class("control")
    if short:
        control.add_class("-short")
    return Horizontal(Label(label, classes="name"), control, Static(help_text, classes="help"), classes="row")


class SettingField(Vertical):
    """One :class:`~vitruvio.cli.setup.Setting`: its control, its help and its error."""

    DEFAULT_CSS = "SettingField { height: auto; }"

    def __init__(self, setting: Setting, value: Any) -> None:
        super().__init__()
        self.setting = setting
        self.start = value

    @property
    def control_id(self) -> str:
        """The control's widget id. A dotted key is not a valid one."""
        return self.setting.key.replace(".", "-")

    def compose(self) -> ComposeResult:
        setting = self.setting
        control: Widget
        if setting.kind is Kind.SWITCH:
            control = Switch(bool(self.start), id=self.control_id)
        elif setting.kind is Kind.CHOICE:
            control = Select(setting.choices, value=self.start, allow_blank=False, id=self.control_id, compact=True)
        else:
            control = Input(show(setting, self.start), id=self.control_id)
        yield row(setting.label, control, setting.help, short=setting.kind not in {Kind.TEXT, Kind.CHOICE})
        yield Static(classes="problem")

    def value(self) -> Any:
        """
        The value as the file would hold it.

        Raises:
            ValueError: If what was typed is not one, with the message to show.
        """
        control = self.query_one(f"#{self.control_id}")
        if isinstance(control, Input):
            return parse(self.setting, control.value, current=self.start)
        return cast("Switch | Select[str]", control).value

    def complain(self, message: str | None) -> None:
        """Show, or clear, what is wrong with it."""
        complain(self.query_one(".problem", Static), message)


def complain(target: Static, message: str | None) -> None:
    """Show a problem in its place, or take it away."""
    target.update(message or "")
    target.set_class(bool(message), "-shown")


class ModelForm(Vertical):
    """
    Choose who runs a model, which model, and the details that go with it.

    The details are the answer; the menus above only fill them in. So a configuration written by hand, with a setting no
    menu offers, is shown as it is and survives being looked at.
    """

    class Changed(Message):
        """The model may be a different one now."""

    def __init__(self, which: str, spec: EmbedderSpec | None, statuses: dict[str, ProviderStatus]) -> None:
        """
        Args:
            which (str): ``text`` or ``vision``. Also the prefix of every widget id.
            spec (EmbedderSpec | None): The model to start from.
            statuses (dict[str, ProviderStatus]): What this machine can run, as far as it is known.
        """
        super().__init__(id=f"{which}-form")
        self.which = which
        self.start = spec
        self.statuses = statuses
        self.providers = TEXT_PROVIDERS if which == "text" else IMAGE_PROVIDERS
        self.provider = spec.provider if spec is not None else NONE
        self.filled = spec
        self.picked: str | None = None

    def compose(self) -> ComposeResult:
        which = self.which
        offered = list(self.providers)
        if self.provider not in offered:
            offered.append(self.provider)
        with RadioSet(id=f"{which}-provider"):
            for provider in offered:
                yield RadioButton(self._label(provider), value=provider == self.provider, name=provider)
        yield Static(id=f"{which}-about", classes="about")
        with Vertical(id=f"{which}-picked", classes="picked"):
            yield row(
                "Model",
                Select([(OTHER, OTHER)], allow_blank=False, id=f"{which}-suggested", compact=True),
                "",
                short=False,
            )
            with Vertical(id=f"{which}-named", classes="picked"):
                yield row("Its name", Input(id=f"{which}-model"), "As the provider writes it.")
            with Collapsible(title="Model details", id=f"{which}-details"):
                yield row("Vector width", Input(id=f"{which}-dims"), "How many numbers each vector has.", short=True)
                yield row(
                    "Published name",
                    Input(id=f"{which}-model_id"),
                    "Lets another runtime of the same model use this index.",
                )
                yield row(
                    "Revision", Input(id=f"{which}-revision"), "Pin a version, so a rebuild gives the same vectors."
                )
                if which == "text":
                    yield row(
                        "Question prompt",
                        Select(PROMPTS, value="", allow_blank=False, id=f"{which}-prompt", compact=True),
                        "How this model tells a question from a passage.",
                    )
                    yield row(
                        "Before a question", Input(id=f"{which}-query_prefix"), "Only for a model with no prompt above."
                    )
                    yield row(
                        "Before a passage",
                        Input(id=f"{which}-document_prefix"),
                        "Only for a model with no prompt above.",
                    )
                    yield row("Address", Input(id=f"{which}-base_url"), "Another server for this provider.")
                    yield row("Batch size", Input(id=f"{which}-batch"), "Texts sent at once.", short=True)
                yield row("Device", Input(id=f"{which}-device"), "cpu, cuda or mps. Empty lets it choose.", short=True)
            with Horizontal(classes="try"):
                yield Button("Try it", id=f"{which}-try")
                yield Static(id=f"{which}-tried", classes="tried")
        yield Static(id=f"{which}-problem", classes="problem")

    def on_mount(self) -> None:
        """Show the model this form started from."""
        self._fill(self.start)
        self._offer()

    # --- Reading ---------------------------------------------------------------

    def _typed(self, name: str) -> str | None:
        found = self.query(f"#{self.which}-{name}")
        return found.first(Input).value.strip() or None if found else None

    def spec(self) -> EmbedderSpec | None:
        """
        The model as it stands.

        Returns:
            EmbedderSpec | None: The model, or ``None`` when images are not searched.

        Raises:
            ValueError: If a detail is not usable, with the message to show.
        """
        if self.provider == NONE:
            return None
        if self.provider == "hashing":
            same = self.start is not None and self.start.provider == "hashing"
            return self.start if same else DEFAULT_TEXT_EMBEDDER
        numbers: dict[str, int | None] = {}
        for name, words in (("dims", "The vector width"), ("batch", "The batch size")):
            typed = self._typed(name)
            if typed is not None and (not typed.isdigit() or int(typed) < 1):
                raise ValueError(f"{words} is a whole number above zero.")
            numbers[name] = int(typed) if typed else None
        prompts = self.query(f"#{self.which}-prompt")
        prompt = cast("PromptName | None", (prompts.first(Select).value or None) if prompts else None)
        # Prefixes keep their spaces: `query: ` and `query:` are different prompts.
        prefixes = {
            name: (self.query_one(f"#{self.which}-{name}", Input).value or None) if self.which == "text" else None
            for name in ("query_prefix", "document_prefix")
        }
        if prompt and any(prefixes.values()):
            raise ValueError("Choose a question prompt or write the text before each, not both.")
        started = self.start
        kept = started if started is not None and started.provider == self.provider else None
        # What this form does not ask for is not an answer. It stays as the file has it.
        unasked = kept if kept is not None and self.which != "text" else EmbedderSpec(provider="", model="")
        return EmbedderSpec(
            provider=self.provider,
            model=self._typed("model") or "",
            model_id=self._typed("model_id"),
            runtime_model=kept.runtime_model if kept is not None and kept.model == self._typed("model") else None,
            revision=self._typed("revision"),
            dims=numbers["dims"],
            batch=numbers["batch"] or unasked.batch,
            device=self._typed("device"),
            base_url=self._typed("base_url") or unasked.base_url,
            prompt=prompt or unasked.prompt,
            query_prefix=prefixes["query_prefix"] or unasked.query_prefix,
            document_prefix=prefixes["document_prefix"] or unasked.document_prefix,
            options=kept.options if kept is not None else {},
        )

    # --- Filling in -------------------------------------------------------------

    def _elsewhere(self) -> bool:
        """Whether the model runs at an address somebody gave, which nothing on this computer says anything about."""
        if self.query(f"#{self.which}-base_url"):
            return self._typed("base_url") is not None
        return self.filled is not None and self.filled.base_url is not None

    def _label(self, provider: str) -> Text:
        name = self.providers.get(provider, (provider, ""))[0]
        status = self.statuses.get(provider)
        label = Text(f"{name:<24}")
        if provider in {NONE, "hashing", "openai-compatible"} or (provider == self.provider and self._elsewhere()):
            return label  # Nothing on this machine decides whether these work.
        if status is None:
            return label.append("checking", style="muted")
        words, style = STATE_WORDS[status.state]
        return label.append(words, style=style)

    def know(self, statuses: dict[str, ProviderStatus]) -> None:
        """Take what the machine answered, and show it."""
        self.statuses = statuses
        self._relabel()
        self._offer()

    def _relabel(self) -> None:
        for button in self.query(RadioButton):
            button.label = self._label(button.name or "")

    def _models(self) -> tuple[SuggestedModel, ...]:
        return suggested(self.provider)

    def _offer(self) -> None:
        """Refill the menu of models for the provider in use, and say what choosing it means."""
        self._say_about()
        status = None if self._elsewhere() else self.statuses.get(self.provider)
        plain = self.provider in {NONE, "hashing"}
        self.query_one(f"#{self.which}-picked").display = not plain
        if plain:
            return

        here = set(status.installed) if status is not None else set()
        options: list[tuple[str, str]] = []
        for item in self._models():
            note = item.note
            if self.provider == "ollama" and status is not None and status.ready:
                note = "On this computer." if item.model in here else "Not pulled yet."
            options.append((f"{item.model}  {note}", item.model))
        known = {item.model for item in self._models()}
        options += [(f"{name}  On this computer.", name) for name in sorted(here - known)]
        options.append(("Another model", OTHER))
        current = self._typed("model") or ""
        chosen = current if current in {value for _, value in options} else OTHER
        self.picked = chosen
        menu = self.query_one(f"#{self.which}-suggested", Select)
        menu.set_options(options)
        menu.value = chosen
        self._name_shown(chosen)
        self._pull_hint()

    def _say_about(self) -> None:
        """What choosing this provider means, where the text goes, and what it still needs."""
        elsewhere = self._elsewhere()
        about = Text(self.providers.get(self.provider, ("", ""))[1])
        if elsewhere and self.provider in LOCAL:
            about = Text("Finds by meaning. Sends the text of your files to the address below.")
        status = None if elsewhere else self.statuses.get(self.provider)
        if status is not None and status.fix:
            about.append(f"\nTo use it, {status.fix}.", style="warn")
        self.query_one(f"#{self.which}-about", Static).update(about)

    def _pull_hint(self) -> None:
        """An Ollama model that is not here yet needs one command, so give it before trying fails."""
        status = self.statuses.get("ollama")
        model = self._typed("model")
        said = self.query_one(f"#{self.which}-tried", Static)
        missing = (
            self.provider == "ollama"
            and not self._elsewhere()
            and status is not None
            and status.ready
            and model not in status.installed
        )
        said.update(Text(f"Pull it first: ollama pull {model}", style="warn") if missing and model else "")

    def _name_shown(self, chosen: str) -> None:
        self.query_one(f"#{self.which}-named").display = chosen == OTHER

    def _fill(self, spec: EmbedderSpec | None) -> None:
        """Put one model's details in the fields."""
        self.filled = spec
        for name in (
            "model",
            "dims",
            "model_id",
            "revision",
            "query_prefix",
            "document_prefix",
            "base_url",
            "batch",
            "device",
        ):
            if found := self.query(f"#{self.which}-{name}"):
                value = getattr(spec, name) if spec is not None else None
                found.first(Input).value = "" if value is None else str(value)
        if found := self.query(f"#{self.which}-prompt"):
            found.first(Select).value = (spec.prompt if spec is not None else None) or ""

    @on(RadioSet.Changed)
    def _provider_chosen(self, event: RadioSet.Changed) -> None:
        event.stop()
        provider = event.pressed.name or NONE
        if provider == self.provider:
            return
        self.provider = provider
        if self.start is not None and self.start.provider == provider:
            self._fill(self.start)
        else:
            models = self._models()
            here = self.statuses[provider].installed if provider in self.statuses else ()
            best = next((item for item in models if item.model in here), models[0] if models else None)
            self._fill(best.spec() if best is not None else None)
        self._offer()
        self.post_message(self.Changed())

    @on(Select.Changed)
    def _model_chosen(self, event: Select.Changed) -> None:
        event.stop()
        if event.select.id == f"{self.which}-suggested":
            chosen = str(event.value)
            if chosen == self.picked or event.value != event.select.value:
                return  # The menu being refilled, which passes through its first option, and nobody choosing.
            self.picked = chosen
            self._name_shown(chosen)
            known = next((item for item in self._models() if item.model == chosen), None)
            if known is not None:
                self._fill(known.spec())
            elif chosen == OTHER:
                self._fill(None)
                self.query_one(f"#{self.which}-model", Input).focus()
            else:
                self._fill(EmbedderSpec(provider=self.provider, model=chosen))
                if not self._elsewhere():
                    self._measure_width(chosen)
            self._pull_hint()
        self.post_message(self.Changed())

    @on(Input.Changed)
    def _detail_changed(self, event: Input.Changed) -> None:
        event.stop()
        if event.input.id == f"{self.which}-base_url":
            self._relabel()
            self._say_about()
        self.post_message(self.Changed())

    @work(thread=True, exclusive=True, group="width")
    def _measure_width(self, model: str) -> None:
        """Ask Ollama how wide a model nobody listed is, so the person does not have to look it up."""
        from vitruvio.runtime.readiness import ollama_width

        if width := ollama_width(model):
            self.app.call_from_thread(self.call_later, self._width_known, model, width)

    def _width_known(self, model: str, width: int) -> None:
        if self.is_attached and self._typed("model") == model:
            self.query_one(f"#{self.which}-dims", Input).value = str(width)

    # --- Trying -----------------------------------------------------------------

    @on(Button.Pressed)
    def _try_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        said = self.query_one(f"#{self.which}-tried", Static)
        try:
            spec = self.spec()
        except ValueError as error:
            said.update(Text(str(error), style="bad"))
            return
        if spec is None:
            return
        event.button.disabled = True
        said.update(Text("Trying. A model that is not on this computer yet downloads first.", style="muted"))
        self._try(spec)

    @work(thread=True, exclusive=True, group="try")
    def _try(self, spec: EmbedderSpec) -> None:
        """Embed one phrase with the model as it stands, off the event loop."""
        from vitruvio.cli.setup import model_problem
        from vitruvio.runtime.ops.embedders import measure

        if message := model_problem(spec):
            self.app.call_from_thread(self.call_later, self._tried, Text(message, style="bad"))
            return
        try:
            result = measure(spec, which=self.which)
            said = Text(
                f"It works. {result['measured_dimensions']} numbers per vector, {result['elapsed_ms']:.0f} ms.",
                style="ok",
            )
        except Exception as error:  # whatever a provider raises is the answer to "does it work"
            said = Text(str(error), style="bad")
        self.app.call_from_thread(self.call_later, self._tried, said)

    def _tried(self, said: Text) -> None:
        if not self.is_attached:
            return
        self.query_one(f"#{self.which}-try", Button).disabled = False
        self.query_one(f"#{self.which}-tried", Static).update(said)

    def complain(self, message: str | None) -> None:
        """Show, or clear, what is wrong with the model."""
        complain(self.query_one(f"#{self.which}-problem", Static), message)


__all__ = ["FORM_CSS", "IMAGE_PROVIDERS", "TEXT_PROVIDERS", "ModelForm", "SettingField", "complain", "row"]
