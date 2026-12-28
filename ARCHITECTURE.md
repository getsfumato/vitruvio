# Architecture

One uv workspace, nine libraries and two apps, sharing the PEP 420 namespace `vitruvio`. Dependencies point
downhill only, enforced by `import-linter` in CI rather than by convention.

```
packages/kernel      which brain, who am I, under what policy
packages/stats       the statistics vocabulary indices produce and the planner consumes
packages/embeddings  text and vision embedders, model tags, caching   [torch behind an extra]
packages/indices     the six Index implementations, plus text analysis
packages/planner     the cost-based QueryPlanner and EXPLAIN
packages/ingest      normalization pipelines, candidate proposers, declared sources
packages/sql         SQL over tables derived from the blocks: guard and sealed engine  [duckdb behind an extra]
packages/runtime     the service layer every interface shares
packages/bench       synthetic corpora and the recall/latency harness  [unpublished]
apps/cli             the CLI, and the TUI it opens                        [dist: vitruvio]
apps/server          Vitruvio Server: query and ingest APIs, one image    [dist: vitruvio-server]
```

## The two contracts that carry weight

**The kernel is the floor.** It imports pydantic and the SDK's value types and nothing heavier. That is
load-bearing: `vitruvio config show` and `vitruvio brain use` must start in tens of milliseconds, and if
configuration lived beside the runtime then importing it would drag in `usearch` and the index registry.

**An app may import `vitruvio.runtime` and `vitruvio.kernel`, and may never import `boltzmann`.** If an app needs an
SDK type, the service layer is missing a method, and adding it there is what makes the same capability available to
all interfaces instead of one. Vitruvio Server uses it now; the same boundary will keep a future MCP server thin.

The one exception that nearly existed — `--actor-kind`, whose values are an SDK enum — was removed by having the CLI
take a string and the kernel coerce it. An exception list in `.importlinter` is a boundary that has started leaking.

[Vitruvio Server](apps/server/README.md) receives an OCI repository, tag and portable configuration per request.
Query keeps a disposable cache of verified layouts; ingest workers use disposable layouts and Redis for job state.

## Inside the service layer

`BrainService` is the surface every interface drives — one method per protocol operation, as ADR-0003 has it — and
it delegates each to the domain that owns it. It was one class of 3034 lines, four times the next largest file in
the workspace, and it grew that way because it was the only place an operation could land.

```mermaid
classDiagram
    class BrainService {
        +config
        +brain(capability)
        +60 operations, each delegated
    }
    class BrainSession {
        +config
        +brain(capability)
        +invalidate()
    }
    BrainService o-- BrainSession : owns one
    BrainService ..> LifecycleOps
    BrainService ..> InspectionOps
    BrainService ..> BrowsingOps
    BrainService ..> RegistrationOps
    BrainService ..> TaskOps
    BrainService ..> SourceOps
    BrainService ..> RetentionOps
    BrainService ..> IndexOps
    BrainService ..> PublishOps
    BrainService ..> InstallOps
    BrainService ..> ProjectOps
    BrainService ..> BenchmarkOps
    BrainService ..> EmbedderOps
    BrainService ..> RetrievalOps
    BrainService ..> CatalogOps
    BrainService ..> AuthenticityOps
    BrainService ..> MigrationOps
    SourceOps o-- FetchOps : one item at a time
    PublishOps o-- RemoteOps : shared endpoint
    InstallOps o-- RemoteOps
    LifecycleOps --> BrainSession
    InstallOps --> BrainSession
    RetrievalOps --> BrainSession
```

Only three arrows back to the session are drawn; every operations class takes it. That is the load-bearing part
rather than a detail: `InstallOps.pull` advances the pointer and calls `invalidate()`, so a brain handed out
earlier describes the composition that was just replaced. It can only invalidate what it can reach, which is why

> an operations class may hold the session, and may never hold a `Brain`.

