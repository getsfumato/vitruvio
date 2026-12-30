"""Guided setup: make a brain, and choose what it searches with.

One screen, one step at a time, with every step reachable from the list on the left. Nothing is written until the last
one, and only the first has questions without an answer: who writes, what the brain is called, and whether its versions
are signed. Vitruvio does not choose that last one for anybody, because it cannot be changed afterwards. Everything else
starts from a value that works, so ``ctrl+r`` goes from the first step straight to the review.

The decisions live in :mod:`vitruvio.cli.setup`. These screens fill in a draft and show what it would do.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

from rich.console import Group, RenderableType
from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import Screen
from textual.widgets import (
    Button,
    Collapsible,
    ContentSwitcher,
    Footer,
    Input,
    OptionList,
    RadioButton,
    RadioSet,
    Select,
    Static,
    Switch,
)
from textual.widgets.option_list import Option

from vitruvio.cli import render, setup
from vitruvio.cli.setup import Draft, Outcome, Target
from vitruvio.cli.tui.forms import FORM_CSS, TEXT_PROVIDERS, ModelForm, SettingField, complain, row
from vitruvio.cli.tui.theme import install as install_theme
from vitruvio.kernel import EmbedderSpec
from vitruvio.runtime.readiness import Check, ProviderStatus

STEPS = {
    "brain": ("Brain", "What it is called, where it lives and who writes into it."),
    "text": ("Text search", "How a question finds a passage."),
    "images": ("Images", "Whether a description can find a picture."),
    "documents": (
        "Documents",
        "The text of PDF and Word files is always read on this computer. Scans are pictures of text.",
    ),
    "audio": ("Recordings", "Whether speech becomes text you can search."),
    "rules": ("Rules", "What may be deleted, whose versions to trust and where it is published."),
    "search": ("Search tuning", "The defaults were measured. Change one when you know what you want from it."),
    "review": ("Review", "Nothing has been written yet."),
}
"""Step id to its name and the sentence under it."""

SAID_APART = {"ingest.audio.enabled", "ingest.ocr.enabled"}
SAID_WITH_THE_READER = {"ingest.ocr.provider", "ingest.ocr.model", "ingest.ocr.base_url"}
"""Settings the review puts in a line of its own instead of listing. The second kind only when a model reads scans."""


def model_words(spec: EmbedderSpec | None) -> str:
    """A model as the review names it."""
    if spec is None:
        return "Not searched"
    if spec.provider == "hashing":
        return "Words only"
    provider = {"local-siglip": "SigLIP 2"}.get(spec.provider) or TEXT_PROVIDERS.get(spec.provider, (spec.provider,))[0]
    return f"{spec.model} with {provider}"


class SetupScreen(Screen["Outcome | None"]):
    """
    The steps, the review and the result.

    Dismisses with what was done, or ``None`` when the person left without writing anything.
    """

    CSS = (
        """
    SetupScreen { background: $background; }
    #setup { height: 1fr; }
    #rail { width: 25; height: 1fr; padding: 1 1; background: $surface; }
    #rail-title { height: 2; padding: 0 1; text-style: bold; color: $primary; }
    #steps { border: none; background: $surface; height: auto; padding: 0; }
    #steps:focus { border: none; }
    #work { width: 1fr; height: 1fr; }
    #heading { height: auto; padding: 1 2 1 2; }
    ContentSwitcher { height: 1fr; }
    .step { height: 1fr; padding: 0 2; }
    .group { height: auto; }
    .question { height: auto; margin-bottom: 1; }
    VerticalScroll { scrollbar-size-vertical: 1; }
    .asked { height: 1; text-style: bold; }
    #key-row { margin-top: 1; }
    #signing-key { width: 1fr; max-width: 56; }
    .checks { height: auto; margin-top: 1; }
    #documents-about { height: auto; margin-bottom: 1; }
    #actions { height: 3; padding: 0 2; background: $surface; align-vertical: middle; }
    #actions Button { margin-right: 1; }
    #gap { width: 1fr; }
    Button { height: 1; min-width: 10; border: none; padding: 0 2; background: $foreground 14%; }
    Button:hover { background: $secondary; color: $background; border: none; }
    Button:focus { background: $primary 45%; text-style: bold; border: none; }
    Button.-primary { background: $primary; color: $background; text-style: bold; }
    Button.-primary:focus { background: $foreground; color: $background; }
    Button:disabled { color: $text-muted; }
    #done-actions { height: 1; margin-top: 1; }
    #done-actions Button { margin-right: 1; }

    SetupScreen.-narrow #rail { display: none; }
    SetupScreen.-narrow .row > .name { width: 100%; }
    SetupScreen.-narrow .row { layout: grid; grid-size: 2; grid-columns: 34 1fr; grid-rows: auto; }
    SetupScreen.-narrow .row > .name { column-span: 2; }
    SetupScreen.-narrow .problem { margin-left: 0; }
    """
        + FORM_CSS
    )

    HORIZONTAL_BREAKPOINTS = [(0, "-narrow"), (100, "-roomy")]

    BINDINGS = [
        Binding("escape", "back", "back"),
        Binding("ctrl+n", "next", "next"),
        Binding("ctrl+r", "review", "review"),
    ]

    def __init__(
        self,
        *,
        config_file: Path | None = None,
        layout: Path | None = None,
        settings: bool = False,
        parent: Path | None = None,
    ) -> None:
        """
        Args:
            config_file (Path | None): The project the session is in, which a new brain is offered to join.
            layout (Path | None): The open brain, when these are its settings.
            settings (bool): Change what ``config_file`` says rather than make a brain.
            parent (Path | None): Where new folders go. Defaults to the working directory.
        """
        super().__init__()
        self.config_file = config_file
        self.within = parent or Path.cwd()
        declares = False
        if config_file is not None and not settings:
            # A file with a single unnamed brain is not a project another brain can join.
            document = setup.load_project(config_file)
            declares = bool(document.project.name or document.brains)
        self.joinable = config_file is not None and declares
        target = Target.SETTINGS if settings else Target.ADD if self.joinable else Target.STANDALONE
        self.draft: Draft = setup.start(target, config_file, parent=self.within, layout=layout)
        self.steps = [name for name in STEPS if name != "brain" or self.draft.creating]
        self.step = self.steps[0]
        self.seen: set[str] = {self.step}
        self.built: set[str] = set()
        self.statuses: dict[str, ProviderStatus] = {}
        self.checks: tuple[Check, ...] | None = None
        self.readers: dict[str, ProviderStatus] = {}
        self.keys: list[str] | None = None
        self.unreadable: dict[str, str] = {}
        self.outcome: Outcome | None = None
        self.writing = False
        self.leaving = False

    def compose(self) -> ComposeResult:
        with Horizontal(id="setup"):
            with Vertical(id="rail"):
                yield Static("New brain" if self.draft.creating else "Settings", id="rail-title")
                yield OptionList(*(Option(STEPS[name][0], id=name) for name in self.steps), id="steps")
            with Vertical(id="work"):
                yield Static(id="heading")
                with ContentSwitcher(initial=f"step-{self.step}", id="pages"):
                    for name in self.steps:
                        yield VerticalScroll(id=f"step-{name}", classes="step", can_focus=False)
                    yield VerticalScroll(id="step-done", classes="step", can_focus=False)
                with Horizontal(id="actions"):
                    yield Button("Back", id="back")
                    yield Static(id="gap")
                    yield Button("Skip to review", id="to-review")
                    yield Button("Next", id="next", variant="primary")
        yield Footer(show_command_palette=False)

    async def on_mount(self) -> None:
        """Open the first step, and ask the machine what it can run while the person reads it."""
        self._look_around()
        await self.go(self.step)

    # --- What this machine has ----------------------------------------------------

    @work(thread=True, exclusive=True, group="look")
    def _look_around(self) -> None:
        """Ask, and hand the answers over through this screen's own queue, so they never arrive half way into a step."""
        from vitruvio.runtime.readiness import (
            OCR_PROVIDERS,
            audio_checks,
            ocr_status,
            provider_statuses,
            signing_keys,
        )

        providers = [name for name in TEXT_PROVIDERS if name != "hashing"]
        keys = signing_keys()
        found = provider_statuses([*providers, "local-siglip"])
        checks = audio_checks()
        readers = {name: ocr_status(name) for name in OCR_PROVIDERS}
        self.app.call_from_thread(self.call_later, self._looked, found, keys, checks, readers)

    def _looked(
        self,
        statuses: dict[str, ProviderStatus],
        keys: list[str],
        checks: tuple[Check, ...],
        readers: dict[str, ProviderStatus],
    ) -> None:
        if not self.is_attached:
            return
        self.statuses, self.keys, self.checks, self.readers = statuses, keys, checks, readers
        for form in self.query(ModelForm):
            form.know(statuses)
        self._offer_keys()
        self._show_checks()
        self.refresh_state()

    # --- Moving between steps -------------------------------------------------------

    async def go(self, step: str) -> None:
        """
        Show one step, building it the first time.

        Args:
            step (str): The step's id.
        """
        self.leaving = False
        self.step = step
        self.seen.add(step)
        page = self.query_one(f"#step-{step}", VerticalScroll)
        if step not in self.built:
            self.built.add(step)
            await page.mount(*getattr(self, f"_{step}_step")())
            if step == "brain":
                self._offer_keys()
        elif step in {"brain", "text", "images", "documents", "audio"}:
            self._look_around()  # Somebody sent to another terminal to fix something comes back to see it fixed.
        self.query_one("#pages", ContentSwitcher).current = f"step-{step}"
        self.refresh_bindings()
        self.refresh_state()
        if step == "review":
            self._show_review()
        else:
            self._focus_first(page)
        page.scroll_home(animate=False)

    def _focus_first(self, page: VerticalScroll) -> None:
        for widget in page.query("RadioSet, Input, Select, Switch"):
            if widget.focusable and widget.display:
                widget.focus(scroll_visible=False)
                return

    async def _move(self, by: int) -> None:
        position = self.steps.index(self.step) + by
        if 0 <= position < len(self.steps):
            await self.go(self.steps[position])

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Offer only what the step can do: there is nothing after the review, and nothing to undo when it is done."""
        if action in {"next", "review"} and self.outcome is not None:
            return False
        return not (action == "review" and self.step == "review")

    async def action_next(self) -> None:
        """Go on, or write everything when this is the last step."""
        if self.outcome is not None or self.writing:
            return
        if self.step == "review":
            self._collect()
            if found := self._problems():
                await self.go(self._step_of(next(iter(found))))
            else:
                self._write_all()
        else:
            await self._move(1)

    async def action_back(self) -> None:
        """Go back a step. From the first one, leave, after saying once that nothing is written."""
        if self.writing:
            return
        if self.outcome is not None:
            self.dismiss(self.outcome)
        elif self.step != self.steps[0]:
            await self._move(-1)
        elif self.leaving or not self._answered():
            self.dismiss(None)
        else:
            self.leaving = True
            self.notify("Press esc again to leave. Nothing has been written.", severity="warning")

    def _answered(self) -> bool:
        """Whether leaving would lose something somebody typed."""
        self._collect()
        return bool(self.draft.brain or self.draft.project) if self.draft.creating else setup.unsaved(self.draft)

    async def action_review(self) -> None:
        """Keep every default from here on and go to the end."""
        if self.outcome is None and not self.writing:
            await self.go("review")

    @on(OptionList.OptionSelected, "#steps")
    async def _step_chosen(self, event: OptionList.OptionSelected) -> None:
        if self.outcome is None and not self.writing and event.option_id:
            await self.go(event.option_id)

    @on(Button.Pressed, "#actions Button")
    async def _action_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "back":
            await self.action_back()
        elif event.button.id == "to-review":
            await self.action_review()
        else:
            await self.action_next()

    @on(Input.Submitted)
    def _entered(self) -> None:
        """Enter in a field moves to the next one, as it does in any form."""
        self.focus_next()

    # --- The steps -------------------------------------------------------------------

    def _brain_step(self) -> list[Any]:
        """Name, place, author and governance."""
        draft = self.draft
        targets = []
        if self.joinable:
            name = draft.base.project.name or (self.config_file.parent.name if self.config_file else "this project")
            targets.append(RadioButton(f"In {name}, with its settings", name=Target.ADD.value, value=True))
        targets.append(RadioButton("On its own", name=Target.STANDALONE.value, value=not self.joinable))
        targets.append(RadioButton("In a new project, for several brains", name=Target.PROJECT.value))
        return [
            Vertical(Static("Where it goes", classes="asked"), RadioSet(*targets, id="target"), classes="question"),
            Vertical(
                row("Project name", Input(placeholder="coursework", id="project"), ""),
                id="project-row",
                classes="group",
            ),
            Static(id="project-problem", classes="problem"),
            row("Brain name", Input(placeholder="optics", id="brain"), "Lowercase, no spaces."),
            Static(id="brain-problem", classes="problem"),
            row("What it holds", Input(placeholder="Lecture notes on light", id="description"), "Optional."),
            Vertical(
                row("Folder", Input(str(self.within), id="parent"), "The new folder is made inside this one."),
                id="parent-row",
                classes="group",
            ),
            Static(id="parent-problem", classes="problem"),
            Vertical(
                row(
                    "Who writes",
                    Input(draft.actor, placeholder="you@example.com", id="actor"),
                    "Recorded with everything you add.",
                ),
                id="actor-row",
                classes="group",
            ),
            Static(id="actor-problem", classes="problem"),
            Vertical(
                Static("Signed versions (cannot be changed later)", classes="asked"),
                RadioSet(
                    RadioButton("Ungoverned: anyone can check it is intact, nobody can check who wrote it", name="no"),
                    RadioButton("Governed: each version is signed with your SSH key", name="yes"),
                    id="governed",
                ),
                Vertical(
                    row("Signing key", Select[str]([], prompt="Looking for keys", id="signing-key", compact=True), ""),
                    Static(id="key-help", classes="about"),
                    id="key-row",
                    classes="group",
                ),
                classes="group",
            ),
            Static(id="governed-problem", classes="problem"),
        ]

    def _text_step(self) -> list[Any]:
        return [ModelForm("text", self.draft.text, self.statuses)]

    def _images_step(self) -> list[Any]:
        return [ModelForm("vision", self.draft.vision, self.statuses)]

    def _settings_of(self, step: str) -> list[Any]:
        """The plain settings of a step, with the advanced ones folded away under them."""
        mine = [item for item in setup.SETTINGS if item.step == step]
        fields = {item.key: SettingField(item, self.draft.values[item.key]) for item in mine}
        folded = [fields[item.key] for item in mine if item.advanced]
        shown: list[Any] = [fields[item.key] for item in mine if not item.advanced]
        return [*shown, Collapsible(*folded, title="More", collapsed=True)] if folded else shown

    def _documents_step(self) -> list[Any]:
        # First, so that nobody turns it on without having read where the pages go, however short the terminal.
        return [Static(id="documents-about"), *self._settings_of("documents")]

    def _audio_step(self) -> list[Any]:
        self.call_after_refresh(self._show_checks)
        return [*self._settings_of("audio"), Static(id="audio-checks", classes="checks")]

    def _rules_step(self) -> list[Any]:
        *shown, folded = self._settings_of("rules")
        people = [
            row(
                "Agents that assist",
                Input(", ".join(self.draft.collaborators), placeholder="anthropic/claude-code", id="assisted_by"),
                "Separated by commas. Only these may be recorded as helping.",
            ),
            Static(id="assisted_by-problem", classes="problem"),
        ]
        return [*shown, *people, folded]

    def _search_step(self) -> list[Any]:
        *shown, folded = self._settings_of("search")
        return [
            *shown,
            row(
                "Index precision",
                Select(setup.PRECISIONS, value=self.draft.dtype, allow_blank=False, id="dtype", compact=True),
                "Half ranks like full in half the space. 8-bit is smaller and finds a little less.",
            ),
            folded,
        ]

    def _review_step(self) -> list[Any]:
        return [Static(id="review")]

    # --- Reading the answers -----------------------------------------------------------

    def _text_of(self, name: str) -> str:
        return self.query_one(f"#{name}", Input).value.strip()

    def _collect_brain(self) -> None:
        draft = self.draft
        draft.project, draft.brain = self._text_of("project"), self._text_of("brain")
        draft.description = self._text_of("description")
        try:
            draft.parent = Path(self._text_of("parent") or ".").expanduser().absolute()
        except RuntimeError:  # `~somebody`, on the way to being typed or for a user this computer does not have
            self.unreadable["parent"] = "This folder starts with a user this computer does not have."
        if draft.base.actor.id is None:
            draft.actor = self._text_of("actor")
        pressed = self.query_one("#governed", RadioSet).pressed_button
        draft.governed = None if pressed is None else pressed.name == "yes"
        key = self.query_one("#signing-key", Select).value
        draft.signing_key = str(key) if draft.governed and isinstance(key, str) else None

    def _collect(self) -> None:
        """Bring the draft up to date with every step that has been opened."""
        self.unreadable = {}
        if "brain" in self.built:
            self._collect_brain()
        for form in self.query(ModelForm):
            if not form.is_attached or not form.children:
                continue
            try:
                chosen = form.spec()
            except ValueError as error:
                self.unreadable[form.which] = str(error)
                continue
            if form.which == "vision":
                self.draft.vision = chosen
            elif chosen is not None:
                self.draft.text = chosen
        for found in self.query(SettingField):
            if not found.children:
                continue
            try:
                self.draft.values[found.setting.key] = found.value()
            except ValueError as error:
                self.unreadable[found.setting.key] = str(error)
        if "rules" in self.built:
            self.draft.collaborators = [
                part.strip() for part in self._text_of("assisted_by").split(",") if part.strip()
            ]
        if "search" in self.built:
            self.draft.dtype = str(self.query_one("#dtype", Select).value)

    def _problems(self) -> dict[str, str]:
        return {**setup.problems(self.draft), **self.unreadable}

    @staticmethod
    def _step_of(name: str) -> str:
        """Which step holds a field."""
        for setting in setup.SETTINGS:
            if setting.key == name:
                return setting.step
        return {"text": "text", "vision": "images", "assisted_by": "rules"}.get(name, "brain")

    # --- Following the answers ----------------------------------------------------------

    @on(Input.Changed)
    @on(Select.Changed)
    @on(Switch.Changed)
    @on(ModelForm.Changed)
    def _something_changed(self) -> None:
        self.leaving = False
        self.refresh_state()

    @on(RadioSet.Changed, "#governed")
    def _governance_chosen(self) -> None:
        self.refresh_state()

    @on(RadioSet.Changed, "#target")
    async def _target_chosen(self, event: RadioSet.Changed) -> None:
        """
        Start the later steps again when the place changes.

        Joining a project means its settings, and a new one means the defaults. Answers already given to the other
        would be written into a file they were not meant for.
        """
        target = Target(event.pressed.name or Target.STANDALONE)
        if target is self.draft.target:
            return
        self._collect()
        old = self.draft
        joining = Target.ADD in {target, old.target}
        if joining:
            self.draft = setup.start(target, self.config_file, parent=old.parent)
            for name in self.built - {"brain"}:
                await self.query_one(f"#step-{name}").remove_children()
            self.built &= {"brain"}
            self.seen = {"brain"}
        else:
            self.draft = replace(old, target=target)
        self.refresh_state()

    def refresh_state(self) -> None:
        """Bring every label, error and button in line with the answers."""
        if not self.is_attached or self.outcome is not None:
            return
        self._collect()
        found = self._problems()
        self._show_problems(found)
        self._show_steps(found)
        self._show_place()
        self._show_reader()
        last = self.step == "review"
        go_on = self.query_one("#next", Button)
        go_on.label = ("Create brain" if self.draft.creating else "Save") if last else "Next"
        idle = last and not found and not setup.unsaved(self.draft)
        if last and found:
            go_on.label = f"Go to {STEPS[self._step_of(next(iter(found)))][0]}"
        go_on.disabled = self.writing or idle
        self.query_one("#to-review").display = not last
        first = self.step == self.steps[0]
        self.query_one("#back", Button).label = "Cancel" if first else "Back"

    def _show_steps(self, found: dict[str, str]) -> None:
        """Mark the steps that are done and the ones that need something, and say where this is."""
        waiting = {self._step_of(name) for name in found}
        rail = self.query_one("#steps", OptionList)
        for index, name in enumerate(self.steps):
            mark, style = ("✓", "ok") if name in self.seen and name != self.step else (" ", "muted")
            if name in waiting and name in self.seen and name != self.step:
                mark, style = "!", "warn"
            if name == "review":
                mark = " "
            label = Text.assemble((f"{mark} ", style), (STEPS[name][0], "bold" if name == self.step else ""))
            rail.replace_option_prompt_at_index(index, label)
        rail.highlighted = self.steps.index(self.step)
        title, about = STEPS[self.step]
        if self.step == "review" and found:
            about = "Some answers are missing. Nothing has been written yet."
        where = f"   {self.steps.index(self.step) + 1} of {len(self.steps)}" if self.has_class("-narrow") else ""
        shared = setup.siblings(self.draft)
        heading = Text.assemble((title, "heading"), (where, "muted"), "\n", (about, "muted"))
        if shared and self.step not in {"brain", "review"}:
            heading.append(f"\nShared with {', '.join(shared)}.", style="warn")
        self.query_one("#heading", Static).update(heading)

    def _show_problems(self, found: dict[str, str]) -> None:
        """
        Put each problem beside its field.

        A field left empty is not an error until the person has moved on: complaining about a name they are about to
        type is noise.
        """
        moved_on = "review" in self.seen
        for name in ("project", "brain", "parent", "actor", "governed", "assisted_by"):
            for target in self.query(f"#{name}-problem").results(Static):
                empty = name in {"governed"} or not getattr(self.draft, name, True)
                complain(target, found.get(name) if moved_on or not empty else None)
        for field in self.query(SettingField):
            if field.children:
                field.complain(found.get(field.setting.key))
        for form in self.query(ModelForm):
            if form.children:
                message = found.get(form.which)
                form.complain(message if moved_on or message != "Name the model." else None)

    def _show_place(self) -> None:
        """Show only the questions the chosen place leaves open."""
        if "brain" not in self.built:
            return
        draft = self.draft
        self.query_one("#project-row").display = draft.target is Target.PROJECT
        self.query_one("#parent-row").display = draft.target is not Target.ADD
        # A project's actor is authoritative, so it is not asked again for each brain.
        self.query_one("#actor-row").display = draft.base.actor.id is None
        self.query_one("#key-row").display = bool(draft.governed)

    def _offer_keys(self) -> None:
        if "brain" not in self.built or self.keys is None:
            return
        menu = self.query_one("#signing-key", Select)
        chosen = menu.value
        menu.prompt = "Choose a key" if self.keys else "No key found"
        menu.set_options([(key, key) for key in self.keys])
        if chosen in self.keys:
            menu.value = chosen
        elif len(self.keys) == 1:
            menu.value = self.keys[0]
        self.query_one("#key-help", Static).update(
            "Losing this key later means nobody can change who may sign."
            if self.keys
            else "ssh-agent offers no Ed25519 key. Add one with `ssh-add ~/.ssh/id_ed25519`, then leave this step and come back."
        )

    def _reader_missing(self) -> str | None:
        """What the chosen reading model still needs on this computer, when that can be known from here."""
        values = self.draft.values
        provider, model = values["ingest.ocr.provider"], values["ingest.ocr.model"]
        status = self.readers.get(provider)
        if not values["ingest.ocr.enabled"] or status is None or values["ingest.ocr.base_url"]:
            return None
        if provider == "ollama" and status.ready and model and model.removesuffix(":latest") not in status.installed:
            return f"get it with `ollama pull {model}`"
        return status.fix

    def _pages_go(self) -> str | None:
        """Who receives a scanned page, or ``None`` when it stays here."""
        from vitruvio.runtime.readiness import pages_go

        values = self.draft.values
        provider, elsewhere = values["ingest.ocr.provider"], values["ingest.ocr.base_url"]
        found = pages_go(provider, model=values["ingest.ocr.model"], base_url=elsewhere)
        return setup.OCR_PROVIDERS.get(found, found) if found else None

    def _reader_words(self) -> str:
        """What happens to a scanned page, and where it goes."""
        values = self.draft.values
        if not values["ingest.ocr.enabled"]:
            return "Not read. Kept and listed"
        goes = self._pages_go()
        where = f"sent to {goes}" if goes else "on this computer"
        return f"Read by {values['ingest.ocr.model'] or '(no model)'}, {where}"

    def _show_reader(self) -> None:
        """Say where the pages go before anybody turns it on, and what is still missing after."""
        if "documents" not in self.built:
            return
        lines: list[RenderableType] = []
        if name := self._pages_go():
            lines.append(Text(f"Scanned pages and pictures are sent to {name}.", style="warn"))
        else:
            lines.append(Text("This model runs on this computer, so no page leaves it.", style="muted"))
        lines.append(Text("Nobody checks what the model reads. Each passage says which model read it.", style="muted"))
        if missing := self._reader_missing():
            lines.append(Text(f"Not ready: {missing}.", style="warn"))
        self.query_one("#documents-about", Static).update(Group(*lines))

    def _show_checks(self) -> None:
        if "audio" not in self.built:
            return
        target = self.query_one("#audio-checks", Static)
        if self.checks is None:
            target.update(Text("Checking what this computer has.", style="muted"))
            return
        lines = [Text("Transcription runs on this computer and needs three things", style="heading")]
        for check in self.checks:
            lines.append(Text.assemble(("  ✓ ", "ok") if check.ok else ("  ! ", "warn"), check.label))
            if not check.ok:
                lines.append(Text(f"    {check.fix}", style="muted"))
        target.update(Group(*lines))

    # --- The review ------------------------------------------------------------------------

    def _warnings(self) -> list[str]:
        """What will still need doing, or will be lost, after writing."""
        draft = self.draft
        said: list[str] = []
        changed = setup.changes(draft)
        shared = setup.siblings(draft)
        beyond = [key for key in changed if key not in {"actor.id", "actor.kind"}]
        if shared and beyond:
            said.append(f"These settings also change for {', '.join(shared)}.")
        for spec in (draft.text, draft.vision):
            # A model at another address says nothing about this computer, nor this computer about it.
            here = spec is not None and spec.base_url is None
            status = self.statuses.get(spec.provider) if spec is not None and here else None
            if status is not None and status.fix:
                said.append(f"{model_words(spec)} cannot run yet: {status.fix}.")
        if draft.values["ingest.audio.enabled"] and self.checks and not all(check.ok for check in self.checks):
            said.append("Recordings cannot be transcribed yet. The Recordings step lists what is missing.")
        if missing := self._reader_missing():
            said.append(f"Scanned pages cannot be read yet: {missing}.")
        if setup.loses_comments(draft):
            said.append(f"Comments in {draft.destination.name} will be lost.")
        originals = draft.base.policy.canonical_drop_allowed
        if "policy.profile" in changed and originals is not None:
            may = "may" if originals else "may not"
            said.append(f"Originals {may} be deleted whatever you choose: canonical_drop_allowed is set in the file.")
        moved = draft.text != draft.started_text or {"embedding.vision", "index"} & set(changed)
        if moved and not draft.creating:
            said.append("The search index has to be rebuilt afterwards.")
        return said

    def _show_review(self) -> None:
        """What will be written, and what is missing."""
        self._collect()
        draft = self.draft
        found = self._problems()
        rows: list[tuple[str, Any]] = []
        if draft.creating:
            where = f"{draft.project}/" if draft.target is Target.PROJECT else ""
            where = f"{draft.base.project.name}/" if draft.target is Target.ADD and draft.base.project.name else where
            signed = {True: "Governed, signed with your SSH key", False: "Ungoverned", None: "Not chosen"}
            rows += [
                ("Brain", f"{where}{draft.brain or '(no name)'}"),
                ("Folder", str(draft.new_layout) if draft.brain else "-"),
                ("Who writes", draft.actor or "Not set"),
                ("Versions", signed[draft.governed]),
            ]
        rows += [
            ("Text search", model_words(draft.text)),
            ("Images", model_words(draft.vision)),
            ("Scanned pages", self._reader_words()),
            ("Recordings", "Transcribed" if draft.values["ingest.audio.enabled"] else "Kept, not transcribed"),
        ]
        changed = setup.changes(draft)
        apart = SAID_APART | (SAID_WITH_THE_READER if draft.values["ingest.ocr.enabled"] else set())
        others = {key: value for key, value in changed.items() if key not in apart}
        rows += [*setup.described(others)]
        if "index" in changed:
            rows.append(("Index precision", next(label for label, value in setup.PRECISIONS if value == draft.dtype)))
        if draft.collaborators:
            rows.append(("Agents that assist", ", ".join(draft.collaborators)))

        parts: list[RenderableType] = [render.fields(rows), Text("")]
        if found:
            parts.append(Text("Before this can be written", style="heading"))
            parts += [
                Text(f"  {STEPS[self._step_of(name)][0]}: {message}", style="warn") for name, message in found.items()
            ]
        else:
            if warnings := self._warnings():
                parts += [*(Text(f"! {line}", style="warn") for line in warnings), Text("")]
            if draft.creating or changed:
                parts.append(Text(f"Writes {draft.destination}", style="muted"))
            elif setup.unsaved(draft):
                parts.append(Text("Clears the text model this computer had chosen for itself.", style="muted"))
            else:
                parts.append(Text("Nothing is different, so there is nothing to save.", style="muted"))
        self.query_one("#review", Static).update(Group(*parts))
        go_on = self.query_one("#next", Button)
        (self.query_one("#steps") if go_on.disabled else go_on).focus()

    # --- Writing -----------------------------------------------------------------------------

    def _write_all(self) -> None:
        self._collect()
        if self._problems():
            return
        self.writing = True
        button = self.query_one("#next", Button)
        button.disabled = True
        button.label = "Creating" if self.draft.creating else "Saving"
        self._write(self.draft)

    @work(thread=True, exclusive=True, group="write")
    def _write(self, draft: Draft) -> None:
        """Write off the event loop: signing waits for an agent, and an agent may wait for a person."""
        try:
            outcome = setup.apply(draft)
        except Exception as error:  # shown beside the review, where it can be fixed and tried again
            self.app.call_from_thread(self.call_later, self._failed, f"{error}")
            return
        self.app.call_from_thread(self.call_later, self._done, outcome)

    def _failed(self, message: str) -> None:
        self.writing = False
        self.refresh_state()
        self._show_review()
        lines = Group(Text(message, style="bad"), Text("Nothing was changed. Fix it and try again.", style="muted"))
        self.query_one("#review", Static).update(lines)

    async def _done(self, outcome: Outcome) -> None:
        """Say what exists now and what to do with it."""
        self.writing = False
        self.outcome = outcome
        name = outcome.brain or (outcome.config_file.parent.name if outcome.created else "")
        title = f"{name} is ready" if outcome.created else "Saved"
        lines: list[RenderableType] = []
        if outcome.created:
            lines.append(Text("It is empty. Open it and add the first files."))
        elif outcome.reindex:
            lines.append(Text("The index was built with the old settings. Rebuild it so searches use the new ones."))
        else:
            lines.append(Text("The new settings apply from the next search."))
        lines += [Text(""), Text(str(outcome.layout if outcome.created else outcome.config_file), style="muted")]
        lines += [Text(f"! {note}", style="warn") for note in outcome.notes]
        buttons = []
        if outcome.created:
            buttons.append(Button("Open it", id="open", variant="primary"))
        if outcome.reindex:
            buttons.append(Button("Rebuild the index", id="rebuild", variant="primary"))
        buttons.append(Button("Close", id="close"))
        self.query_one("#heading", Static).update(Text(title, style="heading"))
        page = self.query_one("#step-done", VerticalScroll)
        await page.mount(Static(Group(*lines), id="done"), Horizontal(*buttons, id="done-actions"))
        self.query_one("#pages", ContentSwitcher).current = "step-done"
        self.query_one("#actions").display = False
        self.query_one("#rail").display = False
        self.refresh_bindings()
        buttons[0].focus()

    @on(Button.Pressed, "#done-actions Button")
    def _finished(self, event: Button.Pressed) -> None:
        assert self.outcome is not None
        if event.button.id == "rebuild":
            for button in self.query("#done-actions Button").results(Button):
                button.disabled = True
            self.query_one("#done", Static).update("Rebuilding the index. A large brain takes a while.")
            self._rebuild(self.outcome)
            return
        self.dismiss(replace(self.outcome, open=event.button.id == "open"))

    @work(thread=True, exclusive=True, group="write")
    def _rebuild(self, outcome: Outcome) -> None:
        from vitruvio.kernel import resolve
        from vitruvio.runtime import BrainService

        try:
            config = resolve(brain=outcome.layout, config=outcome.config_file)
            BrainService(config).index_build(force=True)
        except Exception as error:
            said = Text.assemble((str(error), "bad"), "\nTry again later with `vitruvio index build --force`.")
        else:
            said = Text("The index is rebuilt. Searches use the new settings.", style="ok")
        self.app.call_from_thread(self.call_later, self._rebuilt, said)

    def _rebuilt(self, said: Text) -> None:
        self.query_one("#done", Static).update(said)
        self.query_one("#rebuild").display = False
        close = self.query_one("#close", Button)
        close.disabled = False
        close.focus()


class SetupApp(App["Outcome | None"]):
    """Setup by itself, for ``vitruvio setup``."""

    TITLE = "vitruvio"
    ENABLE_COMMAND_PALETTE = False

    def __init__(self, *, config_file: Path | None = None, layout: Path | None = None, settings: bool = False) -> None:
        super().__init__()
        install_theme(self)
        self.arguments = {"config_file": config_file, "layout": layout, "settings": settings}

    def on_mount(self) -> None:
        self.push_screen(SetupScreen(**self.arguments), self.exit)  # type: ignore[arg-type]

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Not leave while the brain is being written: what was made would go unreported."""
        return not (action == "quit" and isinstance(self.screen, SetupScreen) and self.screen.writing)


__all__ = ["STEPS", "SetupApp", "SetupScreen", "model_words"]
