"""PDF and Word documents as text, and an honest account of what could not be read.

The libraries run in a child process (:mod:`vitruvio.ingest._extract`), because these are the first parsers of
complex untrusted formats that vitruvio runs by default. Both are pinned exactly: their output is a content-addressed
view, so the version that produced it is part of the pipeline's own.

Only text a library reads deterministically belongs here. A scanned page has none, and is reported as unread.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path
from typing import Any, ClassVar

from vitruvio.ingest.pipelines import TEXT_MEDIA_TYPE, fold
from vitruvio.kernel import EvidenceRefusedError

PDF = "application/pdf"
WORD = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
LEGACY_WORD = "application/msword"

LEGACY_WORD_PROBLEM = "the .doc format is not read; save the file as .docx"
TIMEOUT_SECONDS = 120
"""How long one document may take. The library reads a typical one in under a second."""


class DocumentUnreadableError(EvidenceRefusedError):
    """The library could not read the document at all: damaged, encrypted, or over a limit."""


@dataclass(frozen=True, slots=True)
class Unread:
    """A page or a picture whose text the library could not read."""

    number: int
    reason: str


@dataclass(frozen=True, slots=True)
class Extraction:
    """
    What a library read from one document.

    Attributes:
        unit (str): What the document is counted in: ``page`` for a PDF, ``image`` for the pictures inside a Word file.
        count (int): How many of them there are.
        text (str): The normalized view.
        unread (tuple[Unread, ...]): The ones that may hold text the view does not have.
        omitted (dict[str, int]): What a Word file shows and the view leaves out, such as ``{"equation": 2}``.
    """

    unit: str
    count: int
    text: str
    unread: tuple[Unread, ...]
    omitted: dict[str, int]

    def report(self) -> dict[str, Any]:
        """The account a person or a caller reads, without the text."""
        return {
            "unit": self.unit,
            "count": self.count,
            "unread": [{"number": item.number, "reason": item.reason} for item in self.unread],
            "omitted": [{"kind": kind, "count": count} for kind, count in self.omitted.items()],
            "problem": None,
        }


def unread_account(problem: str) -> dict[str, Any]:
    """The account of a document that got no view."""
    return {"unit": None, "count": None, "unread": [], "omitted": [], "problem": problem}


def base_type(media_type: str) -> str:
    """A media type without its parameters."""
    return media_type.partition(";")[0].strip().lower()


_KINDS = {PDF: "pdf", WORD: "word"}
_latest: dict[str, Extraction] = {}
"""The latest document. Registration reads it once to report on it and the SDK once more to store the view."""


def _child(data: bytes, *arguments: str) -> dict[str, Any]:
    """Run :mod:`vitruvio.ingest._extract` over a document and read its answer."""
    # No credentials: the child reads a stranger's file and needs none of them.
    environment = {name: os.environ[name] for name in ("PATH", "SYSTEMROOT", "TMPDIR") if name in os.environ}
    try:
        done = subprocess.run(
            [sys.executable, "-I", str(Path(__file__).with_name("_extract.py")), *arguments],
            input=data,
            capture_output=True,
            timeout=TIMEOUT_SECONDS,
            env=environment,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise DocumentUnreadableError(f"reading the document took over {TIMEOUT_SECONDS} seconds") from error
    if done.returncode != 0:
        # The exception's name and not its message, which can quote the document.
        last = done.stderr.decode(errors="replace").strip().rpartition("\n")[2].partition(":")[0][:80]
        raise DocumentUnreadableError(f"the document made its parser fail ({last or f'status {done.returncode}'})")
    answer: dict[str, Any] = json.loads(done.stdout)
    if "refused" in answer:
        raise DocumentUnreadableError(answer["refused"])
    return answer


def extract(data: bytes, media_type: str) -> Extraction:
    """
    Read a document in a child process.

    Args:
        data (bytes): The original.
        media_type (str): :data:`PDF` or :data:`WORD`.

    Returns:
        Extraction: Its text, and what could not be read.

    Raises:
        DocumentUnreadableError: The library refused it, crashed on it, or ran out of time.
    """
    kind = _KINDS[base_type(media_type)]
    key = f"{kind}:{hashlib.sha256(data).hexdigest()}"
    held = _latest.get(key)
    if held is not None:
        return held
    answer = _child(data, kind)
    found = Extraction(
        unit=answer["unit"],
        count=answer["count"],
        text=fold(answer["text"]),
        unread=tuple(Unread(**item) for item in answer["unread"]),
        omitted=answer["omitted"],
    )
    _latest.clear()
    _latest[key] = found
    return found


def pictures(data: bytes, media_type: str, numbers: Iterable[int]) -> dict[int, bytes | str]:
    """
    The pages of a PDF, or the pictures of a Word file, as JPEG.

    Args:
        data (bytes): The original.
        media_type (str): :data:`PDF` or :data:`WORD`.
        numbers (Iterable[int]): Which ones, as an :class:`Extraction` numbers them.

    Returns:
        dict[int, bytes | str]: For each, its JPEG or the reason there is none. ``blank`` means there is nothing on it.

    Raises:
        DocumentUnreadableError: The document made its parser fail.
    """
    answer = _child(data, _KINDS[base_type(media_type)], ",".join(map(str, numbers)))
    return {
        int(number): base64.b64decode(item["jpeg"]) if "jpeg" in item else str(item["skipped"])
        for number, item in answer["pictures"].items()
    }


class _DocumentPipeline:
    """A pipeline over :func:`extract`, versioned by the libraries that decide its output."""

    NAME: ClassVar[str] = ""
    VERSION: ClassVar[str] = "1"
    LIBRARIES: ClassVar[tuple[str, ...]] = ()
    MEDIA_TYPES: ClassVar[frozenset[str]] = frozenset()

    @property
    def name(self) -> str:
        """The registered name."""
        return self.NAME

    @property
    def version(self) -> str:
        """The version, including the libraries'."""
        return "+".join([self.VERSION, *(f"{name}{version(name)}" for name in self.LIBRARIES)])

    @property
    def output_media_type(self) -> str:
        """UTF-8 text."""
        return TEXT_MEDIA_TYPE

    def accepts(self, media_type: str) -> bool:
        """Whether this is the pipeline's format."""
        return base_type(media_type) in self.MEDIA_TYPES

    def normalize(self, data: bytes) -> bytes:
        """The document's text."""
        return extract(data, next(iter(self.MEDIA_TYPES))).text.encode("utf-8")

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.NAME}/{self.version}>"


