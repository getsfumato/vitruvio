"""Check word ownership, short final windows, limits and WebVTT rounding without weights."""

from __future__ import annotations

from collections.abc import Iterator
from io import BytesIO
from itertools import pairwise

from packages.ingest.workers.audio.audio import SECOND, Word, transcribe, windows
from packages.ingest.workers.audio.webvtt import stamp


class Reference:
    def __init__(self) -> None:
        self.index = 0

    def words(self, pcm: bytes) -> Iterator[Word]:
        self.index += 1
        offset = 0 if self.index == 1 else 28
        yield Word(28.5 - offset, 29.5 - offset, "TOKEN1", 0.9)
        if self.index == 2:
            yield Word(2, 3, "TOKEN2", 0.95)


def test_window_boundaries() -> None:
    assert stamp(3599.9999) == "01:00:00.000"
    rows = list(transcribe(BytesIO(bytes(31 * SECOND)), Reference(), 31, 31))
    assert len(rows) == 1
    assert rows[0]["text"] == "TOKEN1 TOKEN2"
    assert rows[0]["locator"] == "t=28.5,31"
    for length in (1, 30, 31, 58, 59, 180):
        spans = list(windows(BytesIO(bytes(length * SECOND)), length))
        assert spans[0][2] == 0
        assert spans[-1][3] == length
        for before, after in pairwise(spans):
            assert before[3] == after[2]
    try:
        list(windows(BytesIO(bytes(SECOND + 2)), 1))
    except ValueError:
        return
    raise AssertionError("duration ceiling not applied")


if __name__ == "__main__":
    test_window_boundaries()


def test_backend_segment_boundaries_survive_a_single_window() -> None:
    class Segmented:
        def words(self, pcm: bytes) -> Iterator[Word]:
            assert pcm
            yield Word(0, 0.4, "A", 0.98, 1)
            yield Word(0.5, 1, "B", 0.99, 2)

    rows = list(transcribe(BytesIO(bytes(SECOND)), Segmented(), 1, 1))
    assert [row["text"] for row in rows] == ["A", "B"]
