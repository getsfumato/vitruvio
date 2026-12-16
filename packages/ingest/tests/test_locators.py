import pytest

from vitruvio.ingest.locators import display_locator, parse_locator, validate_locator


@pytest.mark.parametrize(
    ("raw", "kind"),
    [
        ("line=0,12", "line"),
        ("lines:40-58", "line"),
        ("char=3,9", "char"),
        ("[page 3]", "page"),
        ("page=1", "page"),
        ("page=3&xywh=percent:12.1,7.4,36.4,1.6", "region"),
        ("xywh=10,20,30,40", "region"),
        ("xywh=pixel:0,0,1,1", "region"),
    ],
)
def test_locators(raw, kind):
    assert validate_locator(raw)["kind"] == kind


@pytest.mark.parametrize(
    "raw", ["unknown", "t=2,2", "page=0", "xywh=percent:99,0,2,1", "xywh=1,1,0,2", "line=2,1", "t=-1,2"]
)
def test_unknown_is_preserved(raw):
    assert parse_locator(raw) is None
    assert display_locator(raw) == "#" + raw
    with pytest.raises(ValueError, match="invalid"):
        validate_locator(raw)


def test_bounds():
    raw = "t=62.40,67.85&speaker=A"
    assert validate_locator(raw, duration_ms=67850) == {
        "kind": "time",
        "start_ms": 62400,
        "end_ms": 67850,
        "speaker": "A",
    }
    assert display_locator(raw).endswith("(1:02)")
    with pytest.raises(ValueError, match="invalid"):
        validate_locator(raw, duration_ms=67849)
    with pytest.raises(ValueError, match="invalid"):
        validate_locator("page=3", pages=2)
