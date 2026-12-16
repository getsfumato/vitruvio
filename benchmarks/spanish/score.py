"""Run a local retrieval pilot on the synthetic worker outputs."""

import hashlib
import json
import math
import re
import sys
import tempfile
import time
from pathlib import Path
from statistics import mean

from vitruvio.ingest.evidence import Evidence
from vitruvio.kernel import EmbedderSpec, resolve
from vitruvio.runtime import BrainService
from vitruvio.runtime.media import commit_rendition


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
    return start < item["end"] and end > item["start"] and end - start <= 15


def metrics(ranks, times):
    result = {f"recall@{k}": mean(0 < r <= k for r in ranks) for k in (1, 5, 10)}
    result["mrr@10"] = mean(1 / r if r else 0 for r in ranks)
    result["ndcg@10"] = mean(1 / math.log2(1 + r) if r else 0 for r in ranks)
    for p in (50, 95):
        result[f"p{p}_ms"] = sorted(times)[math.ceil(len(times) * p / 100) - 1]
    return {k: round(v, 4) for k, v in result.items()}


def measure(service, gold):
    for mode in ("lexical", "semantic", "auto"):
        for group, lang in (("pdf", "es"), ("pdf", "en"), ("audio", "es")):
            ranks = []
            times = []
            tags = set()
            vector_queries = 0
            for item in gold:
                if ("page" in item) != (group == "pdf"):
                    continue
                started = time.perf_counter()
                result = service.search(
                    item[lang],
                    mode=mode,
                    limit=10,
                    diagnostics=True,
                    memory_types=["semantic" if group == "pdf" else "episodic"],
                )
                times.append((time.perf_counter() - started) * 1000)
                models = result["plan"].get("used_embeddings", [])
                tags.update(models)
                vector_queries += bool(models)
                ranks.append(
                    next(
                        (
                            k
                            for k, hit in enumerate(result["matches"], 1)
                            if any(relevant(item, m) for m in hit.get("media", []))
                        ),
                        0,
                    )
                )
            if len(ranks) != 20 or (mode == "semantic" and vector_queries != 20):
                raise ValueError(f"unexpected coverage: {mode} {group} {len(ranks)} {vector_queries}")
            print(
                json.dumps(
                    dict(
                        mode=mode,
                        group=group,
                        lang=lang,
                        models=sorted(tags),
                        vector_queries=vector_queries,
                        **metrics(ranks, times),
                    )
                ),
                flush=True,
            )


def run(root, brain):
    gold = json.loads((root / "gold.json").read_text(encoding="utf-8"))
    cfg = resolve(brain=brain, actor_id="pilot@example.org", assisted_by=[], require_layout=False, declaring=True)
    spec = EmbedderSpec(
        provider="local-st",
        model="BAAI/bge-m3",
        dims=1024,
        revision="5617a9f61b028005a4858fdac845db406aefb181",
        batch=8,
        device="cpu",
    )
    service = BrainService(
        cfg.model_copy(update={"project": cfg.project.model_copy(update={"embedding": {"text": spec}})})
    )
    service.init()
    errors = total = 0
    for name in sorted({i["file"] for i in gold}):
        original = root / name
        with original.open("rb") as stream:
            digest = "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()
        items = [i for i in gold if i["file"] == name]
        for item in items:
            item["digest"] = digest
        source = service.register(Evidence.from_path(original, origin="synthetic://" + name, normalize_with="none"))[
            "block_id"
        ]
        with (root / (name + ".jsonl")).open("rb") as stream:
            if name.endswith(".mp3"):
                header = json.loads(next(stream))
                print(json.dumps({key: header[key] for key in ("model", "revision", "precision")}), flush=True)
                reference = words(" ".join(i["reference"] for i in items))
                observed = words(" ".join(json.loads(line)["text"] for line in stream))
                errors += distance(reference, observed)
                total += len(reference)
                stream.seek(0)
            # Include flagged pages in the synthetic evaluation so OCR errors count.
            commit_rendition(service, source, stream, occurred_at="2026-01-01T12:00:00Z", reviewed=True)
    print(json.dumps({"errors": errors, "words": total, "wer": errors / total}), flush=True)
    service.index_build()
    measure(service, gold)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        run(Path(sys.argv[1]), Path(tmp) / "brain")
