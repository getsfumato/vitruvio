"""What the browser says when there is nothing to show.

An empty pane is where somebody is most likely to be new, so each one says why it is empty and what fills it. The three
reasons are different -- nothing was ever added, this kind of block was never made, the filter hides them -- and one
sentence for all of them sent people looking for a problem they did not have.
"""

from __future__ import annotations

from rich.console import Group, RenderableType
from rich.text import Text

HOLDS = {
    "canonical": ("Your files, exactly as you added them.", "Press a to add files."),
    "episodic": (
        "Things that happened: a class, a meeting, a recording.",
        "An agent adds them from your files. vitruvio skills install teaches it how.",
    ),
    "semantic": (
        "What the files say: concepts, statements and how they relate.",
        "vitruvio ingest run FILE makes them from the headings of a note. An agent can add more.",
    ),
    "procedural": (
        "How to do something, step by step.",
        "An agent adds them from your files. vitruvio skills install teaches it how.",
    ),
    "provenance": ("Where every block came from. It fills by itself.", "Press a to add files."),
}
"""What each module is for, and what puts something in it."""


def module(kind: str, installed: bool) -> RenderableType:
    """
    An empty module: what it is for and what fills it.

    Args:
        kind (str): The memory type.
        installed (bool): Whether this brain has the module at all.

    Returns:
        RenderableType: The explanation.
    """
    holds, how = HOLDS[kind]
    lines = [Text(f"No {kind} blocks", style="heading"), Text(""), Text(holds), Text(how)]
    if not installed:
        lines += [
            Text(""),
            Text("If you pulled this brain, it may have been installed without this module.", style="muted"),
        ]
    return Group(*lines)


def filtered(text: str, held: int) -> RenderableType:
    """
    A filter that matches nothing.

    Args:
        text (str): What was typed.
        held (int): How many blocks are there without it.

    Returns:
        RenderableType: The explanation, and the way back.
    """
    blocks = f"{held} block" + ("" if held == 1 else "s")
    return Group(
        Text(f"Nothing here contains “{text}”", style="heading"),
        Text(""),
        Text(f"The filter hides {blocks}. Clear it to see them again."),
        Text("To find something by what it means, press s."),
    )


def query() -> RenderableType:
    """The query workspace before the first query."""
    return Group(
        Text("Nothing has run yet", style="heading"),
        Text(""),
        Text("Ask in your own words, or paste a sha256: identity."),
        Text("The plan, the indices it used and what it cost appear here."),
    )


START = "This brain is empty"

START_BODY = (
    "Add the files you want to find things in: notes, papers, images or recordings.\n"
    "They are copied into the brain and stay where they are."
)
"""The first thing a person reads in a brain they have just made."""


__all__ = ["HOLDS", "START", "START_BODY", "filtered", "module", "query"]
