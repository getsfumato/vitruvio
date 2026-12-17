# 31. Windowed history audits

Proposed. Extends ADR-0017. Audit the requested window after ordering the complete history.
Zero requests no rows. Total includes unresolved and retained rows. The CLI skips the
independent retained view. API callers retain both by default. Pagination is unanchored.
Compare the first ancestry digest between requests and restart if HEAD changes.
