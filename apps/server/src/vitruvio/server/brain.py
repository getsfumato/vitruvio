"""Portable request configuration, server-approved destinations, and temporary OCI installations.

Everything here is synchronous on purpose. The SDK's registry client performs blocking network I/O behind an async
interface, so awaiting it from a FastAPI handler stalls the event loop for the whole transfer. Callers run these
functions in a worker thread (``asyncio.to_thread``); the runtime's synchronous methods then open a private loop of
their own, which is the path the CLI already exercises.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import tomli_w

from vitruvio.embeddings.tag import without_precision
from vitruvio.kernel import (
    PROVIDER_VARIABLES,
    ConfigError,
    EmbedderSpec,
    ExitCode,
    ProjectConfig,
    UsageError,
    VitruvioError,
    load_project,
    resolve,
)
from vitruvio.runtime import BrainService
from vitruvio.runtime.ops.remote import RemoteArtifact, resolve_artifact
from vitruvio.runtime.registry import host_of, normalize_reference, signatures_required
from vitruvio.runtime.registry_guard import (
    guard_registry_host,
    is_ip_literal,
    public_addresses,
    split_host,
)
from vitruvio.server.models import BrainConfig, BrainRef, CandidateItem, DocumentItem

ENV_ALLOWED_REGISTRIES = "VITRUVIO_SERVER_ALLOWED_REGISTRIES"
"""Registry hosts a request may name. The deployment's registry credentials are offered to these and to nothing else."""

ENV_ALLOW_DELEGATED_PUBLIC_REGISTRIES = "VITRUVIO_SERVER_ALLOW_DELEGATED_PUBLIC_REGISTRIES"
"""When ``1``, a request that brings its own registry credential may name any public HTTPS registry."""

ENV_ALLOWED_EMBEDDING_URLS = "VITRUVIO_SERVER_ALLOWED_EMBEDDING_URLS"
"""Embedding endpoints a request may select with ``embedding.<kind>.base_url``; the provider's API key goes with it."""

ENV_ALLOWED_EMBEDDING_MODELS = "VITRUVIO_SERVER_ALLOWED_EMBEDDING_MODELS"
"""``provider:model`` pairs a request may embed with at the provider's own endpoint. Unset, none that takes a key."""

ENV_EMBEDDING_PROFILES = "VITRUVIO_SERVER_EMBEDDING_PROFILES"
"""Embedding tables by model tag. The operator wrote them, so what they name is approved."""

ENV_ALLOWED_PROPOSER_MODELS = "VITRUVIO_SERVER_ALLOWED_PROPOSER_MODELS"
"""``provider:model`` pairs an item may name as its proposer. Unset, only the ones that use no model."""

ENV_ALLOWED_OCR_MODELS = "VITRUVIO_SERVER_ALLOWED_OCR_MODELS"
"""``provider:model`` pairs a request may name in ``ingest.ocr``. Unset, no request can use OCR."""

ENV_ALLOWED_OCR_URLS = "VITRUVIO_SERVER_ALLOWED_OCR_URLS"
"""Endpoints a request may select with ``ingest.ocr.base_url``; the provider's API key goes with it."""

REF_NAME_ANNOTATION = "org.opencontainers.image.ref.name"
"""The OCI annotation a layout's ``index.json`` tags a manifest with -- how a pull records which manifest it installed."""


class TagMovedError(VitruvioError):
    code = "OCI_TAG_MOVED"
    exit_code = ExitCode.BUSY
    retryable = True
    http_status = 409


class ManifestChangedError(TagMovedError):
    """The requested manifest is no longer at the authorized tag."""

    code = "MANIFEST_CHANGED"
    retryable = False


class DestinationRefusedError(VitruvioError):
    """A request named a host this deployment has not approved for its credentials.

    The request configuration is caller-controlled and the credentials are not: embedding providers attach the
    environment's API key to whatever endpoint the configuration names, and the registry client offers the
    environment's registry token to whatever host the repository names. Excluding credential fields from the request
    does not help -- the disclosure is in the destination -- so destinations are bound to a server-side list.
    """

    code = "DESTINATION_REFUSED"
    exit_code = ExitCode.POLICY
    http_status = 403


