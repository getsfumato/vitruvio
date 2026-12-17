"""Filesystem and stream boundaries for canonical evidence."""

from __future__ import annotations

import hashlib
from io import BytesIO
from pathlib import Path

import pytest

from vitruvio.ingest.staging import MIB, MediaLimits, stage_path, stage_stream
from vitruvio.kernel import EvidenceRefusedError


def test_snapshot_preserves_provenance_and_cleans_on_cancel(tmp_path: Path) -> None:
    source = tmp_path / "original.pdf"
    data = b"%PDF-1.7" + b" " * (2 * MIB)
    source.write_bytes(data)

    def cancel() -> None:
        with stage_path(source, directory=tmp_path) as staged:
            assert staged.sha256 == hashlib.sha256(data).hexdigest()
            assert staged.size == len(data)
            assert staged.origin == str(source.resolve())
            assert staged.media_type == "application/pdf"
            source.unlink()
            assert staged.path.read_bytes() == data
            with pytest.raises(EvidenceRefusedError):
                staged.bounded(5)
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        cancel()
    assert not list(tmp_path.glob("vitruvio-*"))


def test_short_reads_and_digest_failure(tmp_path: Path) -> None:
    class Short(BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            assert size is not None
            assert 0 < size <= MIB
            return super().read(min(size, 3))

    stream = Short(b"abcdefgh")
    with (
        pytest.raises(EvidenceRefusedError, match="digest"),
        stage_stream(stream, origin="test", media_type="audio/mpeg", expected_sha256="incorrect", directory=tmp_path),
    ):
        pytest.fail("invalid digest accepted")
    assert not stream.closed
    assert not list(tmp_path.glob("vitruvio-*"))


@pytest.mark.parametrize("kind", ["application/pdf", "audio/mpeg", "image/png; version=1"])
def test_byte_limit_is_checked_during_read(tmp_path: Path, kind: str) -> None:
    limits = MediaLimits(pdf=4, audio=4, image=4)
    assert limits.ceiling(kind, 2) == 2
    stream = BytesIO(b"oversized")
    with (
        pytest.raises(EvidenceRefusedError, match="max_bytes"),
        stage_stream(stream, origin="test", media_type=kind, limits=limits, directory=tmp_path),
    ):
        pytest.fail("over limit")
    assert stream.tell() == 5
    assert not list(tmp_path.glob("vitruvio-*"))


def test_refuse_links_and_escape(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    source = tmp_path / "outside"
    source.touch()
    link = root / "link"
    link.symlink_to(source)
    for path in (source, link):
        with pytest.raises(EvidenceRefusedError), stage_path(path, root=root):
            pytest.fail("outside declared root")


@pytest.mark.parametrize("payload", [b"%PDF-1.7", b"ID3data", b"GIF89a"])
def test_known_signatures_cannot_bypass_media_limits(payload: bytes) -> None:
    with (
        pytest.raises(EvidenceRefusedError, match="signature"),
        stage_stream(BytesIO(payload), origin="stdin", media_type="application/octet-stream"),
    ):
        pytest.fail("unexpected admission")
