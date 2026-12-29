"""``vitruvio browse`` -- the brain as a place you can walk around in.

The shape is the one a reader already knows from a note-taking application: modules on the left, what is in the
selected module in the middle, and the selected thing itself on the right. What is different is what is being
shown. Every pane is evidence with an identity: a row is a block, the preview is the bytes that block names,
and the tabs beside it are the block's payload, its Merkle inclusion proof, and the provenance records that
name it. Nothing is summarised and nothing is generated -- the brain returns evidence, and so does this.

Three decisions about *this* interface rather than about the CLI.

**Reading is not querying.** The middle pane lists a module in its own order, and the filter box filters the
rows that were read. There is no relevance ranking in it and no index behind it, because reading a module and
retrieving from one are different operations -- ``s`` opens the search screen, which is the planner's answer and
is labelled as such. Blurring the two would put a second, worse retrieval path inside the interface people
spend the most time in.

**Every read happens on a worker thread.** Resolving a page of blocks reads and hashes each one, and a brain
with a canonical module of scanned PDFs will make that take a visible moment. Doing it on the event loop froze
the interface for exactly as long as the store took, which reads as a hang; a thread worker with an exclusive
group also means the fourth arrow-key press cancels the three previews nobody is waiting for any more.

**A block that cannot be read is still shown.** Tombstoned and missing rows appear, marked. A viewer that hid
them would make a redacted brain look like a smaller one, and the protocol is explicit that those two are not
the same thing.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rich.console import Group, RenderableType
from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult, SystemCommand
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.screen import Screen
from textual.widgets import Button, DataTable, Footer, Input, Static, TabbedContent, TabPane, Tree

from vitruvio.cli import render
from vitruvio.cli.tui import empty
from vitruvio.cli.tui.add import signers
from vitruvio.cli.tui.screens import Choice, ClassificationScreen, SearchScreen, SelectionScreen, SigningKeyScreen
from vitruvio.cli.tui.theme import install as install_theme
from vitruvio.kernel import EvidenceRefusedError, StaleBrainError
from vitruvio.runtime import BrainService
from vitruvio.runtime.browse import UNNAMED
from vitruvio.runtime.browse_result import BrowseRowResult, BrowseRowView, ProjectedRowResult, RowContentResult

if TYPE_CHECKING:
    from vitruvio.cli.setup import Outcome

MODULES = ("canonical", "episodic", "semantic", "procedural", "provenance")
"""The five modules, in the order the protocol introduces them: what was observed, what happened, what is
known, how to do it, and where all of it came from."""

PAGE = 200
"""Rows read per page.

Bounded because a page is read, not indexed: every row is a block resolved and verified out of the store, so an
unbounded module would be an unbounded wait. Two hundred fills any terminal several times over, and ``n``
brings the next page.
"""

READING_FIELDS = {
    "episodic": ("summary", "context", "outcome"),
    "semantic": ("label", "statement"),
    "procedural": ("label", "goal"),
}
"""Which payload fields make up the reading view of a derived block, in the order they read.