class PdfMarkdownPipeline(_DocumentPipeline):
    """A PDF as Markdown, one ``[page N]`` section per page.

    Unlike ``pdf-text`` it recovers headings, which is what lets the structure proposer find sections, and it knows
    which pages it could not read.
    """

    NAME = "pdf-markdown"
    LIBRARIES = ("pdf-inspector", "pypdfium2")
    MEDIA_TYPES = frozenset({PDF})


class WordMarkdownPipeline(_DocumentPipeline):
    """A ``.docx`` as Markdown, with an ``[image N]`` marker for each picture."""

    NAME = "docx-markdown"
    LIBRARIES = ("mammoth",)
    MEDIA_TYPES = frozenset({WORD})


PIPELINES = frozenset({PdfMarkdownPipeline.NAME, WordMarkdownPipeline.NAME})
"""The pipelines that can say what they did not read."""


def has_text(view: bytes) -> bool:
    """Whether a view holds anything besides its own page and picture markers."""
    return bool(re.sub(rb"\[(?:page|image) \d+\]", b"", view).strip())


def is_readable_text(data: bytes, media_type: str) -> bool:
    """Whether bytes without a view can be handed to a proposer, which reads text and nothing else."""
    kind = base_type(media_type)
    if kind.startswith("text/"):
        return True
    if kind in {PDF, WORD, LEGACY_WORD}:
        return False
    try:
        return "\0" not in data.decode("utf-8")
    except UnicodeDecodeError:
        return False


__all__ = [
    "LEGACY_WORD",
    "PDF",
    "PIPELINES",
    "WORD",
    "DocumentUnreadableError",
    "Extraction",
    "PdfMarkdownPipeline",
    "Unread",
    "WordMarkdownPipeline",
    "extract",
    "has_text",
    "is_readable_text",
    "pictures",
    "unread_account",
]
