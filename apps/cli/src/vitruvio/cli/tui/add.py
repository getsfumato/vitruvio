"""Add files to the open brain without leaving it.

The same three steps the commands take -- register, sign when the brain is governed, build the index -- with the files
chosen from a tree. Files are copied: the originals are never moved or changed.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any

from rich.console import Group, RenderableType
from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.screen import Screen
from textual.widgets import Button, DirectoryTree, Footer, Input, Static

from vitruvio.cli.render import document_warnings
from vitruvio.cli.tui.screens import SigningKeyScreen
from vitruvio.runtime import BrainService

MARKS = {
    "added": ("✓", "ok"),
    "duplicate": ("=", "muted"),
    "unsigned": ("!", "warn"),
    "failed": ("!", "bad"),
    "waiting": ("·", "muted"),
}
"""How each file is doing. A mark and a word, because color alone does not say it."""


class UnsignedError(Exception):
    """A file went into a governed brain and the version that introduced it was not signed."""

    def __init__(self, cause: Exception, key: str, snapshot: str) -> None:
        super().__init__(str(cause))
        self.command = f"vitruvio auth sign {key} --snapshot {snapshot}"


def signers(service: BrainService, scopes: Iterable[str]) -> list[dict[str, Any]] | None:
    """
    The keys that can sign a write into this brain right now.

    Args:
        service (BrainService): The open brain.
        scopes (Iterable[str]): Any of these is enough.

    Returns:
        list[dict[str, Any]] | None: The trust root's active keys that ``ssh-agent`` also offers, or ``None`` when the
        brain is ungoverned and nothing has to be signed.
    """
    governance = service.auth_trust_root()
    if not governance["governed"]:
        return None
    offered = {item["fingerprint"] for item in service.auth_keys()["keys"]}
    wanted = set(scopes)
    return [
        key
        for key in governance["keys"]
        if key["fingerprint"] in offered and key["active"] and wanted & set(key["scopes"])
    ]


def add_file(service: BrainService, path: Path, *, key: str | None = None) -> tuple[bool, str]:
    """
    Copy one file into the brain, and sign the version that introduced it.

    Each file is signed on its own because a creator is verified by the signature on the version that introduced the
    block. Signing only the last one would leave the others unverified.

    Args:
        service (BrainService): The open brain.
        path (Path): The file.
        key (str | None): The key that signs, for a governed brain.

    Returns:
        tuple[bool, str]: Whether it is new, ``False`` when the brain already held these bytes, and what search will
        not find in it, empty when that is nothing.

    Raises:
        UnsignedError: If the file is in the brain and signing it failed.
    """
    from vitruvio.ingest.staging import MediaLimits, stage_path

    ingest = service.config.project.ingest
    with stage_path(path, max_bytes=ingest.max_bytes, limits=MediaLimits.configured(ingest)) as staged:
        result = service.register(staged)
    missing = "; ".join(document_warnings(result["document"]))
    if result["duplicate"]:
        return False, missing
    if key is not None:
        snapshot = str(result["snapshot"])
        try:
            service.auth_sign(key, snapshot=snapshot)
        except Exception as error:  # an agent that is locked, gone, or was told no
            raise UnsignedError(error, key, snapshot) from error
    return True, missing


def is_recording(path: Path) -> bool:
    """Whether a file holds speech that adding it does not make searchable."""
    from vitruvio.ingest.media import media_type_for

    return str(media_type_for(path)).startswith(("audio/", "video/"))


class FileTree(DirectoryTree):
    """Files to choose from. ``space`` takes a file, or every file directly inside a folder."""

    BINDINGS = [Binding("space", "take", "choose", priority=True)]

    ICON_NODE = "▸ "
    ICON_NODE_EXPANDED = "▾ "
    ICON_FILE = "  "

    def filter_paths(self, paths: Iterable[Path]) -> Iterable[Path]:
        """Hide what the desktop hides."""
        return [path for path in paths if not path.name.startswith(".")]

    def action_take(self) -> None:
        """Choose what the cursor is on."""
        node = self.cursor_node
        screen = self.screen
        if node is not None and node.data is not None and isinstance(screen, AddScreen):
            screen.take(node.data.path)


class AddScreen(Screen[bool]):
    """Choose files and add them. Dismisses with whether the brain changed."""

    CSS = """
    AddScreen { background: $background; }
    #add-heading { height: auto; padding: 1 2 0 2; }
    #add-path { border: none; height: 1; margin: 1 2; padding: 0 1; background: $foreground 12%; }
    #add-path:focus { background: $primary 40%; }
    #add-panes { height: 1fr; }
    #add-tree { width: 1fr; padding: 0 1; background: $background; scrollbar-size-vertical: 1; }
    #add-list { width: 1fr; padding: 0 2; border-left: solid $border; scrollbar-size-vertical: 1; }
    #add-actions { height: 3; padding: 0 2; background: $surface; align-vertical: middle; }
    #add-status { width: 1fr; height: auto; max-height: 3; }
    #add-actions Button { height: 1; min-width: 18; border: none; padding: 0 2; margin-left: 1; }
    #add-actions Button { background: $foreground 14%; }
    #add-actions Button:focus { background: $primary 45%; text-style: bold; }
    #add-actions Button.-primary { background: $primary; color: $background; text-style: bold; }
    #add-actions Button.-primary:focus { background: $foreground; color: $background; }
    #add-actions Button:disabled { background: $foreground 8%; color: $text-muted; }
    """

    BINDINGS = [Binding("ctrl+n", "add", "add"), Binding("escape", "close", "back")]

    def __init__(self, service: BrainService, label: str, *, start: Path | None = None) -> None:
        """
        Args:
            service (BrainService): The open brain.
            label (str): Its name, so nobody adds files to the wrong one.
            start (Path | None): The folder to start from. Defaults to the working directory.
        """
        super().__init__()
        self.service = service
        self.label = label
        self.start = start or Path.cwd()
        self.chosen: dict[Path, tuple[str, str]] = {}
        self.working = False
        self.finished = False
        self.changed = False
        self.unsigned: UnsignedError | None = None

    def compose(self) -> ComposeResult:
        yield Static(id="add-heading")
        yield Input(placeholder="Type a path, or choose below", id="add-path")
        with Horizontal(id="add-panes"):
            yield FileTree(self.start, id="add-tree")
            with VerticalScroll(id="add-list", can_focus=False):
                yield Static(id="add-chosen")
        with Horizontal(id="add-actions"):
            yield Static(id="add-status")
            yield Button("Cancel", id="add-cancel")
            yield Button("Add files", id="add-go", variant="primary")
        yield Footer(show_command_palette=False)

    def on_mount(self) -> None:
        heading = Text.assemble(("Add files", "heading"), (f"  to {self.label}\n", "muted"))
        heading.append("They are copied into the brain and stay where they are.", style="muted")
        self.query_one("#add-heading", Static).update(heading)
        self.query_one("#add-tree").focus()
        self._show()

    # --- Choosing ------------------------------------------------------------

    def take(self, path: Path) -> None:
        """
        Choose a file, or leave it out when it was already chosen.

        Args:
            path (Path): A file, or a folder whose files are all meant.
        """
        if self.working or self.finished:
            return
        try:
            paths = (
                sorted(item for item in path.iterdir() if item.is_file() and not item.name.startswith("."))
                if path.is_dir()
                else [path]
            )
        except OSError as error:
            self.notify(str(error), severity="error")
            return
        if not paths:
            self.notify(f"{path.name} has no files directly inside it.", severity="warning")
        if all(item in self.chosen for item in paths):
            for item in paths:
                del self.chosen[item]
        else:
            self.chosen.update({item: ("waiting", "") for item in paths if item not in self.chosen})
        self._show()

    @on(DirectoryTree.FileSelected)
    def _file_entered(self, event: DirectoryTree.FileSelected) -> None:
        self.take(event.path)

    @on(Input.Submitted, "#add-path")
    def _path_typed(self, event: Input.Submitted) -> None:
        """A file is chosen. A folder is opened in the tree, to choose from it."""
        typed = event.value.strip()
        if not typed:
            return
        try:
            path = Path(typed).expanduser().absolute()
        except RuntimeError:
            self.notify("That path starts with a user this computer does not have.", severity="warning")
            return
        if path.is_dir():
            tree = self.query_one("#add-tree", FileTree)
            tree.path = path
            tree.focus()
        elif path.is_file():
            self.take(path)
        else:
            self.notify(f"There is no file at {path}.", severity="warning")
            return
        event.input.value = ""

    def _show(self) -> None:
        """Draw the list and what can be done with it."""
        body: RenderableType
        if self.chosen:
            lines = []
            for path, (state, detail) in self.chosen.items():
                mark, style = MARKS[state]
                lines.append(Text.assemble((f"{mark} ", style), path.name, (f"  {detail}" if detail else "", "muted")))
            if self.unsigned is not None:
                lines.append(Text.assemble("\nTo sign it later:\n", (self.unsigned.command, "warn")))
            body = Group(*lines)
        else:
            body = Text(
                "Nothing chosen yet.\n\nspace  a file, or every file in a folder\nenter  open a folder", "muted"
            )
        self.query_one("#add-chosen", Static).update(body)
        go_on = self.query_one("#add-go", Button)
        count = len(self.chosen)
        noun = "file" if count == 1 else "files"
        go_on.label = "Done" if self.finished else f"Add {count} {noun}" if count else "Add files"
        go_on.disabled = self.working or not (count or self.finished)
        self.query_one("#add-cancel").display = not self.finished and not self.working

    # --- Adding ---------------------------------------------------------------

    @on(Button.Pressed, "#add-go")
    def action_add(self) -> None:
        """Add what was chosen, asking first who signs when the brain is governed."""
        if self.finished:
            self.dismiss(self.changed)
        elif self.chosen and not self.working:
            self.working = True
            self._show()
            self._prepare()

    @on(Button.Pressed, "#add-cancel")
    def action_close(self) -> None:
        """Leave, unless files are being written."""
        if self.working:
            self.notify("Still adding files.", severity="warning")
        else:
            self.dismiss(self.changed)

    def _later(self, call: Callable[..., Any], *arguments: Any) -> None:
        """Hand a result from a worker to this screen's own queue."""
        self.app.call_from_thread(self.call_later, call, *arguments)

    @work(thread=True, exclusive=True, group="add")
    def _prepare(self) -> None:
        """Find out who can sign before anything is written."""
        try:
            keys = signers(self.service, ("ingest", "commit"))
        except Exception as error:
            self._later(self._stopped, str(error))
            return
        if keys is None:
            self._add_all(list(self.chosen), None)
        elif keys:
            self._later(self._ask_key, keys)
        else:
            self._later(
                self._stopped, "This brain is governed and ssh-agent offers no key that may write. Nothing was added."
            )

    def _ask_key(self, keys: list[dict[str, Any]]) -> None:
        def chosen(key: str | None) -> None:
            if key is None:
                self._stopped("Nothing was added.")
            else:
                self._add_signed(list(self.chosen), key)

        self.app.push_screen(SigningKeyScreen(keys, title="Who signs these files?"), chosen)

    @work(thread=True, exclusive=True, group="add")
    def _add_signed(self, paths: list[Path], key: str) -> None:
        self._add_all(paths, key)

    def _add_all(self, paths: Sequence[Path], key: str | None) -> None:
        """Add each file, going on past the ones that fail, then build the index once."""
        added = incomplete = 0
        for position, path in enumerate(paths, start=1):
            self._later(self._say, f"Adding {position} of {len(paths)}", "muted")
            try:
                new, missing = add_file(self.service, path, key=key)
            except UnsignedError as error:
                added += 1
                self.unsigned = error
                self._later(self._mark, path, "unsigned", f"added, not signed: {error}")
                break  # The same key was going to sign the rest, and each would be left like this one.
            except Exception as error:
                self._later(self._mark, path, "failed", str(error))
                continue
            added += new
            incomplete += bool(missing)
            detail = missing if new else "already in this brain"
            self._later(self._mark, path, "added" if new else "duplicate", detail)
        problem = None
        if added:
            self._later(self._say, "Building the index. A new model may download first.", "muted")
            try:
                self.service.index_build()
            except Exception as error:
                problem = str(error)
        recordings = any(is_recording(path) for path in paths)
        self._later(self._done, added, problem, recordings, incomplete)

    def _mark(self, path: Path, state: str, detail: str) -> None:
        self.chosen[path] = (state, detail)
        self.changed = self.changed or state in {"added", "unsigned"}
        self._show()

    def _say(self, message: str, style: str = "") -> None:
        self.query_one("#add-status", Static).update(Text(message, style=style))

    def _stopped(self, message: str) -> None:
        """Nothing was written, and the choice is still there to try again."""
        self.working = False
        self._say(message, "bad")
        self._show()

    def _done(self, added: int, problem: str | None, recordings: bool, incomplete: int) -> None:
        self.working = False
        self.finished = True
        said = f"{added} file" + ("" if added == 1 else "s") + " added."
        left = sum(state == "waiting" for state, _ in self.chosen.values())
        if self.unsigned is not None:
            rest = f" {left} not added." if left else ""
            self._say(f"{said}{rest} Signing failed, so nobody can check who added it yet.", "warn")
        elif problem is not None:
            self._say(f"{said} The index was not built: {problem}", "warn")
        elif recordings and added:
            self._say(f"{said} To search what a recording says, run vitruvio ingest run FILE.", "warn")
        elif incomplete and added:
            self._say(f"{said} Search will not find everything in them. The list says what is missing.", "warn")
        else:
            self._say(said + (" They can be searched now." if added else ""), "ok" if added else "muted")
        self._show()
        self.query_one("#add-go", Button).focus()


__all__ = ["AddScreen", "UnsignedError", "add_file", "signers"]
