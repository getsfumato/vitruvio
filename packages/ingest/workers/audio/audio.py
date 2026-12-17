"""Offline speech recognition, using bounded mono PCM windows."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import resource
import subprocess
import sys
import tempfile
import unicodedata
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from importlib.metadata import version
from itertools import groupby
from pathlib import Path
from typing import IO, Protocol

RATE = 16000
SECOND = RATE * 2
WINDOW = 30
OVERLAP = 2


@dataclass(frozen=True)
class Word:
    """Absolute or window-relative time in seconds."""

    start: float
    end: float
    text: str
    confidence: float
    segment: int = 0


class AsrBackend(Protocol):
    """Decode one mono signed 16-bit window without retaining its samples."""

    def words(self, pcm: bytes) -> Iterator[Word]: ...


class Whisper:
    """Load an explicit local CTranslate2 model. Never fall back to another precision."""

    def __init__(self, language: str | None = None) -> None:
        from faster_whisper import WhisperModel  # type: ignore[import-not-found]

        self.language = language
        self.model = WhisperModel("/model", device="cpu", compute_type="float32", cpu_threads=2, local_files_only=True)

    def words(self, pcm: bytes) -> Iterator[Word]:
        import numpy as np

        samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
        segments, info = self.model.transcribe(
            samples,
            language=self.language,
            word_timestamps=True,
            beam_size=5,
            condition_on_previous_text=False,
            vad_filter=True,
        )
        self.detected = info.language
        self.probability = info.language_probability
        for segment in segments:
            for word in segment.words or []:
                yield Word(word.start, word.end, word.word.strip(), word.probability, segment.id)


def windows(stream: IO[bytes], limit: float) -> Iterator[tuple[bytes, float, float, float]]:
    """Use one sample of lookahead so a full final window owns its right edge."""
    carry = b""
    offset = 0
    while True:
        raw = carry + stream.read(WINDOW * SECOND + 2 - len(carry))
        if not raw:
            break
        if offset + len(raw) > limit * SECOND:
            raise ValueError("decoded duration limit exceeded")
        last = len(raw) <= WINDOW * SECOND
        pcm = raw[: WINDOW * SECOND]
        start = offset / SECOND
        yield (
            pcm,
            start,
            start + (OVERLAP / 2 if offset else 0),
            start + len(pcm) / SECOND - (0 if last else OVERLAP / 2),
        )
        if last:
            break
        hop = (WINDOW - OVERLAP) * SECOND
        carry = raw[hop:]
        offset += hop


def token(text: str) -> str:
    """Ignore punctuation drift in overlapping recognition windows."""
    return "".join(c for c in unicodedata.normalize("NFC", text).casefold() if c.isalnum())


def transcribe(stream: IO[bytes], model: AsrBackend, duration: float, limit: float) -> Iterator[dict[str, object]]:
    """Resolve overlap by word midpoint. Keep only the last accepted word across windows."""
    previous: Word | None = None
    decoded = 0.0
    for pcm, offset, left, right in windows(stream, limit):
        decoded = offset + len(pcm) / SECOND
        accepted = []
        for word in model.words(pcm):
            start = offset + word.start
            end = min(duration, decoded, offset + word.end)
            if not word.text or not left <= (start + end) / 2 < right:
                continue
            if previous:
                if start < previous.end and token(word.text) and token(previous.text) == token(word.text):
                    continue
                start = max(start, previous.end)
            if end <= start:
                continue
            previous = Word(round(start, 3), round(end, 3), word.text, word.confidence, word.segment)
            accepted.append(previous)
        for _, group in groupby(accepted, key=lambda w: w.segment):
            chunk = list(group)
            yield {
                "locator": f"t={chunk[0].start},{chunk[-1].end}",
                "start": chunk[0].start,
                "end": chunk[-1].end,
                "text": " ".join(w.text for w in chunk),
                "words": [asdict(w) for w in chunk],
                "language": getattr(model, "detected", None),
                "language_probability": getattr(model, "probability", None),
            }
    if not decoded or abs(duration - decoded) > 1:
        raise ValueError("incomplete audio coverage")


def reference_wer(model: AsrBackend, directory: Path) -> float:
    """Fail closed on missing or degraded short reference speech before processing the original."""
    with (directory / "reference.pcm").open("rb") as source:
        pcm = source.read(WINDOW * SECOND + 1)
    if not 0 < len(pcm) <= WINDOW * SECOND or len(pcm) % 2:
        raise ValueError("invalid calibration PCM")
    expected = re.findall(r"\w+", (directory / "reference.txt").read_text().casefold())
    if not 0 < len(expected) <= 200:
        raise ValueError("invalid reference transcript")
    observed = re.findall(r"\w+", " ".join(w.text for w in model.words(pcm)).casefold())
    previous = list(range(len(observed) + 1))
    for i, token in enumerate(expected, 1):
        current = [i]
        for j, word in enumerate(observed, 1):
            current.append(min(current[-1] + 1, previous[j] + 1, previous[j - 1] + int(token != word)))
        previous = current
    return previous[-1] / len(expected)


def arguments() -> argparse.Namespace:
    """Probe input before loading models and check duration again on decoded samples."""
    parser = argparse.ArgumentParser()
    parser.add_argument("model")
    parser.add_argument("revision")
    parser.add_argument("--max-seconds", type=int, default=14400)
    parser.add_argument("--max-bytes", type=int, default=500 * 1024 * 1024)
    parser.add_argument("--language", help="Optional model language. Defaults to automatic detection.")
    parser.add_argument("--max-wer", type=float, help="Optional calibration threshold for a supplied reference")
    args = parser.parse_args()
    if args.max_wer is not None and not 0 <= args.max_wer <= 1:
        parser.error("invalid WER threshold")
    return args


def main() -> None:
    """Publish a completion record only after the decoder has exited successfully."""
    args = arguments()
    digest = hashlib.sha256()
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "input"
        with source.open("xb") as dest:
            while chunk := sys.stdin.buffer.read(1024 * 1024):
                if dest.tell() + len(chunk) > args.max_bytes:
                    raise ValueError("audio byte limit exceeded")
                digest.update(chunk)
                dest.write(chunk)
        common = ["-v", "error", "-protocol_whitelist", "file", "-format_whitelist", "mp3,wav,flac,ogg,mov,matroska"]
        probe = subprocess.run(
            [
                "ffprobe",
                *common,
                "-show_entries",
                "stream=codec_type,duration:format=duration,format_name",
                "-of",
                "json",
                str(source),
            ],
            capture_output=True,
            check=True,
            timeout=15,
        )
        info = json.loads(probe.stdout)
        streams = info["streams"]
        if not streams or any(s["codec_type"] != "audio" for s in streams):
            raise ValueError("expected audio-only input")
        duration = float(streams[0].get("duration") or info["format"]["duration"])
        if not info["streams"] or not math.isfinite(duration) or not 0 < duration <= args.max_seconds:
            raise ValueError("invalid audio or duration")
        model = Whisper(args.language)
        wer = reference_wer(model, Path("/model")) if args.max_wer is not None else None
        if wer is not None and args.max_wer is not None and wer > args.max_wer:
            raise ValueError(f"reference WER {wer:.3f} exceeds {args.max_wer}")
        print(
            json.dumps(
                {
                    "source_blob": "sha256:" + digest.hexdigest(),
                    "model": args.model,
                    "reference_wer": wer,
                    "revision": args.revision,
                    "precision": "float32",
                    "duration": duration,
                    "window": WINDOW,
                    "overlap": OVERLAP,
                    "language": args.language,
                    "schema_version": 1,
                    "runtime": version("faster-whisper"),
                    "sample_rate": RATE,
                    "beam_size": 5,
                    "vad": True,
                }
            )
        )
        command = [
            "ffmpeg",
            "-nostdin",
            *common,
            "-i",
            str(source),
            "-map",
            "0:a:0",
            "-ac",
            "1",
            "-ar",
            str(RATE),
            "-f",
            "s16le",
            "pipe:1",
        ]
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as child:
            assert child.stdout
            try:
                checksum = hashlib.sha256()
                count = 0
                for segment in transcribe(child.stdout, model, duration, args.max_seconds):
                    segment["source_blob"] = "sha256:" + digest.hexdigest()
                    line = json.dumps(segment, sort_keys=True, allow_nan=False)
                    checksum.update(line.encode() + b"\n")
                    print(line)
                    count += 1
                if child.wait(timeout=10):
                    raise ValueError("audio decoding failed")
                print(
                    json.dumps(
                        {
                            "end_of_stream": True,
                            "segments": count,
                            "duration": duration,
                            "sha256": checksum.hexdigest(),
                            "source_blob": "sha256:" + digest.hexdigest(),
                        }
                    )
                )
            finally:
                if child.poll() is None:
                    child.kill()
    print(
        json.dumps(
            {
                "seconds": duration,
                "worker_peak_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                "child_peak_kib": resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss,
            }
        ),
        file=sys.stderr,
    )


if __name__ == "__main__":
    main()
