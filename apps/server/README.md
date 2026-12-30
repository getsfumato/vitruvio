# Vitruvio Server

The Vitruvio runtime over HTTP: a **query** API that reads any published brain, an **ingest** API that accepts jobs
against one, and a **worker** that runs them. Every request names an OCI repository and a tag. No brain or job state
lives on an instance: query keeps a disposable local cache of installed layouts, the worker installs into scratch
space, and Redis holds the ingest jobs and their results. One image, one command, three roles.

The user documentation is at [vitruvio.sh/docs/server](https://vitruvio.sh/docs/server); this file is the operator's
reference.

## Run it

One container, the query API only:

```sh
docker run --rm -e VITRUVIO_SERVER_INSECURE_LOCAL=1 -p 127.0.0.1:8080:8080 -e VITRUVIO_SERVER_ALLOWED_REGISTRIES=ghcr.io ghcr.io/getsfumato/vitruvio-server
curl -s localhost:8080/health/ready
```

Everything — query, ingest, worker and the Redis they share — from a checkout:

```sh
VITRUVIO_SERVER_INSECURE_LOCAL=1 docker compose -f apps/server/compose.yaml up
```

That publishes query on `8080` and ingest on `8081`. Registry credentials come from the shell or from a `.env`
beside the compose file (git-ignored); `VITRUVIO_VERSION=<version>` pins the image tag instead of `latest`.

From a checkout, without Docker:

```sh
uv sync --all-packages
VITRUVIO_SERVER_INSECURE_LOCAL=1 uv run vitruvio-server query                 # 127.0.0.1:8080
VITRUVIO_SERVER_INSECURE_LOCAL=1 uv run vitruvio-server ingest --port 8081    # needs a Redis on VITRUVIO_SERVER_REDIS_URL
VITRUVIO_SERVER_INSECURE_LOCAL=1 uv run vitruvio-server worker
```

## One image, three roles

`ghcr.io/getsfumato/vitruvio-server` has `vitruvio-server` as its entrypoint and `query` as its default argument:

```sh
docker run --rm -e VITRUVIO_SERVER_INSECURE_LOCAL=1 -p 127.0.0.1:8080:8080 ghcr.io/getsfumato/vitruvio-server            # query
docker run --rm -e VITRUVIO_SERVER_INSECURE_LOCAL=1 -p 127.0.0.1:8081:8080 ghcr.io/getsfumato/vitruvio-server ingest     # ingest API
docker run --rm --init -e VITRUVIO_SERVER_INSECURE_LOCAL=1 ghcr.io/getsfumato/vitruvio-server worker     # ingest worker
docker run --rm              ghcr.io/getsfumato/vitruvio-server --help
```

`docker stop` ends the worker within seconds, whatever it is doing: it removes its scratch space and releases its lease, and another worker claims
the interrupted job after two idle minutes. `--init` reaps the processes a job may leave behind. `compose.yaml` sets
`init: true`, a memory limit for each service and a size limit for each log.

### Resource limits

`compose.yaml` reads these from the environment: `VITRUVIO_QUERY_MEMORY` (2g), `VITRUVIO_INGEST_MEMORY` (512m),
`VITRUVIO_WORKER_MEMORY` (2g) and `VITRUVIO_REDIS_MAXMEMORY` (256mb). A query needs memory for every brain it keeps
open, so raise its limit together with the query cache. No queued job
is ever forgotten. At three quarters of the limit of Redis, `ingest` answers a retryable `503 QUEUE_UNAVAILABLE`, so that the
workers have room to finish the queued jobs. Above half of it, the workers shorten finished reports, oldest first and as
many as needed: each item keeps its outcome and its error, but `data` gives way to `"data_dropped": true`. The job's status
and its output stay. Above three quarters, a running job stores its items that way from the start. Only when Redis is over its limit are the
items of finished jobs removed altogether.

Every release publishes the image under its version and `latest`, for `linux/amd64` and `linux/arm64`. The
`vitruvio-server` distribution inside carries the same version as the CLI release it was cut with; `install.sh`
never installs it, because the CLI does not depend on it. A deployment pins the version; `latest` is for trying it.
To build locally, from the repository root:

```sh
docker build -f apps/server/Dockerfile -t ghcr.io/getsfumato/vitruvio-server:latest .
```

Anything that is not a role goes through the entrypoint's argument parser, so to run something else inside the
image pass `--entrypoint`:

```sh
docker run --rm --entrypoint python ghcr.io/getsfumato/vitruvio-server -c 'import vitruvio.kernel; print(vitruvio.kernel.__version__)'
```

## Configuration

Everything is read from the environment. `query` and `ingest` also take `--host` and `--port`.

| variable | default | does |
|---|---|---|
| `VITRUVIO_SERVER_HOST` | `127.0.0.1`; `0.0.0.0` in the image | interface query and ingest bind |
| `VITRUVIO_SERVER_PORT` | `8080` | port they bind |
| `VITRUVIO_SERVER_ALLOWED_REGISTRIES` | unset: **every remote registry is refused** | comma-separated hosts a request may name in `brain.repository`; `docker.io` covers Docker Hub. A `*` label matches one DNS label, e.g. `*.dkr.ecr.*.amazonaws.com` |
| `VITRUVIO_SERVER_ALLOW_DELEGATED_PUBLIC_REGISTRIES` | unset | `1` lets a request that brings `X-Registry-Authorization` name any public HTTPS registry. Off by default. Never falls back to the server's own registry credentials |
| `VITRUVIO_SERVER_ALLOWED_EMBEDDING_URLS` | unset | endpoints a request may name in `config.embedding.<kind>.base_url` |
| `VITRUVIO_SERVER_ALLOWED_EMBEDDING_MODELS` | unset: **no model that needs a key** | comma-separated `provider:model` pairs a request may name in `config.embedding` without a `base_url`, compared exactly. Read by query, ingest and the worker |
| `VITRUVIO_SERVER_ALLOWED_PROPOSER_MODELS` | unset: **no model can propose** | comma-separated `provider:model` pairs an item may name as its `proposer`, compared exactly. `structure` needs no listing |
| `VITRUVIO_SERVER_ALLOWED_OCR_MODELS` | unset: **no request can use OCR** | comma-separated `provider:model` pairs a request may name in `config.ingest.ocr`, compared exactly. The provider's key is the deployment's |
| `VITRUVIO_SERVER_ALLOWED_OCR_URLS` | unset | endpoints a request may name in `config.ingest.ocr.base_url`, compared exactly |
| `VITRUVIO_SERVER_JOB_CREDENTIAL_KEY` | required on hosted ingest and worker | Fernet key that encrypts delegated job credentials in Redis. Generate one with `Fernet.generate_key()`. The gateway token is not used |
| `VITRUVIO_SERVER_JOB_CREDENTIAL_KEY_PREVIOUS` | unset | comma-separated previous Fernet keys that may still decrypt during a rotation |
| `VITRUVIO_SERVER_REDIS_URL` | `redis://localhost:6379/0` | the Redis the ingest API and worker share; query ignores it |
| `VITRUVIO_SERVER_MAX_JOB_BYTES` | 8 MiB | ceiling on a job body; over it is 413 |
| `VITRUVIO_SERVER_ALLOWED_DOCUMENT_HOSTS` | unset: any public host | comma-separated, exact hosts an `https://` document may come from. Listed or not, a host that resolves to a private, loopback or link-local address is refused |
| `VITRUVIO_SERVER_MAX_DOCUMENT_BYTES` | 50 MiB | ceiling on one document download; a lower `config.ingest.max_bytes` also applies |
| `VITRUVIO_SERVER_S3_ENDPOINT` | AWS | an S3-compatible endpoint for `s3://` documents |
| `VITRUVIO_SERVER_LOCAL_REGISTRY` | unset | a filesystem registry of OCI layouts for development and tests; addressed by path, no credentials, exempt from the allowlist |
| `VITRUVIO_SERVER_INSECURE` | false | `true` allows a plain-HTTP registry |
| `VITRUVIO_REGISTRY_TIMEOUT` | `30` | seconds a registry may stay silent on a read before the request fails with a retryable `REGISTRY_FAILED`; the CLI reads it too. Uploads get the larger of this and 300. It bounds silence, so a slow transfer that keeps moving is never cut off |
| `VITRUVIO_SERVER_QUERY_CACHE_ENTRIES` | `4` | installed brains query keeps between requests |
| `VITRUVIO_SERVER_QUERY_CACHE_BYTES` | 2 GiB | their total size on disk. The most recent brain is kept even when it is larger |

Do not set the CLI's selection variables — `VITRUVIO_ACTOR_ID`, `VITRUVIO_BRAIN`, `VITRUVIO_CONFIG`,
`VITRUVIO_PROJECT` — in the server's environment. The request supplies the brain and the actor; an override is
refused (`ACTOR_OVERRIDE_REFUSED`) and every request fails.

Credentials are the ones vitruvio reads everywhere: `VITRUVIO_REGISTRY_USERNAME` / `VITRUVIO_REGISTRY_TOKEN` (or
`DOCKER_USERNAME` / `DOCKER_TOKEN`) for the registry; the provider's key (`OPENAI_API_KEY`, `VOYAGE_API_KEY`,
`COHERE_API_KEY`, …) for API embedders; the standard AWS variables for `s3://`. The worker reads `s3://` URIs with
that AWS identity and `https://` URIs as signed URLs. For governed brains, mount an SSH agent socket into the
worker and set `SSH_AUTH_SOCK`; the request names the authorized fingerprints to sign with.

