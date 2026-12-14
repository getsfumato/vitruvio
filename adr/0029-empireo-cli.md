# ADR-0029 — Optional Empireo login

The CLI alone discovers Empireo. Command registration tolerates an unavailable
integration. Use the standard library HTTP client without automatic redirects.
The device flow exchanges a short-lived OAuth access token at the same origin
for a 90-day PAT. Only the PAT goes to the ordinary registry credential store.
Bind logout to the saved origin, registry and PAT prefix. Generic OCI commands
do not consult the discovery endpoint or the saved Empireo profile.
