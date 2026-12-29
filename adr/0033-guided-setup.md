# ADR-0033: Guided Setup

**Decision status:** Accepted.

## Context

Creating a brain took one command, and making it useful took several more: a model for text, another for images,
transcription, a policy, a namespace. Each is a key in `vitruvio.toml` with its own page. `vitruvio browse`, where a
person starts, could open a brain and could not make one: with nothing to open, it named a CLI command and stopped.

## Decision

### 1. `vitruvio setup` asks, and the other commands do not

It is a screen for a person, like `browse`: it refuses `--json` and a stdout that is not a terminal, and names the
commands that do the same without asking. It adds no capability. What it writes, `project init`, `brain init` and
`config set` can write.

### 2. Only what has no answer is required

A brain needs a name, a writer and a decision about signatures. Every other step starts from the default that would
apply anyway, so `ctrl+r` goes from the first step to the review. The file holds only what differs from the defaults,
so somebody who accepts them all gets the same short file `brain init` writes.

### 3. Governance has no default here

`brain init` defaults to ungoverned because a flag has to mean something when it is absent. A form does not have that
excuse. Nothing is selected, the review refuses to go on, and neither option is recommended, which is the rule the
onboarding guide already follows.

### 4. The review is the only place that writes, and it writes all or nothing

Until then the answers are a draft in memory. Applying it makes the project file, the layout and the registration
together. If making the brain fails, an agent that refuses to sign for example, what was created is removed and the file
that was there is put back byte for byte. An existing folder is refused before anything starts, because undoing deletes.

Remembering the new brain on this computer comes last and is not part of that. If only that fails, the brain stays and
setup says how to open it by its path: it is complete, and may already be signed.

### 5. Every key is asked for or listed as not asked

`vitruvio.cli.setup` declares the settings it asks for and, for each of the others, why it does not. A test compares
the two with the schema, so a new key cannot be added and forgotten.

### 6. Readiness is asked of the machine, and is not a condition

Whether Ollama answers, whether a key is set and whether a package is installed are shown beside each choice with the
command that fixes it. A provider that is not ready can still be chosen: the file is shared, and the person writing it
may not be the one who runs it. Keys are never asked for or stored, only the name of their variable is shown.

### 7. A model chosen here replaces the one chosen for this machine

`config embedder use` records a local choice that wins over the file. Setup shows the model a search uses today, local
choice included. If the person changes it, the local choice is forgotten, because otherwise the new one would be
written and have no effect. Going back to what the file already says is a change too, although no key is written.

## Consequences

The decisions are in a module with no interface, so they are tested without a terminal and `browse` can open the same
screens.

A list of suggested models goes stale. It is short, every entry is tested for a known width, and any other model can
be written by hand.

Settings are per project, and the screen says which other brains share them. Making them per brain would need a
change to the file, not to this screen.

The variables of the hosted server are not part of this. They configure a deployment, not a brain.
