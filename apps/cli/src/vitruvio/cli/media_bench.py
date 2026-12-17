"""Run a local retrieval pilot on the synthetic worker outputs."""

import hashlib
import json
import platform
import re
import resource
import sys
import tempfile
import time
import unicodedata
from pathlib import Path
from statistics import mean

from vitruvio.bench import Judgement
from vitruvio.bench.harness import Measurement, ndcg
from vitruvio.ingest.evidence import Evidence
from vitruvio.kernel import resolve
from vitruvio.runtime import BrainService


def words(text):
    return re.findall(r"\w+", text.casefold())


def distance(a, b):
    row = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        new = [i]
        for j, y in enumerate(b, 1):
            new.append(min(row[j] + 1, new[-1] + 1, row[j - 1] + (x != y)))
        row = new
    return row[-1]


def relevant(item, media):
    if media["blob"] != item["digest"]:
        return False
    fragment = media["fragment"]
    if "page" in item:
        return fragment == f"#page={item['page']}"
    if not fragment.startswith("#t="):
        return False
    start, end = map(float, fragment[3:].split(","))
    return start < item["end"] + item.get("window_seconds", 0) and end > item["start"] - item.get("window_seconds", 0)


def score(gold, search, mode):
    measurement = Measurement(mode)
    ranks, gains, models = [], [], set()
    for item in gold:
        started = time.perf_counter()
        result = search(item["query"], mode=mode, limit=10, include_media=True)
        measurement.latencies_ms.append((time.perf_counter() - started) * 1000)
        models.update(result.get("plan", {}).get("used_embeddings", []))
        found = [
            "hit" if any(relevant(item, m) for m in row.get("media", [])) else "miss" for row in result["matches"][:10]
        ]
        ranks.append(found.index("hit") + 1 if "hit" in found else 0)
        gains.append(ndcg(found, Judgement.graded(item["query"], "", {"hit": 1})))
    measurement.recall = {k: mean(0 < r <= k for r in ranks) for k in (1, 5, 10)}
    measurement.mrr = mean(1 / r if r else 0 for r in ranks)
    measurement.ndcg = mean(gains)
    return {**measurement.as_dict(), "models": sorted(models)}


def checked(root, name, digest):
    path = (root / name).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError("dataset file outside root or missing")
    with path.open("rb") as stream:
        if "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest() != digest:
            raise ValueError(f"wrong digest for {name}")
    return path


def evaluate(dataset, brain):
    from vitruvio.runtime.media import commit_rendition

    root = dataset.resolve().parent
    data = json.loads(dataset.read_text(encoding="utf-8"))
    config = brain.parent / "vitruvio.toml"
    config.write_text('[actor]\nid = "bench@example.org"\n')
    cfg = resolve(
        brain=brain, config=config, actor_id="bench@example.org", assisted_by=[], require_layout=False, declaring=True
    )
    service = BrainService(cfg)
    service.init()
    gold: list[dict] = []
    errors = {"wer": [0, 0], "cer": [0, 0]}
    for entry in data["sources"]:
        original = checked(root, entry["file"], entry["digest"])
        output = checked(root, entry["rendition"], entry["rendition_digest"])
        source = service.register(
            Evidence.from_path(original, origin="synthetic://" + entry["file"], normalize_with="none")
        )["block_id"]
        with output.open("rb") as stream:
            commit_rendition(service, source, stream, occurred_at=entry.get("occurred_at"), reviewed=True)
        if "reference" in entry:
            with output.open(encoding="utf8") as lines:
                observed = " ".join(json.loads(line).get("text", "") for line in lines).strip()
            for metric in entry.get("metrics", ["cer"]):
                transform = words if metric == "wer" else list
                ref, hyp = (transform(unicodedata.normalize("NFC", v)) for v in (entry["reference"], observed))
                if not ref:
                    raise ValueError("empty reference")
                errors[metric][0] += distance(ref, hyp)
                errors[metric][1] += len(ref)
        gold.extend({**q, "digest": entry["digest"]} for q in entry["queries"])
    if not gold:
        raise ValueError("empty dataset")
    service.index_build()
    results = []
    for kind in ("page", "segment"):
        subset = [q for q in gold if ("page" in q) == (kind == "page")]
        if subset:
            for mode in ("lexical", "semantic", "auto"):
                results.append({"kind": kind, **score(subset, service.search, mode)})
    return {
        "results": results,
        "platform": platform.platform(),
        "python": platform.python_version(),
        "dataset_sha256": hashlib.sha256(dataset.read_bytes()).hexdigest(),
        "peak_rss": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        **{m: err / total for m, (err, total) in errors.items() if total},
    }


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        print(json.dumps(evaluate(Path(sys.argv[1]), Path(tmp) / "brain")))
