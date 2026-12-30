"""Talking to an OCI registry, and the four Docker-specific traps that make it work.

The SDK owns the transport: ``OrasRegistryClient`` over ``oras-py``, plus ``LocalLayoutRegistry`` for a filesystem
"registry". Vitruvio adds credentials, the endpoint, a preflight, and error messages -- which is precisely where this
path fails in practice. Every workaround below was learned the hard way, three of them in the SDK's own sandbox.

**1. ``docker.io`` is not the API.** It is the *index* hostname: ``https://docker.io/v2/...`` serves Docker Hub's
website, so a registry client that takes the name literally gets HTTP 200 and a page of HTML where it expected a
manifest. The failure then surfaces as a JSON parse error a long way from its cause. The API lives at
``registry-1.docker.io``, and the ``docker`` CLI performs this substitution for you.

**2. Docker Hub's upload challenge advertises ``pull`` alone.** ORAS asks for exactly the scope the challenge names,
receives a read-only token, retries, and is refused by the same registry -- whose error then lists ``pull`` *and*
``push``. The credentials were never the problem. Fixed in pyboltzmann 0.3.0's ``_authorize_write``, which is one
concrete reason the dependency is pinned at ``>=0.3.0``.

**3. ORAS shells out to the Docker credential helper with no timeout.** Before every request it resolves credentials,
and if ``~/.docker/config.json`` names a ``credsStore`` it runs ``docker-credential-<x>`` through ``subprocess.run``
*without* a timeout. With Docker Desktop on macOS, a helper that blocks blocks the whole process: no output, no error, a
push that never returns. Pre-seeding an empty credential set stops the lookup, because ORAS loads the config once and
only when it holds none. The corollary is worth stating plainly: **a prior ``docker login`` does not authenticate
vitruvio.** Import it deliberately with ``registry login --from-docker``, which runs the helper under *our* timeout.

**4. ORAS narrates to stderr.** It reports a failed credential helper whenever one is configured and unused -- expected
against a local registry -- and prints ``manifest unknown`` for a tag that does not exist yet, which the SDK already
handles. Neither is an error here and both read like one, so its logger is quieted. Nothing is lost: the SDK wraps every
ORAS failure in a ``DistributionError`` carrying the same message.
"""

from __future__ import annotations

import base64
import json
import math
import os
import subprocess
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
from importlib import import_module
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from vitruvio.kernel import (
    TOKEN_URL,
    ConfigError,
    CredentialError,
    Secret,
    VitruvioError,
    credentials_file,
    registry_credentials,
    state_home,
)

HUB_INDEX_HOSTS = frozenset({"docker.io", "index.docker.io"})
"""How people write Docker Hub, and what the registry API is not."""

HUB_REGISTRY_HOST = "registry-1.docker.io"
"""Docker Hub's registry API endpoint."""

HELPER_TIMEOUT = 5.0
"""Seconds to wait for a Docker credential helper.

The number that matters. ORAS runs the same helper with no timeout at all, which is how a push comes to hang with no
output; when vitruvio invokes it, it invokes it bounded.
"""

CONNECT_TIMEOUT = 10.0
"""Seconds to open a connection to a registry."""

READ_TIMEOUT = 30.0
"""Seconds a registry may stay silent while answering a read.

Between bytes, not in total: a large blob takes as long as it takes, provided it keeps arriving.
"""

WRITE_TIMEOUT = 300.0
"""The same bound for an upload. Longer because a registry may commit a whole blob before it answers the final PUT."""

ENV_REGISTRY_TIMEOUT = "VITRUVIO_REGISTRY_TIMEOUT"
"""Overrides :data:`READ_TIMEOUT`, in seconds. An upload gets the larger of this and :data:`WRITE_TIMEOUT`."""

REQUEST_ATTEMPTS = 3
"""Tries per request, the first included."""

PASSING_STATUSES = frozenset({429, *range(500, 600)})
"""Answers that say nothing about what was asked for, and may be different in a moment."""

PREFLIGHT_TAG = "vitruvio-preflight"
"""Tag used by ``registry check``. Named so an operator seeing it in a repository knows what left it there."""


# The host application may delegate a single repository-scoped credential for a call.
delegated_bearer: ContextVar[tuple[str, Secret] | None] = ContextVar("delegated_bearer", default=None)
delegated_scheme: ContextVar[str] = ContextVar("delegated_scheme", default="Bearer")
"""``Bearer`` or ``Basic``. The secret is the token, or the base64 payload of a Basic credential."""

signatures_required: ContextVar[bool] = ContextVar("signatures_required", default=False)
"""Whether a pull fails when the registry cannot serve the signatures it lists.

The SDK goes on without them, which suits a person who reads the warning. A process that keeps the pulled brain would go
on reporting a signed head as unsigned long after the registry recovered.
"""


