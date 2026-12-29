"""Exercise the installed worker launcher without downloading weights or starting Docker."""

import json
import os
from pathlib import Path
from typing import Any

import pytest

from vitruvio.cli.main import main
from vitruvio.runtime import BrainService


@pytest.fixture
def clip(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> Path:
    assert main(["brain", "init", str(tmp_path / "brain"), "--actor", "tester@example.org"]) == 0
    capsys.readouterr()
    path = tmp_path / "clip.mp3"
    path.write_bytes(b"ID3fixture")
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("VITRUVIO_AUDIO_MODEL_DIR", str(tmp_path))
    monkeypatch.setenv("VITRUVIO_AUDIO_REVISION", "fixture")
    (tmp_path / "model.bin").touch()
    docker = tmp_path / "docker"
    docker.write_text("""#!/usr/bin/env python3
import hashlib, json, sys
from pathlib import Path
Path(__file__).with_name("args").write_text(json.dumps(sys.argv))
blob = "sha256:" + hashlib.sha256(sys.stdin.buffer.read()).hexdigest()
print(json.dumps(dict(source_blob=blob, duration=10)))
row = json.dumps(dict(source_blob=blob, words=[dict(start=1,end=2,text="tokengamma")]), sort_keys=True)
print(row)
print(json.dumps(dict(source_blob=blob, duration=10, segments=1, end_of_stream=True,
                      sha256=hashlib.sha256((row+chr(10)).encode()).hexdigest())))
""")
    docker.chmod(0o700)
    return path


def invoke(capsys: pytest.CaptureFixture[str], clip: Path, *args: str) -> dict[str, Any]:
    code = main(
        ["--json", "--config", str(clip.parent / "vitruvio.toml"), "--empty-assisted-by", "ingest", str(clip), *args]
    )
    payload: dict[str, Any] = json.loads(capsys.readouterr().out)
    assert payload["ok"] == (code == 0)
    return payload


def enable(clip: Path, language: str = "auto") -> None:
    with (clip.parent / "vitruvio.toml").open("a") as f:
        f.write(f'\n[ingest.audio]\nenabled = true\nlanguage = "{language}"\n')


def test_opt_in_and_retry(clip: Path, capsys: pytest.CaptureFixture[str]) -> None:
    first = invoke(capsys, clip)["data"]
    assert not first["enabled"]
    enable(clip)
    assert invoke(capsys, clip, "--dry-run")["data"]["dry_run"]
    assert not (clip.parent / "args").exists()
    second = invoke(capsys, clip)["data"]
    assert second["source"] == first["source"]
    assert second["duplicate"]
    args = json.loads((clip.parent / "args").read_text())
    assert "--network=none" in args
    assert "--language" not in args
    output = Path(second["transcript"])
    assert output.stat().st_mode & 0o077 == 0
    output.write_text("keep")
    (clip.parent / "args").unlink()
    assert not invoke(capsys, clip)["ok"]
    assert output.read_text() == "keep"
    assert not (clip.parent / "args").exists()


def test_failure_retains_original(clip: Path, capsys: pytest.CaptureFixture[str]) -> None:
    enable(clip)
    (clip.parent / "model.bin").unlink()
    assert "original registered" in invoke(capsys, clip)["error"]["message"]
    assert not clip.with_name("clip.mp3.transcript.jsonl").exists()
    (clip.parent / "model.bin").touch()
    assert invoke(capsys, clip)["data"]["duplicate"]


def test_recording_time(clip: Path, capsys: pytest.CaptureFixture[str]) -> None:
    enable(clip, "de")
    assert not invoke(capsys, clip, "--occurred-at", "2025-01-01")["ok"]
    assert not (clip.parent / "args").exists()
    response = invoke(capsys, clip, "--occurred-at", "2025-01-01T12:00:00Z")
    assert response["ok"], response
    args = json.loads((clip.parent / "args").read_text())
    assert args[-2:] == ["--language", "de"]
    data = response["data"]
    if hasattr(BrainService, "commit_rendition"):
        assert data["indexed"]
        assert data["committed"] == 1
    else:
        assert data["index_pending"] == "passage importer unavailable"


@pytest.mark.parametrize("missing", ["ACTOR_NOT_DECLARED", "COLLABORATOR_REQUIRED"])
def test_attribution_is_checked_before_transcribing(
    missing: str, clip: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    enable(clip)
    config = clip.parent / "vitruvio.toml"
    flags = ["--json", "--config", str(config)]
    if missing == "ACTOR_NOT_DECLARED":
        config.write_text(config.read_text().replace('id = "tester@example.org"', ""))
        flags.append("--empty-assisted-by")
    before = set((clip.parent / "brain").rglob("*"))
    assert main([*flags, "ingest", str(clip), "--occurred-at", "2025-01-01T12:00:00Z"]) != 0
    assert json.loads(capsys.readouterr().out)["error"]["code"] == missing
    assert not (clip.parent / "args").exists(), "the audio worker never ran"
    assert set((clip.parent / "brain").rglob("*")) == before, "and nothing was registered"


def test_a_transcript_alone_needs_no_attribution(clip: Path, capsys: pytest.CaptureFixture[str]) -> None:
    enable(clip)
    assert main(["--json", "--config", str(clip.parent / "vitruvio.toml"), "ingest", str(clip)]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["transcript"]


def test_worker_failure_does_not_publish_partial_output(clip: Path, capsys: pytest.CaptureFixture[str]) -> None:
    enable(clip)
    (clip.parent / "docker").write_text("#!/bin/sh\necho partial\nexit 1\n")
    before = set(clip.parent.iterdir())
    response = invoke(capsys, clip)
    assert "audio worker failed" in response["error"]["message"]
    assert set(clip.parent.iterdir()) == before
