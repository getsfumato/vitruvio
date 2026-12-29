"""Keep protocol operations on the SDK side of the CLI boundary."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from boltzmann.authenticity import Scope, SignatureRecord, sshsig
from boltzmann.identity.digest import OciDigest

from vitruvio.kernel import UsageError
from vitruvio.runtime.mapping import translated

if TYPE_CHECKING:
    from vitruvio.runtime import BrainService
    from vitruvio.runtime.passkeys import LocalSigner


def signing_scopes(service: BrainService, snapshot: str, requested: list[str] | None) -> dict[str, list[str]]:
    """The browser must distinguish claimed scopes from what governance actually requires."""
    report = service.auth_status(snapshot=snapshot)
    if not report["integrity"] or report.get("undetermined"):
        raise UsageError("cannot determine signing permissions for this snapshot")
    required = sorted(report["required_scopes"])
    try:
        scopes = sorted({Scope(value).value for value in (requested or required)})
    except ValueError as exc:
        raise UsageError("unknown signing scope") from exc
    return {"scopes": scopes, "required_scopes": required}


def sign_snapshot(
    service: BrainService, signer: LocalSigner, snapshot: str, scopes: list[str] | None = None
) -> dict[str, Any]:
    with translated():
        record = service.brain().sign(
            signer,
            snapshot=OciDigest.parse(snapshot),
            scopes=[Scope(s) for s in scopes] if scopes is not None else None,
        )
        return record.model_dump(mode="json")


def receipt(signer: LocalSigner, ticket: str, record: dict[str, Any] | None = None) -> dict[str, str]:
    """The device binds possession and the exact portable record to a single browser ceremony."""
    digest = str(SignatureRecord.model_validate(record).digest) if record is not None else "enroll"
    proof = sshsig.sign(f"{ticket}/{digest}".encode(), signer, namespace="empireo-passkey-v1")
    return {"proof": proof.armored(), "record_digest": digest}