def _keep_delegated(_reference: str) -> None:
    """Nothing to exchange: the delegated token already carries what it may do."""


def _canonical_host(host: str) -> str:
    """One ASCII spelling for a DNS name: the IDNA UTS 46 form requests uses, lowercase, no trailing dot."""
    name = host.strip().rstrip(".").lower()
    if name.startswith("[") and name.endswith("]"):
        name = name[1:-1]
    try:
        import idna

        return idna.encode(name, uts46=True).decode("ascii")
    except UnicodeError:
        return name


def _origin(url: str, *, scheme: str) -> str:
    """Scheme, host and port. Default ports are written out so HTTP and HTTPS never compare equal."""
    from vitruvio.runtime.registry_guard import split_host

    if "://" in url:
        parts = urlsplit(url)
        host = _canonical_host(parts.hostname or "")
        port = parts.port or (443 if parts.scheme == "https" else 80)
        return f"{parts.scheme}://{host}:{port}"
    name, given = split_host(url)
    host = _canonical_host(name)
    port = given or (443 if scheme == "https" else 80)
    return f"{scheme}://{host}:{port}"


def _drop_authorization(request: Any) -> None:
    for key in [name for name in request.headers if name.lower() == "authorization"]:
        del request.headers[key]


def _scope_delegated_authorization(request: Any, registry: Any) -> None:
    """Attach a delegated credential only when scheme, host and port match the registry."""
    expected = _origin(registry.credential_host, scheme=registry.credential_scheme)
    if _origin(request.url, scheme=registry.credential_scheme) != expected:
        _drop_authorization(request)
        return
    header = getattr(registry, "delegated_authorization", None)
    if header and not any(name.lower() == "authorization" for name in request.headers):
        request.headers["Authorization"] = header


def _basic_pair(secret: Secret) -> tuple[str, str]:
    """Decode a delegated Basic payload without putting it in an error."""
    try:
        decoded = base64.b64decode(secret.reveal(), validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError) as error:
        raise CredentialError("delegated registry credential is not valid Basic authentication") from error
    username, separator, password = decoded.partition(":")
    if not separator or not username or not password:
        raise CredentialError("delegated registry credential is not valid Basic authentication")
    return username, password


def delegated_client(reference: str, *, insecure: bool) -> Any:
    """Build an isolated ORAS client that presents one delegated Bearer or Basic credential."""
    delegated = delegated_bearer.get()
    if not delegated or delegated[0] != normalize_reference(reference)[1]:
        raise CredentialError("registry credential is scoped to a different repository")
    scheme = delegated_scheme.get()
    basic = scheme == "Basic"
    registry = _registry_type()(
        hostname=host_of(reference), insecure=insecure, auth_backend="basic" if basic else "token"
    )
    client = _client_type()(insecure=insecure, registry=registry)
    quiet_oras()
    isolate_docker_config(client)
    # Bind the credential to this registry host. An upload Location on another host is a new request, not a
    # redirect, so requests would otherwise forward Authorization there.
    registry.credential_host = host_of(reference)
    registry.credential_scheme = "http" if insecure else "https"
    if basic:
        username, password = _basic_pair(delegated[1])
        registry.auth.set_basic_auth(username, password)
        # ORAS's token backend sends nothing until a challenge. A Basic-only registry may answer 404 instead of
        # 401, so the credential has to be on the first request. session.auth would also attach it to every host.
        registry.delegated_authorization = "Basic " + delegated[1].reveal()
    else:
        registry.auth.set_token_auth(delegated[1].reveal())
        registry.delegated_authorization = "Bearer " + delegated[1].reveal()
        # The SDK prepares a write by exchanging the login for a push token. There is no login here, so the exchange
        # would be anonymous, and a registry that grants anonymous callers a read token would replace the delegated one.
        setattr(client, "_authorize_write", _keep_delegated)  # noqa: B010 -- a method, which mypy refuses to assign
    if hasattr(client, "upload_chunk_size"):
        client.upload_chunk_size = 4 * 1024 * 1024
    return client


def bearer_client(reference: str, *, insecure: bool) -> Any:
    """Build an isolated ORAS client for a delegated credential. Kept for callers that still use this name."""
    return delegated_client(reference, insecure=insecure)


