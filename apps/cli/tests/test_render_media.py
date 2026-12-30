"""A preview that cannot be drawn says what is missing."""

from __future__ import annotations

import sys

import pytest
from rich.console import Console

from vitruvio.cli.render.media import pdf_page


def test_a_pdf_without_pillow_names_the_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "PIL.Image", None)
    monkeypatch.setitem(sys.modules, "PIL", None)
    console = Console(width=200)
    with console.capture() as out:
        console.print(pdf_page(b"%PDF-1.7"))
    assert "vitruvio[vision]" in out.get()