<!-- operations:begin -->
| module | operations | capability | writes |
|---|---|---|---|
| `ops/lifecycle.py` | init, state, verify, history, info | INSPECT | yes |
| `ops/inspection.py` | resolvability, resolve, prove, module, roots | INSPECT | no |
| `ops/browsing.py` | blocks, content, content_range, export_content, related | INSPECT, BROWSE | yes |
| `ops/catalog.py` | catalog_show, catalog_tree, catalog_apply, catalog_browse, catalog_path | INSPECT, BROWSE, WRITE | yes |
| `ops/authenticity.py` | auth_keys, auth_status, auth_trust_root, auth_sign, auth_pin, auth_attribution, auth_plan_rotation, auth_countersign, auth_rotate, auth_revoke | INSPECT, WRITE | yes |
| `ops/migration.py` | plan_migration, migrate | INSPECT, WRITE | yes |
| `ops/registration.py` | register, replace, put_content | WRITE | yes |
| `ops/tasks.py` | define_task, task_schema, validate_candidates, commit_candidates, commit_rendition, ingest_run, pipelines | RETRIEVE, WRITE | yes |
| `ops/sources.py` | sources, source_kinds, scaffold_source, add_source, remove_source, pull_source, pull_all | WRITE | yes |
| `ops/retention.py` | plan_drop, drop, drop_by_producer, supersede, demote, prune, redact, policy | WRITE | yes |
| `ops/indices.py` | index_list, index_build, index_stats, index_verify, index_gc | INSPECT, RETRIEVE, WRITE | yes |
| `ops/benchmarking.py` | bench | RETRIEVE | no |
| `ops/embedders.py` | embedders, test_embedder, use_embedder | — | yes |
| `ops/diagnosis.py` | doctor | INSPECT | no |
| `ops/projects.py` | project, add_brain, remove_brain | INSPECT | yes |
| `ops/remote.py` | reference_for | — | no |
| `ops/publish.py` | pack, registry_check, push, push_all, tags | INSPECT, WRITE | yes |
| `ops/install.py` | plan_pull, pull, fetch | INSPECT, WRITE | yes |
| `ops/branches.py` | branch_current, branch_list, branch_create, branch_switch, branch_delete, branch_merge | INSPECT, WRITE | yes |
| `ops/reconcile.py` | declared_strategy, contains, plan, reconcile, status, resolve, accept_removals, continue, abort, tree | INSPECT, WRITE | yes |
| `ops/retrieval.py` | search, explain | RETRIEVE | no |
| `ops/sql.py` | sql, sql_explain, sql_schema | RETRIEVE | no |
| `ops/compound.py` | compound_search, compound_explain, compound_sql, compound_sql_explain | RETRIEVE | no |
<!-- operations:end -->

`ops/fetch.py` is absent because every one of its methods is private: it is one item of a pull, driven by
`ops/sources.py`. `ops/*.py` are the operations, which open brains. `runtime/*.py` beside them — `wire`, `mapping`, `assembly`,
`browse`, `block_rows`, `authorship`, `registry`, `distribution`, `indexset`, `vouch`, `query_diagnostics`,
`cross_brain` — are request-scoped or stateless helpers,
which do not. The naming is close enough to be worth stating: `ops/publish.py` publishes, `runtime/distribution.py`
transports; `ops/registration.py` registers a block, `runtime/registry.py` talks to an OCI registry.

`block_rows.project_rows` is the narrow shared projection used by browsing and catalog navigation. It accepts the
identities a caller has already selected, so a catalog directory does not instantiate `BrowsingOps` or widen into a
whole canonical-module scan. `AuthorshipAudit` caches joins for that one projection; only lifecycle audit operations
ask it to rehash a historical brain. The boundary and the compatibility split between retained snapshots and audit
commits are recorded in [ADR-0017](adr/0017-auditable-browse-projections.md).

`runtime/operation_catalogue.py` is the authoritative list of those protocol operations, and of what is true about
each one: which capability it needs, whether it changes anything, what kind of result it hands back, whether it names
a path on this host, and which coroutine *is* it — `push` and `push_async` are declared as one operation, so an
interface built over the catalogue offers six distribution operations rather than twelve. The table above is rendered
from it, as are the generated `BrainService` forwarding surface, the documentation metadata and the conformance
checks; `ops/reconcile.py` is marked there as the deliberate property-exposed exception rather than being absent.
Every declared fact is checked against the implementation by `test_operation_catalogue.py`, one-directionally: an
operation may declare more than it needs, never less. The reasoning is [ADR-0020](adr/0020-what-the-operation-catalogue-declares.md).

**Heavy imports stay inside functions.** `import vitruvio.runtime` costs ~124ms, and eager `vitruvio.indices`
(+24ms), `asyncio` (+17ms), `stats`, `embeddings` and `bench` would add ~50ms to every invocation, `--help`
included. `packages/runtime/tests/test_import_cost.py` fails if any of them leaks, in a subprocess because by the
time pytest runs it has imported most of them itself.

## Why a cost model rather than a heuristic router

Embedding one query costs about 4.5 ms locally. On a brain of a couple of hundred blocks that is more expensive than
reading the entire module, so "natural language means use the vector index" is simply wrong there — and it runs in
both directions: the same heuristic picks a term scan on a 100k-block brain where a bitmap-masked probe would have
been two orders of magnitude cheaper.

Only a cost model notices. Verified by running the CLI at two scales with the same code: at 3000 blocks `TermScan`
(13.4 ms) beats `SeqScan` (143 ms). At 4 blocks the scan is the cheaper one, and since the amendment of 2026-12-28 it
still loses there, because it ranks badly. Cost and expected recall decide together.

The reasoning is [ADR-0005](adr/0005-statistics-and-the-cost-model.md); the reader's view is
[chapter 6](docs/under-the-hood/the-planner.mdx).

## Where things are written down

- [`docs/`](docs/) — how to use it, in order.
- [`adr/`](adr/README.md) — why it is like this, one file per decision, never renumbered.
- [`skills/`](skills/README.md) — how an *agent* drives it. Authored once at the repository root and reached
  through a symlink from inside the package, so `vitruvio skills install` ships exactly what is under version
  control.
- `.claude/skills/` — skills for agents working *on* this repository, which is a different audience. Every one is
  marked with `metadata.internal: true`: `npx skills add` scans agent-specific directories as well as `skills/`, and
  that metadata keeps development tooling available locally without publishing it in the default catalog.
