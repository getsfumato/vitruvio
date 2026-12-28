from unittest.mock import Mock

from vitruvio.runtime.media_results import with_media


def test_scoped_media():
    service = Mock()
    service.resolve.return_value = {
        "memory_type": "canonical",
        "payload": {"media_type": "audio/mpeg", "blob": "digest", "size": 42},
    }
    raw = {
        "matches": [
            {
                "memory_type": "semantic",
                "sources": [{"block_id": "one", "locator": "t=12.4,57.85"}, {"block_id": "one", "locator": "custom"}],
            }
        ]
    }
    media = with_media(service, raw)["matches"][0]["media"]
    assert media[0]["fragment"] == "#t=12.4,57.85"
    assert media[1]["segment"] is None
    assert media[1]["locator"] == "custom"
    service.resolve.assert_called_once_with("one")
    assert "media" not in raw["matches"][0]


def test_a_malformed_locator_is_returned_raw_and_does_not_fail_the_search() -> None:
    from types import SimpleNamespace

    canonical = {"memory_type": "canonical", "payload": {"media_type": "audio/mpeg", "blob": "sha256:b", "size": 1}}
    service = SimpleNamespace(resolve=lambda _block_id: canonical)
    for raw in ("t=9,1", "t=", "xywh=percent:90,90,90,90", "page=0", "\x00", "t=" + "9" * 400):
        hit = {"block_id": "s", "memory_type": "semantic", "sources": [{"block_id": "c", "locator": raw}]}
        (media,) = with_media(service, {"matches": [hit]})["matches"][0]["media"]
        assert (media["locator"], media["segment"], media["fragment"]) == (raw, None, "")
