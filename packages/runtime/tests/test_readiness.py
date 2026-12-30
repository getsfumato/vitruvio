"""What a machine can run: every answer is a state and a fix, and none of them is an exception."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from vitruvio.runtime import readiness
from vitruvio.runtime.readiness import State


class Answer:
    """What the daemon said."""

    def __init__(self, body: Any) -> None:
        self.body = body

    def json(self) -> Any:
        return self.body


def refuse(*_args: object, **_kwargs: object) -> Any:
    raise OSError("connection refused")


def test_models_are_named_the_way_a_person_types_them(monkeypatch: pytest.MonkeyPatch) -> None:
    body = {"models": [{"name": "nomic-embed-text:latest"}, {"name": "bge-m3:567m"}]}
    monkeypatch.setattr("httpx.get", lambda *_args, **_kwargs: Answer(body))
    assert readiness.ollama_models() == ("bge-m3:567m", "nomic-embed-text")
    assert readiness.provider_status("ollama").installed == ("bge-m3:567m", "nomic-embed-text")


@pytest.mark.parametrize("answer", [refuse, lambda *_args, **_kwargs: Answer({"unexpected": True})])
def test_a_daemon_that_is_not_ollama_is_not_running(monkeypatch: pytest.MonkeyPatch, answer: Any) -> None:
    monkeypatch.setattr("httpx.get", answer)
    status = readiness.provider_status("ollama")
    assert status.state is State.NOT_RUNNING
    assert "ollama serve" in (status.fix or "")


def test_the_width_comes_from_the_models_own_card(monkeypatch: pytest.MonkeyPatch) -> None:
    card = {"model_info": {"general.architecture": "bert", "bert.embedding_length": 1024}}
    monkeypatch.setattr("httpx.post", lambda *_args, **_kwargs: Answer(card))
    assert readiness.ollama_width("anything") == 1024
    monkeypatch.setattr("httpx.post", refuse)
    assert readiness.ollama_width("anything") is None


def test_a_missing_key_names_the_variable_and_never_a_value(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("OPENAI_API_KEY", "VITRUVIO_OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    status = readiness.provider_status("openai")
    assert status.state is State.NO_KEY
    assert "OPENAI_API_KEY" in (status.fix or "")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret")
    ready = readiness.provider_status("openai")
    assert ready.ready
    assert "sk-secret" not in repr(ready)


def test_transcription_lists_each_missing_piece(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(readiness.shutil, "which", lambda _name: None)
    monkeypatch.delenv("VITRUVIO_AUDIO_MODEL_DIR", raising=False)
    monkeypatch.delenv("VITRUVIO_AUDIO_REVISION", raising=False)
    assert [check.ok for check in readiness.audio_checks()] == [False, False, False]
    assert all(check.fix for check in readiness.audio_checks())
    (tmp_path / "model.bin").write_bytes(b"")
    monkeypatch.setenv("VITRUVIO_AUDIO_MODEL_DIR", str(tmp_path))
    monkeypatch.setenv("VITRUVIO_AUDIO_REVISION", "abc")
    assert [check.ok for check in readiness.audio_checks()] == [False, True, True]


def test_no_agent_means_no_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SSH_AUTH_SOCK", raising=False)
    assert readiness.signing_keys() == []


def test_a_reading_model_needs_its_key_or_its_daemon(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("VITRUVIO_ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    assert readiness.ocr_status("anthropic").fix == "set ANTHROPIC_API_KEY in your shell"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret")
    assert readiness.ocr_status("anthropic").ready
    assert readiness.ocr_status("openai-compatible").ready, "a server of one's own may ask for no key"

    asked: list[str] = []

    def models(url: str, **_kwargs: object) -> Answer:
        asked.append(url)
        return Answer({"models": [{"name": "reader:latest"}]})

    monkeypatch.setattr("httpx.get", models)
    assert readiness.ocr_status("ollama", model="reader", base_url="http://box:1/v1").ready
    assert asked == ["http://box:1/api/tags"]
    assert "ollama pull other" in (readiness.ocr_status("ollama", model="other").fix or "")
    monkeypatch.setattr("httpx.get", refuse)
    assert readiness.ocr_status("ollama", model="reader").state is State.NOT_RUNNING


@pytest.mark.parametrize(
    ("provider", "model", "base_url", "goes"),
    [
        ("openrouter", "m", None, "openrouter"),
        ("ollama", "reader:7b", None, None),
        ("ollama", "reader:235b-cloud", None, "ollama.com"),
        ("ollama", "reader:235b-CLOUD", None, "ollama.com"),
        ("openai-compatible", "m", "http://[", "http://["),
        ("ollama", "reader:cloud", "http://localhost:11434/v1", "ollama.com"),
        ("ollama", "reader", "http://box:1/v1", "http://box:1/v1"),
        ("openai-compatible", "m", "http://127.0.0.1:1234/v1", None),
        ("openai-compatible", "m", "https://elsewhere.example/v1", "https://elsewhere.example/v1"),
    ],
)
def test_where_a_page_goes(provider: str, model: str, base_url: str | None, goes: str | None) -> None:
    assert readiness.pages_go(provider, model=model, base_url=base_url) == goes
