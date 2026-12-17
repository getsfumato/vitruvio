"""Deterministic retrieval checks without model downloads."""

from vitruvio.cli.media_bench import score


def test_temporal_tolerance_never_matches_a_different_original():
    gold = [{"query": "Q01", "digest": "A", "start": 20, "end": 25, "window_seconds": 5}]

    def search(query, **options):
        assert query == "Q01"
        assert options == {"mode": "auto", "limit": 10, "include_media": True}
        return {"matches": [{"media": [{"blob": blob, "fragment": "#t=26,28"}]} for blob in ("B", "A")]}

    result = score(gold, search, "auto")
    assert result["mrr"] == 0.5
    assert result["recall"] == {"@1": 0, "@5": 1, "@10": 1}
