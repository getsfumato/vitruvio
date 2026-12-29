"""One-use Empireo approvals, distinct from portable snapshot signatures."""

import json
from typing import Any

from boltzmann.authenticity import AgentSigner, SignatureRecord, sshsig

from vitruvio.runtime.mapping import translated
from vitruvio.runtime.passkeys import LocalSigner


def approval_proof(
    binding: dict[str, Any], nonce: str, record: dict[str, Any], *, signer: LocalSigner | None = None
) -> str:
    """Bind the local approval to the reviewed destination and challenge."""
    with translated():
        digest = str(SignatureRecord.model_validate(record).digest)
        message = json.dumps(
            {"binding": binding, "nonce": nonce, "record_digest": digest}, sort_keys=True, separators=(",", ":")
        ).encode()
        return sshsig.sign(
            message, signer or AgentSigner(binding["fingerprint"]), namespace="empireo-approval-v1"
        ).armored()
