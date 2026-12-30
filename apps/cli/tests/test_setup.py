"""``vitruvio setup``: what a draft writes, and the screens that fill one in.

The decisions are tested without a terminal. The screens are driven through Textual's pilot, and what is asserted is
what ends up on disk or in the draft rather than how it is drawn.
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel
from rich.console import Console
from textual.widgets import Button, Input, RadioButton, Select, Static, Switch

from vitruvio.cli import setup
from vitruvio.cli.main import main
from vitruvio.cli.setup import Draft, Target
from vitruvio.cli.tui.forms import PROMPTS, TEXT_PROVIDERS, ModelForm
from vitruvio.cli.tui.setup import SetupApp, SetupScreen
from vitruvio.embeddings.catalog import IMAGE_MODELS, TEXT_MODELS
from vitruvio.kernel import (
    DEFAULT_TEXT_EMBEDDER,
    EmbedderSpec,
    ExitCode,
    ProjectConfig,
    embedding_choice,
    is_layout,
    known_projects,
    load_project,
    read_state,
    remember_embedding_choice,
    resolve,
    update_config_values,
)
from vitruvio.runtime import BrainService, readiness
from vitruvio.runtime.readiness import Check, ProviderStatus, State


@pytest.fixture(autouse=True)
def machine(monkeypatch: pytest.MonkeyPatch) -> dict[str, ProviderStatus]:
    """A machine whose answers do not depend on the one running the tests."""
    statuses = {name: ProviderStatus(name, State.NO_KEY, "set A_KEY in your shell") for name in TEXT_PROVIDERS}
    statuses["ollama"] = ProviderStatus("ollama", State.READY, installed=("bge-m3", "house-model"))
    statuses["local-siglip"] = ProviderStatus("local-siglip", State.READY)
    monkeypatch.setattr(readiness, "provider_statuses", lambda _names: statuses)
    monkeypatch.setattr(readiness, "signing_keys", list)
    monkeypatch.setattr(readiness, "audio_checks", lambda: (Check("Whisper weights", False, "export IT"),))
    readers = {"ollama": ProviderStatus("ollama", State.READY, installed=("reader",))}
    no_key = ProviderStatus("openrouter", State.NO_KEY, "set A_KEY in your shell")
    monkeypatch.setattr(readiness, "ocr_status", lambda name: readers.get(name, no_key))
    monkeypatch.setattr(readiness, "ollama_width", lambda _model: 512)
    monkeypatch.setattr(setup, "guess_actor", lambda: "")
    return statuses


def draft(tmp_path: Path, target: Target = Target.STANDALONE, **answers: Any) -> Draft:
    """A draft that is ready to be written, with some answers replaced."""
    made = setup.start(target, None, parent=tmp_path)
    made.brain, made.actor, made.governed = "optics", "you@example.com", False
    if target is Target.PROJECT:
        made.project = "coursework"
    for name, value in answers.items():
        setattr(made, name, value)
    return made


def keys_of(model: type[BaseModel], prefix: str = "") -> set[str]:
    """Every dotted key a configuration model declares."""
    found: set[str] = set()
    for name, field in model.model_fields.items():
        kind = field.annotation
        if isinstance(kind, type) and issubclass(kind, BaseModel) and name != "brain":
            found |= keys_of(kind, f"{prefix}{name}.")
        else:
            found.add(prefix + name)
    return found


class TestWhatIsAsked:
    def test_every_key_of_the_file_is_asked_for_or_says_why_not(self) -> None:
        """Setup promises to cover the configuration, and a promise nobody checks goes stale at the next setting."""
        asked = {item.key for item in setup.SETTINGS}
        assert asked | set(setup.ELSEWHERE) == keys_of(ProjectConfig)
        assert not asked & set(setup.ELSEWHERE)

    def test_every_offered_choice_is_one_the_schema_accepts(self, tmp_path: Path) -> None:
        for item in setup.SETTINGS:
            for _, value in item.choices:
                made = draft(tmp_path)
                made.values[item.key] = value
                assert setup.problems(made) == {}, f"{item.key} = {value}"

    def test_every_prompt_the_schema_names_is_offered(self) -> None:
        from typing import get_args

        from vitruvio.kernel.config import PromptName

        assert {value for _, value in PROMPTS} - {""} == set(get_args(PromptName))

    @pytest.mark.parametrize("item", [*TEXT_MODELS, *IMAGE_MODELS], ids=lambda item: f"{item.provider}-{item.model}")
    def test_a_suggested_model_is_complete_enough_to_use(self, item: Any) -> None:
        assert setup.model_problem(item.spec()) is None

    def test_a_field_shows_back_exactly_the_value_it_was_filled_from(self) -> None:
        """A ceiling of 500,000 bytes is no round number of MiB, and looking at it must not change it."""
        size = next(item for item in setup.SETTINGS if item.key == "ingest.max_bytes")
        assert setup.parse(size, setup.show(size, 500_000), current=500_000) == 500_000
        assert setup.parse(size, "2") == 2 << 20
        assert setup.parse(size, " ") is None
        with pytest.raises(ValueError, match="number"):
            setup.parse(size, "lots")


class TestWhatIsWritten:
    def test_accepting_every_default_writes_only_who_and_where(self, tmp_path: Path) -> None:
        outcome = setup.apply(draft(tmp_path))
        assert tomllib.loads(outcome.config_file.read_text(encoding="utf-8")) == {
            "brain": {"path": "./brain"},
            "actor": {"id": "you@example.com", "kind": "human"},
        }
        assert outcome.layout is not None
        assert is_layout(outcome.layout)
        assert BrainService(resolve(brain=outcome.layout)).state()["block_count"] == 0

    def test_a_new_project_can_be_reached_by_name_and_opens_its_brain(self, tmp_path: Path) -> None:
        outcome = setup.apply(draft(tmp_path, Target.PROJECT, description="Lecture notes"))
        assert known_projects()["coursework"] == outcome.config_file.resolve()
        found = resolve(project="coursework", brain=Path("optics"))
        assert found.brain == outcome.layout
        assert load_project(outcome.config_file).brains["optics"].description == "Lecture notes"
        assert read_state()["selected"] == {"coursework": "optics"}

    def test_joining_a_project_leaves_its_actor_and_settings_alone(self, tmp_path: Path) -> None:
        first = setup.apply(draft(tmp_path, Target.PROJECT))
        before = tomllib.loads(first.config_file.read_text(encoding="utf-8"))
        joining = setup.start(Target.ADD, first.config_file)
        joining.brain, joining.governed = "calculus", False
        assert setup.problems(joining) == {}
        assert setup.siblings(joining) == ["optics"]
        setup.apply(joining)
        after = tomllib.loads(first.config_file.read_text(encoding="utf-8"))
        assert after.pop("brains").keys() == {"optics", "calculus"}
        before.pop("brains")
        assert after == before

    def test_the_models_and_the_precision_land_where_the_runtime_reads_them(self, tmp_path: Path) -> None:
        text = next(item for item in TEXT_MODELS if item.provider == "ollama").spec()
        outcome = setup.apply(draft(tmp_path, text=text, vision=IMAGE_MODELS[0].spec(), dtype="i8"))
        project = load_project(outcome.config_file)
        assert project.text_embedder == text
        assert project.vision_embedder == IMAGE_MODELS[0].spec()
        assert {spec.dtype for spec in project.indices if spec.kind.value == "vector"} == {"i8"}
        assert len(project.indices) == len(ProjectConfig().indices)

    def test_a_brain_that_cannot_be_signed_leaves_nothing_behind(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def refuse(*_args: object, **_kwargs: object) -> None:
            raise OSError("agent refused operation")

        with monkeypatch.context() as patched:
            patched.setattr(BrainService, "init", refuse)
            with pytest.raises(OSError, match="agent refused"):
                setup.apply(draft(tmp_path, Target.PROJECT))
        assert not (tmp_path / "coursework").exists()
        assert "coursework" not in known_projects()
        assert setup.apply(draft(tmp_path, Target.PROJECT)).created, "and trying again is not refused"

    def test_a_failure_while_joining_restores_the_project_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        first = setup.apply(draft(tmp_path, Target.PROJECT))
        first.config_file.write_text("# mine\n" + first.config_file.read_text(encoding="utf-8"), encoding="utf-8")
        before = first.config_file.read_bytes()
        joining = setup.start(Target.ADD, first.config_file)
        joining.brain, joining.governed = "calculus", False
        joining.values["planner.rrf_k"] = 10

        def refuse(*_args: object, **_kwargs: object) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(BrainService, "add_brain", refuse)
        assert setup.loses_comments(joining)
        with pytest.raises(OSError, match="disk full"):
            setup.apply(joining)
        assert first.config_file.read_bytes() == before
        assert not joining.new_layout.exists()
        assert is_layout(first.config_file.parent / "brains" / "optics")

    def test_an_existing_folder_is_never_taken_over_or_removed(self, tmp_path: Path) -> None:
        made = draft(tmp_path)
        made.new_layout.mkdir(parents=True)
        (made.new_layout / "thesis.md").write_text("mine", encoding="utf-8")
        assert "already exists" in setup.problems(made)["brain"]
        with pytest.raises(Exception, match="already exists"):
            setup.apply(made)
        assert (made.new_layout / "thesis.md").read_text(encoding="utf-8") == "mine"

    def test_a_governed_brain_is_signed_and_joins_its_project(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: dict[str, Any] = {}
        original = BrainService.init

        def init(self: BrainService, **options: Any) -> Any:
            seen.update(options)
            return original(self, write_config=False)

        monkeypatch.setattr(BrainService, "init", init)
        setup.apply(draft(tmp_path, Target.PROJECT, governed=True, signing_key="SHA256:abc"))
        assert seen["governed"] is True
        assert seen["sign_with"] == ("SHA256:abc",)

    @pytest.mark.parametrize("target", [Target.STANDALONE, Target.PROJECT])
    def test_the_person_named_is_the_one_recorded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: Target
    ) -> None:
        """In a governed brain the actor goes in the trust root, so a shell that names another must not win."""
        monkeypatch.setenv("VITRUVIO_ACTOR_ID", "ci@example.com")
        monkeypatch.setenv("VITRUVIO_ACTOR_KIND", "agent")
        seen: list[Any] = []
        original = BrainService.init

        def init(self: BrainService, **options: Any) -> Any:
            seen.append(self.config.actor())
            return original(self, **options)

        monkeypatch.setattr(BrainService, "init", init)
        setup.apply(draft(tmp_path, target))
        assert (seen[0].id, seen[0].kind.value) == ("you@example.com", "human")

    def test_a_brain_that_cannot_be_remembered_is_still_made(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def refuse(*_args: object, **_kwargs: object) -> None:
            raise PermissionError("read-only")

        monkeypatch.setattr(setup, "remember_brain", refuse)
        made = setup.apply(draft(tmp_path))
        assert made.layout is not None
        assert is_layout(made.layout)
        assert "read-only" in made.notes[0]


class TestWhatIsRefused:
    def test_governance_is_never_chosen_for_anybody(self, tmp_path: Path) -> None:
        assert "cannot be changed" in setup.problems(draft(tmp_path, governed=None))["governed"]
        assert "ssh-add" in setup.problems(draft(tmp_path, governed=True))["governed"]

    @pytest.mark.parametrize(
        ("answers", "field"),
        [
            ({"brain": "Optics Notes"}, "brain"),
            ({"brain": ""}, "brain"),
            ({"brain": "notes.v2"}, "brain"),
            ({"brain": "a" * 300}, "brain"),
            ({"text": EmbedderSpec(provider="ollama", model="bge-m3", base_url="https://me:pass@host/v1")}, "text"),
            ({"actor": ""}, "actor"),
            ({"actor": "You@Example.com"}, "actor"),
            ({"collaborators": ["Claude Code"]}, "assisted_by"),
            ({"text": EmbedderSpec(provider="ollama", model="unheard-of")}, "text"),
            ({"text": EmbedderSpec(provider="ollama", model="bge-m3", prompt="jina-task")}, "text"),
            ({"vision": EmbedderSpec(provider="local-siglip", model="")}, "vision"),
        ],
    )
    def test_each_wrong_answer_is_named_by_its_field(self, tmp_path: Path, answers: dict[str, Any], field: str) -> None:
        assert list(setup.problems(draft(tmp_path, **answers))) == [field]

    def test_a_project_name_already_in_use_would_take_over_the_other_one(self, tmp_path: Path) -> None:
        setup.apply(draft(tmp_path, Target.PROJECT))
        (tmp_path / "elsewhere").mkdir()
        other = draft(tmp_path / "elsewhere", Target.PROJECT)
        assert "Another project" in setup.problems(other)["project"]

    def test_a_setting_out_of_range_says_so_before_anything_is_written(self, tmp_path: Path) -> None:
        made = draft(tmp_path)
        made.values["ingest.audio.max_seconds"] = 999_999
        assert "ingest.audio.max_seconds" in setup.problems(made)

    @pytest.mark.parametrize(
        ("answers", "field"),
        [
            ({"enabled": True}, "model"),
            ({"enabled": True, "model": "m", "provider": "openai-compatible"}, "base_url"),
            ({"model": "m", "provider": "openai", "base_url": "https://elsewhere.example/v1"}, "base_url"),
            ({"max_pages": 0}, "max_pages"),
        ],
    )
    def test_an_incomplete_reading_model_is_named_by_its_field(
        self, tmp_path: Path, answers: dict[str, Any], field: str
    ) -> None:
        made = draft(tmp_path)
        made.values.update({f"ingest.ocr.{name}": value for name, value in answers.items()})
        assert list(setup.problems(made)) == [f"ingest.ocr.{field}"]

    def test_a_reading_model_is_written_as_the_file_states_it(self, tmp_path: Path) -> None:
        made = draft(tmp_path)
        made.values.update({"ingest.ocr.enabled": True, "ingest.ocr.model": "m", "ingest.ocr.provider": "anthropic"})
        spec = load_project(setup.apply(made).config_file).ingest.ocr
        assert (spec.enabled, spec.provider, spec.model) == (True, "anthropic", "m")

    def test_a_folder_nobody_may_look_into_is_a_problem_and_not_a_crash(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def refuse(_draft: Draft) -> dict[str, str]:
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(setup, "_place_problems", refuse)
        assert "Permission denied" in setup.problems(draft(tmp_path))["parent"]

    @pytest.mark.parametrize("typed", ["inf", "nan", "-1", "many"])
    def test_a_size_is_a_number_that_can_be_one(self, typed: str) -> None:
        size = next(item for item in setup.SETTINGS if item.key == "ingest.pdf_max_bytes")
        with pytest.raises(ValueError, match=r"number|below zero"):
            setup.parse(size, typed)

    def test_a_pipe_and_json_are_told_what_to_run_instead(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert main(["--json", "setup"]) == ExitCode.USAGE
        assert "config set" in capsys.readouterr().out
        assert main(["setup"]) == ExitCode.USAGE


class TestChangingSettings:
    def test_only_what_changed_is_written(self, tmp_path: Path) -> None:
        made = setup.apply(draft(tmp_path))
        changing = setup.start(Target.SETTINGS, made.config_file, layout=made.layout)
        assert setup.problems(changing) == {}
        assert setup.changes(changing) == {}
        before = made.config_file.read_bytes()
        setup.apply(changing)
        assert made.config_file.read_bytes() == before
        changing.values["policy.profile"] = "archival"
        assert setup.apply(changing).written == ("policy.profile",)

    def test_a_new_model_replaces_the_one_chosen_for_this_machine(self, tmp_path: Path) -> None:
        """The local choice wins over the file, so leaving it would make the new declaration do nothing."""
        made = setup.apply(draft(tmp_path))
        assert made.layout is not None
        remember_embedding_choice(made.layout, EmbedderSpec(provider="ollama", model="nomic-embed-text", dims=768))
        changing = setup.start(Target.SETTINGS, made.config_file, layout=made.layout)
        assert changing.text.model == "nomic-embed-text", "setup shows what a search uses today"
        changing.text = EmbedderSpec(provider="openai", model="text-embedding-3-small", dims=1536)
        setup.apply(changing)
        assert embedding_choice(made.layout) is None
        assert resolve(brain=made.layout).text_embedder == changing.text

    def test_going_back_to_words_clears_the_choice_made_for_this_machine(self, tmp_path: Path) -> None:
        made = setup.apply(draft(tmp_path))
        assert made.layout is not None
        remember_embedding_choice(made.layout, EmbedderSpec(provider="ollama", model="nomic-embed-text", dims=768))
        changing = setup.start(Target.SETTINGS, made.config_file, layout=made.layout)
        assert not setup.unsaved(changing)
        changing.text = DEFAULT_TEXT_EMBEDDER
        assert setup.changes(changing) == {}, "the file already says so"
        assert setup.unsaved(changing)
        setup.apply(changing)
        assert embedding_choice(made.layout) is None

    @pytest.mark.parametrize(
        ("line", "lost"), [("rrf_k = 61 # measured", True), ("# mine", True), ('tag = "a#b"', False)]
    )
    def test_a_comment_anywhere_on_a_line_is_warned_about(self, tmp_path: Path, line: str, lost: bool) -> None:
        file = tmp_path / "vitruvio.toml"
        table = "registry" if "tag" in line else "planner"
        file.write_text(f"[{table}]\n{line}\n", encoding="utf-8")
        changing = setup.start(Target.SETTINGS, file)
        changing.values["policy.profile"] = "archival"
        assert setup.loses_comments(changing) is lost

    def test_a_changed_model_asks_for_a_rebuild_only_when_there_is_an_index(self, tmp_path: Path) -> None:
        made = setup.apply(draft(tmp_path))
        assert made.layout is not None
        changing = setup.start(Target.SETTINGS, made.config_file, layout=made.layout)
        changing.vision = IMAGE_MODELS[0].spec()
        assert setup.apply(changing).reindex is False
        (made.layout / ".vitruvio" / "indices").mkdir(parents=True)
        changing = setup.start(Target.SETTINGS, made.config_file, layout=made.layout)
        changing.vision = None
        assert setup.apply(changing).reindex is True

    def test_what_a_collaborator_declares_about_itself_survives(self, tmp_path: Path) -> None:
        made = setup.apply(draft(tmp_path, collaborators=["openai/codex"]))
        update_config_values(made.config_file, {"assisted_by": [{"id": "openai/codex", "name": "Codex"}]})
        changing = setup.start(Target.SETTINGS, made.config_file)
        changing.collaborators.append("anthropic/claude-code")
        setup.apply(changing)
        parties = load_project(made.config_file).assisted_by
        assert [(item.id, item.name) for item in parties] == [
            ("openai/codex", "Codex"),
            ("anthropic/claude-code", None),
        ]


def screen_of(app: SetupApp) -> SetupScreen:
    """The setup screen the app is showing."""
    assert isinstance(app.screen, SetupScreen)
    return app.screen


async def settle(pilot: Any) -> None:
    """Let the workers and the messages they cause finish."""
    for _ in range(100):
        await pilot.pause(0.02)
        if all(not worker.is_running for worker in pilot.app.workers):
            await pilot.pause(0.02)
            return
    raise AssertionError("setup did not settle")


def press(screen: SetupScreen, group: str, name: str) -> None:
    """Choose one radio button by its name."""
    next(button for button in screen.query_one(group).query(RadioButton) if button.name == name).value = True


class TestTheScreens:
    async def test_a_brain_is_created_with_the_keyboard_and_every_default(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Name, address, governance, review, create: the shortest way through."""
        monkeypatch.chdir(tmp_path)
        app = SetupApp()
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(pilot)
            await pilot.press("tab", *"optics", "enter", "enter", "enter", *"you@example.com", "enter", "enter")
            await pilot.press("ctrl+r")
            await settle(pilot)
            screen = screen_of(app)
            assert screen.draft.governed is False
            await pilot.press("enter")
            await settle(pilot)
            assert screen.outcome is not None
            await pilot.press("enter")
            await settle(pilot)
        assert app.return_value is not None
        assert app.return_value.open is True
        assert is_layout(tmp_path / "optics" / "brain")

    async def test_the_review_leads_to_what_is_missing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        app = SetupApp()
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(pilot)
            await pilot.press("ctrl+r")
            await settle(pilot)
            screen = screen_of(app)
            assert str(screen.query_one("#next", Button).label) == "Go to Brain"
            await pilot.press("enter")
            await settle(pilot)
            assert screen.step == "brain"
            assert screen.query_one("#brain-problem", Static).has_class("-shown")
        assert list(tmp_path.glob("**/vitruvio.toml")) == []

    async def test_choosing_a_model_fills_in_what_it_needs(self, tmp_path: Path) -> None:
        app = SetupApp()
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(pilot)
            screen = screen_of(app)
            await screen.go("text")
            await settle(pilot)
            press(screen, "#text-provider", "ollama")
            await settle(pilot)
            assert screen.draft.text == next(item for item in TEXT_MODELS if item.provider == "ollama").spec()
            screen.query_one("#text-suggested", Select).value = "house-model"
            await settle(pilot)
            assert (screen.draft.text.model, screen.draft.text.dims) == ("house-model", 512), "Ollama was asked"
            press(screen, "#text-provider", "hashing")
            await settle(pilot)
            assert screen.draft.text.provider == "hashing"

    async def test_a_hand_written_model_is_shown_and_kept(self, tmp_path: Path) -> None:
        made = setup.apply(draft(tmp_path))
        written = EmbedderSpec(
            provider="openrouter",
            model="acme/embed",
            dims=99,
            query_prefix="q: ",
            options={"provider": {"order": ["acme"]}},
        )
        changing = setup.start(Target.SETTINGS, made.config_file)
        changing.text = written
        setup.apply(changing)
        app = SetupApp(config_file=made.config_file, layout=made.layout, settings=True)
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(pilot)
            screen = screen_of(app)
            for step in screen.steps:
                await screen.go(step)
                await settle(pilot)
            assert screen.draft.text == written
            assert setup.changes(screen.draft) == {}
            assert screen.query_one("#next", Button).disabled, "there is nothing to save"

    async def test_moving_to_another_place_does_not_carry_that_projects_settings(self, tmp_path: Path) -> None:
        made = setup.apply(draft(tmp_path, Target.PROJECT, vision=IMAGE_MODELS[0].spec()))
        app = SetupApp(config_file=made.config_file)
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(pilot)
            screen = screen_of(app)
            assert screen.draft.target is Target.ADD
            await screen.go("images")
            await screen.go("brain")
            assert screen.draft.vision == IMAGE_MODELS[0].spec()
            press(screen, "#target", "standalone")
            await settle(pilot)
            assert setup.problems(screen.draft).get("vision") is None
            assert screen.draft.values == setup.start(Target.STANDALONE, None).values
            await screen.go("images")
            await settle(pilot)
            assert screen.query_one("#vision-form", ModelForm).spec() is None

    async def test_the_documents_step_says_where_scans_go(self) -> None:
        app = SetupApp()
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(pilot)
            screen = screen_of(app)
            await screen.go("documents")
            await settle(pilot)

            def said() -> str:
                console = Console(width=200)
                with console.capture() as out:
                    console.print(screen.query_one("#documents-about", Static).content)
                return out.get()

            assert "sent to OpenRouter" in said(), "before it is turned on"
            assert screen._reader_words() == "Not read. Kept and listed"
            screen.query_one("#ingest-ocr-enabled", Switch).value = True
            screen.query_one("#ingest-ocr-model", Input).value = "some/model"
            await settle(pilot)
            assert "set A_KEY" in said()
            screen.query_one("#ingest-ocr-provider", Select).value = "ollama"
            await settle(pilot)
            assert "no page leaves it" in said()
            assert "ollama pull some/model" in said()
            screen.query_one("#ingest-ocr-model", Input).value = "reader"
            await settle(pilot)
            assert "Not ready" not in said()
            assert screen._reader_words() == "Read by reader, on this computer"

    async def test_an_address_can_be_typed_one_character_at_a_time(self) -> None:
        app = SetupApp()
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(pilot)
            screen = screen_of(app)
            await screen.go("documents")
            screen.query_one("#ingest-ocr-provider", Select).value = "openai-compatible"
            await settle(pilot)
            address = screen.query_one("#ingest-ocr-base_url", Input)
            address.focus()
            for character in "http://[::1]:1/v1":
                await pilot.press(character)
            await settle(pilot)
            assert address.value == "http://[::1]:1/v1"

    async def test_where_scans_go_is_on_screen_before_the_switch(self) -> None:
        app = SetupApp()
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            screen = screen_of(app)
            await screen.go("documents")
            await settle(pilot)
            note = screen.query_one("#documents-about", Static)
            assert note.region.height
            assert note.region.bottom <= screen.query_one("#ingest-ocr-enabled", Switch).region.y
            assert screen.region.contains_region(note.region)
            screen.query_one("#ingest-ocr-provider", Select).value = "ollama"
            screen.query_one("#ingest-ocr-model", Input).value = "reader:235b-cloud"
            screen.query_one("#ingest-ocr-enabled", Switch).value = True
            await settle(pilot)
            assert screen._reader_words() == "Read by reader:235b-cloud, sent to ollama.com"

    async def test_a_number_that_is_not_one_is_said_beside_its_field(self, tmp_path: Path) -> None:
        app = SetupApp()
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            screen = screen_of(app)
            await screen.go("audio")
            await settle(pilot)
            screen.query_one("#ingest-audio-enabled", Switch).value = True
            screen.query_one("#ingest-audio-max_seconds", Input).value = "an hour"
            await settle(pilot)
            assert "ingest.audio.max_seconds" in screen.unreadable
            shown = [str(item.content) for item in screen.query(".problem.-shown").results(Static)]
            assert shown == ["This needs a number."]

    async def test_leaving_with_answers_asks_once(self, tmp_path: Path) -> None:
        app = SetupApp()
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(pilot)
            screen = screen_of(app)
            screen.query_one("#brain", Input).value = "optics"
            await settle(pilot)
            await pilot.press("escape")
            await settle(pilot)
            assert app.is_running
            assert app.screen is screen
            await pilot.press("escape")
            await settle(pilot)
        assert app.return_value is None

    async def test_a_failure_is_shown_and_can_be_tried_again(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)

        def refuse(*_args: object, **_kwargs: object) -> None:
            raise OSError("disk full")

        app = SetupApp()
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(pilot)
            screen = screen_of(app)
            screen.query_one("#brain", Input).value = "optics"
            screen.query_one("#actor", Input).value = "you@example.com"
            press(screen, "#governed", "no")
            await settle(pilot)
            await screen.go("review")
            with monkeypatch.context() as patched:
                patched.setattr(BrainService, "init", refuse)
                await pilot.press("ctrl+n")
                await settle(pilot)
            assert screen.outcome is None
            assert not screen.query_one("#next", Button).disabled
            await pilot.press("ctrl+n")
            await settle(pilot)
            assert screen.outcome is not None

    async def test_typing_somebody_elses_folder_is_said_beside_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Typed on the way to a real one, so it must not end the program."""
        monkeypatch.chdir(tmp_path)
        app = SetupApp()
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(pilot)
            screen = screen_of(app)
            screen.query_one("#parent", Input).value = "~nobody-by-this-name"
            await settle(pilot)
            assert "does not have" in str(screen.query_one("#parent-problem", Static).content)

    async def test_what_the_images_step_does_not_ask_for_stays(self, tmp_path: Path) -> None:
        made = setup.apply(draft(tmp_path))
        update_config_values(
            made.config_file,
            {
                "embedding.vision": {
                    **IMAGE_MODELS[0].spec().model_dump(mode="json", exclude_none=True, exclude_defaults=True),
                    "batch": 4,
                }
            },
        )
        app = SetupApp(config_file=made.config_file, settings=True)
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(pilot)
            screen = screen_of(app)
            await screen.go("images")
            await settle(pilot)
            screen.refresh_state()
            assert setup.changes(screen.draft) == {}

    async def test_a_key_added_meanwhile_is_found_on_coming_back(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        app = SetupApp()
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(pilot)
            screen = screen_of(app)
            press(screen, "#governed", "yes")
            await settle(pilot)
            await screen.go("text")
            monkeypatch.setattr(readiness, "signing_keys", lambda: ["SHA256:new"])
            await screen.go("brain")
            await settle(pilot)
            assert screen.draft.signing_key == "SHA256:new"

    async def test_a_model_on_another_server_is_not_judged_by_this_computer(
        self, tmp_path: Path, machine: dict[str, ProviderStatus]
    ) -> None:
        machine["ollama"] = ProviderStatus("ollama", State.NOT_RUNNING, "start it with `ollama serve`")
        made = setup.apply(draft(tmp_path))
        remote = {"provider": "ollama", "model": "bge-m3", "dims": 1024, "base_url": "http://gpu-box:11434/v1"}
        update_config_values(made.config_file, {"embedding.text": remote})
        app = SetupApp(config_file=made.config_file, settings=True)
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(pilot)
            screen = screen_of(app)
            await settle(pilot)
            assert "serve" not in str(screen.query_one("#text-about", Static).content)
            assert not any("cannot run" in line for line in screen._warnings())
            screen.query_one("#text-base_url", Input).value = ""
            await settle(pilot)
            assert "serve" in str(screen.query_one("#text-about", Static).content)

    async def test_leaving_waits_for_the_brain_being_written(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        app = SetupApp()
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(pilot)
            screen = screen_of(app)
            screen.writing = True
            await pilot.press("ctrl+q")
            await pilot.pause()
            assert app.is_running
            assert app.screen is screen
            screen.writing = False
            await pilot.press("ctrl+q")