Canonical is absent because a canonical block *is* its bytes -- the preview draws those. Provenance is absent
because a record is a set of fields rather than a text, and the payload tab shows it whole.
"""


def named_bytes(row: BrowseRowResult) -> tuple[str, str | None, str] | None:
    """
    The bytes a row lets ``o`` and ``e`` act on: content address, a name for the file, and the media type.

    One resolver rather than each action reading the row itself, because there are now two places a row can
    name bytes -- flat for a canonical block, whose bytes are the block, and nested under ``content`` for a
    derived block whose bytes are its own datum -- and an action that knew only the first told the owner of a
    diagram-bearing semantic block that it "names no content".

    Args:
        row (BrowseRowResult): A row from ``service.blocks``.

    Returns:
        tuple[str, str | None, str] | None: ``(blob, name, media_type)``, or ``None`` when the row names no
        bytes at all. The name is the canonical block's recorded origin, or the derived block's title -- what
        a viewer's title bar should say, since a content address identifies without identifying anything *to*
        the person reading it.
    """
    if blob := row.get("blob"):
        return str(blob), row.get("origin"), str(row.get("media_type") or "")
    if content := row.get("content"):
        return str(content["blob"]), row.get("title"), str(content.get("media_type") or "")
    return None


def readable_size(size: int) -> str:
    """
    A size a person can picture.

    Args:
        size (int): Bytes.

    Returns:
        str: Such as ``812 bytes`` or ``2.4 MB``.
    """
    if size < 1000:
        return f"{size} bytes"
    return f"{size / 1000:.0f} KB" if size < 1_000_000 else f"{size / 1_000_000:.1f} MB"


@dataclass(frozen=True, slots=True)
class PendingClassification:
    """One catalog write carried intact across class and signing-key prompts."""

    source: str
    classes: tuple[str, ...]
    key: str | None = None


class ModuleTree(Tree[Any]):
    """
    The module sidebar, with one binding the default tree does not have.

    Every module is a leaf, so ``right`` -- which a tree binds to "expand this node" -- had nothing to do and did
    nothing. That left the sidebar as a place a reader could arrive at and not get out of: the modules are on the
    left and their blocks are in the *next pane*, and no key in the tree went there.

    So ``right`` descends into the blocks when the cursor is on a module, and still expands when the cursor is on
    something that has children.
    """

    BINDINGS = [
        Binding("right,l", "descend", "open module", show=False),
    ]

    def focus_current_module(self) -> None:
        """
        Take focus, with the cursor on the module that is open rather than on the root.

        Coming back to the sidebar from the blocks and landing on "brain" would mean one wasted keypress every
        time, and worse, it would make the highlight disagree with what the middle pane is showing -- and moving
        the highlight is what switches modules, so the disagreement is one arrow key away from being real.
        """
        self.focus()
        app = self.app
        current = getattr(app, "kind", None)
        frontier = list(self.root.children)
        while frontier:
            node = frontier.pop(0)
            if node.data == current:
                # Assigning the line rather than calling a move helper: the cursor is addressed by row, and the
                # node's line is where the tree has laid it out.
                self.cursor_line = node.line
                return
            frontier.extend(node.children)

    def action_descend(self) -> None:
        """Move into the selected module's blocks, or expand a node that is still collapsed.

        The collapsed check matters rather than a plain "has children": the root is expanded from the start, so
        testing for children alone made ``right`` on arrival expand something already open and go nowhere.
        """
        node = self.cursor_node
        if node is not None and node.children and not node.is_expanded:
            node.expand()
            return
        self.screen.query_one("#blocks", DataTable).focus()


class FilterInput(Input):
    """The filter box, with a way out of it: ``escape`` clears it and goes back to the rows."""

    BINDINGS = [Binding("escape", "leave", "clear filter")]

    def action_leave(self) -> None:
        """Show every row again and hand the cursor to them."""
        self.value = ""
        self.screen.query_one("#blocks", DataTable).focus()


class BlockTable(DataTable[Any]):
    """
    The block list, with the way back out.

    ``left`` and ``escape`` return to the module sidebar. With a row cursor there is nothing horizontal to move
    along, so the key is free -- and a pane you can enter and not leave is the same trap the tree had.
    """

    BINDINGS = [
        Binding("left,h,escape", "ascend", "back to modules", show=False),
    ]

    laid_out: list[tuple[str, int]] | None = None
    """The columns the rows were last drawn with."""

    def on_resize(self) -> None:
        """Tell the browser there is more or less room for the title."""
        if isinstance(self.app, BrainBrowser):
            self.app.fit_rows()

    def action_ascend(self) -> None:
        """Hand the cursor back to the module tree, landing on the module currently open."""
        tree = self.screen.query_one("#modules", ModuleTree)
        tree.focus_current_module()


class BrainBrowser(App[None]):
    """
    The browser.

    Attributes:
        service (BrainService | None): The one way in. Every pane goes through it, exactly as a command body
            does. ``None`` until a brain is chosen -- ``p`` opens the picker, and the browser can be pointed at
            another project's brain without being restarted.
        brain (str): The brain's path, for the title bar.
        project (str | None): The project it belongs to, so two projects' identically named brains are told apart.
        config_file (str | None): That project's configuration file, which is half of a brain's identity here.
    """

    CSS = """
    Screen { background: $background; color: $text; }
    Footer { background: $surface; color: $text; }

    #masthead { height: 1; padding: 0 1; background: $surface; }
    #panes { height: 1fr; }
    #modules { width: 24; padding: 1 0 0 1; background: $surface; scrollbar-size-vertical: 1; }
    #reading { width: 1fr; }
    #middle { width: 1fr; }
    #detail { width: 1fr; border-left: solid $border; background: $background; }

    #filter { border: none; height: 1; margin-bottom: 1; padding: 0 1; background: $foreground 8%; color: $text; }
    #filter:focus { background: $primary 40%; }
    #blocks { height: 1fr; scrollbar-size-vertical: 1; }
    #blocks:focus, #modules:focus { background-tint: $foreground 0%; }

    #preview, #payload, #links, #authorship, #proof { padding: 0 1; }
    #detail VerticalScroll { scrollbar-size-vertical: 1; }

    #start { display: none; width: 1fr; padding: 3 4; }
    #start-text { height: auto; margin-bottom: 1; }
    #start Button { height: 1; min-width: 16; border: none; margin-bottom: 1; background: $foreground 14%; }
    #start Button:focus { background: $primary 45%; text-style: bold; }
    #start Button.-primary { background: $primary; color: $background; text-style: bold; }
    #start Button.-primary:focus { background: $foreground; color: $background; }
    #panes.-empty #reading { display: none; }
    #panes.-empty #start { display: block; }

    .-narrow #modules { width: 19; }
    .-narrow #reading { layout: vertical; }
    .-narrow #middle { height: 2fr; }
    .-narrow #detail { height: 3fr; border-left: none; border-top: solid $border; }
    """
    """Inline rather than a ``.tcss`` file, and for a packaging reason: hatchling drops non-Python files from a
    package directory unless they are named as artifacts, so a stylesheet in a wheel is one more thing that can
    ship missing. A stylesheet that failed to install would be a completely unstyled interface."""

    BINDINGS = [
        # The footer holds what the interface is for, in the order a session needs it. A key that acts on the block
        # being read is named under the block, and everything else is one press away in `?`. Eighteen keys in one line
        # were cut at the edge of the terminal, so the ones at the end did not exist.
        Binding("slash", "focus_filter", "filter"),
        Binding("s", "search", "search"),
        Binding("a", "add_files", "add files"),
        Binding("p", "select_brain", "brains"),
        Binding("comma", "settings", "settings"),
        Binding("question_mark", "help_panel", "keys"),
        Binding("q", "quit", "quit"),
        Binding("tab", "focus_next", "next pane", show=False),
        Binding("m", "focus_modules", "modules", show=False),
        Binding("i", "identify", "which brain is this", show=False),
        Binding("r", "reload", "read again", show=False),
        Binding("t", "toggle_view", "original or text", show=False),
        Binding("o", "open_external", "open the file", show=False),
        Binding("e", "export", "export the file", show=False),
        Binding("y", "copy_id", "copy block id", show=False),
        Binding("c", "classify", "classify", show=False),
        Binding("n", "next_page", "next page", show=False),
        Binding("b", "previous_page", "previous page", show=False),
        Binding("right_square_bracket", "next_pdf_page", "next PDF page", show=False),
        Binding("left_square_bracket", "previous_pdf_page", "previous PDF page", show=False),
    ]

    HORIZONTAL_BREAKPOINTS = [(0, "-narrow"), (100, "-wide")]
    """Below a hundred columns the list goes above the block instead of beside it. Side by side, the block was pushed
    past the edge of an eighty-column terminal, which is the width a terminal opens at."""

    def __init__(
        self,
        service: BrainService | None,
        *,
        brain: str,
        origin: str | None = None,
        name: str | None = None,
        project: str | None = None,
        config_file: str | None = None,
    ) -> None:
        """
        Build the browser over an already-resolved service, or over nothing yet.

        Args:
            service (BrainService | None): The service layer. ``None`` opens the selection screen instead of a
                brain, which is what ``vitruvio browse`` does when no layer named one: a picker is a better
                answer to "which brain did you mean" than an error naming five flags.
            brain (str): The brain's path, shown in the title.
            origin (str | None): Which layer of precedence selected that path -- flag, environment, file or state.
            name (str | None): Which of the project's named brains this is, when it is one.
            project (str | None): Which project it belongs to, when it belongs to a named one.
            config_file (str | None): That project's configuration file, so the picker can start where the
                session is rather than at whatever sorts first.

        Several layers can select a brain and only one of them is visible in the command that was typed, so a
        bare ``vitruvio browse`` opens *something* and the interface used to show only the path it landed on.
        That is the question the last four arguments exist to answer: a reader has to be able to tell one
        project's ``metrica-a`` from another's, because those are different brains and the path alone does not
        say which one you got.
        """
        super().__init__()
        install_theme(self)
        self.service = service
        self.brain = brain
        self.origin = origin
        # `brain_name` rather than `name`: Textual's App already has a read-only `name` property, and assigning to
        # it raises. A shadowed attribute on a framework base class is a collision that only shows up at runtime.
        self.brain_name = name
        self.project = project
        self.config_file = config_file
        self.kind: str = MODULES[0]
        self.rows: list[ProjectedRowResult] = []
        self.selected: ProjectedRowResult | None = None
        self.offset = 0
        self.filter: str | None = None
        self.pdf_page = 0
        self.normalized = False
        self.counts: dict[str, int] = {}
        self.catalog: dict[str, Any] = {"schemes": [], "unclassified": []}
        self.catalog_context: str | None = None
        self.catalog_rows: list[ProjectedRowResult] = []
        self._filter_timer: Any = None
        self._select_timer: Any = None
        self._land_timer: Any = None

    @property
    def opened(self) -> BrainService:
        """
        The service for the brain currently open.

        A property rather than the attribute itself because the attribute is now optional -- ``browse`` with no
        brain selected opens the picker instead of failing -- and every reader below runs only once something is
        open. Raising here rather than returning ``None`` keeps that assumption checkable: each caller is inside a
        worker that already reports its own failures, so the worst case is a notification rather than a crash.

        Returns:
            BrainService: The service.

        Raises:
            RuntimeError: If no brain is open. A bug in this module, not something a user can cause.
        """
        if self.service is None:
            raise RuntimeError("no brain is open yet")
        return self.service

    # --- Layout ---------------------------------------------------------------

    def compose(self) -> ComposeResult:
        """Lay out the three panes."""
        yield Static(id="masthead")
        with Horizontal(id="panes"):
            modules = ModuleTree("brain", id="modules")
            modules.show_root = False
            modules.show_guides = False
            modules.guide_depth = 2
            yield modules
            with Horizontal(id="reading"):
                with Vertical(id="middle"):
                    yield FilterInput(placeholder="/ to filter this list", id="filter")
                    yield BlockTable(id="blocks", cursor_type="row")
                with Vertical(id="detail"), TabbedContent(id="tabs"):
                    with TabPane("preview", id="tab-preview"), VerticalScroll():
                        yield Static(id="preview")
                    with TabPane("payload", id="tab-payload"), VerticalScroll():
                        yield Static(id="payload")
                    with TabPane("links", id="tab-links"), VerticalScroll():
                        yield Static(id="links")
                    with TabPane("authorship", id="tab-authorship"), VerticalScroll():
                        yield Static(id="authorship")
                    with TabPane("proof", id="tab-proof"), VerticalScroll():
                        yield Static(id="proof")
            with Vertical(id="start"):
                yield Static(Group(Text(empty.START, style="heading"), "", empty.START_BODY), id="start-text")
                yield Button("Add files", id="start-add", variant="primary")
                yield Button("Settings", id="start-settings")
        yield Footer(show_command_palette=False)

    def on_mount(self) -> None:
        """Install the house theme, then populate the module tree and load the first module."""
        self.title = "vitruvio"
        self._announce()
        table = self.query_one("#blocks", DataTable)
        # The blocks, not the sidebar. Browsing starts by reading what is in the module you opened on, so the
        # arrow keys should walk the evidence from the first keystroke. Focusing the tree instead -- which is what
        # composing it first made Textual do -- put the cursor in a five-item list of leaves where the arrows
        # appeared to do nothing at all.
        table.focus()
        if self.service is None:
            # Nothing was selected, so the first thing to do is ask. `call_after_refresh` rather than a direct
            # push: a screen pushed from `on_mount` is pushed before the app has a screen stack to put it on.
            self.call_after_refresh(self.action_select_brain)
            return
        self.load_modules()

    def _where(self) -> str:
        """
        Which brain this is, and which layer of precedence chose it, short enough to survive the header.

        The full path used to go here and the header truncated it -- which cut off the *end*, where the reason
        was. So the header carries the identifying short form and ``i`` carries the whole thing: a project brain
        by ``project/brain``, and an unnamed one by its parent directory and basename, because "brain" on its own
        is the name of every second brain on a machine and identifies nothing.

        The project is part of the short form rather than part of the detail, because two projects holding a
        ``metrica-a`` each is the normal case this interface now has to survive: ``eticompass/metrica-a`` and
        ``eticompass-v2/metrica-a`` are told apart by exactly the half that used to be dropped.

        Returns:
            str: e.g. ``facultad/analisis-numerico by flag``, or ``(no brain open)``.
        """
        from pathlib import Path

        if self.service is None:
            return "(no brain open -- p to choose one)"

        path = Path(self.brain)
        if self.project:
            # Whenever the project is known, not only when the brain has a name inside it. A single-brain project
            # declares its brain in `[brain].path` and never names it, so requiring both dropped the project from
            # the header of exactly the brain whose own label -- `brain` -- identifies nothing on its own.
            label = f"{self.project}/{self.brain_name or path.name}"
        else:
            label = self.brain_name or (f"{path.parent.name}/{path.name}" if path.parent.name else path.name)
        return f"{label} by {self.origin}" if self.origin else label

    def _announce(self, reading: str = "") -> None:
        """
        Say which brain is open, and how much of what is on screen.

        Args:
            reading (str): The module or folder, and how many of its rows are shown.
        """
        where = self._where()
        self.sub_title = f"{where}    {reading}" if reading else where
        label, _, origin = where.partition(" by ") if self.service is not None else (where, "", "")
        self.query_one("#masthead", Static).update(
            Text.assemble(
                ("vitruvio  ", "muted"),
                (label, "heading"),
                (f"  by {origin}" if origin else "", "muted"),
                (f"    {reading}" if reading else "", "value"),
            )
        )

    # --- Loading --------------------------------------------------------------

    @work(thread=True, exclusive=True, group="modules")
    def load_modules(self) -> None:
        """Read the brain's anatomy and fill the tree."""
        try:
            info = self.opened.info()
            catalog = self.opened.catalog_tree()
        except Exception as error:  # a brain that cannot be opened is a message, not a traceback
            self.call_from_thread(self.notify, str(error), severity="error", timeout=10)
            return
        counts = {entry["memory_type"]: entry["block_count"] for entry in info["modules"]}
        self.call_from_thread(self._fill_tree, counts, catalog)

    def _fill_tree(self, counts: dict[str, int], catalog: dict[str, Any]) -> None:
        """
        Rebuild the module tree.

        Every module is listed, installed or not: a module absent from a selectively pulled brain is a fact
        about this brain, and a tree that showed only what is present would make it invisible.

        Args:
            counts (dict[str, int]): Block count per installed module.
        """
        self.counts = counts
        tree = self.query_one("#modules", Tree)
        tree.clear()
        self.catalog = catalog
        tree.root.expand()
        memory = tree.root.add(Text("memory", style="heading"), expand=True)
        for name in MODULES:
            held = counts.get(name)
            # A module that is not installed is listed with a dash rather than a sentence: the sidebar is 22
            # cells wide, and "(not installed)" was truncated to "(not instal" in every terminal narrower than
            # a laptop's. The absence still has to be visible, so it is a mark rather than prose.
            label = Text.assemble(
                (name, name if held else "muted"),
                (f"  {held}", "count") if held else ("  -", "muted"),
            )
            memory.add_leaf(label, data=name)

        nothing = not sum(counts.values())
        self.query_one("#panes").set_class(nothing, "-empty")
        if nothing:
            self.rows, self.selected = [], None
            self._announce()
            self.query_one("#start-add", Button).focus()
            return
        if self.query_one("#start").has_focus_within:
            self.query_one("#blocks", DataTable).focus()

        schemes = catalog.get("schemes") or ()
        if not schemes:
            # With no scheme declared, "unclassified" is the canonical module under another name.
            self.load_rows()
            return
        catalog_branch = tree.root.add(Text("catalog", style="heading"), expand=True)
        for scheme in schemes:
            suffix = "exclusive" if scheme.get("exclusive") else "multi"
            scheme_branch = catalog_branch.add(
                Text.assemble((str(scheme.get("name")), "semantic"), (f"  {suffix}", "muted")), expand=True
            )
            for node in scheme.get("roots") or ():
                self._add_catalog_node(scheme_branch, node)
        unclassified = catalog.get("unclassified") or ()
        if unclassified:
            loose = catalog_branch.add(
                Text.assemble(("unclassified", "warn"), (f"  {len(unclassified)}", "count")),
                data={"type": "catalog-class", "label": "unclassified", "rows": list(unclassified)},
            )
            for source in unclassified:
                loose.add_leaf(
                    Text(str(source.get("title") or source.get("block_id")), style="canonical"),
                    data={"type": "catalog-source", "row": source},
                )
        self.load_rows()

    def _add_catalog_node(self, parent: Any, node: dict[str, Any]) -> None:
        """Recursively add one catalog class and the sources placed directly in it."""
        label = Text.assemble(
            (str(node.get("label") or UNNAMED), "semantic"),
            (f"  {node.get('effective_source_count', 0)}", "count"),
        )
        branch = parent.add(
            label,
            data={
                "type": "catalog-class",
                "label": str(node.get("reference") or node.get("label")),
                "rows": list(node.get("effective_sources") or ()),
            },
        )
        for source in node.get("direct_sources") or ():
            branch.add_leaf(
                Text(str(source.get("title") or source.get("block_id")), style="canonical"),
                data={"type": "catalog-source", "row": source},
            )
        for child in node.get("children") or ():
            self._add_catalog_node(branch, child)

    @work(thread=True, exclusive=True, group="rows")
    def load_rows(self) -> None:
        """Read a page of the selected module."""
        try:
            result = self.opened.blocks(self.kind, limit=PAGE, offset=self.offset, contains=self.filter)
        except Exception as error:
            self.call_from_thread(self.notify, str(error), severity="error", timeout=10)
            return
        self.call_from_thread(self._fill_rows, result)

    def _fill_rows(self, result: dict[str, Any]) -> None:
        """
        Fill the middle pane.

        Args:
            result (dict[str, Any]): What ``service.blocks`` produced.
        """
        self.rows = list(result["rows"])
        # The read ran in a thread and lands here through call_from_thread; by then the app may be shutting down,
        # or a modal may hold the screen. Filling nothing is the right answer in both cases.
        if not self.is_running:
            return
        try:
            table = self.query_one("#blocks", DataTable)
        except NoMatches:
            return
        self._draw_rows(table)
        noun = "block" if result["matched"] == 1 else "blocks"
        shown = f"{result['matched']} {noun}"
        if len(self.rows) < result["matched"]:
            shown = f"{self.offset + 1} to {self.offset + len(self.rows)} of {shown}"
        location = self.catalog_context or self.kind
        self._announce(f"{location}, {shown}")
        if not self.rows:
            self._show_nothing(result)
            return
        table.move_cursor(row=0)
        self.select(self.rows[0])

    def _show_nothing(self, result: dict[str, Any]) -> None:
        """
        Say why the list is empty, and clear what described the block that was there before.

        Args:
            result (dict[str, Any]): The empty page.
        """
        self.selected = None
        if self.filter:
            held = int(result.get("block_count") or self.counts.get(self.kind, 0))
            self._set("preview", empty.filtered(self.filter, held))
        else:
            self._set("preview", empty.module(self.kind, self.kind in self.counts))
        for tab in ("payload", "links", "authorship", "proof"):
            self._set(tab, render.empty("No block is selected."))

    def _columns(self, width: int) -> list[tuple[str, int]]:
        """
        The columns that fit, most useful first, with the title taking what is left.

        A title is how a person recognises a block. It used to come after an identity nobody reads and lose its end to
        a horizontal scrollbar, so now the others give way: who made it and its identity are in the detail pane too.

        Args:
            width (int): Cells the table has.

        Returns:
            list[tuple[str, int]]: Label and width.
        """
        room = width - 1  # the scrollbar
        columns = [("type", 16)] if room >= 44 else []
        if room >= 84:
            columns.append(("creator", 32))
        if room >= 110:
            columns.append(("block", 19))
        taken = sum(size + 2 for _, size in columns)
        return [("title", max(12, room - taken - 2)), *columns]

    def fit_rows(self) -> None:
        """Lay the rows out again when the table's width changed, keeping the cursor where it was."""
        table = self.query_one("#blocks", BlockTable)
        if self.rows and self._columns(table.size.width) != table.laid_out:
            row = table.cursor_row
            self._draw_rows(table)
            table.move_cursor(row=row)

    def _draw_rows(self, table: DataTable[Any]) -> None:
        """
        Put the current rows in the table.

        Args:
            table (DataTable[Any]): The block list.
        """
        columns = self._columns(table.size.width)
        if isinstance(table, BlockTable):
            table.laid_out = columns
        table.clear(columns=True)
        for label, width in columns:
            table.add_column(label, width=width)
        for row in self.rows:
            # Every interpreted cell comes from `BrowseRowView`, which is also what the CLI table reads. The type
            # column's fall-through to the content a derived block names used to live here alone: a semantic block
            # whose datum is a 2 MB diagram has a media type the same way a canonical PDF does, and a blank column
            # said otherwise. It is the shared rule now rather than this table's private one.
            view = BrowseRowView(row)
            actor, verified = render.creator(row.get("authorship"))
            title = Text()
            if view.state:
                title.append(f"{view.state.upper()}  ", style="bad" if view.state == "unreadable" else "flag")
            title.append(view.title, style="muted" if view.state == "superseded" else "value")
            title.no_wrap, title.overflow = True, "ellipsis"
            cells = {
                "title": title,
                "type": Text(view.media_label, no_wrap=True, overflow="ellipsis"),
                "creator": Text.assemble(actor, " ", verified, no_wrap=True, overflow="ellipsis"),
                "block": render.digest(row.get("block_id")),
            }
            table.add_row(*(cells[label] for label, _ in columns), key=row["block_id"])

    def select(self, row: ProjectedRowResult) -> None:
        """
        Make a row the selected block and load its detail.

        Markup opens on its extracted text rather than on its source, when it has one. An HTML page's source is
        the wrapper and its text is the content; a reader who wants the tags presses ``t``. Everything else
        opens on its bytes, which for a PDF or an image is the only view a terminal can draw.

        Args:
            row (ProjectedRowResult): The row.
        """
        self.selected = row
        self.pdf_page = 0
        view: RowContentResult | dict[str, str] = row.get("normalized_view") or {}
        self.normalized = render.media.prefers_text(str(row.get("media_type", ""))) and bool(view.get("blob"))
        self._set("preview", render.empty("reading..."))
        # Debounced, for the same reason the filter is: holding an arrow key crosses a row every few dozen
        # milliseconds, and each one read and laid out a block nobody was going to look at. The worker below is
        # exclusive, so the reads were already cancelled -- but a thread is cancelled by flag and runs on until
        # it checks, so the stale reads still happened. Now they mostly never start.
        if self._select_timer is not None:
            self._select_timer.stop()
        self._select_timer = self.set_timer(0.12, lambda: self._load_selected(row))

    def _load_selected(self, row: ProjectedRowResult) -> None:
        """
        The debounce firing: read the row that was still selected when the cursor stopped.

        Not while the application is shutting down. An app-level timer outlives the screens -- Textual prunes
        those first and closes its own message pump last -- so a ``q`` pressed within the debounce started a
        worker against a DOM that no longer had a preview pane, and the worker's failure was the exit's.

        Args:
            row (ProjectedRowResult): The row that armed the timer.
        """
        self._select_timer = None
        if self.selected is row and self.is_running:
            self.load_detail(row)

    @work(thread=True, exclusive=True, group="detail")
    def load_detail(self, row: ProjectedRowResult) -> None:
        """
        Read everything the right-hand pane shows about one block.

        The four tabs are loaded together rather than on demand. Each is one service call against a block
        already in the store, and loading them lazily would mean a visible pause every time somebody pressed
        a tab -- which is most of what browsing *is*.

        Nothing is painted for a row that is no longer the selection. The worker is exclusive, so a newer
        selection cancels this one, but a thread worker is cancelled by flag and runs on until it checks -- and
        the paint it was about to do would land over the newer row's "reading...". Each paint is guarded rather
        than the whole read, because the alternative is a preview of the wrong block.

        Args:
            row (ProjectedRowResult): The selected row.
        """
        width = max(20, self.query_one("#preview", Static).size.width or 80)
        for _ in range(2):
            try:
                self._read_detail(row, width=width)
                return
            except StaleBrainError:
                # A write landed while the five reads were running, so the panes just painted describe two
                # compositions. Reading again is the remedy, but the retry can collide too, and an exception out
                # of a thread worker takes the application down -- so the second collision is reported instead.
                continue
        self.call_from_thread(
            self.notify,
            "the brain kept changing while reading this block; select it again",
            severity="warning",
        )

    def _read_detail(self, row: ProjectedRowResult, *, width: int) -> None:
        """
        Paint the preview and the four tabs from one composition.

        Args:
            row (ProjectedRowResult): The selected row.
            width (int): The preview pane's width in cells.

        Raises:
            StaleBrainError: A write replaced the composition while the reads ran.
        """
        with self.opened.pinned():
            try:
                preview = self._preview(row, width=width)
            except Exception as error:
                # A worker that raises takes the whole application down -- Textual re-raises `WorkerFailed` and
                # the interface is gone. That happened over one canonical block whose bytes were not the image
                # its media type claimed: a decoder exception four calls deep ended the session. Every pane
                # below already reports its own failure, and the preview draws arbitrary registered bytes, so it
                # is the one most able to meet something unexpected. It reports too.
                preview = Text(f"{type(error).__name__}: {error}", style="bad")
            if self.selected is not row:
                return
            self.call_from_thread(self._set, "preview", preview)
            self._load_tabs(row)

    def _load_tabs(self, row: ProjectedRowResult) -> None:
        """
        The payload, links, authorship and proof tabs, read in that order on the detail worker's thread.

        Args:
            row (ProjectedRowResult): The selected row. Each tab is painted only while this is still the selection;
                the first one that finds the selection moved ends the read.
        """
        identity = row["block_id"]
        tabs: tuple[tuple[str, Callable[[], RenderableType | list[RenderableType]]], ...] = (
            (
                "payload",
                lambda: [
                    render.media.describe(row),
                    Text(""),
                    render.payload(self.opened.resolve(identity)["payload"]),
                ],
            ),
            ("links", lambda: render.records(self.opened.related(identity))),
            ("authorship", lambda: render.authorship(row.get("authorship"))),
            ("proof", lambda: self._proof(identity, row["memory_type"])),
        )
        for target, read in tabs:
            try:
                view = read()
            except Exception as error:
                view = Text(str(error), style="bad")
            if self.selected is not row:
                return
            self.call_from_thread(self._set, target, view)

    def _proof(self, identity: str, memory_type: str) -> RenderableType:
        """
        The proof tab: the block's Merkle inclusion proof, already checked against the module root.

        Args:
            identity (str): The block identity.
            memory_type (str): The module it is proven in.

        Returns:
            RenderableType: The label-and-value block.
        """
        proof = self.opened.prove(identity, memory_type)
        return render.fields(
            [
                ("root", render.digest(proof["root"], full=True)),
                ("leaf index", f"{proof['leaf_index']} of {proof['tree_size']}"),
                ("audit path", f"{len(proof['audit_path'])} hashes"),
                ("verified", render.verdict(proof["verified"], no="NO")),
            ]
        )

    def _preview(self, row: ProjectedRowResult, *, width: int) -> RenderableType:
        """
        What to show in the preview tab.

        Args:
            row (ProjectedRowResult): The selected row.
            width (int): Cells available, for the drawings.

        Returns:
            RenderableType: The rendering.
        """
        from rich.console import Group

        head = self._head(row)
        if not row.get("resolvable", True):
            return Group(head, "", Text(str(row.get("detail", "not resolvable")), style="bad"))

        view: RowContentResult | dict[str, str] = row.get("normalized_view") or {}
        if self.normalized and view.get("blob"):
            try:
                data = self.opened.content(str(view["blob"]))
            except Exception as error:
                return Group(head, "", Text(str(error), style="bad"))
            shown = render.media.preview(
                data,
                str(view.get("media_type", "text/plain")),
                width=width,
                limit=render.media.PREVIEW_TEXT_BYTES,
                max_lines=render.media.PREVIEW_TEXT_LINES,
                hint=self._keys(row, normalized=True),
            )
            return Group(head, "", shown)

        if blob := row.get("blob"):
            return self._blob_preview(row, str(blob), head=head, width=width)

        if content := row.get("content"):
            return self._content_preview(row, content, head=head, width=width)

        return Group(head, "", self._reading(row))

    def _head(self, row: ProjectedRowResult) -> RenderableType:
        """
        What the block is called and one line about it, above the block itself.

        The identity, the content addresses and the rest are in the payload tab. Above the preview they filled the
        pane, and the thing being previewed started below the fold.

        Args:
            row (ProjectedRowResult): The selected row.

        Returns:
            RenderableType: The heading.
        """
        from rich.console import Group

        view = BrowseRowView(row)
        content: RowContentResult | dict[str, str] = row.get("content") or {}
        size = view.size if view.size is not None else content.get("size")
        actor, verified = render.creator(row.get("authorship"))
        facts = [
            view.media_label,
            str(content.get("media_type") or "") if content.get("media_type") != view.media_label else "",
            readable_size(size) if isinstance(size, int) else "",
            "" if verified.plain == "not applicable" else f"by {actor.plain}, {verified.plain}",
            str(row.get("occurred_at") or ""),
            f"about {row['subject']}" if row.get("subject") else "",
            ", ".join(str(tag) for tag in row.get("tags") or ()),
        ]
        lines: list[RenderableType] = [
            Text(view.title, style="heading"),
            Text(" · ".join(fact for fact in facts if fact), style="muted"),
        ]
        if view.state == "superseded":
            lines.insert(0, Text(f"SUPERSEDED by {render.short(row['superseded_by'])}", style="flag"))
        elif view.state in ("drop record", "removal record"):
            lines.insert(0, Text(view.state.upper() + " · provenance history", style="flag"))
        return Group(*lines)

    def _blob_preview(self, row: BrowseRowResult, blob: str, *, head: RenderableType, width: int) -> RenderableType:
        """
        A canonical block's bytes, drawn. The block *is* its bytes, so they are the whole preview.

        Args:
            row (ProjectedRowResult): The selected row.
            blob (str): The content address.
            head (RenderableType): The metadata block above the drawing.
            width (int): Cells available.

        Returns:
            RenderableType: The rendering, with the keys that act on it named underneath: text carries them in
            its own footer beside whatever was cut, a PDF names its page instead, and a drawing gets them as a
            line of their own.
        """
        from rich.console import Group

        media_type = str(row.get("media_type", "application/octet-stream"))
        try:
            data = self.opened.content(blob)
        except Exception as error:
            return Group(head, "", Text(str(error), style="bad"))
        keys = self._keys(row, normalized=False)
        body = render.media.preview(
            data,
            media_type,
            width=width,
            page=self.pdf_page,
            limit=render.media.PREVIEW_TEXT_BYTES,
            max_lines=render.media.PREVIEW_TEXT_LINES,
            hint=keys,
        )
        hint = None
        if render.media.is_pdf(media_type):
            pages = render.media.pdf_pages(data)
            hint = Text(f"page {self.pdf_page + 1} of {pages}   [ ] to turn", style="muted")
        elif not render.media.is_text(media_type):
            hint = Text(keys, style="muted")
        return Group(head, "", body, *(("", hint) if hint is not None else ()))

    def _content_preview(
        self, row: BrowseRowResult, content: RowContentResult, *, head: RenderableType, width: int
    ) -> RenderableType:
        """
        A derived block that names bytes shows both halves, text first.

        The text is what the block claims *about* the bytes and is the only part a query can reach, so reading
        it before the drawing keeps the preview in the same order retrieval sees the block in.

        Args:
            row (ProjectedRowResult): The selected row.
            content (dict[str, Any]): The reference the block names: ``blob``, ``media_type``, ``size``.
            head (RenderableType): The metadata block above the text.
            width (int): Cells available.

        Returns:
            RenderableType: The rendering.
        """
        from rich.console import Group

        media_type = str(content.get("media_type", "application/octet-stream"))
        try:
            data = self.opened.content(str(content["blob"]))
        except Exception as error:
            # A block may legitimately name bytes this brain does not hold -- a selective install -- and it is
            # still fully readable without them. The missing datum is reported under the text, not instead of it.
            return Group(head, "", self._reading(row), "", Text(str(error), style="bad"))
        parts: list[RenderableType] = [head, "", self._reading(row), ""]
        parts.append(
            render.media.preview(
                data,
                media_type,
                width=width,
                page=self.pdf_page,
                limit=render.media.PREVIEW_TEXT_BYTES,
                max_lines=render.media.PREVIEW_TEXT_LINES,
                hint="o open, e export",
            )
        )
        if render.media.is_pdf(media_type):
            pages = render.media.pdf_pages(data)
            parts += ["", Text(f"page {self.pdf_page + 1} of {pages}   [ ] to turn", style="muted")]
        return Group(*parts)

    def _keys(self, row: BrowseRowResult, *, normalized: bool) -> str:
        """
        The keys that act on what the preview is showing, as the line under it names them.

        Args:
            row (ProjectedRowResult): The selected row.
            normalized (bool): Whether the pane is showing the normalized view rather than the bytes.

        Returns:
            str: ``t`` first when it has somewhere to go -- back to the bytes, or on to the text view the row
            names -- then ``o`` and ``e``, which every row with bytes answers.
        """
        keys: list[str] = []
        if normalized:
            keys.append("t original bytes")
        elif (row.get("normalized_view") or {"blob": ""})["blob"]:
            keys.append("t text view")
        keys += ["o open", "e export"]
        return ", ".join(keys)

    def _reading(self, row: BrowseRowResult) -> RenderableType:
        """
        The reading view of a block that names no bytes.

        A derived block's text is the block: an episode's summary, a definition's statement, a procedure's
        goal. Shown as prose here and as the document in the payload tab, because both questions get asked.

        Args:
            row (ProjectedRowResult): The selected row.

        Returns:
            RenderableType: The rendering.
        """
        from rich.console import Group
        from rich.markdown import Markdown

        try:
            payload = self.opened.resolve(row["block_id"])["payload"]
        except Exception as error:
            return Text(str(error), style="bad")

        fields = READING_FIELDS.get(str(row.get("memory_type")), ())
        parts: list[RenderableType] = []
        for name in fields:
            value = payload.get(name)
            # The title above is the block's own label, so printing the label again under it says nothing.
            if isinstance(value, str) and value.strip() and value.strip() != row.get("title"):
                parts += [Markdown(value.strip()), ""]
        if steps := payload.get("steps"):
            parts.append(
                render.lines(
                    (f"{position}. {step.get('action', '')}" for position, step in enumerate(steps, start=1)),
                )
            )
        if not parts:
            parts = [render.payload(payload)]
        return Group(*parts)

    def _set(self, target: str, renderable: RenderableType | list[RenderableType]) -> None:
        """
        Put a renderable into one of the detail panes.

        A list is grouped first. The shared renderers return a *sequence* of renderables -- a heading, a blank
        line, a table -- because ``Console.print`` takes them one at a time, and a widget takes exactly one:
        handing the list straight to ``Static.update`` renders the words "unable to display 'list' type", which
        is what this used to do in the links tab.

        Args:
            target (str): The widget id, without the ``#``.
            renderable (RenderableType | list[RenderableType]): What to show.
        """
        from rich.console import Group

        content = Group(*renderable) if isinstance(renderable, list) else renderable
        self.query_one(f"#{target}", Static).update(content)

    # --- Events ---------------------------------------------------------------

    @on(Tree.NodeHighlighted, "#modules")
    def _module_highlighted(self, event: Tree.NodeHighlighted[Any]) -> None:
        """Switch modules as the sidebar cursor moves, rather than waiting to be told twice.

        Moving onto a module is unambiguous about what the reader wants to see, and requiring enter as well meant
        the middle pane sat showing the previous module while the highlight said otherwise.
        """
        self._navigate(event.node.data)

    @on(Tree.NodeSelected, "#modules")
    def _module_chosen(self, event: Tree.NodeSelected[Any]) -> None:
        """On enter, switch if the highlight has not already, then move into the blocks.

        Enter on a module means "show me this one", and the answer to that is in the next pane -- so the cursor
        goes there. Leaving it in the tree is what made a selected module look like a module that did nothing.
        """
        self._navigate(event.node.data)
        self.query_one("#blocks", DataTable).focus()

    def _navigate(self, data: Any) -> None:
        """Open a memory module, catalog folder, or canonical source from the shared tree."""
        if isinstance(data, str):
            self._switch(data)
            return
        if not isinstance(data, dict):
            return
        if data.get("type") == "catalog-class":
            self._show_catalog(str(data.get("label") or "catalog"), list(data.get("rows") or ()))
        elif data.get("type") == "catalog-source" and isinstance(data.get("row"), dict):
            row = data["row"]
            self._show_catalog(str(row.get("title") or "catalog source"), [row])

    def _show_catalog(self, label: str, rows: list[ProjectedRowResult]) -> None:
        """Fill the middle pane from an already-resolved virtual catalog folder."""
        self.kind = "canonical"
        self.offset = 0
        self.catalog_context = f"catalog/{label}"
        self.catalog_rows = rows
        self._fill_catalog_rows()

    def _fill_catalog_rows(self) -> None:
        from vitruvio.runtime import browse as browsing

        rows = [row for row in self.catalog_rows if not self.filter or browsing.matches(row, self.filter)]
        self._fill_rows(
            {
                "rows": rows,
                "matched": len(rows),
                "block_count": len(self.catalog_rows),
            }
        )

    def _switch(self, name: object) -> None:
        """
        Open a module, if it is one and not the one already open.

        Args:
            name (object): A tree node's data, which is a memory type for a module and ``None`` for the root.
        """
        if not isinstance(name, str) or (name == self.kind and self.catalog_context is None):
            return
        self.kind = name
        self.catalog_context = None
        self.catalog_rows = []
        self.offset = 0
        self.load_rows()

    def action_classify(self) -> None:
        """Add the selected canonical source to existing catalog classes."""
        source = self.selected
        if source is None or source.get("memory_type") != "canonical":
            self.notify("classification is available on a canonical source", severity="warning")
            return
        classes: list[dict[str, Any]] = []
        source_id = source["block_id"]
        existing_by_scheme: dict[str, set[str]] = {}
        for scheme in self.catalog.get("schemes") or ():
            for item in scheme.get("classes") or ():
                selected = any(row.get("block_id") == source_id for row in item.get("direct_sources") or ())
                if selected:
                    existing_by_scheme.setdefault(str(scheme["name"]), set()).add(str(item["reference"]))
        for scheme in self.catalog.get("schemes") or ():
            name = str(scheme["name"])
            has_exclusive = bool(scheme.get("exclusive") and existing_by_scheme.get(name))
            for item in scheme.get("classes") or ():
                reference = str(item["reference"])
                selected = reference in existing_by_scheme.get(name, set())
                classes.append(
                    {
                        "scheme": name,
                        "label": item["label"],
                        "reference": reference,
                        "exclusive": bool(scheme.get("exclusive")),
                        "selected": selected,
                        "disabled": selected or (has_exclusive and not selected),
                    }
                )
        if not classes:
            self.notify(
                "the catalog has no classes; declare them with `vitruvio catalog class` first",
                severity="warning",
                timeout=10,
            )
            return
        self.push_screen(
            ClassificationScreen(source, classes),
            lambda selected: self._classes_selected(source_id, classes, selected),
        )

    def _classes_selected(self, source: str, classes: list[dict[str, Any]], selected: list[str] | None) -> None:
        """Continue classification only for newly selected placements."""
        if selected is None:
            return
        existing = {str(item["reference"]) for item in classes if item.get("selected")}
        additions = sorted(set(selected) - existing)
        if not additions:
            self.notify("no new catalog placements selected")
            return
        self.prepare_classification(PendingClassification(source, tuple(additions)))

    @work(thread=True, exclusive=True, group="classification")
    def prepare_classification(self, pending: PendingClassification) -> None:
        """Resolve governance and eligible agent keys before a catalog write."""
        try:
            eligible = signers(self.opened, ("commit",))
            if eligible is None:
                self._write_classification(pending)
                return
        except Exception as error:
            self.call_from_thread(self.notify, str(error), severity="error", timeout=10)
            return
        if not eligible:
            self.call_from_thread(
                self.notify,
                "this governed brain has no active commit-scoped key in ssh-agent; nothing was changed",
                severity="error",
                timeout=12,
            )
            return
        self.call_from_thread(self._choose_signing_key, pending, eligible)

    def _choose_signing_key(self, pending: PendingClassification, keys: list[dict[str, Any]]) -> None:
        """Ask which eligible key should sign before the catalog commit exists."""

        def selected(key: str | None) -> None:
            if key is not None:
                self.apply_classification(PendingClassification(pending.source, pending.classes, key))

        self.push_screen(SigningKeyScreen(keys), selected)

    @work(thread=True, exclusive=True, group="classification")
    def apply_classification(self, pending: PendingClassification) -> None:
        """Apply and sign a governed classification after the user chose its key."""
        self._write_classification(pending)

    def _write_classification(self, pending: PendingClassification) -> None:
        """Validate, commit, optionally sign, and report the one post-commit failure honestly."""
        manifest = {
            "schema": "vitruvio.catalog/v1",
            "placements": [{"source": pending.source, "classes": list(pending.classes)}],
        }
        try:
            checked = self.opened.catalog_apply(manifest, dry_run=True)
            if not checked["clean"]:
                problems = [
                    issue.get("message", "catalog declaration rejected")
                    for verdict in checked["verdicts"]
                    for issue in verdict.get("issues", [])
                ]
                self.call_from_thread(
                    self.notify,
                    "; ".join(problems) or "catalog declaration rejected",
                    severity="error",
                    timeout=12,
                )
                return
            applied = self.opened.catalog_apply(manifest)
        except Exception as error:
            self.call_from_thread(self.notify, str(error), severity="error", timeout=12)
            return
        snapshot = str(applied["snapshot"])
        if pending.key is not None:
            try:
                self.opened.auth_sign(pending.key, snapshot=snapshot)
            except Exception as error:
                self.call_from_thread(
                    self.notify,
                    f"catalog committed as {render.short(snapshot)} but signing failed: {error}. "
                    f"Recover with `vitruvio auth sign {pending.key} --snapshot {snapshot}`",
                    severity="error",
                    timeout=20,
                )
                self.call_from_thread(self.load_modules)
                return
        self.call_from_thread(
            self.notify,
            f"classified in {', '.join(pending.classes)}" + (f" and signed with {pending.key}" if pending.key else ""),
            severity="information",
            timeout=8,
        )
        self.call_from_thread(self.load_modules)

    @on(DataTable.RowHighlighted, "#blocks")
    def _row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        """Follow the cursor: the highlighted row is the selected block."""
        # Textual lets the cursor go to row -1 on an empty table (up, page down, ctrl+end), and when rows arrive
        # it reports that row first, with no key, before the real one. There is nothing to follow there. Tested on
        # the row rather than the key because Textual types the key as never None.
        if event.cursor_row < 0 or event.cursor_row != event.data_table.cursor_row:
            # The second is a report about a table that has been drawn again since.
            return
        key = event.row_key.value
        for row in self.rows:
            if row["block_id"] == key:
                if self.selected is None or self.selected["block_id"] != key:
                    self.select(row)
                return

    @on(Input.Changed, "#filter")
    def _filter_changed(self, event: Input.Changed) -> None:
        """Debounce typing so a remote store is not reopened for every intermediate prefix."""
        self.filter = event.value or None
        self.offset = 0
        if self._filter_timer is not None:
            self._filter_timer.stop()
        self._filter_timer = self.set_timer(0.15, self._apply_filter)

    def _apply_filter(self) -> None:
        """Apply only the most recent filter after the short typing pause."""
        self._filter_timer = None
        if self.catalog_context:
            self._fill_catalog_rows()
        else:
            self.load_rows()

    @on(Input.Submitted, "#filter")
    def _filter_submitted(self) -> None:
        """Hand the cursor back to the rows, which is where the reading happens."""
        if self._filter_timer is not None:
            self._filter_timer.stop()
            self._apply_filter()
        self.query_one("#blocks", DataTable).focus()

    # --- Actions --------------------------------------------------------------

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """
        Offer a key only where it does something.

        The bindings are the application's, so without this they also fired inside every screen on top of it: ``s`` on
        a search result opened a second search, and ``q`` in the middle of setup threw the answers away.
        """
        if action not in {binding.action for binding in self.BINDINGS if isinstance(binding, Binding)} - {"focus_next"}:
            return True
        if len(self.screen_stack) > 1:
            return False
        return self.service is not None or action in {"select_brain", "help_panel", "quit"}

    def get_system_commands(self, screen: Screen[Any]) -> Iterable[SystemCommand]:
        """The command palette: the same actions, for somebody who does not know the key."""
        # The palette is on the stack by the time it asks, so what matters is the screen it was opened over.
        if screen is self.screen_stack[0]:
            yield SystemCommand("New brain", "Create a brain and choose its models", self.action_new_brain)
            yield SystemCommand("Open another brain", "Choose a project and a brain", self.action_select_brain)
            if self.service is not None:
                yield SystemCommand("Add files", "Copy files into this brain", self.action_add_files)
                yield SystemCommand("Search", "Ask this brain a question", self.action_search)
                yield SystemCommand("Settings", "Models, recordings, rules and search", self.action_settings)
                yield SystemCommand("Which brain is this", "Its path, version and writer", self.action_identify)
        yield SystemCommand("Keys", "Show every key", self.action_help_panel)
        yield SystemCommand("Quit", "Leave vitruvio", self.action_quit)

    @on(Button.Pressed, "#start-add")
    def action_add_files(self) -> None:
        """Add files to this brain, then show them."""
        from vitruvio.cli.tui.add import AddScreen

        def done(changed: bool | None) -> None:
            if changed:
                self._switch("canonical")
                self.load_modules()

        self.push_screen(AddScreen(self.opened, self._where().partition(" by ")[0]), done)

    @on(Button.Pressed, "#start-settings")
    def action_settings(self) -> None:
        """Change what this project searches with, and open the brain again so it applies."""
        from vitruvio.cli.tui.setup import SetupScreen

        if self.config_file is None:
            self.notify("This brain has no vitruvio.toml, so there are no settings to change.", severity="warning")
            return
        config_file = Path(self.config_file)

        def done(outcome: Outcome | None) -> None:
            if outcome is not None:
                # By its path when the file has no name for it: this project may have a brain of its own to open.
                self.retarget(config_file, self.brain_name or self.brain)

        self.push_screen(SetupScreen(config_file=config_file, layout=Path(self.brain), settings=True), done)

    def action_new_brain(self) -> None:
        """Create a brain, and open it."""
        from vitruvio.cli.tui.setup import SetupScreen

        def done(outcome: Outcome | None) -> None:
            if outcome is not None and outcome.open:
                self.retarget(outcome.config_file, outcome.brain or str(outcome.layout))
            elif self.service is None:
                self.exit()

        self.push_screen(SetupScreen(config_file=Path(self.config_file) if self.config_file else None), done)

    def action_focus_filter(self) -> None:
        """Focus the filter box."""
        self.query_one("#filter", Input).focus()

    def action_focus_modules(self) -> None:
        """Focus the module sidebar, from wherever the cursor is."""
        self.query_one("#modules", ModuleTree).focus_current_module()

    def action_select_brain(self) -> None:
        """Choose which project, and which brain in it, to read.

        The interface used to be about whichever brain the command line resolved, and changing that meant quitting
        and running `vitruvio browse` again with different flags. That is untenable once a person keeps a project
        per subject or per client: reading across two of them is the normal case, not an exotic one.
        """
        self.browse_catalogue()

    @work(thread=True, exclusive=True, group="catalogue")
    def browse_catalogue(self) -> None:
        """Read every openable project off disk, then show the picker.

        On a worker because it reads a `vitruvio.toml` per project and checks a layout per brain. Small work, but
        it is filesystem work, and the event loop is not where filesystem work goes.
        """
        from pathlib import Path

        from vitruvio.cli.tui.selection import catalogue

        try:
            entries = catalogue(Path(self.config_file) if self.config_file else None)
        except Exception as error:
            self.call_from_thread(self.notify, str(error), severity="error", timeout=10)
            return
        self.call_from_thread(self._ask, entries)

    def _ask(self, entries: list[dict[str, Any]]) -> None:
        """
        Push the picker.

        Args:
            entries (list[dict[str, Any]]): The catalogue.
        """
        if self.service is None and not any(brain["present"] for entry in entries for brain in entry["brains"]):
            # A list of nothing is not a question. The only useful thing left is to make one.
            self.action_new_brain()
            return
        self.push_screen(
            SelectionScreen(entries, config_file=self.config_file, open_brain=self.brain or None),
            self._selected,
        )

    def _selected(self, choice: Choice | None) -> None:
        """
        Act on what the picker returned.

        Args:
            choice (Choice | None): The project's configuration file and the brain's
                name, ``"new"`` to make one, or ``None`` when the screen was dismissed without choosing.
        """
        if choice is None:
            if self.service is None:
                # Dismissing the picker that opened *instead of* a brain leaves nothing to look at, so the only
                # honest thing to do is leave -- an empty interface would read as a brain that failed to load.
                self.exit()
            return
        if choice == "new":
            self.action_new_brain()
            return
        config_file, brain = choice
        self.retarget(config_file, brain)

    @work(thread=True, exclusive=True, group="retarget")
    def retarget(self, config_file: Path, brain: str | None) -> None:
        """
        Point the whole interface at another brain.

        Resolution goes through the kernel rather than through anything this module knows, so the brain a picked
        row opens is the same brain ``--project x --brain y`` would open. Opening it is real work -- a brain's
        indices are rebuilt on open -- which is why this is a worker and why the header says so first.

        Args:
            config_file (Path): The project's configuration file.
            brain (str | None): The brain's name in that project, its path, or ``None`` for a single-brain project's
                own.
        """
        from vitruvio.cli.tui.selection import open_selection

        label = config_file.parent.name if brain is None or Path(brain).is_absolute() else brain
        self.call_from_thread(self.notify, f"opening {label}...")
        try:
            opened = open_selection(config_file, brain)
        except Exception as error:
            self.call_from_thread(self.notify, str(error), severity="error", timeout=10)
            return
        self.call_from_thread(self._adopt, opened, str(config_file))

    def _adopt(self, opened: dict[str, Any], config_file: str) -> None:
        """
        Make an opened brain the one on screen.

        Everything the reader was looking *at* is reset -- the page, the filter, the selected block -- because
        none of it refers to anything in the new brain. The module stays: "I was reading semantic memory" is a
        statement about what you are doing rather than about which brain you were in.

        Args:
            opened (dict[str, Any]): What :func:`~vitruvio.cli.tui.selection.open_selection` returned.
            config_file (str): The project's configuration file.
        """
        self.service = opened["service"]
        self.brain = str(opened["brain"])
        self.origin = opened["origin"]
        self.brain_name = opened["name"]
        self.project = opened["project"]
        self.config_file = config_file

        self.offset = 0
        self.filter = None
        self.selected = None
        self.catalog_context = None
        self.catalog_rows = []
        self.pdf_page = 0
        self.normalized = False
        self.query_one("#filter", Input).value = ""
        self._announce()
        self.refresh_bindings()
        self.load_modules()

    def action_identify(self) -> None:
        """Say exactly which brain this is, in full, and which layer of precedence chose it.

        The question this answers is the first one a person actually has -- "wait, which brain am I looking at" --
        and it is a fair question, because a bare `vitruvio browse` consults four layers and only one of them is
        visible in what was typed. The header has room for the short form; this has room for the path.
        """
        self.identify()

    @work(thread=True, exclusive=True, group="identify")
    def identify(self) -> None:
        """Read the brain's own account of itself, then show it."""
        try:
            state = self.opened.state()
        except Exception as error:
            self.call_from_thread(self.notify, str(error), severity="error", timeout=10)
            return
        actor = state["actor"]
        where = f"selected by {self.origin}"
        if self.brain_name:
            where += f", as {self.project or 'the project'}'s {self.brain_name!r}"
        lines = [
            self.brain,
            where,
            f"snapshot {render.short(state['snapshot']['digest'])}, {state['block_count']} blocks",
            f"installed: {', '.join(state['installed']) or 'nothing'}",
            f"writes attributed to {actor.get('id') or '(no actor set)'}",
        ]
        if origin := state.get("origin"):
            lines.append(f"pulled from {origin['reference']}:{origin['tag']}")
        self.call_from_thread(self.notify, "\n".join(lines), title="which brain", timeout=20)

    def action_reload(self) -> None:
        """Re-read the brain. For a brain something else is writing to."""
        self.load_modules()

    def action_next_page(self) -> None:
        """Read the next page of this module."""
        if len(self.rows) == PAGE:
            self.catalog_context = None
            self.catalog_rows = []
            self.offset += PAGE
            self.load_rows()

    def action_previous_page(self) -> None:
        """Read the previous page of this module."""
        if self.catalog_context is None and self.offset:
            self.offset = max(0, self.offset - PAGE)
            self.load_rows()

    def action_next_pdf_page(self) -> None:
        """Turn to the next page of a PDF -- the block's own bytes, or the content a derived block names."""
        if self.selected is not None and (named := named_bytes(self.selected)) and render.media.is_pdf(named[2]):
            self.pdf_page += 1
            self.load_detail(self.selected)

    def action_previous_pdf_page(self) -> None:
        """Turn back one page of a PDF."""
        if self.selected and self.pdf_page:
            self.pdf_page -= 1
            self.load_detail(self.selected)

    def action_toggle_view(self) -> None:
        """Swap between the original bytes and the normalized view of them."""
        view = self.selected.get("normalized_view") if self.selected is not None else None
        if self.selected is None or view is None or not view.get("blob"):
            self.notify("this block names no normalized view", severity="warning")
            return
        self.normalized = not self.normalized
        self.load_detail(self.selected)

    def action_copy_id(self) -> None:
        """Copy the selected block's identity to the clipboard."""
        if self.selected:
            self.copy_to_clipboard(self.selected["block_id"])
            self.notify("block id copied")

    def action_export(self) -> None:
        """Write the selected block's bytes into the working directory."""
        named = named_bytes(self.selected) if self.selected else None
        if named is None:
            self.notify("this block names no content to export", severity="warning")
            return
        self.export(*named)

    @work(thread=True, group="export")
    def export(self, blob: str, name: str | None, media_type: str | None = None) -> None:
        """
        Copy content out of the brain.

        Args:
            blob (str): The content address.
            name (str | None): The origin's file name, when one was recorded.
            media_type (str | None): The block's media type, which names the file when the origin does not.
        """
        from pathlib import Path

        from vitruvio.cli.render import desktop

        # `within` because the name is derived from the origin recorded in the brain, which for a pulled brain
        # is somebody else's text: `..` in it would otherwise write outside the directory the user is looking at.
        target = Path.cwd() / desktop.filename(name, blob, media_type)
        try:
            result = self.opened.export_content(blob, target, within=Path.cwd())
        except EvidenceRefusedError as error:
            self.call_from_thread(self.notify, f"not exported: {error.message}", severity="warning", timeout=10)
            return
        except Exception as error:
            self.call_from_thread(self.notify, str(error), severity="error", timeout=10)
            return
        self.call_from_thread(self.notify, f"wrote {result['path']} ({result['size']} bytes)")

    def action_open_external(self) -> None:
        """Hand the selected block's bytes to whatever the desktop opens them with.

        For everything a terminal cannot show: a video, a spreadsheet, a PDF someone wants to read properly.
        The bytes are written to a temporary file first, because the brain is a content-addressed store and
        there is no path inside it to hand over.
        """
        named = named_bytes(self.selected) if self.selected else None
        if named is None:
            self.notify("this block names no content to open", severity="warning")
            return
        self.open_externally(*named)

    @work(thread=True, group="open")
    def open_externally(self, blob: str, name: str | None, media_type: str | None = None) -> None:
        """
        Write the bytes out and hand them to the desktop's own handler.

        This is how a PDF gets read rather than glanced at: the preview is a thumbnail bounded by how many
        character cells the pane has, and the operating system already owns a program that opens a page at full
        resolution.

        Args:
            blob (str): The content address.
            name (str | None): The origin recorded at registration, which becomes the file's name.
            media_type (str | None): The block's media type. Load-bearing rather than decorative: a handler is
                chosen by suffix, and a brain whose blocks record no origin -- a pulled one -- would otherwise
                hand a PDF to a text editor under a name that is a bare content address.
        """
        from pathlib import Path

        from vitruvio.cli.render import desktop

        target = desktop.scratch(name, blob, media_type)
        try:
            result = self.opened.export_content(blob, target, overwrite=True)
        except Exception as error:
            self.call_from_thread(self.notify, str(error), severity="error", timeout=10)
            return
        try:
            desktop.open_path(Path(result["path"]))
        except desktop.NoOpenerError as error:
            # The bytes are already written, so the useful message is where they are -- not that opening failed.
            # Over SSH with no display this is the whole outcome rather than a degraded one.
            self.call_from_thread(
                self.notify,
                f"{error}\nthe bytes are at {result['path']}",
                severity="warning",
                timeout=20,
            )
            return
        self.call_from_thread(self.notify, f"opened {result['path']}")

    def action_search(self) -> None:
        """Open the search screen -- the planner's answer, as distinct from the filter box."""
        self.push_screen(SearchScreen(self.opened), self._searched)

    def _searched(self, block_id: str | None) -> None:
        """
        Jump to a block the search screen returned.

        Args:
            block_id (str | None): The chosen block, or ``None`` if the screen was dismissed.
        """
        if block_id:
            self.reveal(block_id)

    @work(thread=True, exclusive=True, group="reveal")
    def reveal(self, block_id: str) -> None:
        """
        Show a block that may not be in the current module or on the current page.

        Args:
            block_id (str): The block to show.
        """
        try:
            resolved = self.opened.resolve(block_id)
        except Exception as error:
            self.call_from_thread(self.notify, str(error), severity="error", timeout=10)
            return
        kind = str(resolved["memory_type"])
        found = None
        offset = 0
        while found is None:
            page = self.opened.blocks(kind, limit=PAGE, offset=offset)
            for row in page["rows"]:
                if row["block_id"] == block_id:
                    found = row
                    break
            if found is not None or not page["truncated"]:
                break
            offset += PAGE
        if found is None:
            self.call_from_thread(self.notify, "that block is not in its module's composition", severity="warning")
            return
        self.kind, self.offset, self.filter = kind, offset, None
        self.catalog_context = None
        self.catalog_rows = []
        self.call_from_thread(self._jump, block_id)

    def _jump(self, block_id: str) -> None:
        """
        Reload the middle pane and put the cursor on one row.

        Args:
            block_id (str): The row to land on.
        """
        self.query_one("#filter", Input).value = ""
        self.load_rows()
        if self._land_timer is not None:
            self._land_timer.stop()
        self._land_timer = self.set_timer(0.4, lambda: self._land(block_id))

    def _land(self, block_id: str) -> None:
        """
        Move the cursor onto a row once its page has arrived.

        The timer that schedules this outlives a screen: it can fire while the app is shutting down, or while a
        modal is up, and then the table it wants is not on the current screen. Landing nowhere is the right answer
        in both cases; raising would take the interface down, or the test run with it.

        Args:
            block_id (str): The row to land on.
        """
        self._land_timer = None
        if not self.is_running:
            return
        try:
            table = self.query_one("#blocks", DataTable)
        except NoMatches:
            return
        for index, row in enumerate(self.rows):
            if row["block_id"] == block_id:
                table.move_cursor(row=index)
                self.select(row)
                return

    def action_help_panel(self) -> None:
        """Show every key binding, including the ones the footer has no room for."""
        self.action_show_help_panel()


def run(service: BrainService, brain: Path | str) -> None:
    """
    Open the browser on a brain.

    Args:
        service (BrainService): The service layer, already resolved.
        brain (Path | str): The brain's path, for the title bar.
    """
    BrainBrowser(service, brain=str(brain)).run()


__all__ = ["MODULES", "PAGE", "BrainBrowser", "run"]
