"""Recompute the offered changes locally, before the SSH agent sees any bytes."""

from __future__ import annotations

import json
import re
import sys
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from vitruvio.kernel import CredentialError, Secret, resolve
from vitruvio.runtime import BrainService, registry

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@contextmanager
def _delegated(repository: str, bearer: str) -> Iterator[None]:
    secret = Secret(bearer, source="empireo")
    token = registry.delegated_bearer.set((registry.normalize_reference(repository)[1], secret))
    required = registry.signatures_required.set(True)
    try:
        yield
    finally:
        registry.signatures_required.reset(required)
        registry.delegated_bearer.reset(token)


def _install(root: Path, repository: str, tag: str, expected: str, bearer: str) -> BrainService:
    root.mkdir()
    config = root / "vitruvio.toml"
    config.write_text(
        '[actor]\nid="vitruvio/reviewer"\nkind="human"\n[brain]\npath="brain"\npublish=true\n', encoding="utf-8"
    )
    layout = root / "brain"
    service = BrainService(resolve(config=config, brain=layout, require_layout=False))
    service.init(write_config=False)
    with _delegated(repository, bearer):
        service.pull(repository, tag=tag, insecure=False)
    # A second tag lookup would race a concurrent push. Inspect the artifact actually installed.
    index = json.loads((layout / "index.json").read_text(encoding="utf-8"))
    observed = [
        item.get("digest")
        for item in index["manifests"]
        if item.get("annotations", {}).get("org.opencontainers.image.ref.name") == tag
    ]
    if observed != [expected] or not service.verify()["verified"]:
        raise CredentialError("the installed artifact failed digest or integrity verification")
    return service


def validate(data: dict[str, Any], host: str, code: str) -> None:
    """Only accept the two repositories on the registry selected at login."""
    fields = (
        "repository",
        "draft_repository",
        "tag",
        "draft_tag",
        "base_token",
        "draft_token",
        "snapshot",
        "base_digest",
        "draft_digest",
        "id",
        "confirmation",
    )
    if any(not isinstance(data.get(field), str) or not data[field] for field in fields):
        raise CredentialError("incomplete Empireo signing request")
    repository = data["repository"]
    if (
        data.get("code") != code
        or data.get("status") != "pending"
        or not re.fullmatch(re.escape(host) + r"(?:/[a-z0-9][a-z0-9_.-]*)+", repository)
        or data["draft_repository"] != repository + "-draft"
        or not re.fullmatch(r"ingest-[0-9a-f]{32}", data["draft_tag"])
        or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}", data["tag"])
        or not all(re.fullmatch(r"sha256:[a-f0-9]{64}", data[k]) for k in ("snapshot", "base_digest", "draft_digest"))
    ):
        raise CredentialError("invalid or inactive Empireo signing request")


def inspect(root: Path, data: dict[str, Any]) -> tuple[BrainService, dict[str, Any]]:
    base = _install(root / "base", data["repository"], data["tag"], data["base_digest"], data["base_token"])
    draft = _install(
        root / "draft", data["draft_repository"], data["draft_tag"], data["draft_digest"], data["draft_token"]
    )
    snapshot = data["snapshot"]
    if draft.state()["snapshot"]["digest"] != snapshot:
        raise CredentialError("the proposed snapshot has changed")
    # Reuse the pinned OCI layout. Resolving the remote tag again could select a
    # different manifest even when the new manifest carries the same snapshot.
    fetched = base.fetch("draft/brain", tag=data["draft_tag"], reconcile=False, local=root)
    if fetched["digest"] != snapshot:
        raise CredentialError("the draft moved while reviewing it")
    plan = base.reconcile_ops.plan(snapshot)
    # A clean three-way merge may contain blocks absent from the draft we would actually sign.
    if plan["ancestor"] != base.state()["snapshot"]["digest"]:
        raise CredentialError("the draft does not descend from the reviewed base")
    offered = base.auth_status(snapshot=snapshot, offered=True)
    if not offered["integrity"]:
        raise CredentialError("the offered history failed verification")
    review = {
        k: data[k]
        for k in ("id", "code", "repository", "tag", "base_digest", "draft_digest", "snapshot", "confirmation")
    }
    review.update(
        integrity=True,
        authenticity=offered,
        base_authenticity=base.auth_status(),
        plan=plan,
        attribution=draft.auth_attribution(),
    )
    return base, review


def confirm(service: BrainService, review: dict[str, Any], key: str, local: bool = False) -> None:
    """A signature approves one exact snapshot, never an unresolved reconciliation."""
    plan = review["plan"]
    if not plan["is_clean"] or plan["is_noop"] or plan["is_blocked"]:
        raise CredentialError("resolve this draft locally before signing")
    root = service.auth_trust_root()
    if root["trust_root"] != service.auth_trust_root(snapshot=review["snapshot"])["trust_root"]:
        raise CredentialError("a draft cannot change governance")
    offered = review["authenticity"]
    if offered.get("undetermined"):
        raise CredentialError("the required signing permissions could not be determined")
    required = set(offered["required_scopes"])
    if root["governed"] and (
        review["base_authenticity"]["state"] != "authorized"
        or not any(
            item["fingerprint"] == key and item["active"] and required.issubset(item["scopes"]) for item in root["keys"]
        )
    ):
        raise CredentialError("the base or signing key is not authorized")
    if not local and key not in {item["fingerprint"] for item in service.auth_keys()["keys"]}:
        raise CredentialError("the selected key is unavailable")
    print(json.dumps({**review, "signing_key": key}, ensure_ascii=True, indent=2), file=sys.stderr)
    print("Type the request code to sign this snapshot:", file=sys.stderr, flush=True)
    if sys.stdin.readline().strip() != review["code"]:
        raise CredentialError("approval cancelled")
