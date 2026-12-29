"""``vitruvio setup`` -- make a brain, or change what one searches with, by answering questions.

For a person at a terminal. Everything it writes can be written by ``project init``, ``brain init`` and ``config set``,
which is what a script or an agent uses.
"""

from __future__ import annotations

from typing import Annotated

from cyclopts import App, Parameter

from vitruvio.cli import render
from vitruvio.cli.context import current
from vitruvio.kernel import BrainNotSelectedError, ExitCode, UsageError

app = App(
    name="setup",
    help="Create a brain and choose its models, step by step.",
    result_action="return_value",
    exit_on_error=False,
)


@app.default
def setup(
    *,
    settings: Annotated[bool, Parameter(name=["--settings"], negative=())] = False,
) -> ExitCode:
    """Create a brain and choose its models, step by step.

    Asks what the brain is called, who writes into it and whether its versions are signed. Then how text, images and
    recordings are searched, what may be deleted and where it is published. Every step after the first starts from a
    working default, and nothing is written until the review at the end.

    Inside a project the new brain can join it.

    Parameters
    ----------
    settings
        Change the settings of the selected project instead of creating a brain.
    """
    import os
    import sys

    context = current()
    console = context.console
    if console.json_mode:
        raise UsageError(
            "setup asks a person questions and has no JSON output",
            hint="`vitruvio brain init`, `vitruvio project add` and `vitruvio config set` do the same without asking",
        )
    served = "web_driver" in os.environ.get("TEXTUAL_DRIVER", "")
    if not served and not (sys.stdout.isatty() and sys.stdin.isatty()):
        raise UsageError(
            "setup needs a terminal",
            hint="`vitruvio brain init`, `vitruvio project add` and `vitruvio config set` do the same without asking",
        )

    found = context.config_file()
    if settings and found is None:
        raise UsageError(
            "there is no vitruvio.toml here to change", hint="run `vitruvio setup` to create a brain with one"
        )
    layout = None
    if settings:
        try:
            layout = context.resolve(require_layout=False).brain
        except BrainNotSelectedError:
            layout = None  # Several brains share this file and none was named. The settings are the project's.

    from vitruvio.cli.tui.setup import SetupApp

    outcome = SetupApp(config_file=found, layout=layout, settings=settings).run()
    if outcome is None:
        console.warn("nothing was written")
        return ExitCode.OK
    if outcome.open:
        from vitruvio.cli.tui import BrainBrowser
        from vitruvio.cli.tui.selection import open_selection

        # By its path when it has no name. Without either, a brain named by the environment would open instead.
        opened = open_selection(outcome.config_file, outcome.brain or str(outcome.layout))
        BrainBrowser(
            opened["service"],
            brain=str(opened["brain"]),
            origin=opened["origin"],
            name=opened["name"],
            project=opened["project"],
            config_file=str(outcome.config_file),
        ).run()
        return ExitCode.OK
    pairs: list[tuple[str, object]] = [("wrote", outcome.config_file)]
    if outcome.created:
        pairs.insert(0, ("created", outcome.layout))
    for note in outcome.notes:
        console.warn(note)
    return console.emit("setup", view=render.fields(pairs))


__all__ = ["app"]
