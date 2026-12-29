# Product

<!-- impeccable:product-schema 1 -->

What design work on Vitruvio should know before it starts. Facts marked *(inferred)* were read from the
documentation and the ADRs and have not been confirmed by a maintainer.

## Platform

web

The surface this record was written for is a terminal interface, which the schema has no value for. The
documentation site is the only web surface in this repository.

## Users

- People who keep material they will come back to, such as lecture notes, papers and recordings, and want to find
  things in it from a terminal. *(inferred)*
- People who set up knowledge for agents: they create and publish the brains that agents then read and write through
  the same CLI with `--json`. *(inferred)*

## Product Purpose

Vitruvio is the runtime for a Boltzmann brain: portable, verifiable, model-agnostic knowledge that any model can read
and none of them owns. It keeps the evidence and what was derived from it, and returns evidence rather than prose.

Success in the terminal interface is a person creating a brain, adding their first file and finding something in it
without reading the reference first. *(inferred)*

## Positioning

Every block is named by the hash of its bytes, every snapshot can be verified, and a governed brain says who signed
it. A search returns blocks with their provenance and has no answer field.

## Operating Context

- `vitruvio browse` and `vitruvio setup` are for a person at a terminal. Every other command serves people and agents
  and takes `--json`.
- Brains live in folders on this computer, alone or several to a project, and are published to OCI registries.
- Models run on this computer or behind an API. The interface has to say which, because it decides where the text goes.

## Capabilities and Constraints

- Whether a brain is governed is decided once. Vitruvio asks and never recommends, and the words *governed* and
  *ungoverned* stay on screen.
- Reading a module, filtering it and searching it are three different things and never share a control.
- A block previews as the media type it claims.
- Images are drawn with half-blocks, because terminal image protocols print garbage where they are not supported.
- The interface holds no protocol logic. It calls the service layer.

## Brand Commitments

- The name is written *vitruvio* in the interface and in commands.
- One dark theme of ink and gold. A color means one thing: a memory type, a verdict or the cursor.

## Evidence on Hand

- `docs/`, `adr/` and `packages/bench`. There are no testimonials, user studies or usage figures. Do not invent any.

## Product Principles

1. Show what is stored before what describes it.
2. A decision that cannot be undone is the person's, and is said to be one.
3. Say what is missing and the command that fixes it.
4. Nothing on screen claims more than the brain can prove.

## Accessibility & Inclusion

Everything works from the keyboard. Color is never the only sign: a state always has a word or a mark beside it.
No formal standard has been set.