### Where credentials may go

The request chooses the registry and may choose an embedding endpoint, and the environment holds the credentials
for both. The server therefore only presents credentials to destinations the operator listed:

- `VITRUVIO_SERVER_ALLOWED_REGISTRIES` — comma-separated registry hosts (`ghcr.io,registry.example:5000`;
  `docker.io` covers Docker Hub). A `*` is one DNS label (`*.dkr.ecr.*.amazonaws.com`). Wildcard matches, and
  hosts allowed only by `VITRUVIO_SERVER_ALLOW_DELEGATED_PUBLIC_REGISTRIES=1`, must be HTTPS DNS names whose
  A/AAAA answers are all public; the same check applies to the token realm and to redirects, and the
  connection uses the address that was checked. A `brain.repository` on any other host is refused with
  `DESTINATION_REFUSED` (403) before a registry client is built. Unset, every remote registry is refused
  unless delegated public registries are enabled and the request brings its own credential.
- `VITRUVIO_SERVER_ALLOWED_EMBEDDING_URLS` — comma-separated endpoints a request may name in
  `config.embedding.<kind>.base_url`, compared exactly after trimming a trailing slash. Any other endpoint is
  refused the same way.
- `VITRUVIO_SERVER_ALLOWED_EMBEDDING_MODELS` — comma-separated `provider:model` pairs a request may embed with when it
  names no `base_url`, so that it uses the provider's own endpoint and the deployment's key. When the request sets
  `runtime_model`, that is the name compared, and `options` cannot replace the model. Unset, every provider that needs
  a key is refused, and so is `openai-compatible`, which may have one; `hashing`, local models and Ollama are not. A
  table without a `base_url` in `VITRUVIO_SERVER_EMBEDDING_PROFILES` needs no listing on the services where that
  variable is set. An endpoint in `VITRUVIO_SERVER_ALLOWED_EMBEDDING_URLS` is approved for any model it serves. Set it on
  query, ingest and the worker.
