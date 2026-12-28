"""Synthetic corpora with known ground truth, and a recall/latency harness.

Not published. It exists because a cost-based planner cannot be evaluated on a fixture: among a handful of blocks almost
any ranking puts the answer in the first ten, so a small test corpus would pass whatever the plan did.

Corpora here are generated *from* their relevance judgements, so recall is measurable rather than estimated.
"""

from __future__ import annotations

from vitruvio.bench.corpus import SUBJECTS, VOCABULARY, Corpus, Judgement, generate

__all__ = ["SUBJECTS", "VOCABULARY", "Corpus", "Judgement", "generate"]
