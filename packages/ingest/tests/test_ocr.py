"""The OCR client against a fake provider, and the pictures it is given."""

from __future__ import annotations

import base64
import io
import json
import time
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image, ImageDraw
from pydantic import ValidationError

from vitruvio.ingest import ocr
from vitruvio.ingest.documents import PDF, WORD, extract, pictures
from vitruvio.kernel.config import OcrSpec

DOCUMENTS = Path(__file__).parents[3] / "tests" / "fixtures" / "documents"
OPENAI = {"choices": [{"finish_reason": "stop", "message": {"content": "Hello"}}]}


@pytest.fixture(autouse=True)
def _keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VITRUVIO_OPENROUTER_API_KEY", "router-key")
    monkeypatch.setenv("VITRUVIO_ANTHROPIC_API_KEY", "claude-key")
    monkeypatch.setenv("VITRUVIO_OPENAI_API_KEY", "openai-key")
    monkeypatch.setattr(ocr, "MAX_WAIT", 0.0)
    monkeypatch.setattr(ocr, "ATTEMPTS", 2)


def reader(handler: Any, provider: str = "openrouter", **extra: Any) -> ocr.OcrReader:
    spec = OcrSpec.model_validate({"enabled": True, "provider": provider, "model": "some/model", **extra})
    return ocr.OcrReader(spec, transport=httpx.MockTransport(handler))


def read(engine: ocr.OcrReader, *numbers: int, seconds: float = 30) -> ocr.Reading:
    return engine.read(dict.fromkeys(numbers or (1,), b"jpeg"), deadline=time.monotonic() + seconds)