- `VITRUVIO_SERVER_ALLOWED_PROPOSER_MODELS` — comma-separated `provider:model` pairs (`anthropic:some-model`) an item
  may name as its `proposer`. Unset, only `structure` and supplied candidates work. A provider named alone means its
  default model, and that pair has to be listed. Set it on ingest and on the worker.
- `VITRUVIO_SERVER_ALLOWED_OCR_MODELS` — comma-separated `provider:model` pairs (`openrouter:some/model`) a request
  may name in `config.ingest.ocr`. Unset, OCR is off, because the key that pays for it is the deployment's. A
  `base_url` must also be in `VITRUVIO_SERVER_ALLOWED_OCR_URLS`. Set both on ingest and on the worker.

**Upgrading from 0.56.0 or earlier:** the embedding and proposer lists are new, and without them those models are
refused. If callers use one, set the lists before upgrading. Jobs already queued with an unlisted model fail.

Keep both APIs on a private network. See Gateway credentials below before upgrading.

## API

All brain requests take `brain: {"repository": "registry.example/team/brain", "tag": "v1"}` and a portable
`config` object. The config may contain `actor`, `assisted_by`, `authenticity`, `policy`, `embedding`, `index`,
`planner`, and `ingest`. Server-local paths, source commands and credentials are excluded. The adapter validates
it through Vitruvio's project schema and writes a temporary `vitruvio.toml` so provenance uses the declared actor.
A `null` field means what an absent one means; a field the schema does not know is a `CONFIG_INVALID` (400).
Responses are the CLI's `--json` envelope. Both listening roles serve `/docs` and `/openapi.json`.

