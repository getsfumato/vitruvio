# Media retrieval benchmark

After installing the bench extra and the passage runtime from #146, run
`vitruvio bench media --dataset benchmarks/media/fixtures/synthetic/dataset.json`.
Regenerate the small structural fixtures with `python benchmarks/media/generate.py`.
The placeholder bytes exercise ingestion and retrieval only. They do not measure extraction accuracy.

For real evaluation supply an external manifest. Each source pairs a relative original path and digest
with a relative worker output and rendition_digest. Both hashes use the sha256: prefix. Include the
recording start (occurred_at with timezone) for audio. Each query has text in query and either a
one-based page or start and end in seconds. Optional window_seconds sets temporal tolerance.
Reference transcripts enable CER by default. Select metrics explicitly for whitespace-based WER.
Content and query language metadata are optional. No language determines search mode or filters.
Results use exact source grounding, report page and time queries separately and include model tags,
rank metrics, wall-time percentiles and process peak RSS in platform units.
