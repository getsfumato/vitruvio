---
name: vitruvio-onboarding
description: Guide a person through creating a first Boltzmann brain with vitruvio, standalone or inside a project, governed or ungoverned, and confirm it works. Use when the user is new to vitruvio, asks to set up, create, start or initialize a brain or project, asks whether they need a project, or asks what governed means before creating anything.
allowed-tools: Bash(vitruvio:*), Read
---

# A first brain

<!-- Mirrors docs/onboarding/*.mdx. Change the flow in both places. -->

Creating a brain is one command. Two things about that command cannot be changed afterwards — whether the brain
is governed, and, less strictly, whether it stands alone or belongs to a project — so this skill is mostly about
getting those two decisions made **by the user, on purpose**, before anything is written. Nothing here creates a
brain until both are decided.

Everything below assumes the habits of the `vitruvio` skill: pass `--json`, branch on `ok` then `error.code`, and
read `warnings` even when `ok` is true.

If the user would rather do this themselves, tell them to run `vitruvio setup` in their own terminal. It asks the same
questions on screen and also covers image search, scanned documents, recordings and index settings. You cannot run it: it needs a terminal
and has no `--json`. `vitruvio setup --settings` changes those settings later.

## 1. Look before asking

```bash
vitruvio --version
vitruvio project list --json
vitruvio config path --json
```

- If `vitruvio` is not installed, give the user the install line and stop. Do not run it for them: an installer is
  their decision.

  ```bash
  curl -fsSL https://vitruvio.sh/install.sh | sh
  vitruvio --version
  ```

- If `project list` names a project, or `config path` finds a `vitruvio.toml` above the working directory, the user
  is already inside a project. The path from here is *add a brain to it*, never *init a second project*. Show them
  what it holds with `vitruvio project show --json` before proposing anything.

## 2. Decision one: standalone, or in a project

Explain the difference in one paragraph, in the user's language. A brain is the unit of publication. A **project**
is what several brains share — one actor, one retention policy, one embedder, one registry account — in one
`vitruvio.toml`, with a repository per brain derived as `<namespace>/<project>-<brain>`.

Here a recommendation is welcome: one subject and one writer → standalone; several subjects that publish separately,
several people, or a brain that will live beside others → a project. A standalone brain can join a project later with
`project add NAME --path PATH --no-create`, so the cheaper mistake is standalone.

## 3. Decision two: governed, or ungoverned

Treat both `brain init` and the destination of `brain migrate` as an irreversible trust choice. Governance belongs
in genesis and cannot be added to that same brain later. If the user has not chosen, stop before either command and
ask, in the user's language, whether the new brain should be **governed** or **ungoverned**. Offer exactly those two
protocol choices, keeping the words `governed` and `ungoverned` visible. Do not rename them as personal, shared,
public, or similar categories; do not recommend or select a default; and do not create anything until the user
answers.

Explain the choices as:

- **ungoverned** — integrity, provenance and retention still apply, but the head has no trust root and remains
  unsigned; or
- **governed** — a trust root names the public keys whose signatures consumers may accept.

Never let the CLI defaults make this decision silently: `brain init` defaults to ungoverned, while migration
defaults to governed. For ungoverned, omit `--governed` on init and pass `--no-governed` explicitly on migrate.

For a governed brain, do not choose authorities on the user's behalf. Ask for all of these before creating it:

1. Each authority's canonical two-field Ed25519 public key (`ssh-ed25519 BASE64`), never a private key.
2. The canonical actor `subject` that key represents.
3. The scopes that key receives: `ingest`, `commit`, `drop:canonical`, `redact`, `govern`, or `propose`.
4. `govern_quorum`, and which authorized fingerprints currently loaded in `ssh-agent` will sign the genesis.
   `vitruvio auth keys --json` lists them; `ssh-add` is the user's step, not yours.

Explain the permission boundary while asking: scopes authorize a signature in the eyes of a verifier; they do not
grant filesystem access or stop somebody modifying a local copy. OS permissions control local writes, retention
policy controls allowed removal operations, registry credentials control publication, and the trust root controls
which resulting snapshots consumers call authorized.

Use `--governed --sign-with FINGERPRINT` only when the user explicitly wants every supplied key associated with the
configured actor and granted every scope. For distinct subjects or least-privilege scopes, author a reviewed
`TrustRoot` TOML/JSON document from the answers and pass `--trust-root`; do not take the all-scope shortcut merely
because it is shorter. A trust root must include at least one active `govern` holder, and its quorum must be
reachable. Expect the CLI to warn when the quorum equals the number of `govern` holders — losing one key would then
freeze governance permanently — and relay that warning rather than swallowing it.

## 4. Decision three: who writes, who assists, and the policy

Every write is attributed, and the declaration in `vitruvio.toml` is what it is attributed to. Two questions,
both mandatory, both answered by the user and never inferred:

1. **Which email is the actor.** A lowercase address (`ana@example.org`) that identifies the person; it is hashed
   into every block and cannot be normalized or changed afterwards. Ask for it in so many words. Do not take it
   from git config, `$USER`, a previous project, or your own identity, and do not offer a namespaced name here:
   the actor is the person, and you are an assistant.

   For a brain that goes **into a project**, the question has a second half, and it is asked every time: read the
   project's actor with `vitruvio --json --project NAME config show` and ask whether this brain is written by
   **that actor** or by **somebody else**. Name the project's actor in the question -- "the project's actor is
   `ana@example.org`; is this brain hers, or does another person keep it?" -- and do not pick for the user, because
   the project's actor is the silent default and a brain attributed to the wrong person cannot be fixed afterwards.
   The project's actor means plain `project add`; somebody else means `project add BRAIN --actor MAIL` (or
   `[brains.BRAIN.actor] id = "MAIL"`), which declares that brain's own actor.
2. **Which agents will assist this brain.** One canonical namespaced id per agent that will write into *this* brain
   (`anthropic/claude-code`, `openai/codex`), optionally with a display name and model. Name yourself if you will
   be one of them. They are declared per brain, so a project with several brains answers this once per brain.

Both are written into `vitruvio.toml` by the commands below and become the only accepted values afterwards: a later
`--actor` naming somebody else is refused, and a `--assisted-by` naming an undeclared agent is refused. State both
back to the user before creating anything.

`brain init --policy` takes `conservative` (the default), `permissive` or `archival`. Unlike governance, leaving the
default is acceptable when the user has no opinion — say that the default was taken.

## 4a. Choose text embeddings

Ask whether this brain should use deterministic hashing/BOW, an OpenAI-compatible endpoint, or a local
Sentence Transformers model. Hashing/BOW is the default when the user declines a model; explain that it ranks
words but does not understand synonyms. Keep the model's canonical identity (for example
`openai/text-embedding-3-small`) separate from the runtime that reaches it (`openai`, `openrouter`, `ollama`,
`cohere`, `voyage`, `openai-compatible`, or `local-st`). Credentials belong in the environment, never in
`vitruvio.toml` or local state.

For a shared project model, write `[embedding.text]` with `provider`, `model`, `model_id`, `revision`, and `dims`
when needed. After creating the brain, select this machine's runtime with
`vitruvio --brain PATH config embedder use PROVIDER MODEL --model-id OWNER/MODEL --dims N --revision REV --json`.
The CLI inherits revision and dimensions from the shared declaration when the canonical model identity matches;
pass them explicitly when configuring an imported brain without that declaration.
Use `--runtime-model` when the endpoint's model alias differs and `--base-url` for a custom compatible endpoint.
For a local model, install `vitruvio[local]` and use provider `local-st`; weights load only when retrieval needs
them and remain in RAM for later calls. If the user chooses no model, say that `hashing/bow` will be used.

## 4b. Ask about scanned documents

Ask whether the user will add PDF or Word files with scanned pages or pictures of text. Say both halves: the text of
those files is always read on this machine, and scans are not, unless a model reads them. Without one they are kept and
listed as unread, which is a good default for someone with no scans.

If they want a model, the provider and the model are theirs to name; there is no default. Unless the model runs on this
machine, say that **those pages are sent to** whoever runs it and wait for a yes before enabling it. That covers
`openrouter`, `openai`, `anthropic`, any `ingest.ocr.base_url` on another host, and an Ollama model tagged `cloud`, which
runs on ollama.com. For `openai-compatible`, set `ingest.ocr.base_url` right after the provider. To change a provider that is
already enabled, set `ingest.ocr.enabled false` first, and `ingest.ocr.base_url null` if there was an address. After
creating the brain:

```bash
vitruvio --json --brain PATH config set ingest.ocr.provider PROVIDER
vitruvio --json --brain PATH config set ingest.ocr.model MODEL
vitruvio --json --brain PATH config set ingest.ocr.enabled true
```

In that order: enabling it without a model is refused. The setting is shared by every brain of a project. The key goes in
the environment, never in the file. The `documents.ocr` row of `inspect doctor` says whether the model can be asked.

## 5. Create — four recipes

Always with `--json` and `--actor ACTOR`, and with one `--assisted-by AGENT` per declared agent on the command that
creates the brain. Replace the placeholders with what the user answered.

Standalone, ungoverned:

```bash
vitruvio --json --actor ACTOR --assisted-by AGENT brain init PATH
```

Standalone, governed:

```bash
vitruvio --json --actor ACTOR --assisted-by AGENT brain init PATH --governed --sign-with FINGERPRINT --govern-quorum N
vitruvio --json --actor ACTOR --assisted-by AGENT brain init PATH --trust-root root.toml   # distinct subjects or scopes
```

In a project, ungoverned — `project init` only if step 1 found no project:

```bash
vitruvio --json --actor ACTOR project init NAME --namespace HOST/ACCOUNT     # --namespace only if they know where it publishes
vitruvio --json --project NAME --assisted-by AGENT project add BRAIN --description "..."                 # the project's actor
vitruvio --json --project NAME --assisted-by AGENT --actor MAIL project add BRAIN --description "..."   # this brain's own actor
```

In a project, governed. `project add` has no governance flags and **always creates an ungoverned brain**, so the
genesis comes from `brain init` and `project add` only declares it:

```bash
vitruvio --json --actor ACTOR project init NAME
vitruvio --json --project NAME --actor ACTOR --assisted-by AGENT brain init ./brains/BRAIN --governed --sign-with FINGERPRINT
vitruvio --json --project NAME --assisted-by AGENT project add BRAIN --path ./brains/BRAIN --no-create
```

A brain the user wants no agent in gets no `--assisted-by`; say so explicitly rather than omitting it silently. To
declare agents for a brain that already exists, `vitruvio --json --project NAME config set 'brains.BRAIN.assisted_by'
'[{"id":"AGENT","kind":"agent"}]'` writes the same table (and loses comments in the file, which the command warns
about).

Run inside the project directory, `brain init` finds the project's `vitruvio.toml` and writes no second one; the
envelope's `data.config_file` is `null` in that case, which is correct.

## 6. Confirm, and report both results separately

```bash
vitruvio --json --brain PATH brain verify
vitruvio --json --brain PATH auth status
vitruvio --json --brain PATH brain state
vitruvio --json --project NAME project show          # in a project
```

`brain verify` is integrity; `auth status` is authenticity. Report each on its own line. On an ungoverned brain,
`auth status` reporting no trust root is the expected description, not a failure. Then run
`vitruvio --json --brain PATH inspect doctor` and relay every row whose `severity` is `warn` or `fail`, with its
`remedy`; a `skip` on the registry is normal, because doctor does not touch the network unless asked.

Also run `vitruvio --json --brain PATH config show` and read the actor and the declared collaborators back to the
user, word for word. That is the last moment a wrong email or a missing agent is cheap to fix.

## 7. First evidence

```bash
vitruvio --json --brain PATH source register FILE
vitruvio --json --brain PATH index build
vitruvio --json --brain PATH search "TEXT"
```

Say what came back is an evidence bundle — block ids and provenance — and that the prose is the user's, or yours,
with citations only to block ids the brain returned.

## 8. Where to go next

- interpreting the evidence with a model → `vitruvio-ingest`
- publishing, or installing somebody else's brain → `vitruvio-dist`
- a published copy already exists, or a push exits 8 → `vitruvio-sync`
- one question across several brains of the project → `vitruvio-compound`
- a pre-0.9 brain to bring forward → `brain migrate`; its destination is a genesis, so step 3 applies, and it
  defaults to governed

## Never

- Run `brain init`, `project add` or `brain migrate` before both decisions are made and stated back to the user.
- Invent, infer or default the actor's email, or put your own identity in `--actor`.
- Add a brain to a project without asking whether the project's actor or another person writes into it.
- Pass `--actor` to any command other than `brain init`, `project init` or `brain migrate` once `vitruvio.toml`
  declares one; it is refused, and the declaration is the thing to change.
- Pass `--assisted-by` for an agent the brain has not declared. Stop and ask the user to declare it instead.
- Enable `ingest.ocr` with a model that runs elsewhere before the user agreed to send it their scanned pages.
- Choose the governance, or rename the two choices into friendlier categories.
- Ask for, read, or pass a private key. Only fingerprints from `auth keys` and public keys ever appear.
- Run `brain use`; pass `--project` and `--brain` instead.
- Pass `--force` to anything during onboarding.
- Offer `project add` as the way to create a governed brain.
- Run `browse`: it is an interface for a person and refuses `--json`.
