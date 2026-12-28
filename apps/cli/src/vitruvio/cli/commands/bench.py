"""``vitruvio bench`` -- measuring retrieval instead of asserting it.

The planner rests on a claim: that consulting several indices under a cost model retrieves better than any single
strategy, and by enough to justify the latency. This is what checks it, against a corpus whose answers are known
because it was generated from them.

It runs on a **generated** brain, not yours. Recall can only be measured where the answers are known, and pointing
this at a real brain would produce latency numbers with no way to say whether the results were right. What it does
take from your project is the *configuration* -- your embedder, your indices -- so the numbers describe your setup.
Which is what makes it actionable: switch to a different embedding model, re-run, and read the recall column.

``--dataset`` replaces the generated corpus with questions people wrote. The generated one shares words between a
question and its answer, so it cannot tell a good embedding model from a poor one.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

from cyclopts import App, Parameter

from vitruvio.cli import render
from vitruvio.cli.context import current
from vitruvio.kernel import ExitCode, VitruvioError

app = App(
    name="bench",
    help="Measure recall and latency against a corpus with known answers.",
    result_action="return_value",
    exit_on_error=False,
)


@app.default
def bench(
    *,
    tier: int = 1000,
    seed: int = 1234,
    queries: int = 24,
    limit: int = 10,
    gate: bool = False,
    dataset: Path | None = None,
) -> ExitCode:
    """Generate a corpus and compare four retrieval strategies over it.

    The four rows are `scan` (the SDK's linear scan — the oracle), `lexical` (the inverted index alone), `vector`
    (the vector index alone) and `planner` (the cost model choosing). The last one is the design under test: if it
    does not beat the single-index rows on recall, the single-authority rule is buying latency and nothing else.

    Latency is reported as percentiles, never as a mean — a mean hides the p99 that makes something unusable.

    Parameters
    ----------
    tier
        Corpus size in blocks. Among a few hundred almost any ranking finds the answer, so a small tier cannot tell
        the strategies apart.
    seed
        Makes the corpus reproducible, so two runs are comparable.
    queries
        How many judged queries to run.
    limit
        Results per query.
    gate
        Exit non-zero when the planner fails either gate: recall@10 at least the scan's, and p95 within 3x of it.
        For CI.
    dataset
        Measure over a judged dataset instead: passages, and questions people wrote about them. This is what
        compares embedding models, or languages; the generated corpus cannot. `python -m vitruvio.bench.datasets`
        downloads a public one. Tier, seed and queries then do not apply.
    """
    console = current().console
    result = (
        current()
        .service(require_brain=False)
        .bench(tier=tier, seed=seed, queries=queries, limit=limit, dataset=dataset)
    )

    judged = result["dataset"]
    head = render.fields(
        [
            ("blocks", str(result["blocks"])),
            ("queries", str(result["queries"])),
            ("embedder", result["embedder"]),
            *([("dataset", f"{judged['name']} sha256:{judged['sha256']}")] if judged else []),
        ]
    )
    table = render.table(
        "configuration",
        ("r@1", "right"),
        ("r@5", "right"),
        ("r@10", "right"),
        ("nDCG", "right"),
        ("MRR", "right"),
        ("p50", "right"),
        ("p95", "right"),
        ("p99", "right"),
    )
    for row in result["measurements"]:
        recall = row["recall"]
        table.add_row(
            str(row["configuration"]),
            f"{recall.get('@1', 0):.2f}",
            f"{recall.get('@5', 0):.2f}",
            f"{recall.get('@10', 0):.2f}",
            f"{row['ndcg@10']:.2f}",
            f"{row['mrr']:.2f}",
            f"{row['p50_ms']:.1f}ms",
            f"{row['p95_ms']:.1f}ms",
            f"{row['p99_ms']:.1f}ms",
        )
        if row["failure_count"]:
            console.warn(
                f"{row['configuration']}: {row['failure_count']} queries could not be answered at all -- "
                f"{row['failures'][0] if row['failures'] else ''}"
            )

    languages = None
    if judged:
        languages = render.table(
            "question->passage",
            "configuration",
            ("r@1", "right"),
            ("r@10", "right"),
            ("nDCG", "right"),
            ("MRR", "right"),
        )
        rows = [(item["configuration"], scores) for item in result["measurements"] for scores in item["subjects"]]
        for configuration, scores in sorted(rows, key=lambda row: str(row[1]["subject"])):
            languages.add_row(
                scores["subject"],
                configuration,
                *(f"{scores[metric]:.2f}" for metric in ("recall@1", "recall@10", "ndcg@10", "mrr")),
            )

    verdict = result["verdict"]
    gates = None
    if verdict.get("gated"):
        recall = verdict["recall_at_10"]
        latency = verdict["p95_ms"]
        gates = render.table("gate", "measured", "")
        gates.add_row(
            "recall@10",
            f"planner {recall['planner']:.3f} vs scan {recall['scan']:.3f}",
            render.verdict(bool(recall["passed"]), yes="ok", no="FAIL"),
        )
        gates.add_row(
            "p95",
            f"planner {latency['planner']:.1f}ms vs budget {latency['budget']:.1f}ms",
            render.verdict(bool(latency["passed"]), yes="ok", no="FAIL"),
        )

    view = render.stack(head, "", table, "" if languages else None, languages, "" if gates else None, gates)
    if gate and not verdict.get("passed", False):
        # One envelope, carrying the measurements. Emitting the success envelope and *then* raising printed a second
        # JSON document from main's handler, so `--json --gate` -- the only combination CI runs -- broke the
        # one-object contract for precisely the callers that parse it, and did so only on failure.
        return console.fail(
            "bench",
            VitruvioError(
                "the planner did not clear both gates",
                hint="recall@10 must be at least the scan's, and p95 within 3x of it; the rows above show which failed",
            ),
            data=result,
            view=view,
        )
    return console.emit("bench", result, view=view)


@app.command(name="corpus")
def corpus(
    path: Annotated[str, Parameter(name=["--into"])],
    *,
    tier: int = 1000,
    seed: int = 1234,
    queries: int = 24,
) -> ExitCode:
    """Write a generated corpus to disk and keep it.

    What `bench` builds in a temporary directory and throws away. Useful for looking at what is being measured, or
    for running `query explain` against a brain whose answers you know.

    Parameters
    ----------
    path
        Where to create the brain.
    tier
        How many blocks.
    seed
        Makes it reproducible.
    queries
        How many judged queries to build.
    """
    from pathlib import Path

    try:
        from vitruvio.bench.corpus import generate
    except ImportError as error:
        raise VitruvioError("the benchmark harness is not installed", hint="install vitruvio[bench]") from error

    console = current().console
    target = Path(path).expanduser().resolve()
    built = generate(target, blocks=tier, seed=seed, queries=queries)

    view = render.stack(
        render.fields(
            [
                ("brain", str(target)),
                ("blocks", str(built.blocks)),
                ("queries", str(len(built.judgements))),
            ]
        ),
        "",
        render.lines((item.query for item in built.judgements[:5]), style="muted"),
    )
    return console.emit(
        "bench.corpus",
        {
            "brain": str(target),
            "blocks": built.blocks,
            "judgements": [
                {"query": item.query, "subject": item.subject, "relevant": sorted(item.relevant)}
                for item in built.judgements
            ],
        },
        view=view,
    )


@app.command(name="media")
def media(*, dataset: str) -> ExitCode:
    """Measure retrieval against an external media dataset.

    Parameters
    ----------
    dataset
        Path to a manifest of originals, verified worker outputs and judged queries.
    """
    import json
    import tempfile
    from pathlib import Path

    try:
        from vitruvio.cli.media_bench import evaluate

        with tempfile.TemporaryDirectory() as tmp:
            result = evaluate(Path(dataset), Path(tmp) / "brain")
    except ImportError as exc:
        raise VitruvioError("media benchmarks require the bench extra and passage runtime") from exc
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise VitruvioError(f"invalid media dataset: {exc}") from exc
    return current().console.emit("bench.media", result, view=json.dumps(result, indent=2))
