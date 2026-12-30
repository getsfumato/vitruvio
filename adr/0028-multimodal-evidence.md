# ADR-0028 — Located evidence for audio, documents and images

Proposed for #113. Extends ADR-0008. An author supplies the original bytes.
An ASR transcript, OCR result or generated description is a derived rendition.
Only a publisher-supplied transcript may itself be registered as evidence.

## Representation

- Preserve the canonical block and its content digest. An image is a canonical
  image block indexed by its own id in the SigLIP2 space. Keep the text index
  independent. Each space has its own tag, preprocessing and reference probes.
- Store rendition data as a derived block with content pointing to a JSON blob.
  Record the input digest, producer, model revision, runtime, precision and
  parameters, plus the ordered words or layout elements and their locations.
- Derive passages of at most 4,000 characters. Split audio at sentence boundaries
  in 30–60 second windows. Audio passages are episodic with occurred_at supplied
  by the source context. Never invent an event date from the ingestion clock.
  Document and image passages are semantic. Preserve page and bounding box.
- Each candidate cites one canonical source. Concepts are independent of
  segments. Facts and relations carry a locator and quote the rendition.
  Commit concepts and passages before referencing them. Missing grounding,
  uncertain ASR and unverified visual facts require review before promotion.

## Locator contract

Keep the original string. Time is t=start,end in seconds, optionally followed
by &speaker=label. Page numbers start at one. Regions use xywh=percent:x,y,w,h
or pixel coordinates and may follow page=N&. Line and character offsets use
line=start,end and char=start,end. Accept lines:40-58 and [page 3] when reading.
Unknown historical values retain their text and have a null parsed segment.
Reject invalid new media candidates and segments outside probed bounds.
No wire change to pyboltzmann. Video, diarization and VLM descriptions follow later.

## Amendment

ADR-0034 commits the text a configured OCR model reads without prior review. It is marked as unreviewed and names the
model.