The query role exposes `POST /v1/search`, `/v1/explain`, `/v1/brain/state`, and `/v1/blocks/resolve`.
Search accepts the runtime's text, filters, mode, limit and expansion depth. Responses include the runtime's
evidence, snapshot and manifest digests, authenticity and warnings. Each request resolves its tag; a changed
manifest gets a fresh cache entry, and an install whose downloaded manifest is not the one resolved is refused
with `OCI_TAG_MOVED` (409) rather than served under the wrong digest. A governed head is also checked for
signatures published after it was cached -- they are referrers, so they do not move the manifest digest -- and
reinstalled when they changed. A governed unsigned head is served with a warning; an unauthorized head is refused
by the runtime's pull gate. Registry I/O runs off the event loop, and one brain's installation does not hold up
requests for brains already cached.

The ingest role exposes `POST /v1/ingestions` and `GET /v1/ingestions/{job_id}`. A job body adds explicit
`assisted_by` selection, optional `sign_with` fingerprints, and up to 100 mixed items:

```json
{
  "brain": {"repository": "registry.example/team/brain", "tag": "v1"},
  "config": {"actor": {"id": "alex@example.org"}},
  "assisted_by": [],
  "sign_with": [],
  "items": [
    {"kind": "document", "uri": "https://example.org/signed/document.md", "origin": "https://example.org/document.md", "media_type": "text/markdown", "proposer": "structure"}
  ]
}
```

To submit candidates, add an item with `kind: "candidates"`, the task returned by `task define`, and a matching
`boltzmann.candidates/v1` document under `candidates`. Each item gets a verdict.
The job continues after an item failure and publishes a new `ingest-<job_id>` tag when the brain changed. A
governed output is signed and checked before publication. The job reports `partial` when some items failed.
`ingest_run` registers canonical evidence before validating derived candidates; a failed document item may
therefore report `changed: true` and that evidence may be present in the published brain.

Both listening roles expose `/health/live` and `/health/ready`; ingest readiness checks Redis. Job results expire
after seven days.

Send an `Idempotency-Key` header to make a submission safe to repeat after a timeout. The same key with the same body
returns the job it already created, with its current status, and renews the delegated registry token of a job that has
not finished. A job that failed with `CREDENTIAL_EXPIRED` is queued again under its own id. To repeat a job that failed
for another reason, use a new key. The same key with a different body is refused with `409 IDEMPOTENCY_KEY_REUSED`.
Keys are 1 to 255 printable characters, last seven days, and are shared by every caller of the service, so use a UUID.

### How a job survives its worker

