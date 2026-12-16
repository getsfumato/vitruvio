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
