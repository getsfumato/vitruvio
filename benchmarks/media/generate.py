"""Build deterministic structural test data. No speech engine or network required."""

import hashlib
import json
from pathlib import Path


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def generate(root):
    root.mkdir(parents=True, exist_ok=True)
    sources = []
    for index in range(2):
        key = f"object{index}"
        original = f"%PDF-fixture-{index}".encode()
        row = {
            "source_blob": digest(original),
            "locator": "page=1",
            "pages": 1,
            "review": False,
            "text": f"{key} common",
        }
        output = json.dumps(row).encode()
        (root / f"{key}.pdf").write_bytes(original)
        (root / f"{key}.jsonl").write_bytes(output)
        sources.append(
            {
                "file": f"{key}.pdf",
                "digest": digest(original),
                "rendition": f"{key}.jsonl",
                "rendition_digest": digest(output),
                "queries": [{"query": key, "page": 1}],
            }
        )
    (root / "dataset.json").write_text(json.dumps({"sources": sources}, indent=2))


if __name__ == "__main__":
    generate(Path(__file__).parent / "fixtures" / "synthetic")