Each attempt at a job holds a lease in Redis (`vitruvio:ingest:lease:<job_id>`, 120 s, renewed every 10 s by
the worker's heartbeat). Every job-state write, the publication and the acknowledgement are conditioned on that
lease in the same Redis transaction, so an attempt whose heartbeats stopped -- paused, partitioned, or dead -- can
neither publish nor overwrite the work of the attempt that replaced it. A delivery idle for longer than the lease
is claimed by another worker; the scan carries Redis's `XAUTOCLAIM` cursor so an abandoned delivery behind busy
ones is still found.

The request body stays in the job hash until a terminal state is recorded, so an attempt interrupted at any point
can be resumed. Before pushing, a job records the exact manifest digest it is about to publish. A later attempt --
or the same attempt, after a push that raised once the registry had already taken the artifact -- resolves the
output tag, requires it to name that digest, installs and verifies it, and for a governed brain requires the head
to be authorized: the SDK uploads the manifest before its signature referrers, so the worker may have died between
the two. In that case the recovering worker signs the installed head with the request's `sign_with` keys, pushes
again, and verifies from the registry before reporting the job `completed`. If the registry cannot be reached to
decide, the job is left `running` with its state intact and the delivery pending, to be checked again rather than
reported `failed`.

### Drafts

`"publish": "draft"` publishes the result unsigned. The server never signs a draft: the job needs no `sign_with`, no
SSH agent and no key, on a governed brain too, and combining it with `sign_with` is refused with `422`. The result reports
`"authenticity": "unsigned"` with the output digest. A person then pulls the draft, reviews it and signs it on their own
machine.

Pull a draft into a new local brain. There, an unsigned head of a governed brain warns and does not fail. A local brain
that has already pulled a signed head from the same repository refuses it, because a missing signature is what an attack
that strips signatures looks like. Publishing drafts to an [`output`](#where-a-delegated-job-publishes) repository of their own avoids that too.

Without the field, or with `"signed"`, a governed brain needs `sign_with` as before. Upgrade every worker before
sending drafts: an older one rejects the job.

### One job per container

`vitruvio-server worker --once` handles at most one job and exits, so an orchestrator can give each job a fresh
container:

| exit | meaning |
|---|---|
| `0` | a job reached a terminal state; read its result from the ingest API |
| `3` | there was nothing to claim. A job that another worker holds, or left less than two minutes ago, does not count |
| `4` | the job is unfinished, for example because the registry is unreachable or the worker was told to stop. It stays queued, and a later worker claims it once it has been idle for two minutes |

### Gateway credentials

Set `VITRUVIO_SERVER_AUTH_TOKEN` in both private services to require a matching
`Authorization: Bearer ...` on every route except the two health probes.
The gateway can delegate a short-lived OCI pull or draft credential using
`X-Registry-Authorization: Bearer ...` or `X-Registry-Authorization: Basic ...`. Restrict the registry allowlist,
strip incoming client credentials at the gateway and use a private network.
The delegated token is bound to the normalized request repository. Query
installations reuse verified bytes only after resolving the manifest with the current credential on every call.
Both APIs refuse startup without a gateway token. Delegation is mandatory for hosted registry operations and jobs.
Upgrade workers before ingest, and drain delegated jobs before rolling workers back. For isolated development only, set `VITRUVIO_SERVER_INSECURE_LOCAL=1` on
all roles (or use `--insecure-local` for a standalone API) to permit ambient credentials and unauthenticated
access when no gateway token is configured. Workers deny S3 unless `VITRUVIO_SERVER_ALLOWED_S3_PREFIXES`
lists approved comma-separated directory URIs such as `s3://data/docs/`.

Redis is a secret-bearing service. Restrict access, protect transport and
disable command logging. A queued job retains its delegated credential,
encrypted with `VITRUVIO_SERVER_JOB_CREDENTIAL_KEY` until the job reaches a
terminal state; the ciphertext is then removed. Ingest and worker must share
that key. To rotate it, put the old key in
`VITRUVIO_SERVER_JOB_CREDENTIAL_KEY_PREVIOUS` until queued jobs have finished.
Never issue a real-repository write token to a draft worker.

### Where a delegated job publishes

A delegated job never writes to its source. It names a second repository and brings a second token for it:

```http
X-Registry-Authorization: Bearer <pull on the source>
X-Registry-Output-Authorization: Bearer <pull and push on output.repository>
```

```json
{"brain": {"repository": "registry.example/alice/book", "tag": "v1"}, "output": {"repository": "registry.example/drafts/alice"}}
```

Either header may also be `Basic <base64(username:password)>` for a registry that has no token realm.
The worker reads the source with the first credential, and publishes `ingest-<job_id>` to `output.repository` with the
second. A delegated submission that names no output, sends no output token, or names its own source is refused with
`403 DESTINATION_REFUSED` before anything is queued. Both tokens leave Redis when the job ends. The output token has to
outlast the job, waiting time included: a job whose token expired ends as `CREDENTIAL_EXPIRED`.

Upgrade every worker before sending `output`: an older one rejects the job.

### Query model selection

Set `VITRUVIO_SERVER_EMBEDDING_PROFILES` to a JSON object mapping exact model
tags to server-managed embedding tables (the same shape as `config.embedding`).
A single declared model in a verified snapshot can select a matching profile. The
tags are compared without their dtype, since stored precision does not change the model.
Explicit request configuration takes precedence. The endpoint allowlist
applies to both paths. Deploy only approved models and restart the service
after changing profiles. Search reports `data.embedding.declared` and
`data.embedding.effective` as tag lists and `data.embedding.semantic` as a
boolean. A plan with no vector operations reports no effective tags.
