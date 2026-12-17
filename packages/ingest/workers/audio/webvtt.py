"""Convert a completed JSONL transcript on stdin to WebVTT on stdout."""

from __future__ import annotations

import html
import json
import sys


def stamp(seconds: float) -> str:
    """Format at millisecond precision, including hour boundaries."""
    hours, remainder = divmod(round(seconds * 1000), 3600000)
    minutes, remainder = divmod(remainder, 60000)
    seconds_part, millis = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds_part:02d}.{millis:03d}"


def main() -> None:
    duration = json.loads(next(sys.stdin))["duration"]
    print("WEBVTT\n")
    previous = 0.0
    for line in sys.stdin:
        segment = json.loads(line)
        if segment.get("end_of_stream"):
            return
        start, end = segment["start"], segment["end"]
        if not previous <= start < end <= duration + 0.0005:
            raise ValueError("invalid transcript time range")
        print(f"{stamp(start)} --> {stamp(end)}")
        print(html.escape(" ".join(segment["text"].split())), end="\n\n")
        previous = end


if __name__ == "__main__":
    main()