def normalize_reference(reference: str) -> tuple[str, str]:
    """
    Split a reference into what to show a user and what to hand a registry client.

    Only Docker Hub needs this, and it needs it badly: a request to ``https://docker.io/v2/...`` lands on the website and
    comes back HTTP 200 with HTML, which resembles no registry error at all.

    Args:
        reference (str): ``<host>/<namespace>/<repo>``, or ``<namespace>/<repo>`` for Docker Hub.

    Returns:
        tuple[str, str]: The reference as configured, and the reference to use against the API.

    Raises:
        CredentialError: If the reference carries a tag or names no repository.
    """
    cleaned = reference.strip().rstrip("/")
    if ":" in cleaned.rsplit("/", 1)[-1]:
        raise CredentialError(
            f"{cleaned!r} carries a tag; a repository and a tag are separate",
            hint="pass the repository, and the tag with --tag",
        )
    if "/" not in cleaned:
        raise CredentialError(
            f"{cleaned!r} names no repository",
            hint="a reference needs at least <namespace>/<repo>, e.g. docker.io/you/my-brain",
        )

    head, _, rest = cleaned.partition("/")
    # A bare `namespace/repo` is Docker Hub's official-image shorthand, and Hub is where it goes.
    if "." not in head and ":" not in head and head != "localhost":
        return cleaned, f"{HUB_REGISTRY_HOST}/{cleaned}"
    if head in HUB_INDEX_HOSTS:
        return cleaned, f"{HUB_REGISTRY_HOST}/{rest}"
    return cleaned, cleaned


def host_of(reference: str) -> str:
    """
    The host a reference authenticates against.

    Args:
        reference (str): A reference, configured or effective.

    Returns:
        str: The registry host, with Docker Hub's index hostname resolved to its API endpoint.
    """
    _, effective = normalize_reference(reference)
    return effective.split("/", 1)[0]


def is_docker_hub(reference: str) -> bool:
    """Whether a reference points at Docker Hub, whose free-tier rate limits are worth a warning."""
    return host_of(reference) == HUB_REGISTRY_HOST


# --- Credentials --------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Credential:
    """
    One host's credentials, and where they came from.

    Attributes:
        host (str): The registry host.
        username (str): The account.
        token (Secret): The token, which refuses to print itself.
        source (str): flag, env, keyring, file, or docker. Displayed, and the answer to "why is it authenticating as
            someone else".
    """

    host: str
    username: str
    token: Secret
    source: str

    @property
    def anonymous(self) -> bool:
        """Whether this is really no credential at all."""
        return not (self.username and self.token)


def _keyring() -> Any | None:
    """The keyring module, or ``None`` when the extra is absent."""
    try:
        import keyring
    except ModuleNotFoundError:
        return None
    return keyring


SERVICE = "vitruvio-registry"
"""Keyring service name."""


def _keyring_account(host: str, username: str) -> str:
    """Encode both fields unambiguously without NULs, which D-Bus strings forbid."""
    return json.dumps([host, username], ensure_ascii=True, separators=(",", ":"))


def store(host: str, username: str, token: str) -> str:
    """
    Save a credential, preferring the system keyring.

    Args:
        host (str): The registry host.
        username (str): The account.
        token (str): The token.

    Returns:
        str: Where it went -- ``keyring`` or the path of the fallback file, so a user knows whether a secret is on disk.
    """
    module = _keyring()
    if module is not None:
        module.set_password(SERVICE, _keyring_account(host, username), token)
        _remember_username(host, username)
        return "keyring"

    path = credentials_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    held = _read_file(path)
    held[host] = {"username": username, "token": token}
    # Written 0600 *before* the secret goes in, so there is no window where the file exists world-readable.
    path.touch(mode=0o600, exist_ok=True)
    path.chmod(0o600)
    path.write_text(json.dumps(held, indent=2, sort_keys=True), encoding="utf-8")
    return str(path)


def forget(host: str) -> bool:
    """
    Remove a host's credential from wherever it is held.

    Args:
        host (str): The registry host.

    Both stores are attempted even if the first one refuses, so a file credential is still removed when the keyring
    balks. A keyring that refused is then reported rather than swallowed: ``logout`` printing "logged out of" over a
    secret that still authenticates is the one outcome worse than failing.

    Returns:
        bool: Whether anything was removed.

    Raises:
        CredentialError: If a store held a credential and would not give it up.
    """
    removed = False
    refused: str | None = None
    module = _keyring()
    usernames = _read_usernames()
    if module is not None and host in usernames:
        try:
            module.delete_password(SERVICE, _keyring_account(host, usernames[host]))
        except Exception as error:  # any backend failure is the same outcome to a caller: the secret is still there
            refused = f"{type(error).__name__}: {error}"
        else:
            removed = True
            # Popped only on success. Removing the mapping after a failed delete leaves a secret in the keyring
            # that vitruvio can no longer address: `forget` would never find it again, and `whoami` would stop
            # reporting a credential that still authenticates.
            usernames.pop(host, None)
            _write_usernames(usernames)

    path = credentials_file()
    held = _read_file(path)
    if host in held:
        held.pop(host)
        path.write_text(json.dumps(held, indent=2, sort_keys=True), encoding="utf-8")
        removed = True

    if refused is not None:
        raise CredentialError(
            f"the keyring would not delete the credential for {host} ({refused})",
            hint="remove it with the platform's own keychain tool; `vitruvio registry whoami` shows what is still held",
        )
    return removed