class TestRequests:
    @pytest.mark.parametrize(
        ("provider", "limit", "url"),
        [
            ("openrouter", "max_tokens", "https://openrouter.ai/api/v1/chat/completions"),
            ("openai", "max_completion_tokens", "https://api.openai.com/v1/chat/completions"),
        ],
    )
    def test_the_openai_shape(self, provider: str, limit: str, url: str) -> None:
        seen: list[httpx.Request] = []

        def answer(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json=OPENAI)

        assert read(reader(answer, provider)).texts == {1: "Hello"}
        body = json.loads(seen[0].content)
        assert str(seen[0].url) == url
        assert seen[0].headers["authorization"].startswith("Bearer ")
        assert limit in body
        image = body["messages"][0]["content"][1]["image_url"]["url"]
        assert image == "data:image/jpeg;base64," + base64.b64encode(b"jpeg").decode()

    def test_the_anthropic_shape(self) -> None:
        seen: list[httpx.Request] = []

        def answer(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            content = [{"type": "thinking", "thinking": "..."}, {"type": "text", "text": "Hello"}]
            return httpx.Response(200, json={"stop_reason": "end_turn", "content": content})

        assert read(reader(answer, "anthropic")).texts == {1: "Hello"}
        assert str(seen[0].url) == "https://api.anthropic.com/v1/messages"
        assert seen[0].headers["x-api-key"] == "claude-key"
        assert json.loads(seen[0].content)["messages"][0]["content"][0]["source"]["media_type"] == "image/jpeg"

    def test_a_local_server_needs_no_key(self) -> None:
        def answer(request: httpx.Request) -> httpx.Response:
            assert "authorization" not in request.headers
            assert str(request.url) == "http://box:11434/v1/chat/completions"
            return httpx.Response(200, json=OPENAI)

        assert read(reader(answer, "ollama", base_url="http://box:11434/v1/")).texts == {1: "Hello"}


class TestAnswers:
    @pytest.mark.parametrize(
        ("content", "expected"),
        [("[no text]", ""), ("```markdown\n# A\n\nb\n```", "# A\n\nb"), ("  spaced  ", "spaced")],
    )
    def test_what_counts_as_the_transcription(self, content: str, expected: str) -> None:
        body = {"choices": [{"finish_reason": "stop", "message": {"content": content}}]}
        assert read(reader(lambda _: httpx.Response(200, json=body))).texts == {1: expected}

    @pytest.mark.parametrize(
        ("body", "reason"),
        [
            ({"choices": [{"finish_reason": "length", "message": {"content": "cut"}}]}, "answer-too-long"),
            ({"choices": [{"finish_reason": "content_filter", "message": {"content": "x"}}]}, "refused-by-model"),
            ({"choices": [{"finish_reason": "stop", "message": {"content": None}}]}, "empty-answer"),
            ({"choices": []}, "unusable-answer"),
            ([], "unusable-answer"),
        ],
    )
    def test_an_answer_that_is_not_a_transcription_fails_the_page(self, body: Any, reason: str) -> None:
        found = read(reader(lambda _: httpx.Response(200, json=body)))
        assert (found.texts, found.failed) == ({}, {1: reason})


class TestFailures:
    def test_a_busy_provider_is_asked_again(self) -> None:
        answers = iter([httpx.Response(429, headers={"retry-after": "9"}), httpx.Response(200, json=OPENAI)])
        assert read(reader(lambda _: next(answers))).texts == {1: "Hello"}

    @pytest.mark.parametrize("status", [429, 500, 400])
    def test_one_page_fails_and_the_others_are_kept(self, status: int, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(ocr, "ATTEMPTS", 1)
        monkeypatch.setattr(ocr, "CONCURRENT", 1)
        answers = iter([httpx.Response(200, json=OPENAI), httpx.Response(status), httpx.Response(200, json=OPENAI)])
        found = read(reader(lambda _: next(answers)), 1, 2, 3)
        assert found.texts == {1: "Hello", 3: "Hello"}
        assert found.failed == {2: f"status-{status}"}
        assert found.problem is None

    def test_a_timeout_is_a_reason(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(ocr, "ATTEMPTS", 1)

        def slow(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("slow", request=request)

        assert read(reader(slow)).failed == {1: "timeout"}

    def test_a_refused_key_stops_the_document_without_repeating_what_the_provider_said(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(ocr, "CONCURRENT", 1)
        calls: list[int] = []

        def refuse(_: httpx.Request) -> httpx.Response:
            calls.append(1)
            return httpx.Response(401, text="router-key is wrong")

        found = read(reader(refuse), 1, 2, 3)
        assert len(calls) == 1
        assert found.problem == "openrouter refused some/model with status 401"

    def test_without_a_key_nothing_is_sent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in ("VITRUVIO_OPENROUTER_API_KEY", "OPENROUTER_API_KEY"):
            monkeypatch.delenv(name, raising=False)
        found = read(reader(lambda _: pytest.fail("called")))
        assert "VITRUVIO_OPENROUTER_API_KEY" in (found.problem or "")

    def test_past_the_deadline_nothing_is_sent(self) -> None:
        assert read(reader(lambda _: pytest.fail("called")), seconds=-1).failed == {1: "out-of-time"}

    def test_a_forbidden_page_costs_itself_and_a_forbidden_key_everything(self) -> None:
        answers = iter([403, 200, 200, 403, 403, 403])

        def some(_request: httpx.Request) -> httpx.Response:
            body = {"choices": [{"finish_reason": "stop", "message": {"content": "ok"}}]}
            return httpx.Response(next(answers), json=body)

        engine = reader(some)
        found = [read(engine, number) for number in range(1, 7)]
        assert [item.failed for item in found[:2]] == [{1: "status-403"}, {}]
        assert not any(item.problem for item in found)
        engine = reader(lambda _request: httpx.Response(403))
        assert [bool(read(engine, number).problem) for number in (1, 2, 3)] == [False, False, True]

    def test_a_refusal_says_nothing_of_the_pages_never_asked(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(ocr, "CONCURRENT", 1)
        found = read(reader(lambda _request: httpx.Response(401)), 1, 2, 3)
        assert found.problem
        assert found.failed == {}

    def test_a_key_with_foreign_characters_is_a_problem(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("VITRUVIO_OPENROUTER_API_KEY", "clavé")
        problem = str(read(reader(lambda _request: httpx.Response(200)), 1).problem)
        assert "openrouter" in problem
        assert "clavé" not in problem

    def test_half_a_character_does_not_stop_an_ingest(self) -> None:
        body = b'{"choices":[{"finish_reason":"stop","message":{"content":"ok \\ud83d x"}}]}'
        assert read(reader(lambda _request: httpx.Response(200, content=body)), 1).texts == {1: "ok \ufffd x"}

    def test_an_answer_has_a_total_time_and_size(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(ocr, "ATTEMPTS", 1)

        class Slow(httpx.SyncByteStream):
            def __iter__(self) -> Any:
                for _ in range(50):
                    time.sleep(0.05)
                    yield b" "

        started = time.monotonic()
        slow = reader(lambda _request: httpx.Response(200, stream=Slow()))
        assert read(slow, 1, seconds=0.2).failed == {1: "timeout"}
        assert time.monotonic() - started < 1.5
        monkeypatch.setattr(ocr, "MAX_ANSWER", 10)
        assert read(reader(lambda _request: httpx.Response(200, content=b"x" * 11)), 1).failed == {1: "unusable-answer"}

    def test_a_redirect_is_not_followed(self) -> None:
        found = read(reader(lambda _: httpx.Response(302, headers={"location": "https://elsewhere.example"})))
        assert found.failed == {1: "status-302"}


class TestConfiguration:
    @pytest.mark.parametrize(
        "spec",
        [
            {"enabled": True},
            {"enabled": True, "provider": "openai-compatible", "model": "m"},
            {"provider": "openai", "model": "m", "base_url": "https://elsewhere.example/v1"},
            {"provider": "ollama", "base_url": "https://user:pass@example.com/v1"},
            {"provider": "ollama", "base_url": "file:///etc/passwd"},
            {"provider": "ollama", "base_url": "http://localhost:1143a/v1"},
            {"provider": "ollama", "base_url": "http://a..b/v1"},
            {"provider": "ollama", "base_url": "https://example.com\n/v1"},
            {"max_pages": 0},
        ],
    )
    def test_an_incomplete_or_unsafe_one_is_refused(self, spec: dict[str, Any]) -> None:
        with pytest.raises(ValidationError):
            OcrSpec.model_validate(spec)

    def test_it_is_off_by_default(self) -> None:
        assert OcrSpec().enabled is False


def word_with(*images: tuple[str, bytes]) -> bytes:
    """A .docx with these pictures, in this order."""
    source = zipfile.ZipFile(DOCUMENTS / "plan.docx")
    namespace = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    office = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    drawing = "http://schemas.openxmlformats.org/drawingml/2006"
    body = "".join(
        f'<w:p><w:r><w:drawing><wp:inline xmlns:wp="{drawing}/wordprocessingDrawing"><a:graphic xmlns:a="{drawing}/main">'
        f'<a:graphicData><pic:pic xmlns:pic="{drawing}/picture"><pic:blipFill><a:blip xmlns:r="{office}" r:embed="i{index}"/>'
        "</pic:blipFill></pic:pic></a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>"
        for index in range(len(images))
    )
    links = "".join(
        f'<Relationship Id="i{index}" Type="{office}/image" Target="media/{name}"/>'
        for index, (name, _) in enumerate(images)
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="png" ContentType="image/png"/><Default Extension="emf" ContentType="image/x-emf"/></Types>',
        )
        archive.writestr("_rels/.rels", source.read("_rels/.rels"))
        archive.writestr("word/document.xml", f"<w:document {namespace}><w:body>{body}</w:body></w:document>")
        archive.writestr(
            "word/_rels/document.xml.rels",
            f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">{links}</Relationships>',
        )
        for name, data in images:
            archive.writestr(f"word/media/{name}", data)
    return buffer.getvalue()


def png(size: tuple[int, int], *, ink: bool = True) -> bytes:
    image = Image.new("RGBA", size, (0, 0, 0, 0))
    if ink:
        ImageDraw.Draw(image).text((5, 5), "Invoice", fill="black")
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


class TestPictures:
    def test_only_the_pages_named_are_drawn_within_the_limit(self) -> None:
        drawn = pictures((DOCUMENTS / "mixed.pdf").read_bytes(), PDF, [2])
        assert list(drawn) == [2]
        assert isinstance(drawn[2], bytes)
        with Image.open(io.BytesIO(drawn[2])) as image:
            assert image.format == "JPEG"
            assert max(image.size) <= 2400

    def test_a_page_that_does_not_exist_is_a_reason(self) -> None:
        assert pictures((DOCUMENTS / "scan.pdf").read_bytes(), PDF, [9]) == {9: "cannot-be-drawn"}

    def test_word_pictures_follow_the_markers_of_the_view(self) -> None:
        data = word_with(
            ("a.png", png((300, 200))),
            ("b.emf", b"not a bitmap"),
            ("c.png", png((20, 20))),
            ("d.png", png((300, 200), ink=False)),
            ("e.png", png((5000, 100))),
            ("f.png", png((800, 8000))),
        )
        assert extract(data, WORD).count == 6
        drawn = pictures(data, WORD, [1, 2, 3, 4, 5, 6])
        assert drawn[6] == "too-long-to-read"
        assert [drawn[n] for n in (2, 3, 4)] == ["unsupported-picture", "small-picture", "blank"]
        assert isinstance(drawn[1], bytes)
        assert isinstance(drawn[5], bytes)
        with Image.open(io.BytesIO(drawn[1])) as image:
            assert image.getpixel((299, 199)) == (255, 255, 255), "transparent is white, as on paper"
        with Image.open(io.BytesIO(drawn[5])) as image:
            assert image.width == 2400

    def test_deep_grey_and_white_ink_are_not_blank(self) -> None:
        deep = Image.new("I;16", (300, 200), 60_000)
        for x in range(50, 100):
            deep.putpixel((x, 100), 8_000)
        white = Image.new("RGBA", (300, 200), (255, 255, 255, 0))
        ImageDraw.Draw(white).rectangle((50, 50, 100, 60), fill="white")
        files: list[tuple[str, bytes]] = []
        for picture in (deep, white):
            buffer = io.BytesIO()
            picture.save(buffer, "PNG")
            files.append((f"{len(files)}.png", buffer.getvalue()))
        drawn = pictures(word_with(*files), WORD, [1, 2])
        for number, paper in ((1, 255), (2, 0)):
            data = drawn[number]
            assert isinstance(data, bytes)
            with Image.open(io.BytesIO(data)) as image:
                shades = image.convert("L").tobytes()
            assert min(shades) < 40
            assert max(shades) > 200
            assert abs(shades[0] - paper) < 20
