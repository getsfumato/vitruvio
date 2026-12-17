# 32. Bounded canonical registration

Proposed extension to ADR-0021. The single register operation also accepts a verified,
short-lived snapshot. Only the ingest boundary opens a user path. Above 16 MiB,
automatic normalization is deferred to a separate derivative. Explicit requests
for oversized in-memory normalization fail before opening a write transaction.
