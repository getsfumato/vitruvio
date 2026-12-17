"""Run the offline audio worker with host-approved weights and a private snapshot."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from vitruvio.ingest.staging import StagedEvidence
from vitruvio.kernel import UsageError
from vitruvio.kernel.config import AudioSpec


def transcribe(snapshot: StagedEvidence, output: Path, spec: AudioSpec) -> None:
    """The operator supplies one local model per invocation. Never download weights."""
    directory = os.getenv("VITRUVIO_AUDIO_MODEL_DIR")
    revision = os.getenv("VITRUVIO_AUDIO_REVISION")
    if not directory or not revision or revision.startswith("-"):
        raise UsageError("set VITRUVIO_AUDIO_MODEL_DIR and VITRUVIO_AUDIO_REVISION for local transcription")
    model = Path(directory).resolve()
    if "," in str(model) or not (model / "model.bin").is_file():
        raise UsageError("expected a dedicated local CTranslate2 directory containing model.bin")
    command = [
        "sh",
        str(Path(__file__).with_name("run_audio.sh")),
        str(snapshot.path),
        str(output),
        str(model),
        spec.model,
        revision,
        "--max-seconds",
        str(spec.max_seconds),
    ]
    if spec.language != "auto":
        command.extend(["--language", spec.language])
    try:
        subprocess.run(command, check=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise UsageError("audio worker failed; check Docker, vitruvio-asr:local, model and input limits") from exc
