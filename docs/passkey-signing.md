# Local passkey signing

This client requires an Empireo deployment with signing passkeys enabled.
Use a trusted browser and host. Sign in with the CLI and the same browser
account. A signing passkey is a separate credential from account login.
The authenticator must support WebAuthn PRF and user verification.

- Run `vitruvio auth passkey enroll` and follow the browser prompt. Save the
  printed SSH public key and fingerprint. Authorize the public key in each
  brain's governance before relying on its signatures.
- Run `vitruvio auth passkey add-passkey FINGERPRINT` to unlock and wrap the
  same signing key with an independent credential. Back up the encrypted
  signing-keys directory under the Vitruvio config directory. Keep both
  the encrypted backup and access to a registered passkey.
- Run `vitruvio auth sign FINGERPRINT` or
  `vitruvio empireo approve CODE --key FINGERPRINT`. Check the digest, origin
  and request details before approving. Set VITRUVIO_EMPIREO_HOST consistently
  when using a custom deployment.

## Security and recovery

Each credential has a separate authenticated file. The SSH key is ordinary
Ed25519. Empireo records the passkey confirmation separately. A third party
verifying the portable SSH signature cannot infer biometric verification.
Losing every encrypted copy or all matching passkeys loses the key. Use a
surviving governance quorum to rotate to a newly enrolled public key.

The browser sends the 32-byte PRF result only to a random IPv4 loopback port,
encrypted to a fresh RSA-OAEP SHA-256 public key using WebCrypto. This directly
encrypts a short value and avoids a separate browser key agreement protocol.
The URL fragment contains the ephemeral public key, state, port and ceremony
ID. The OAEP label binds state, ceremony and credential. The CLI checks
the exact browser origin and the server's verification of the same credential.
The server must enforce session ownership, RP ID, challenge and user verification.

The PRF derives an AES-256-GCM key via HKDF-SHA256 with a random per-file
salt. Authenticated metadata includes the origin, credential and public key.
Vitruvio clears mutable secret buffers and drops the private key handle after
each operation. Python, browser and provider internals can retain copies.
There is no guarantee of memory locking, complete zeroization or protection
against malware controlling this machine. A synced passkey also depends on
the security of its provider account. Never forward a browser unlock link.

If a registration or confirmation loses its response, use
`vitruvio auth passkey resume TICKET` with the printed ticket and the same
host. A pending enrollment stays outside the unlock list until binding
succeeds. A pending signature is already stored locally. Resume sends the
original receipt for that exact record without signing again. Treat pending
files as private. Once an unverified ceremony expires, start a new one.

## Paired signing notifications

On a trusted desktop, run `vitruvio empireo login`, then
`vitruvio empireo signer pair`. In your browser, verify the host and account
before entering the one-time code from your terminal. It expires in five
minutes. Use `vitruvio empireo signer status` to check the current login.

Run `vitruvio empireo signer start` in a terminal. The client polls Empireo
over outbound HTTP requests and prints each pending code once while it remains
pending. A restart can repeat notices. Stop with Ctrl+C. For a single scan use
`vitruvio --json empireo signer start --once`.

Review the draft with `vitruvio empireo review CODE` before choosing to approve
or reject it. The watcher never signs, downloads draft contents or starts a
listener. Each approval requires your interactive confirmation as described
above. Keep the same host and login for all commands.

`vitruvio empireo signer unpair` stops notifications for this login.
It leaves manual review and approval available. Use `vitruvio empireo logout`
to revoke the login, or revoke its CLI token in Empireo settings for a lost device.
