"""What this machine can run right now, asked before a model is chosen rather than after it fails.

Every answer is about the host and none is about a brain, so these are functions rather than service operations. Each
one is a quick local question with a short timeout: whether a package is importable, whether a key is set, whether a
daemon answers. Nothing here loads a model, and nothing leaves the machine.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

OLLAMA = "http://localhost:11434"
AUDIO_IMAGE = "vitruvio-asr:local"


class State(StrEnum):
    """Whether a provider can be used, and what is missing when it cannot."""

    READY = "ready"
    NO_KEY = "no-key"
    NOT_INSTALLED = "not-installed"
    NOT_RUNNING = "not-running"


@dataclass(frozen=True, slots=True)
class ProviderStatus:
    """
    One embedding provider on this machine.

    Attributes:
        provider (str): Registry key.
        state (State): Whether it can run.
        fix (str | None): What to do when it cannot.
        installed (tuple[str, ...]): Models already here, for a provider that can list them.
    """

    provider: str
    state: State
    fix: str | None = None
    installed: tuple[str, ...] = ()

    @property
    def ready(self) -> bool:
        """Whether it can run."""
        return self.state is State.READY


@dataclass(frozen=True, slots=True)
class Check:
    """One thing local transcription needs, whether it is here, and how to get it."""

    label: str
    ok: bool
    fix: str


def ollama_models(base_url: str = OLLAMA) -> tuple[str, ...] | None:
    """
    The models a local Ollama holds, or ``None`` when nothing answers there.

    Args:
        base_url (str): Where the daemon listens.

    Returns:
        tuple[str, ...] | None: Model names, without the ``:latest`` that Ollama adds and accepts back unwritten.
    """
    try:
        import httpx

        answer = httpx.get(f"{base_url.rstrip('/').removesuffix('/v1')}/api/tags", timeout=2.0)
        rows = answer.json()["models"]
        return tuple(sorted(str(row["name"]).removesuffix(":latest") for row in rows))
    except Exception:
        # Not installed, not running, or something else on that port. All three mean "not available from here".
        return None


def ollama_width(model: str, base_url: str = OLLAMA) -> int | None:
    """
    How wide an Ollama model's vectors are, from the model's own card.

    Args:
        model (str): A model the daemon holds.
        base_url (str): Where it listens.

    Returns:
        int | None: The width, or ``None`` when the daemon does not say.
    """
    try:
        import httpx

        answer = httpx.post(f"{base_url.rstrip('/').removesuffix('/v1')}/api/show", json={"model": model}, timeout=2.0)
        facts = answer.json()["model_info"]
        return next((int(value) for key, value in facts.items() if key.endswith(".embedding_length")), None)
    except Exception:
        return None


def provider_status(provider: str) -> ProviderStatus:
    """
    Whether one provider can embed on this machine.

    Args:
        provider (str): Registry key.

    Returns:
        ProviderStatus: The state, and the fix when it is not ready.
    """
    from vitruvio.embeddings import available
    from vitruvio.kernel import PROVIDER_VARIABLES, provider_key

    row = next((item for item in available() if item["provider"] == provider), None)
    if row is None or not row["installed"]:
        extra = str((row or {}).get("extra") or "vitruvio").removeprefix("vitruvio[").removesuffix("]")
        return ProviderStatus(provider, State.NOT_INSTALLED, f"reinstall with VITRUVIO_EXTRAS={extra}")
    if provider == "ollama":
        models = ollama_models()
        if models is None:
            return ProviderStatus(provider, State.NOT_RUNNING, "start it with `ollama serve`")
        return ProviderStatus(provider, State.READY, installed=models)
    # A gateway may ask for nobody's key, so a missing one is not a reason to call it unusable.
    if provider in PROVIDER_VARIABLES and provider != "openai-compatible" and provider_key(provider) is None:
        return ProviderStatus(provider, State.NO_KEY, f"set {PROVIDER_VARIABLES[provider][-1]} in your shell")
    return ProviderStatus(provider, State.READY)


def provider_statuses(providers: Sequence[str]) -> dict[str, ProviderStatus]:
    """The same question for several providers, keyed by name."""
    return {provider: provider_status(provider) for provider in providers}


OCR_PROVIDERS = ("openrouter", "openai", "anthropic", "ollama", "openai-compatible")
"""Who can read a scanned page, in the order a menu offers them."""


def pages_go(provider: str, *, model: str | None = None, base_url: str | None = None) -> str | None:
    """
    Who receives a scanned page: a provider, an address or ``ollama.com``. ``None`` when it stays on this machine.

    The daemon on this machine also serves models that run on ollama.com, and their tag says ``cloud``.
    """
    from urllib.parse import urlsplit

    if provider == "ollama" and (model or "").lower().rpartition(":")[2].endswith("cloud"):
        return "ollama.com"
    if base_url:
        try:
            host = urlsplit(base_url).hostname
        except ValueError:
            # Half an IPv6 address, while it is being typed.
            return base_url
        return None if host in {"localhost", "127.0.0.1", "::1"} else base_url
    return None if provider == "ollama" else provider


def ocr_status(provider: str, *, model: str | None = None, base_url: str | None = None) -> ProviderStatus:
    """
    Whether one provider can read scanned pages from this machine.

    Apart from :func:`provider_status`, which asks about embeddings: Anthropic has none, and reading pages needs no
    extra.

    Args:
        provider (str): One of :data:`OCR_PROVIDERS`.
        model (str | None): The model, to ask whether Ollama holds it.
        base_url (str | None): Where it listens, when that is not the provider's own address.

    Returns:
        ProviderStatus: The state, and the fix when it is not ready.
    """
    from vitruvio.kernel import PROVIDER_VARIABLES, provider_key

    if provider == "ollama":
        models = ollama_models(base_url or OLLAMA)
        if models is None:
            return ProviderStatus(provider, State.NOT_RUNNING, "start it with `ollama serve`")
        if model and model.removesuffix(":latest") not in models:
            return ProviderStatus(provider, State.NOT_INSTALLED, f"get it with `ollama pull {model}`", models)
        return ProviderStatus(provider, State.READY, installed=models)
    if provider != "openai-compatible" and provider_key(provider) is None:
        return ProviderStatus(provider, State.NO_KEY, f"set {PROVIDER_VARIABLES[provider][-1]} in your shell")
    return ProviderStatus(provider, State.READY)


def audio_checks() -> tuple[Check, ...]:
    """
    What local transcription needs on this machine: the worker image, and weights the person supplied.

    Returns:
        tuple[Check, ...]: One row per requirement, in the order to fix them.
    """
    image = False
    if docker := shutil.which("docker"):
        try:
            found = subprocess.run(
                [docker, "image", "inspect", AUDIO_IMAGE], capture_output=True, timeout=5, check=False
            )
            image = found.returncode == 0
        except (OSError, subprocess.SubprocessError):
            image = False
    directory = os.getenv("VITRUVIO_AUDIO_MODEL_DIR", "")
    return (
        Check(
            "Transcription worker",
            image,
            f"From a Vitruvio checkout: docker build -t {AUDIO_IMAGE} packages/ingest/workers/audio",
        ),
        Check(
            "Whisper weights",
            bool(directory) and (Path(directory) / "model.bin").is_file(),
            "export VITRUVIO_AUDIO_MODEL_DIR=/path/to/model",
        ),
        Check(
            "Weights revision",
            bool(os.getenv("VITRUVIO_AUDIO_REVISION")),
            "export VITRUVIO_AUDIO_REVISION=its-revision",
        ),
    )


def signing_keys() -> list[str]:
    """
    The fingerprints of the Ed25519 keys ``ssh-agent`` offers, or none when there is no agent.

    Returns:
        list[str]: Fingerprints, as ``--sign-with`` takes them.
    """
    from boltzmann.authenticity import AgentSigner

    try:
        return [str(key.fingerprint) for key in AgentSigner.identities()]
    except Exception:
        # No agent, or one that is locked. Either way there is nothing to offer, and the caller says how to add a key.
        return []


__all__ = [
    "AUDIO_IMAGE",
    "OCR_PROVIDERS",
    "Check",
    "ProviderStatus",
    "State",
    "audio_checks",
    "ocr_status",
    "ollama_models",
    "ollama_width",
    "pages_go",
    "provider_status",
    "provider_statuses",
    "signing_keys",
]