def _read_file(path: Path) -> dict[str, dict[str, str]]:
    """The fallback credential file, tolerating absence and damage."""
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _usernames_path() -> Path:
    """Where keyring usernames are noted. A keyring is keyed by account, so the account has to be recorded."""
    return credentials_file().with_name("registry-accounts.json")


def _read_usernames() -> dict[str, str]:
    """Host to account, for the keyring path."""
    path = _usernames_path()
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _write_usernames(usernames: dict[str, str]) -> None:
    """Record host-to-account, which holds no secret."""
    path = _usernames_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(usernames, indent=2, sort_keys=True), encoding="utf-8")


def _remember_username(host: str, username: str) -> None:
    """Note which account a host's keyring entry belongs to."""
    usernames = _read_usernames()
    usernames[host] = username
    _write_usernames(usernames)


def from_docker(host: str) -> Credential | None:
    """
    Import a credential from ``~/.docker/config.json``.

    This is trap 3 turned into a feature. ORAS would read the same file and run the same helper, but *without a timeout*
    -- so a blocking helper hangs the push with no output. Here the helper runs under :data:`HELPER_TIMEOUT`, once, and
    the result is stored, so nothing shells out again on the hot path.

    Args:
        host (str): The registry host.

    Returns:
        Credential | None: What Docker holds for that host, or ``None``.
    """
    path = Path(os.environ.get("DOCKER_CONFIG", str(Path.home() / ".docker"))) / "config.json"
    if not path.is_file():
        return None
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None

    # Docker files the API host under either name; try both rather than guessing.
    candidates = [host, *(HUB_INDEX_HOSTS if host == HUB_REGISTRY_HOST else ())]
    auths = config.get("auths", {})
    for candidate in candidates:
        entry = auths.get(candidate) or auths.get(f"https://{candidate}/v1/")
        if isinstance(entry, dict) and entry.get("auth"):
            try:
                decoded = base64.b64decode(entry["auth"]).decode("utf-8")
                username, _, token = decoded.partition(":")
            except Exception:
                continue
            if username and token:
                return Credential(host=host, username=username, token=Secret(token, source="docker"), source="docker")

    helper = config.get("credHelpers", {}).get(host) or config.get("credsStore")
    if not helper:
        return None
    for candidate in candidates:
        found = _run_helper(str(helper), candidate)
        if found is not None:
            return Credential(host=host, username=found[0], token=Secret(found[1], source="docker"), source="docker")
    return None