@dataclass(slots=True)
class InstalledBrain:
    service: BrainService
    manifest_digest: str
    snapshot_digest: str
    authenticity: dict[str, Any]
    attribution: dict[str, Any] | None
    warnings: list[str]

    @property
    def governed(self) -> bool:
        """Whether the head carries a trust root, and therefore whether detached signatures decide its state."""
        return bool(self.authenticity.get("trust_root"))

    def metadata(self) -> dict[str, Any]:
        return {
            "manifest_digest": self.manifest_digest,
            "snapshot_digest": self.snapshot_digest,
            "authenticity": self.authenticity,
            "attribution": self.attribution,
        }


def local_registry() -> Path | None:
    value = os.environ.get("VITRUVIO_SERVER_LOCAL_REGISTRY")
    return Path(value) if value else None


def _insecure() -> bool:
    return os.environ.get("VITRUVIO_SERVER_INSECURE", "").lower() in {"1", "true", "yes"}


def _listed(variable: str) -> list[str]:
    return [item.strip() for item in os.environ.get(variable, "").split(",") if item.strip()]


def _endpoint(url: str) -> str:
    """One spelling for an endpoint, so ``https://Host/v1/`` and ``https://host/v1`` compare equal."""
    parts = urlsplit(url.strip())
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}{parts.path.rstrip('/')}"


