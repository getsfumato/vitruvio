"""Private, short-lived disk snapshots for local registration and media workers."""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, BinaryIO

from vitruvio.ingest.evidence import contain
from vitruvio.ingest.media import media_type_for
from vitruvio.kernel import EvidenceRefusedError

MIB = 1024 * 1024


@dataclass(frozen=True, slots=True)
class MediaLimits:
    """Byte ceilings for staging. A smaller project ceiling always wins."""

    pdf: int = 200 * MIB
    audio: int = 500 * MIB
    image: int = 50 * MIB

    @classmethod
    def configured(cls, policy: Any) -> MediaLimits:
        """Per-type limits apply independently of the global project ceiling."""
        return cls(pdf=policy.pdf_max_bytes, audio=policy.audio_max_bytes, image=policy.image_max_bytes)

    def ceiling(self, media_type: str, project: int | None) -> int | None:
        """Resolve the configured ceiling, including MIME parameters."""
        kind = media_type.partition(";")[0].strip().lower()
        limit = (
            self.pdf
            if kind == "application/pdf"
            else {"audio": self.audio, "image": self.image}.get(kind.partition("/")[0])
        )
        return min((n for n in (limit, project) if n is not None), default=None)


@dataclass(frozen=True, slots=True)
class StagedEvidence:
    """The snapshot path is valid only inside the staging context."""

    path: Path
    origin: str
    media_type: str
    size: int
    sha256: str
    license: str | None = None
    retention_policy: str | None = None
    normalize_with: str | None = None

    def bounded(self, max_bytes: int | None) -> StagedEvidence:
        """Recheck the project policy when crossing the runtime boundary."""
        if max_bytes is not None and self.size > max_bytes:
            raise EvidenceRefusedError(f"evidence exceeds max_bytes ({max_bytes})")
        return self

    @contextmanager
    def open_verified(self) -> Iterator[_SnapshotReader]:
        """Check the snapshot as the SDK consumes it, before it commits the registration."""
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(self.path, flags)
        except OSError as exc:
            raise EvidenceRefusedError("cannot open staged evidence") from exc
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size != self.size:
                raise EvidenceRefusedError("staged evidence size or type changed")
            yield _SnapshotReader(source, self)


class _SnapshotReader:
    """Sequential reads only. Withhold the final chunk on hash or length mismatch."""

    def __init__(self, source: BinaryIO, staged: StagedEvidence) -> None:
        self.source = source
        self.remaining = staged.size
        self.expected = staged.sha256
        self.digest = hashlib.sha256()

    def read(self, size: int) -> bytes:
        if size <= 0:
            raise ValueError("a positive read size is required")
        chunk = self.source.read(min(size, self.remaining))
        if not chunk and self.remaining:
            raise EvidenceRefusedError("staged evidence truncated")
        self.remaining -= len(chunk)
        self.digest.update(chunk)
        if self.remaining == 0 and (self.source.read(1) or self.digest.hexdigest() != self.expected):
            raise EvidenceRefusedError("staged evidence digest mismatch")
        return chunk


def _compatible(detected: str, declared: str) -> bool:
    kind = declared.partition(";")[0].strip().lower()
    return kind.startswith(detected) if detected.endswith("/") else kind == detected


def _signature(prefix: bytes) -> str | None:
    if prefix.startswith(b"%PDF-"):
        return "application/pdf"
    if prefix.startswith((b"ID3", b"fLaC", b"OggS")) or prefix[8:12] == b"WAVE":
        return "audio/"
    if prefix.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a")) or prefix[8:12] == b"WEBP":
        return "image/"
    return None


@contextmanager
def stage_stream(
    source: BinaryIO,
    *,
    origin: str,
    media_type: str,
    max_bytes: int | None = None,
    limits: MediaLimits = MediaLimits(),
    expected_sha256: str | None = None,
    directory: Path | None = None,
) -> Iterator[StagedEvidence]:
    """Copy from the current position without taking ownership of the input."""
    ceiling = limits.ceiling(media_type, max_bytes)
    digest = hashlib.sha256()
    size = 0
    prefix = b""
    with TemporaryDirectory(dir=directory, prefix="vitruvio-") as scratch:
        path = Path(scratch) / "original"
        with path.open("xb") as output:
            while True:
                chunk = source.read(MIB if ceiling is None else min(MIB, max(1, ceiling - size + 1)))
                if chunk is None:
                    raise EvidenceRefusedError("incomplete evidence stream")
                if not chunk:
                    break
                if len(prefix) < 12:
                    prefix += chunk[: 12 - len(prefix)]
                    detected = _signature(prefix)
                    if detected and not _compatible(detected, media_type):
                        raise EvidenceRefusedError("evidence signature conflicts with declared media type")
                size += len(chunk)
                if ceiling is not None and size > ceiling:
                    raise EvidenceRefusedError(f"evidence exceeds max_bytes ({ceiling})")
                digest.update(chunk)
                output.write(chunk)
        actual = digest.hexdigest()
        if expected_sha256 is not None and actual != expected_sha256:
            raise EvidenceRefusedError("evidence digest mismatch")
        path.chmod(0o400)
        yield StagedEvidence(path, origin, media_type, size, actual)


@contextmanager
def stage_path(
    path: Path,
    *,
    root: Path | None = None,
    media_type: str | None = None,
    origin: str | None = None,
    max_bytes: int | None = None,
    limits: MediaLimits = MediaLimits(),
    directory: Path | None = None,
) -> Iterator[StagedEvidence]:
    """Check the opened file and reject a changed source before yielding the snapshot."""
    kind = media_type_for(path, media_type)
    ceiling = limits.ceiling(kind, max_bytes)
    resolved = contain(path, root=root, max_bytes=ceiling)
    before = resolved.stat()
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(resolved, flags), "rb") as source:
        opened = os.fstat(source.fileno())
        if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(before, opened):
            raise EvidenceRefusedError("evidence file changed before opening")
        if root is not None and not resolved.resolve().is_relative_to(root.resolve()):
            raise EvidenceRefusedError("evidence escaped the declared root")
        with stage_stream(
            source,
            origin=origin or str(resolved),
            media_type=kind,
            max_bytes=ceiling,
            limits=limits,
            directory=directory,
        ) as snapshot:
            after = os.fstat(source.fileno())
            if after.st_mtime_ns != before.st_mtime_ns or snapshot.size != before.st_size:
                raise EvidenceRefusedError("evidence changed during reading")
            yield snapshot
