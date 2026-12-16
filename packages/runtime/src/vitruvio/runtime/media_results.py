"""Join search hits to their own canonical media, preserving opaque locators."""

from __future__ import annotations

from typing import Any

from vitruvio.ingest.locators import parse_locator
from vitruvio.kernel import VitruvioError


def with_media(service: Any, evidence: dict[str, Any]) -> dict[str, Any]:
    """Enrich a response copy. Repeated references are resolved once per query."""
    cache: dict[str, dict[str, Any]] = {}
    matches = []
    for hit in evidence["matches"]:
        sources = hit.get("sources") or []
        if hit["memory_type"] == "canonical" and hit.get("resolvable", True):
            sources = [{"block_id": hit["block_id"]}]
        media = []
        for source in sources:
            block_id = source["block_id"]
            if block_id not in cache:
                try:
                    block = service.resolve(block_id)
                except VitruvioError:
                    cache[block_id] = {}
                else:
                    cache[block_id] = block["payload"] if block["memory_type"] == "canonical" else {}
            payload = cache[block_id]
            kind = payload.get("media_type", "")
            if not payload.get("blob") or not (kind == "application/pdf" or kind.startswith(("audio/", "image/"))):
                continue
            raw = source.get("locator")
            segment = parse_locator(raw) if raw else None
            fragment = ""
            if segment and segment["kind"] == "time":
                fragment = f"#t={segment['start_ms'] / 1000:g},{segment['end_ms'] / 1000:g}"
            elif segment and "page" in segment:
                fragment = f"#page={segment['page']}"
            media.append(
                {
                    "block_id": block_id,
                    "blob": payload["blob"],
                    "media_type": kind,
                    "size": payload.get("size"),
                    "locator": raw,
                    "segment": segment,
                    "fragment": fragment,
                }
            )
        matches.append({**hit, "media": media})
    return {**evidence, "matches": matches}