REPOSITORY_PATH = re.compile(
    r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*(?:/[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*)*", re.I | re.A
)
"""A repository name by the OCI grammar, in any case. An HTTP client would resolve ``.`` and ``..`` to another one."""


def _exact_hosts() -> set[str]:
    """Listed hosts with no wildcard, normalized the way a request's host is."""
    return {host_of(f"{item.lower()}/probe/probe") for item in _listed(ENV_ALLOWED_REGISTRIES) if "*" not in item}


def _wildcard_patterns() -> list[str]:
    return [item.lower() for item in _listed(ENV_ALLOWED_REGISTRIES) if "*" in item]


def host_matches_pattern(host: str, pattern: str) -> bool:
    """
    Whether ``host`` matches a wildcard allow-list entry.

    Each ``*`` is one DNS label, so ``*.ghcr.io`` matches ``team.ghcr.io`` and not ``ghcr.io`` or
    ``a.b.ghcr.io``. A port on the pattern, when present, must match too.
    """
    host_name, host_port = split_host(host)
    pattern_name, pattern_port = split_host(pattern)
    if pattern_port is not None and pattern_port != (host_port or 443):
        return False
    if pattern_port is None and host_port not in {None, 443}:
        # A pattern without a port is the HTTPS default; an explicit non-default port is a different destination.
        return False
    host_labels = host_name.split(".")
    pattern_labels = pattern_name.split(".")
    if len(host_labels) != len(pattern_labels):
        return False
    return all(expected in {"*", actual} for actual, expected in zip(host_labels, pattern_labels, strict=True))


def _delegated_public_enabled() -> bool:
    return os.environ.get(ENV_ALLOW_DELEGATED_PUBLIC_REGISTRIES) == "1"


def _require_public_registry(host: str) -> str:
    """HTTPS, a DNS name, and only public addresses. Used for wildcards and delegated public hosts."""
    from vitruvio.runtime.registry_guard import RegistryDestinationError

    if _insecure():
        raise DestinationRefusedError("a wildcard or delegated public registry requires HTTPS")
    if is_ip_literal(host):
        raise DestinationRefusedError("registry host does not resolve to a public address")
    name, port = split_host(host)
    try:
        public_addresses(name, port or 443)
    except RegistryDestinationError as error:
        raise DestinationRefusedError(error.message) from error
    return host


def check_approved_registry(
    repository: str, *, field: str = "brain.repository", delegated: bool | None = None
) -> str | None:
    """
    Refuse a repository whose host the deployment has not approved, without recording the guard.

    The DNS lookup is blocking, so an async handler runs this in a worker thread and records the returned
    host on its own context afterwards.

    A filesystem registry (``VITRUVIO_SERVER_LOCAL_REGISTRY``) is exempt: it is addressed by path, carries no
    credentials, and the SDK refuses a path outside its root.

    Args:
        repository (str): The requested repository.
        field (str): Where the request named it, for the error.
        delegated (bool | None): Whether this request brought its own registry credential. ``None`` reads the
            bound credential, which is what a later approval of the same request should see.

    Raises:
        UsageError: If the repository is not a well-formed reference.
        DestinationRefusedError: If its host is not listed in ``VITRUVIO_SERVER_ALLOWED_REGISTRIES``.
    """
    if local_registry() is not None:
        return None
    try:
        host = host_of(repository)
    except VitruvioError as error:
        raise UsageError(f"{field}: {error.message}", hint=error.hint) from error
    if not REPOSITORY_PATH.fullmatch(normalize_reference(repository)[1].partition("/")[2]):
        raise UsageError(f"{field}: {repository!r} is not a valid repository name")
    # Each listed host goes through the same normalization as the request's, so `docker.io` in the list matches
    # the API host the client actually authenticates against.
    if host.lower() in _exact_hosts():
        return None
    if any(host_matches_pattern(host, pattern) for pattern in _wildcard_patterns()):
        return _require_public_registry(host)
    if delegated is None:
        from vitruvio.runtime.registry import delegated_bearer
        from vitruvio.server.auth import credential

        delegated = credential.get() is not None or delegated_bearer.get() is not None
    if _delegated_public_enabled() and delegated:
        return _require_public_registry(host)
    raise DestinationRefusedError(
        f"registry {host!r} is not an approved destination for this deployment",
        hint=f"the operator lists the registries this service may present its credentials to in {ENV_ALLOWED_REGISTRIES}",
    )


def require_approved_registry(
    repository: str, *, field: str = "brain.repository", delegated: bool | None = None
) -> None:
    """Approve a repository and, when it needs the public-registry guard, remember that host on this context."""
    guarded = check_approved_registry(repository, field=field, delegated=delegated)
    if guarded is not None:
        guard_registry_host(guarded)


def require_approved_embedding(project: ProjectConfig) -> None:
    """
    Refuse an embedding endpoint or model the deployment has not approved.

    A request that names no ``base_url`` uses the provider's own endpoint, where the server's key pays, so the model
    has to be approved. Naming one redirects the key, so it has to match a listed endpoint exactly.

    Args:
        project (ProjectConfig): The validated request configuration.

    Raises:
        DestinationRefusedError: If any embedder names an endpoint outside ``VITRUVIO_SERVER_ALLOWED_EMBEDDING_URLS``,
            or a model outside ``VITRUVIO_SERVER_ALLOWED_EMBEDDING_MODELS``.
    """
    allowed = {_endpoint(item) for item in _listed(ENV_ALLOWED_EMBEDDING_URLS)}
    for kind, spec in project.embedding.items():
        if spec.base_url is None:
            _require_approved_embedding_model(kind, spec)
            continue
        parts = urlsplit(spec.base_url)
        if parts.username or parts.password or parts.query or parts.fragment:
            raise UsageError(f"embedding.{kind}.base_url must not contain credentials, query parameters or a fragment")
        if _endpoint(spec.base_url) not in allowed:
            raise DestinationRefusedError(
                f"embedding.{kind}.base_url {spec.base_url!r} is not an approved endpoint for this deployment",
                hint=(
                    f"leave base_url out to use the provider's own endpoint, or ask the operator to list it in "
                    f"{ENV_ALLOWED_EMBEDDING_URLS}"
                ),
            )


def _require_approved_embedding_model(kind: str, spec: EmbedderSpec) -> None:
    """Approve the model the provider will be asked for, which is not always the one the vectors are tagged with."""
    if spec.provider not in PROVIDER_VARIABLES:
        return
    # Options are merged over the request, so these would replace the model that was approved.
    replaced = sorted({"model", "models"} & spec.options.keys())
    pair = f"{spec.provider}:{spec.runtime_model or spec.model}"
    # The list first, so that a mistake in a profile does not reach requests that need none.
    if (not replaced and pair in _listed(ENV_ALLOWED_EMBEDDING_MODELS)) or _in_a_profile(spec):
        return
    if replaced:
        raise DestinationRefusedError(
            f"embedding.{kind}.options must not contain {replaced[0]!r}", hint=f"name it in embedding.{kind}.model"
        )
    raise DestinationRefusedError(
        f"{pair} is not approved to embed in this deployment",
        hint=f"ask the operator to list it in {ENV_ALLOWED_EMBEDDING_MODELS}",
    )


def _embedding_profiles() -> dict[str, dict[str, Any]]:
    profiles: dict[str, dict[str, Any]] = json.loads(os.environ.get(ENV_EMBEDDING_PROFILES) or "{}")
    return profiles


def _in_a_profile(spec: EmbedderSpec) -> bool:
    """Whether the operator wrote this same table, options included."""
    try:
        return any(
            EmbedderSpec.model_validate(table) == spec
            for profile in _embedding_profiles().values()
            for table in profile.values()
        )
    except (ValueError, AttributeError) as error:
        raise ConfigError(f"the server's {ENV_EMBEDDING_PROFILES} is not valid; ask the operator to fix it") from error


def require_approved_proposers(items: Iterable[DocumentItem | CandidateItem]) -> None:
    """
    Refuse a model that proposes unless the deployment has approved it: the key that pays for it is the operator's.

    A name no proposer has is left for its item to report, since it reaches no provider.

    Raises:
        DestinationRefusedError: If an item names a model outside ``VITRUVIO_SERVER_ALLOWED_PROPOSER_MODELS``.
    """
    from vitruvio.ingest import proposers

    allowed = _listed(ENV_ALLOWED_PROPOSER_MODELS)
    for index, item in enumerate(items):
        if isinstance(item, CandidateItem):
            continue
        provider = item.proposer.partition(":")[0]
        if provider == "structure" or provider not in proposers.PROPOSERS:
            continue
        # Resolved, because a provider named alone uses its default model.
        pair = f"{provider}:{proposers.resolve(item.proposer).model}"
        if pair not in allowed:
            raise DestinationRefusedError(
                f"items[{index}].proposer: {pair} is not approved to propose in this deployment",
                hint=f"use structure, or ask the operator to list it in {ENV_ALLOWED_PROPOSER_MODELS}",
            )


def require_approved_ocr(project: ProjectConfig) -> None:
    """
    Refuse a model that reads pages unless the deployment has approved it: the key that pays for it is the operator's.

    Raises:
        DestinationRefusedError: If the request enables ``ingest.ocr`` with a provider and model outside
            ``VITRUVIO_SERVER_ALLOWED_OCR_MODELS``, or an endpoint outside ``VITRUVIO_SERVER_ALLOWED_OCR_URLS``.
    """
    ocr = project.ingest.ocr
    if not ocr.enabled:
        return
    if f"{ocr.provider}:{ocr.model}" not in _listed(ENV_ALLOWED_OCR_MODELS):
        raise DestinationRefusedError(
            f"{ocr.provider}:{ocr.model} is not approved to read pages in this deployment",
            hint=f"leave ingest.ocr out of the request, or ask the operator to list it in {ENV_ALLOWED_OCR_MODELS}",
        )
    if ocr.base_url is not None and _endpoint(ocr.base_url) not in map(_endpoint, _listed(ENV_ALLOWED_OCR_URLS)):
        raise DestinationRefusedError(
            f"ingest.ocr.base_url {ocr.base_url!r} is not an approved endpoint for this deployment",
            hint=f"ask the operator to list it in {ENV_ALLOWED_OCR_URLS}",
        )


def _without_none(value: Any, *, path: str) -> Any:
    """
    Drop ``null`` from a JSON configuration before it becomes TOML, which has no way to spell it.

    A nullable field left null means what an absent field means in ``vitruvio.toml`` -- every optional field in the
    project schema defaults to ``None`` -- so dropping it is the normalization, not a loss. A null inside a list has
    no such reading and is refused as a caller error rather than crashing the serializer.
    """
    if isinstance(value, dict):
        return {key: _without_none(item, path=f"{path}.{key}") for key, item in value.items() if item is not None}
    if isinstance(value, list):
        if any(item is None for item in value):
            raise ConfigError(f"{path} contains null, which has no meaning in a vitruvio configuration")
        return [_without_none(item, path=f"{path}[{index}]") for index, item in enumerate(value)]
    return value


def portable_config(config: BrainConfig) -> dict[str, Any]:
    """The request configuration as the sections a temporary ``vitruvio.toml`` receives, normalized."""
    document: dict[str, Any] = _without_none(config.model_dump(exclude_none=True, exclude_defaults=True), path="config")
    return document


def make_service(
    root: Path,
    brain: BrainRef,
    config: BrainConfig,
    *,
    assisted_by: list[str] | None = None,
) -> BrainService:
    require_approved_registry(brain.repository)
    root.mkdir(parents=True, exist_ok=True)
    layout = root / "brain"
    document = portable_config(config)
    # Pull opens a WRITE view even for a read-only consumer. This identity is used only for its
    # disposable bootstrap genesis; the installed snapshot keeps its original provenance.
    document.setdefault("actor", {"id": "vitruvio/server-reader", "kind": "service"})
    document["brain"] = {"path": str(layout), "publish": True}
    document["registry"] = {"reference": brain.repository, "tag": brain.tag, "insecure": _insecure()}
    config_path = root / "vitruvio.toml"
    config_path.write_text(tomli_w.dumps(document), encoding="utf-8")
    # The same loader as a normal project, including its actor-id and field diagnostics, so a malformed request is
    # the caller's error rather than the serializer's.
    project = load_project(config_path)
    require_approved_embedding(project)
    require_approved_ocr(project)
    selected = resolve(
        brain=layout,
        config=config_path,
        assisted_by=assisted_by,
        require_layout=False,
    )
    return BrainService(selected)


def resolve_remote(brain: BrainRef) -> RemoteArtifact:
    """Resolve a tag to the manifest it names now. Blocking; run it off the event loop."""
    require_approved_registry(brain.repository)
    remote = resolve_artifact(brain.repository, brain.tag, insecure=_insecure(), local=local_registry())
    if brain.expected_manifest_digest is not None and remote.digest != brain.expected_manifest_digest:
        raise ManifestChangedError("the tag no longer references the requested manifest")
    return remote


def installed_manifest_digest(layout: Path, tag: str) -> str | None:
    """
    Which manifest a pull actually wrote into a layout, under the tag it was asked for.

    Read from the layout rather than by resolving the tag again: a tag that moved A -> B -> A during the pull
    resolves to A afterwards while B is what was downloaded, and a second resolve would bless it.
    """
    index_path = layout / "index.json"
    if not index_path.is_file():
        return None
    index = json.loads(index_path.read_text(encoding="utf-8"))
    for entry in index.get("manifests", []):
        if entry.get("annotations", {}).get(REF_NAME_ANNOTATION) == tag:
            return str(entry["digest"])
    return None


def install(service: BrainService, brain: BrainRef, expected_digest: str) -> InstalledBrain:
    """Pull one tag into a fresh layout and verify it is the artifact the caller resolved. Blocking."""
    service.init(write_config=False)
    scope = signatures_required.set(True)
    try:
        pulled = service.pull(brain.repository, tag=brain.tag, local=local_registry())
    finally:
        signatures_required.reset(scope)
    observed = installed_manifest_digest(service.config.brain, brain.tag)
    if brain.expected_manifest_digest is not None and observed != brain.expected_manifest_digest:
        raise ManifestChangedError("the installed manifest differs from the requested manifest")
    if observed != expected_digest:
        raise TagMovedError("the OCI tag moved while the brain was being installed")
    verification = service.verify()
    if not verification["verified"]:
        raise VitruvioError("the installed brain failed integrity verification")
    authenticity = service.auth_status()
    attribution = service.auth_attribution() if authenticity.get("trust_root") else None
    warnings = list(pulled.get("warnings", []))
    state = authenticity.get("state")
    if authenticity.get("trust_root") and state != "authorized":
        warnings.append(f"governed head authenticity is {state}")
    if attribution and (not attribution["complete"] or not attribution["fully_vouched"]):
        warnings.append("governed head attribution is not fully vouched")
    return InstalledBrain(
        service=service,
        manifest_digest=expected_digest,
        snapshot_digest=pulled["snapshot"]["digest"],
        authenticity=authenticity,
        attribution=attribution,
        warnings=warnings,
    )


def declared_models(service: BrainService) -> list[str]:
    """Use the verified snapshot, never an untrusted manifest annotation."""
    from vitruvio.runtime.capability import Capability

    snapshot = service.session.brain(Capability.INSPECT).snapshot()
    return sorted(
        {ref.embedding_model for ref in snapshot.modules.values() if ref.embedding_model and ref.index_digest}
    )


def select_query_model(installed: InstalledBrain, root: Path, brain: BrainRef, config: BrainConfig) -> None:
    """Only operator-registered exact tags can select an encoder for a caller."""
    if config.embedding:
        return
    # The precision a layer was stored in does not change which model encodes a query for it, and a brain written across
    # an upgrade holds two.
    declared = {without_precision(tag) for tag in declared_models(installed.service)}
    if len(declared) != 1:
        return
    mapping = _embedding_profiles()
    profile = next((mapping[tag] for tag in mapping if without_precision(tag) in declared), None)
    if profile is not None:
        selected = config.model_copy(update={"embedding": profile})
        replacement = make_service(root, brain, selected)
        installed.service.session.close()
        installed.service = replacement


def embedding_report(installed: InstalledBrain, consulted: dict[str, list[str]]) -> tuple[dict[str, Any], list[str]]:
    """Which embedding spaces a plan uses, including a degradation to hashing, and what to warn about."""
    from vitruvio.indices import VectorIndex
    from vitruvio.runtime.capability import Capability

    service = installed.service
    brain = service.session.brain(Capability.RETRIEVE)
    declared = declared_models(service)
    tags = {
        vector.expected_model_tag: vector.embedder.tag.is_fallback
        for module, vectors in brain.indices.items()
        for vector in vectors
        if isinstance(vector, VectorIndex) and "vector" in consulted.get(module.value, [])
    }
    semantic = bool(tags) and not any(tags.values())
    warnings = list(installed.warnings)
    if declared and {without_precision(tag) for tag in tags} != {without_precision(tag) for tag in declared}:
        warnings.append(f"Embedding mismatch: declared {declared}, effective {sorted(tags)}")
    if not semantic:
        warnings.append(f"Semantic ranking was not used. Declared embedding models: {declared}")
    return {"declared": declared, "effective": sorted(tags), "semantic": semantic}, warnings


def search_with_model(installed: InstalledBrain, args: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    evidence = installed.service.search(**args)
    embedding, warnings = embedding_report(installed, evidence.get("plan", {}).get("indices_consulted", {}))
    return {"evidence": evidence, "embedding": embedding}, warnings


def explain_with_model(installed: InstalledBrain, args: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    explanation = installed.service.explain(**args)
    embedding, warnings = embedding_report(installed, explanation.get("indices_consulted", {}))
    return {"explanation": explanation, "embedding": embedding}, warnings
