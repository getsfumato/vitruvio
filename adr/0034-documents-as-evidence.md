# ADR-0034: PDF And Word As Evidence

**Decision status:** Accepted. Extends ADR-0008 and ADR-0028.

## Context

A PDF had a view only with the `[vision]` extra, which the server image does not install, and Word had none. Without a
view, `ingest run` handed the proposer the bytes of a container. Nothing said that a page was a scan.

## Decision

- **The original is the evidence, always.** A document no library can read is still registered, without a view and with
  the reason. The exception is a pipeline the caller named: that is an instruction, and it fails.
- **`pdf-markdown` uses `pdf-inspector`, `docx-markdown` uses `mammoth`.** Both are regular dependencies. The first
  recovers headings and says which pages have no readable text. These and PDFium are pinned to one exact version, which is part of
  the pipeline version, because it decides a content-addressed view. Upgrading one is a deliberate change.
- **This relaxes ADR-0008, which refused HTML libraries.** The objection there was drift on a dependency bump. An exact
  pin removes it, and neither format has a parser in the standard library.
- **The parsers run in a child process** without credentials, with a time limit and, on Linux, a memory limit. A file
  that crashes a parser costs that file.
- **What was not read is reported by number.** Never guessed, and never left out silently. PDFium supplies the text of
  pages the first library empties or reads only in part, and counts the pages again: a file two readers count differently is
  refused. A page is listed for a picture when it takes an eighth of the page with no text over it. What a Word file
  shows and the view cannot hold, such as a chart, is counted.
- **A Word file does not configure its own reading.** The style map mammoth accepts inside a file is ignored.
- **`pdf-text` stays registered**, so the views it made can be reproduced. It is no longer suggested.

### Reading with a model

- **Off by default and without a default model.** Turning it on sends pages to a provider, so a person names it.
- **What a model reads is a passage, never the view.** It can differ between two runs, and ADR-0008 asks for the same
  bytes every time. The passage cites `page=N` or `image=N`.
- **It is committed without review, and this amends ADR-0028**, which asked for one. The producer records
  `method: model`, `review: true`, the provider, the model and the prompt version, so every unreviewed reading can be
  found, replaced or dropped. A rendition a person supplied is never replaced by a model.
- **A hosted provider has no `base_url`.** A project file is shared, and must not be able to send a key elsewhere.
- **The call happens outside the write transaction.** A failed page is reported and the ingest goes on.
- **`.vitruvio/ocr.json` remembers page numbers, never text.** An empty page leaves no block to show it was read, and
  text kept there would survive a redaction.

## Consequences

- Registering a PDF again that had a `pdf-text` view makes a second canonical block.
- A model that reads the unread pages produces a rendition under ADR-0028, never part of the view.
- A Word file is counted in pictures, not pages: a `.docx` has no pages until something lays it out.

## Rejected

- **MarkItDown.** It brings a larger dependency tree, and uses mammoth for Word.
- **A Docker worker for every document**, as audio has. Reading a Word file should not need Docker.
