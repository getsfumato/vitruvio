"""``vitruvio browse`` for somebody who has nothing in it yet, or little room to see it.

Separate from ``test_tui.py``, which is about reading a brain that already holds something.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, TypeVar

import pytest
from test_tui import _pane, governed_service  # type: ignore[import-not-found]
from textual.screen import Screen
from textual.widgets import Button, DataTable, Input, RadioButton, Static

from vitruvio.cli import setup
from vitruvio.cli.setup import Outcome, Target
from vitruvio.cli.tui import BrainBrowser
from vitruvio.cli.tui.add import AddScreen
from vitruvio.cli.tui.app import readable_size
from vitruvio.cli.tui.screens import SearchScreen, SelectionScreen, SigningKeyScreen
from vitruvio.cli.tui.setup import SetupScreen
from vitruvio.kernel import resolve
from vitruvio.runtime import BrainService


@pytest.fixture
def made(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Outcome:
    """An empty brain in a project of its own, with the working directory beside some notes."""
    draft = setup.start(Target.STANDALONE, None, parent=tmp_path)
    draft.brain, draft.actor, draft.governed = "optics", "you@example.com", False
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "refraction.md").write_text("# Refraction\n\nLight changes direction.\n", encoding="utf-8")
    (notes / "diffraction.md").write_text("# Diffraction\n\nLight bends at an edge.\n", encoding="utf-8")
    (notes / ".hidden").write_text("no", encoding="utf-8")
    monkeypatch.chdir(notes)
    return setup.apply(draft)


def browser(made: Outcome) -> BrainBrowser:
    """The browser on that brain, as the command opens it."""
    assert made.layout is not None
    config = resolve(brain=made.layout, config=made.config_file)
    return BrainBrowser(BrainService(config), brain=str(made.layout), config_file=str(made.config_file))


def fill(made: Outcome) -> None:
    """Put both notes in, without the interface."""
    assert made.layout is not None
    from vitruvio.cli.tui.add import add_file

    service = BrainService(resolve(brain=made.layout, config=made.config_file))
    for path in sorted(Path.cwd().glob("*.md")):
        add_file(service, path)
    service.index_build()


S = TypeVar("S", bound=Screen[Any])


def shown(app: BrainBrowser, kind: type[S]) -> S:
    """The screen on top, which has to be this kind."""
    assert isinstance(app.screen, kind)
    return app.screen


async def settle(pilot: Any) -> None:
    """
    Let every read and write finish.

    Not ``test_tui._settle``: a file tree keeps one worker waiting for folders to be opened for as long as it is on
    screen, so waiting for no workers at all would wait forever.
    """
    for _ in range(200):
        await pilot.pause(0.05)
        busy = [worker for worker in pilot.app.workers if not worker.is_finished and worker.name != "_loader"]
        timers = ("_filter_timer", "_select_timer", "_land_timer")
        if not busy and all(getattr(pilot.app, name) is None for name in timers):
            await pilot.pause(0.05)
            return
    raise AssertionError("the interface did not settle within ten seconds")


class TestAnEmptyBrain:
    async def test_files_can_be_added_and_found_without_leaving(self, made: Outcome) -> None:
        app = browser(made)
        async with app.run_test(size=(120, 34)) as pilot:
            await settle(pilot)
            assert app.focused is app.query_one("#start-add"), "the one thing to do is one key away"
            await pilot.press("enter")
            await settle(pilot)
            screen = shown(app, AddScreen)
            await pilot.press("space")
            await settle(pilot)
            assert sorted(path.name for path in screen.chosen) == ["diffraction.md", "refraction.md"]
            await pilot.press("ctrl+n")
            await settle(pilot)
            assert screen.finished
            assert {state for state, _ in screen.chosen.values()} == {"added"}
            await pilot.press("enter")
            await settle(pilot)
            assert {row["title"] for row in app.rows} == {"diffraction.md", "refraction.md"}
            assert app.service is not None
            assert app.service.search("refraction", limit=5)["matches"], "the index was built too"

    async def test_a_file_search_cannot_read_is_not_called_searchable(self, made: Outcome, tmp_path: Path) -> None:
        app = browser(made)
        async with app.run_test(size=(120, 34)) as pilot:
            await settle(pilot)
            await pilot.press("a")
            await settle(pilot)
            screen = shown(app, AddScreen)
            old = tmp_path / "notes" / "old.doc"
            old.write_bytes(b"\xd0\xcf\x11\xe0")
            screen.take(old)
            await pilot.press("ctrl+n")
            await settle(pilot)
            assert "save the file as .docx" in screen.chosen[old][1]
            assert "searched now" not in str(screen.query_one("#add-status", Static).content)

    async def test_one_bad_file_does_not_stop_the_others(self, made: Outcome, tmp_path: Path) -> None:
        app = browser(made)
        async with app.run_test(size=(120, 34)) as pilot:
            await settle(pilot)
            await pilot.press("a")
            await settle(pilot)
            screen = shown(app, AddScreen)
            gone = tmp_path / "notes" / "gone.md"
            gone.write_text("soon gone", encoding="utf-8")
            screen.take(gone)
            screen.take(tmp_path / "notes" / "refraction.md")
            gone.unlink()
            await pilot.press("ctrl+n")
            await settle(pilot)
            assert [state for state, _ in screen.chosen.values()] == ["failed", "added"]
            assert "1 file added" in str(screen.query_one("#add-status", Static).content)

    async def test_a_typed_path_is_chosen_and_a_wrong_one_is_kept_to_correct(
        self, made: Outcome, tmp_path: Path
    ) -> None:
        app = browser(made)
        async with app.run_test(size=(120, 34)) as pilot:
            await settle(pilot)
            await pilot.press("a")
            await settle(pilot)
            screen = shown(app, AddScreen)
            field = screen.query_one("#add-path", Input)
            field.focus()
            field.value = str(tmp_path / "notes" / "nothing.md")
            await pilot.press("enter")
            await settle(pilot)
            assert not screen.chosen
            assert field.value.endswith("nothing.md")
            field.value = str(tmp_path / "notes" / "refraction.md")
            await pilot.press("enter")
            await settle(pilot)
            assert [path.name for path in screen.chosen] == ["refraction.md"]
            assert str(screen.query_one("#add-go", Button).label) == "Add 1 file"

    async def test_an_empty_module_says_what_it_is_for(self, made: Outcome) -> None:
        fill(made)
        app = browser(made)
        async with app.run_test(size=(120, 34)) as pilot:
            await settle(pilot)
            app._switch("semantic")
            await settle(pilot)
            assert "concepts" in _pane(app, "preview")
            assert "No block is selected" in _pane(app, "payload"), "not the block from the module before"

    async def test_a_filter_that_hides_everything_says_so_and_escape_undoes_it(self, made: Outcome) -> None:
        fill(made)
        app = browser(made)
        async with app.run_test(size=(120, 34)) as pilot:
            await settle(pilot)
            await pilot.press("slash", *"zebra")
            await settle(pilot)
            assert "hides 2 blocks" in _pane(app, "preview")
            await pilot.press("escape")
            await settle(pilot)
            assert len(app.rows) == 2
            assert app.focused is app.query_one("#blocks")


class TestCreatingFromTheBrowser:
    async def test_with_no_brain_anywhere_it_starts_at_setup(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        app = BrainBrowser(None, brain="")
        async with app.run_test(size=(120, 34)) as pilot:
            await settle(pilot)
            assert shown(app, SetupScreen)
            await pilot.press("escape")
            await settle(pilot)
        assert not app.is_running, "there is nothing behind it to go back to"

    async def test_the_picker_makes_a_brain_and_opens_it(self, made: Outcome, tmp_path: Path) -> None:
        app = browser(made)
        async with app.run_test(size=(120, 34)) as pilot:
            await settle(pilot)
            await pilot.press("p")
            await settle(pilot)
            assert shown(app, SelectionScreen)
            await pilot.press("n")
            await settle(pilot)
            screen = shown(app, SetupScreen)
            screen.draft = setup.start(Target.STANDALONE, None, parent=tmp_path)
            screen.query_one("#brain", Input).value = "calculus"
            screen.query_one("#actor", Input).value = "you@example.com"
            screen.query_one("#parent", Input).value = str(tmp_path)
            screen.query_one("#governed").query(RadioButton).first().value = True
            await settle(pilot)
            await pilot.press("ctrl+r")
            await settle(pilot)
            await pilot.press("ctrl+n")
            await settle(pilot)
            await pilot.press("enter")
            await settle(pilot)
            assert app.brain == str(tmp_path / "calculus" / "brain")

    async def test_a_changed_setting_applies_to_the_open_brain(self, made: Outcome) -> None:
        app = browser(made)
        async with app.run_test(size=(120, 34)) as pilot:
            await settle(pilot)
            await pilot.press("comma")
            await settle(pilot)
            screen = shown(app, SetupScreen)
            assert "brain" not in screen.steps
            screen.draft.values["planner.rrf_k"] = 7
            await pilot.press("ctrl+r")
            await settle(pilot)
            await pilot.press("ctrl+n")
            await settle(pilot)
            await pilot.press("enter")
            await settle(pilot)
            assert app.service is not None
            assert app.service.config.project.planner.rrf_k == 7


class TestAGovernedBrain:
    async def test_each_added_file_is_signed(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        service, _ = governed_service(tmp_path, monkeypatch)
        notes = tmp_path / "more"
        notes.mkdir()
        for name in ("one.md", "two.md"):
            (notes / name).write_text(f"# {name}\n", encoding="utf-8")
        monkeypatch.chdir(notes)
        app = BrainBrowser(service, brain=str(tmp_path / "governed"))
        async with app.run_test(size=(150, 42)) as pilot:
            await settle(pilot)
            await pilot.press("a")
            await settle(pilot)
            await pilot.press("space", "ctrl+n")
            await settle(pilot)
            assert shown(app, SigningKeyScreen)
            await pilot.press("enter")
            await settle(pilot)
            await pilot.press("enter")
            await settle(pilot)
            added = [row for row in app.rows if row["title"] in {"one.md", "two.md"}]
            assert len(added) == 2
            assert all(claim["actor_verified"] for row in added for claim in row["authorship"]["claims"])

    async def test_a_file_that_could_not_be_signed_is_not_called_a_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """It is in the brain. Saying otherwise hid it, and adding it again would find a duplicate and never sign."""
        service, _ = governed_service(tmp_path, monkeypatch)
        notes = tmp_path / "more"
        notes.mkdir()
        for name in ("one.md", "two.md"):
            (notes / name).write_text(f"# {name}\n", encoding="utf-8")
        monkeypatch.chdir(notes)

        def refuse(*_args: object, **_options: object) -> None:
            raise OSError("the agent refused")

        app = BrainBrowser(service, brain=str(tmp_path / "governed"))
        async with app.run_test(size=(150, 42)) as pilot:
            await settle(pilot)
            await pilot.press("a")
            await settle(pilot)
            await pilot.press("space", "ctrl+n")
            await settle(pilot)
            monkeypatch.setattr(BrainService, "auth_sign", refuse)
            await pilot.press("enter")
            await settle(pilot)
            screen = shown(app, AddScreen)
            assert [state for state, _ in screen.chosen.values()] == ["unsigned", "waiting"]
            assert screen.changed
            assert screen.unsigned is not None
            assert "auth sign" in screen.unsigned.command
            await pilot.press("enter")
            await settle(pilot)
            assert "one.md" in {row["title"] for row in app.rows}


class TestTheRightBrainOpens:
    @pytest.fixture
    def other(self, made: Outcome, tmp_path: Path) -> Outcome:
        """A second brain, whose own file is not the one the browser was started with."""
        draft = setup.start(Target.STANDALONE, None, parent=tmp_path)
        draft.brain, draft.actor, draft.governed = "other", "you@example.com", False
        return setup.apply(draft)

    async def test_after_changing_settings_it_is_still_the_same_one(self, made: Outcome, other: Outcome) -> None:
        assert other.layout is not None
        service = BrainService(resolve(brain=other.layout, config=made.config_file))
        app = BrainBrowser(service, brain=str(other.layout), config_file=str(made.config_file))
        async with app.run_test(size=(120, 34)) as pilot:
            await settle(pilot)
            app.action_settings()
            await settle(pilot)
            screen = shown(app, SetupScreen)
            screen.dismiss(Outcome(made.config_file, None, other.layout, False, ("policy.profile",)))
            await settle(pilot)
            assert Path(app.brain).resolve() == other.layout.resolve()

    async def test_a_new_one_opens_although_the_environment_names_another(
        self, made: Outcome, other: Outcome, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert other.layout is not None
        app = browser(made)
        async with app.run_test(size=(120, 34)) as pilot:
            await settle(pilot)
            monkeypatch.setenv("VITRUVIO_BRAIN", str(made.layout))
            app.action_new_brain()
            await settle(pilot)
            shown(app, SetupScreen).dismiss(Outcome(other.config_file, None, other.layout, True, (), open=True))
            await settle(pilot)
            assert Path(app.brain).resolve() == other.layout.resolve()

    async def test_the_palette_lists_what_the_browser_can_do(self, made: Outcome) -> None:
        app = browser(made)
        async with app.run_test(size=(120, 34)) as pilot:
            await settle(pilot)
            below = app.screen
            await pilot.press("ctrl+p")
            await pilot.pause()
            assert app.screen is not below
            assert "Add files" in {command.title for command in app.get_system_commands(below)}


class TestTheLayout:
    async def test_at_eighty_columns_the_block_is_on_screen(self, made: Outcome) -> None:
        fill(made)
        app = browser(made)
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            for pane in ("#modules", "#blocks", "#detail"):
                region = app.query_one(pane).region
                assert region.width > 0
                assert region.right <= 80
                assert region.bottom <= 24
            assert app.query_one("#preview").region.y < 16, "and the preview starts near the top"

    @pytest.mark.parametrize(
        ("width", "labels"), [(80, ["title", "type"]), (300, ["title", "type", "creator", "block"])]
    )
    async def test_the_title_comes_first_and_the_rest_joins_when_it_fits(
        self, made: Outcome, width: int, labels: list[str]
    ) -> None:
        fill(made)
        app = browser(made)
        async with app.run_test(size=(width, 30)) as pilot:
            await settle(pilot)
            table = app.query_one("#blocks", DataTable)
            assert [str(column.label) for column in table.columns.values()] == labels
            assert table.virtual_size.width <= table.size.width, "nothing scrolls sideways"

    async def test_resizing_keeps_the_block_being_read(self, made: Outcome) -> None:
        fill(made)
        app = browser(made)
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(pilot)
            await pilot.press("down")
            await settle(pilot)
            reading = app.selected
            await pilot.resize_terminal(200, 40)
            await settle(pilot)
            assert app.selected is reading
            assert app.query_one("#blocks", DataTable).cursor_row == 1

    async def test_keys_do_not_reach_the_browser_through_another_screen(self, made: Outcome) -> None:
        """``q`` on a search result used to quit, and ``s`` opened a second search over the first."""
        fill(made)
        app = browser(made)
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(pilot)
            await pilot.press("s")
            await settle(pilot)
            await pilot.press(*"light", "enter")
            await settle(pilot)
            screen = shown(app, SearchScreen)
            await pilot.press("s", "q")
            await settle(pilot)
            assert app.screen is screen
            titles = {str(screen.query_one("#results", DataTable).get_row_at(row)[0]) for row in range(2)}
            assert titles == {"diffraction.md", "refraction.md"}, "a match is called by its file"

    @pytest.mark.parametrize(("size", "said"), [(812, "812 bytes"), (2400, "2 KB"), (3_100_000, "3.1 MB")])
    def test_a_size_is_one_a_person_can_picture(self, size: int, said: str) -> None:
        assert readable_size(size) == said