def _run_helper(helper: str, host: str) -> tuple[str, str] | None:
    """
    Ask a Docker credential helper for one host, under a timeout.

    The timeout is the entire point. ORAS runs the same program with none, which is how a push comes to hang silently on
    a machine with Docker Desktop.
    """
    try:
        completed = subprocess.run(
            [f"docker-credential-{helper}", "get"],
            input=f"{host}\n",
            capture_output=True,
            text=True,
            timeout=HELPER_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0:
        return None
    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError:
        return None
    username, token = payload.get("Username"), payload.get("Secret")
    if username and token:
        return str(username), str(token)
    return None


# a precedence chain over credential sources, one return each, in the order they are consulted.
def credential_for(  # noqa: PLR0911
    reference: str,
    *,
    username: str | None = None,
    token: str | None = None,
    anonymous: bool = False,
    allow_docker: bool = False,
) -> Credential:
    """
    Resolve a host's credentials, in precedence order.

    Flags, then the environment, then vitruvio's own store, then -- only when asked -- Docker's config. Docker is opt-in
    because reading it silently would make "which account am I publishing as" depend on a file vitruvio does not own.

    Args:
        reference (str): The repository being addressed.
        username (str | None): From a flag.
        token (str | None): From a flag.
        anonymous (bool): Force no credentials, for a public pull or a local registry.
        allow_docker (bool): Permit importing from Docker's config.

    Returns:
        Credential: What to authenticate with. May be anonymous.
    """
    host = host_of(reference)
    if anonymous:
        return Credential(host=host, username="", token=Secret("", source="anonymous"), source="anonymous")

    if username and token:
        return Credential(host=host, username=username, token=Secret(token, source="flag"), source="flag")

    env_username, env_token = registry_credentials()
    if env_username and env_token:
        return Credential(host=host, username=env_username, token=env_token, source=env_token.source)

    module = _keyring()
    usernames = _read_usernames()
    if module is not None and host in usernames:
        held = module.get_password(SERVICE, _keyring_account(host, usernames[host]))
        if held:
            return Credential(
                host=host, username=usernames[host], token=Secret(held, source="keyring"), source="keyring"
            )

    stored = _read_file(credentials_file()).get(host)
    if stored and stored.get("username") and stored.get("token"):
        return Credential(
            host=host,
            username=str(stored["username"]),
            token=Secret(str(stored["token"]), source="file"),
            source="file",
        )

    if allow_docker:
        imported = from_docker(host)
        if imported is not None:
            return imported

    return Credential(host=host, username="", token=Secret("", source="none"), source="none")


def account_for(host: str = HUB_REGISTRY_HOST, *, allow_docker: bool = True) -> str | None:
    """
    Which registry account a derived repository should be published under.

    This is what makes "log in once, then publish every brain in the project" work. A project that sets no
    ``[registry].namespace`` derives one from whoever is logged in, so adding a subject to a project is adding a
    directory rather than editing a registry reference.

    Docker's own config is consulted here by default, unlike in :func:`credential_for`. The asymmetry is
    deliberate: reading Docker's *token* silently would make "which account am I publishing as" depend on a file
    vitruvio does not own, while reading the *username* only ever proposes a destination, which is then printed
    before anything is pushed and can be overridden by configuration.

    Args:
        host (str): The registry host to look the account up for.
        allow_docker (bool): Whether ``~/.docker/config.json`` may supply it.

    Returns:
        str | None: The account name, or ``None`` when nothing knows one.
    """
    credential = credential_for(f"{host}/probe/probe", allow_docker=allow_docker)
    return credential.username or None


# --- The client ---------------------------------------------------------------


def quiet_oras() -> None:
    """
    Stop ORAS narrating to stderr.

    It reports a failed credential helper whenever one is configured and unused -- expected against a local registry --
    and prints ``manifest unknown`` for a tag that does not exist yet, which the SDK already handles. Neither is an error
    here and both read like one. Nothing is lost: the SDK wraps every ORAS failure in a ``DistributionError`` carrying
    the same message.
    """
    import logging

    logging.getLogger("oras").setLevel(logging.CRITICAL)
    try:
        import oras.logger

        oras.logger.logger.quiet = True
    except (ImportError, AttributeError):
        pass


def isolate_docker_config(client: Any) -> str | None:
    """
    Keep ORAS away from the Docker credential store.

    Before every request ORAS resolves credentials, and if ``~/.docker/config.json`` names a ``credsStore`` it shells out
    to the helper through ``subprocess.run`` **with no timeout**. On a Mac running Docker Desktop, a helper that blocks
    blocks the whole process: no output, no error, a push that never returns.

    Pre-seeding an empty credential set stops the lookup, because ORAS loads the config only once and only when it holds
    none. It costs nothing here, since vitruvio's credentials are explicit and an explicit ``login`` sets them by a
    different path this does not touch.

    Args:
        client (Any): The ORAS registry client.

    Returns:
        str | None: ``None`` on success, or a warning when a newer ORAS has reorganised its auth backend -- worth saying
        out loud, because without the workaround the symptom is a run that hangs with no output, which is an expensive
        thing to rediscover.
    """
    auth = getattr(getattr(client, "registry", None), "auth", None)
    if auth is None or not hasattr(auth, "_auth_config"):
        return (
            "could not isolate ORAS from the Docker credential store; if a push or pull hangs with no output, that is "
            "why -- see vitruvio.runtime.registry.isolate_docker_config"
        )
    auth._auth_config = {"auths": {}, "credsStore": None, "credHelpers": {}}
    return None


def read_timeout() -> float:
    """
    How long a registry may stay silent on a read, from :data:`ENV_REGISTRY_TIMEOUT` or the default.

    Returns:
        float: Seconds.

    Raises:
        ConfigError: If the variable is not a positive, finite number. Requests reads some of those as "forever",
            which is what the bound exists to prevent.
    """
    raw = os.environ.get(ENV_REGISTRY_TIMEOUT, "").strip()
    if not raw:
        return READ_TIMEOUT
    try:
        value = float(raw)
    except ValueError:
        value = 0.0
    if not (math.isfinite(value) and value > 0):
        raise ConfigError(f"{ENV_REGISTRY_TIMEOUT} must be a positive number of seconds, not {raw!r}")
    return value


def _caused_by(error: BaseException, kinds: tuple[type[BaseException], ...]) -> BaseException | None:
    """The first exception of these kinds behind one, itself included. urllib3 reports a timed-out send as a reset."""
    seen: BaseException | None = error
    while seen is not None and not isinstance(seen, kinds):
        seen = seen.__cause__ or seen.__context__
    return seen


@lru_cache(maxsize=1)
def _client_type() -> Any:
    """The SDK's client, able to tell a signature the registry failed to serve from one that is not valid."""
    from boltzmann.distribution.oras_client import OrasRegistryClient
    from boltzmann.exceptions import DistributionError
    from requests.exceptions import HTTPError, RequestException

    from vitruvio.runtime.mapping import translate

    def refused(error: DistributionError) -> bool:
        """Whether the registry answered, and its answer was not a passing failure."""
        found = _caused_by(error, (RequestException,))
        if isinstance(found, HTTPError) and found.response is not None:
            return found.response.status_code not in PASSING_STATUSES
        return found is None

    def unavailable(error: DistributionError) -> VitruvioError:
        # Translated here, because the SDK takes a DistributionError as "this brain has no signatures" and goes on.
        return translate(DistributionError(f"the registry could not serve this brain's signatures: {error}"))

    class Client(OrasRegistryClient):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.signatures_required = signatures_required.get()

        async def referrers(self, *args: Any, **kwargs: Any) -> Any:
            try:
                return await super().referrers(*args, **kwargs)
            except DistributionError as error:
                if self.signatures_required:
                    raise unavailable(error) from error
                raise

        async def pull_referrer(self, *args: Any, **kwargs: Any) -> Any:
            self.registry.last_status = None
            try:
                return await super().pull_referrer(*args, **kwargs)
            except DistributionError as error:
                # The SDK reports a bad status in words only. Any other failure is a malformed attachment, which
                # anyone who can push may leave there, and which must not make the brain impossible to pull.
                passing = self.registry.last_status in PASSING_STATUSES
                if self.signatures_required and (passing or not refused(error)):
                    raise unavailable(error) from error
                raise

        async def pull_blob(self, *args: Any, **kwargs: Any) -> None:
            try:
                await super().pull_blob(*args, **kwargs)
            except DistributionError as error:
                if self.signatures_required and not refused(error):
                    raise unavailable(error) from error
                raise

    return Client


@lru_cache(maxsize=1)
def _registry_type() -> Any:
    """
    ORAS's registry, with a timeout on every request and a bounded retry policy.

    ORAS sends no timeout, so a registry that accepts a connection and then says nothing holds the calling thread
    forever. It also retries any failure five times, sleeping 131 seconds in total, so a timeout alone would only
    turn "forever" into minutes. Any failure but a timeout is worth trying again; a request that timed out has already
    used the silence it was allowed, and asking again mostly doubles the wait.

    Types rather than functions patched onto an instance: a patched instance refers to itself, so each server request
    would keep its socket and its delegated token until the garbage collector ran. Built on first use because
    importing ORAS is slow.
    """
    import time
    import weakref
    from io import BytesIO

    import oras.provider
    from boltzmann.exceptions import DistributionError
    from requests.adapters import HTTPAdapter
    from requests.exceptions import RequestException, SSLError, Timeout
    from urllib3.connection import HTTPConnection, HTTPSConnection

    from vitruvio.runtime.registry_guard import connect_pinned, registry_ssrf, require_public_https_url

    class GuardedHTTPConnection(HTTPConnection):
        def _new_conn(self) -> Any:
            if registry_ssrf.get():
                return connect_pinned(self)
            return super()._new_conn()

    class GuardedHTTPSConnection(HTTPSConnection):
        def _new_conn(self) -> Any:
            if registry_ssrf.get():
                return connect_pinned(self)
            return super()._new_conn()

    # ORAS applies its retry decorator with functools.wraps, which keeps the original reachable.
    once = getattr(oras.provider.Registry.do_request, "__wrapped__", oras.provider.Registry.do_request)

    class Adapter(HTTPAdapter):
        """On the session, so that no request made through it can go without a bound."""

        def __init__(self, read: float, registry: Any) -> None:
            super().__init__()
            self.read = read
            # A strong reference here would cycle through the session and keep the delegated secret alive.
            self.registry = weakref.ref(registry)

        def send(  # noqa: PLR0917 -- the signature requests calls
            self,
            request: Any,
            stream: bool = False,
            timeout: Any = None,
            verify: Any = True,
            cert: Any = None,
            proxies: Any = None,
        ) -> Any:
            owner = self.registry()
            guarded = bool(owner is not None and getattr(owner, "ssrf", False))
            token = registry_ssrf.set(guarded)
            try:
                if guarded:
                    require_public_https_url(request.url)
                    proxies = None
                if owner is not None and getattr(owner, "credential_host", None):
                    _scope_delegated_authorization(request, owner)
                return self._send(request, stream=stream, timeout=timeout, verify=verify, cert=cert, proxies=proxies)
            finally:
                registry_ssrf.reset(token)

        def _send(  # noqa: PLR0917 -- mirrors send
            self,
            request: Any,
            stream: bool = False,
            timeout: Any = None,
            verify: Any = True,
            cert: Any = None,
            proxies: Any = None,
        ) -> Any:
            if timeout is None:
                writing = request.method not in {"GET", "HEAD"}
                silence = max(self.read, WRITE_TIMEOUT) if writing else self.read
                connect = CONNECT_TIMEOUT
                if isinstance(request.body, bytes):
                    # The connect timeout also covers sending the body, and for a body of bytes it covers all of it
                    # at once, so a slow uplink could never send a large one. From a file the body leaves in small
                    # blocks and the timeout applies to each, which makes it a bound on silence again.
                    request = request.copy()
                    request.body = BytesIO(request.body)
                    connect = silence
                timeout = (connect, silence)
            return super().send(request, stream=stream, timeout=timeout, verify=verify, cert=cert, proxies=proxies)

    # Pool classes keep the hostname for TLS; guarded connections pin the checked address underneath.
    from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

    class GuardedHTTPPool(HTTPConnectionPool):
        ConnectionCls = GuardedHTTPConnection

    class GuardedHTTPSPool(HTTPSConnectionPool):
        ConnectionCls = GuardedHTTPSConnection

    def _install_guarded_pools(adapter: Adapter) -> None:
        adapter.poolmanager.pool_classes_by_scheme = {"http": GuardedHTTPPool, "https": GuardedHTTPSPool}

    class Registry(oras.provider.Registry):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.read = read_timeout()
            self.last_status: int | None = None
            self.ssrf = False
            self.credential_host: str | None = None
            self.credential_scheme = "https"
            self.delegated_authorization: str | None = None
            for scheme in ("https://", "http://"):
                adapter = Adapter(self.read, self)
                _install_guarded_pools(adapter)
                self.session.mount(scheme, adapter)

        def do_request(self, url: str, method: str = "GET", *args: Any, **kwargs: Any) -> Any:
            for attempt in range(1, REQUEST_ATTEMPTS + 1):
                last = attempt == REQUEST_ATTEMPTS
                try:
                    response = once(self, url, method, *args, **kwargs)
                except RequestException as error:
                    if last or isinstance(error, SSLError) or _caused_by(error, (TimeoutError, Timeout)):
                        # Not every SDK call wraps a transport failure, and an unwrapped one reads as an internal error.
                        raise DistributionError(f"registry request failed: {error}") from error
                else:
                    self.last_status = response.status_code
                    uploading = method in {"POST", "PATCH"}
                    if uploading and self.last_status in PASSING_STATUSES and (last or self.last_status != 500):
                        # An upload starts with one and a large layer goes on with the other. The SDK looks for the next
                        # address in the answer and not at the status, and reports a missing one as an internal error.
                        raise DistributionError(f"registry refused an upload: {self.last_status}")
                    if response.status_code != 500 or last:
                        return response
                    response.close()
                time.sleep(0.5 * 2 ** (attempt - 1))
            raise AssertionError("unreachable")  # pragma: no cover

    return Registry


class _TokenTransport:
    """Retry only the token exchange, never the challenged upload."""

    def __init__(self, session: Any) -> None:
        self.session = session

    def get(self, url: str, **kwargs: Any) -> Any:
        return self.request("GET", url, **kwargs)

    def request(self, method: str, url: str, **kwargs: Any) -> Any:
        import time

        from oras.auth import AuthenticationException
        from requests.exceptions import ConnectionError, Timeout

        kwargs.setdefault("timeout", 15)
        for attempt in range(3):
            try:
                response = self.session.request(method, url, **kwargs)
            except (ConnectionError, Timeout):
                pass
            else:
                if response.status_code < 500:
                    if response.status_code in (401, 403):
                        raise AuthenticationException("registry authentication renewal refused")
                    return response
                response.close()
            if attempt < 2:
                time.sleep(0.25 * (2**attempt))
        raise AuthenticationException("registry authentication service unavailable")


transfer_reporter: ContextVar[Callable[[str], None] | None] = ContextVar("transfer_reporter", default=None)


def _observe_upload(client: Any, report: Callable[[str], None]) -> None:
    """Report manifest size and acknowledged offsets without exposing signed upload URLs."""
    push = client.push
    request = client.registry.do_request

    async def publish(reference: str, tag: str, manifest: Any, store: Any) -> Any:
        blobs = [manifest.config, *manifest.layers]
        report(f"Push plan: {len(blobs)} blobs, {sum(blob.size for blob in blobs)} bytes before deduplication")
        return await push(reference, tag, manifest, store)

    def observe(url: str, method: str = "GET", *args: Any, **kwargs: Any) -> Any:
        response = request(url, method, *args, **kwargs)
        if method.upper() == "PATCH" and response.status_code == 202:
            start, _, end = response.headers.get("Range", "").removeprefix("bytes=").partition("-")
            if start == "0" and end.isascii() and end.isdigit() and len(end) <= 20:
                report(f"Blob progress: {int(end) + 1} bytes acknowledged")
        return response

    client.push = publish
    client.registry.do_request = observe


def _configure_transfers(client: Any) -> None:
    """Bound uploads on SDK 0.11+ and refresh a rejected bearer once per ORAS request."""
    if hasattr(client, "upload_chunk_size"):
        client.upload_chunk_size = 4 * 1024 * 1024
    auth = getattr(getattr(client, "registry", None), "auth", None)
    authenticate = getattr(auth, "authenticate_request", None)
    if auth is None or not callable(authenticate) or not hasattr(auth, "session"):
        return
    auth.session = _TokenTransport(auth.session)

    def on_challenge(original: Any, headers: dict[str, str], refresh: bool = False) -> Any:
        # ORAS otherwise retries a 401 with the cached token. Its PATCH payload is
        # replayable bytes. Never share the refreshed token across client instances.
        challenge = original.headers.get("Www-Authenticate", "")
        if original.status_code == 401 and challenge.lower().startswith("bearer "):
            from oras.auth import AuthenticationException

            for key in list(headers):
                if key.lower() == "authorization":
                    del headers[key]
            updated, changed = authenticate(original, headers, refresh=True)
            if not changed:
                # ValueError would trigger ORAS transport retries, including the rejected payload.
                raise AuthenticationException("registry authentication renewal refused")
            return updated, changed
        return authenticate(original, headers, refresh=refresh)

    auth.authenticate_request = on_challenge


def _enable_resume(client: Any, reference: str, credential: Credential, *, insecure: bool) -> str | None:
    """Use UUID sessions only for an explicitly selected Distribution registry."""
    target = os.environ.get("VITRUVIO_RESUME_REGISTRY", "").strip()
    if not target or target != host_of(reference) or credential.host != target or credential.anonymous:
        return None
    if not hasattr(client, "upload_journal"):
        return "upload resume unavailable with this SDK; interrupted blobs will restart"
    journal = import_module("boltzmann.distribution.uploads").UploadJournal
    directory = state_home() / "uploads" / ("http" if insecure else "https")
    client.upload_journal = journal(directory, credential.username)
    return None


def build_client(reference: str, credential: Credential, *, insecure: bool = False) -> tuple[Any, list[str]]:
    """
    An authenticated registry client, with every workaround applied.

    Args:
        reference (str): The repository, used only to decide the host.
        credential (Credential): What to authenticate with.
        insecure (bool): Allow plain HTTP, for a local registry.

    Returns:
        tuple[Any, list[str]]: The client and any warnings worth surfacing.

    Raises:
        CredentialError: If the SDK's ``[oci]`` extra is absent.
    """
    try:
        client = _client_type()(insecure=insecure, registry=_registry_type()(insecure=insecure))
    except ModuleNotFoundError as error:  # pragma: no cover - a declared dependency of vitruvio-runtime
        raise CredentialError(
            "the registry transport needs the SDK's [oci] extra", hint="pip install 'pyboltzmann[oci]'"
        ) from error

    quiet_oras()
    _configure_transfers(client)
    if report := transfer_reporter.get():
        _observe_upload(client, report)
    warnings: list[str] = []
    if warning := isolate_docker_config(client):
        warnings.append(warning)

    if warning := _enable_resume(client, reference, credential, insecure=insecure):
        warnings.append(warning)
    if not credential.anonymous:
        try:
            client.registry.auth.set_basic_auth(credential.username, credential.token.reveal())
        except Exception as error:
            raise CredentialError(
                f"{credential.host} refused the credentials for {credential.username}: {error}",
                hint=(
                    f"for Docker Hub, create a Personal Access Token with Read & Write scope at {TOKEN_URL} -- "
                    f"the account password will not do"
                ),
            ) from error
    elif is_docker_hub(reference):
        warnings.append("publishing to Docker Hub anonymously will be refused; its free tier also rate-limits pulls")

    return client, warnings
