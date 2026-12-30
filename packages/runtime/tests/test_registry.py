"""Registry credentials, the Docker traps, and a full publish/install round trip."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from collections.abc import Awaitable, Iterator
from pathlib import Path
from typing import Any

import pytest
from boltzmann.authenticity import AuthorshipState, UnsignedPolicy, VerificationPolicy
from boltzmann.exceptions import AuthenticityError

from vitruvio.ingest.evidence import Evidence
from vitruvio.kernel import AuthenticitySpec, CredentialError, VitruvioError, resolve
from vitruvio.runtime import BrainService, Capability
from vitruvio.runtime.ops.remote import RemoteOps
from vitruvio.runtime.registry import (
    HUB_INDEX_HOSTS,
    HUB_REGISTRY_HOST,
    credential_for,
    forget,
    from_docker,
    host_of,
    is_docker_hub,
    isolate_docker_config,
    normalize_reference,
    store,
)


class TestReferenceNormalisation:
    @pytest.mark.parametrize("host", sorted(HUB_INDEX_HOSTS))
    def test_docker_hubs_index_hostname_is_rewritten_to_its_api(self, host: str) -> None:
        """`https://docker.io/v2/...` serves the website: HTTP 200 and HTML where a manifest was expected."""
        configured, effective = normalize_reference(f"{host}/alex/brain")
        assert configured == f"{host}/alex/brain"
        assert effective == f"{HUB_REGISTRY_HOST}/alex/brain"

    def test_a_bare_namespace_goes_to_docker_hub(self) -> None:
        """Docker's own shorthand, and Hub is where it resolves."""
        assert normalize_reference("alex/brain")[1] == f"{HUB_REGISTRY_HOST}/alex/brain"

    def test_another_registry_is_left_alone(self) -> None:
        assert normalize_reference("ghcr.io/alex/brain")[1] == "ghcr.io/alex/brain"

    def test_a_port_is_not_mistaken_for_a_tag(self) -> None:
        assert normalize_reference("localhost:5000/alex/brain")[1] == "localhost:5000/alex/brain"

    def test_a_tag_in_the_reference_is_refused(self) -> None:
        """`repo:tag` plus `--tag` produces `repo:tag:tag`."""
        with pytest.raises(CredentialError, match="carries a tag"):
            normalize_reference("docker.io/alex/brain:v1")

    def test_a_reference_with_no_repository_is_refused(self) -> None:
        with pytest.raises(CredentialError, match="names no repository"):
            normalize_reference("docker.io")

    def test_the_host_resolves_through_the_same_rule(self) -> None:
        assert host_of("docker.io/a/b") == HUB_REGISTRY_HOST
        assert host_of("ghcr.io/a/b") == "ghcr.io"

    def test_docker_hub_is_recognised_under_every_spelling(self) -> None:
        assert is_docker_hub("docker.io/a/b")
        assert is_docker_hub("index.docker.io/a/b")
        assert is_docker_hub("a/b")
        assert not is_docker_hub("ghcr.io/a/b")


class TestCredentials:
    def test_a_flag_wins_over_everything(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("DOCKER_USERNAME", "env-account")
        monkeypatch.setenv("DOCKER_TOKEN", "env-token")
        credential = credential_for("docker.io/a/b", username="flag-account", token="flag-token")
        assert credential.username == "flag-account"
        assert credential.source == "flag"

    def test_the_environment_beats_the_store(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store(HUB_REGISTRY_HOST, "stored-account", "stored-token")
        monkeypatch.setenv("VITRUVIO_REGISTRY_USERNAME", "env-account")
        monkeypatch.setenv("VITRUVIO_REGISTRY_TOKEN", "env-token")
        assert credential_for("docker.io/a/b").username == "env-account"

    def test_the_store_round_trips(self) -> None:
        store(HUB_REGISTRY_HOST, "alex", "dckr_pat_secret")
        credential = credential_for("docker.io/a/b")
        assert credential.username == "alex"
        assert credential.token.reveal() == "dckr_pat_secret"

    def test_a_stored_token_never_prints_itself(self) -> None:
        store(HUB_REGISTRY_HOST, "alex", "dckr_pat_secret")
        credential = credential_for("docker.io/a/b")
        assert "dckr_pat_secret" not in f"{credential.token}"
        assert "dckr_pat_secret" not in repr(credential)

    def test_the_fallback_file_is_not_world_readable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """When no keyring exists a token lands on disk, and it must not be readable by anyone else."""
        from vitruvio.kernel import credentials_file
        from vitruvio.runtime import registry

        monkeypatch.setattr(registry, "_keyring", lambda: None)
        store("ghcr.io", "alex", "token")
        assert credentials_file().stat().st_mode & 0o077 == 0

    def test_logout_removes_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from vitruvio.runtime import registry

        monkeypatch.setattr(registry, "_keyring", lambda: None)
        store("ghcr.io", "alex", "token")
        assert forget("ghcr.io") is True
        assert credential_for("ghcr.io/a/b").anonymous

    def test_a_keyring_that_refuses_is_reported_rather_than_called_a_logout(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`logout` printing "logged out of" over a secret that still authenticates is worse than failing.

        The delete was wrapped in `except Exception: pass`, so a backend that refused produced a successful-looking
        logout as long as *some* other store had something to remove.
        """
        from vitruvio.kernel import CredentialError
        from vitruvio.runtime import registry

        class Refusing:
            def get_password(self, service: str, key: str) -> str | None:
                return "token"

            def set_password(self, service: str, key: str, value: str) -> None:
                return None

            def delete_password(self, service: str, key: str) -> None:
                raise RuntimeError("the keychain is locked")

        monkeypatch.setattr(registry, "_keyring", Refusing)
        store("ghcr.io", "alex", "token")

        with pytest.raises(CredentialError, match="would not delete"):
            forget("ghcr.io")

    def test_a_refused_delete_does_not_orphan_the_credential(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The username mapping is how vitruvio addresses a keyring entry, and it was popped either way.

        So a refused delete left a secret that still authenticated and that `forget` could never find again --
        undeletable by vitruvio, and invisible to `whoami`.
        """
        from vitruvio.runtime import registry

        class Refusing:
            def get_password(self, service: str, key: str) -> str | None:
                return "token"

            def set_password(self, service: str, key: str, value: str) -> None:
                return None

            def delete_password(self, service: str, key: str) -> None:
                raise RuntimeError("the keychain is locked")

        monkeypatch.setattr(registry, "_keyring", Refusing)
        store("ghcr.io", "alex", "token")
        assert "ghcr.io" in registry._read_usernames()

        with pytest.raises(Exception, match="would not delete"):
            forget("ghcr.io")
        assert "ghcr.io" in registry._read_usernames(), "the mapping is the only way back to that secret"

    def test_anonymous_is_explicit(self) -> None:
        assert credential_for("docker.io/a/b", anonymous=True).anonymous is True

    def test_docker_is_not_read_unless_asked(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A prior `docker login` must not silently decide which account publishes."""
        import base64

        config = tmp_path / "docker"
        config.mkdir()
        auth = base64.b64encode(b"docker-account:docker-token").decode()
        (config / "config.json").write_text(json.dumps({"auths": {HUB_REGISTRY_HOST: {"auth": auth}}}))
        monkeypatch.setenv("DOCKER_CONFIG", str(config))

        assert credential_for("docker.io/a/b").anonymous is True
        assert credential_for("docker.io/a/b", allow_docker=True).username == "docker-account"

    def test_docker_config_is_read_under_either_hostname(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Docker files Hub under its index hostname; vitruvio asks about the API host."""
        import base64

        config = tmp_path / "docker"
        config.mkdir()
        auth = base64.b64encode(b"alex:token").decode()
        (config / "config.json").write_text(json.dumps({"auths": {"docker.io": {"auth": auth}}}))
        monkeypatch.setenv("DOCKER_CONFIG", str(config))

        imported = from_docker(HUB_REGISTRY_HOST)
        assert imported is not None
        assert imported.username == "alex"

    def test_a_missing_docker_config_is_not_an_error(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path / "absent"))
        assert from_docker(HUB_REGISTRY_HOST) is None

    def test_a_credential_helper_runs_under_a_timeout(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """The trap that matters: ORAS runs the same program with *no* timeout, and a blocking helper hangs the push."""
        from vitruvio.runtime import registry

        config = tmp_path / "docker"
        config.mkdir()
        (config / "config.json").write_text(json.dumps({"credsStore": "slow"}))
        monkeypatch.setenv("DOCKER_CONFIG", str(config))

        calls: dict[str, float | None] = {}

        def record(*args: object, **kwargs: object) -> None:
            calls["timeout"] = kwargs.get("timeout")  # type: ignore[assignment]
            raise subprocess.TimeoutExpired(cmd="docker-credential-slow", timeout=1.0)

        monkeypatch.setattr(registry.subprocess, "run", record)
        assert from_docker(HUB_REGISTRY_HOST) is None
        assert calls["timeout"] == registry.HELPER_TIMEOUT, "the helper must be bounded"


class TestOrasIsolation:
    def test_the_credential_store_is_neutralised(self) -> None:
        """Without this, a blocking Docker helper hangs the process with no output at all."""

        class Auth:
            _auth_config = {"auths": {"docker.io": {"auth": "x"}}, "credsStore": "desktop"}

        class Registry:
            auth = Auth()

        class Client:
            registry = Registry()

        client = Client()
        assert isolate_docker_config(client) is None
        assert client.registry.auth._auth_config == {"auths": {}, "credsStore": None, "credHelpers": {}}

    def test_a_reorganised_oras_is_reported_rather_than_silently_skipped(self) -> None:
        """The symptom without the workaround is a hang with no output, which is expensive to rediscover."""

        class Client:
            registry = type("R", (), {"auth": object()})()

        warning = isolate_docker_config(Client())
        assert warning is not None
        assert "hangs" in warning


@pytest.fixture
def published(tmp_path: Path, source_file: Path) -> tuple[Path, str]:
    """A brain with canonical evidence, derived semantic knowledge, indices, and a published artifact.

    Semantic blocks matter here: they are derived knowledge, and the interesting assertions are about the index that
    travels with them. The canonical block embeds too -- `register` produces a Markdown view by default -- but nothing
    below depends on it.

    Module level rather than inside one class, because two classes need it -- and a class-scoped fixture reached from
    a second class fails as "fixture 'published' not found", which reads like a typo rather than like a scope.
    """
    from boltzmann.blocks.memory_type import MemoryType
    from boltzmann.ingest.proposer import Candidate, CandidateSet

    config = resolve(brain=tmp_path / "producer", actor_id="producer@example.com", require_layout=False, declaring=True)
    service = BrainService(config)
    service.init()
    registered = service.register(Evidence.from_path(source_file, media_type="text/markdown"))

    from boltzmann.identity.digest import BlockId

    brain = service.brain(Capability.WRITE)
    source = BlockId.parse(registered["block_id"])
    task = brain.define_task(source, allowed=[MemoryType.SEMANTIC])
    candidates = CandidateSet(
        task_id=task.task_id,
        candidates=[
            Candidate(
                memory_type=MemoryType.SEMANTIC,
                evidence=[source],
                locator="p1",
                payload={
                    "kind": "concept",
                    "label": "Serie de Fourier",
                    "subject": "senales",
                    "statement": "Descompone una funcion periodica en senos y cosenos.",
                },
            )
        ],
    )
    brain.commit(brain.validate(candidates, task))
    service.index_build()

    registry_root = tmp_path / "registry"
    registry_root.mkdir()
    service.push("demo/brain", tag="v1", local=registry_root)
    return registry_root, "demo/brain"


class TestPack:
    """The half of `push` a registry never sees. No test had called it, so nothing had pinned what it returns."""

    def test_the_artifact_is_built_without_a_registry(self, service: BrainService, source_file: Path) -> None:
        service.register(Evidence.from_path(source_file, media_type="text/markdown"))

        manifest = service.pack()

        assert manifest["digest"].startswith("sha256:")
        assert {layer["annotations"].get("ai.gaussia.boltzmann.memory-type") for layer in manifest["layers"]} >= {
            "canonical",
            "provenance",
        }
        assert manifest["vouched"] == {"canonical": "vouched"}

    def test_a_module_restriction_leaves_the_others_out(self, service: BrainService, source_file: Path) -> None:
        service.register(Evidence.from_path(source_file, media_type="text/markdown"))

        manifest = service.pack(modules=["canonical"])

        layers = [layer["media_type"] for layer in manifest["layers"]]
        assert any("module.canonical" in layer for layer in layers)
        assert not any("module.provenance" in layer for layer in layers)


class TestLocalPreflight:
    """The public response contract must be exercised even when Docker is unavailable."""

    def test_the_preflight_accepts_a_brain_shaped_artifact(self, service: BrainService, tmp_path: Path) -> None:
        result = service.registry_check("demo/brain", local=tmp_path / "registry")

        assert result["ok"] is True
        assert result["hint"] is None
        assert {check["check"] for check in result["checks"]} >= {"write", "config_media_type", "artifact_type"}
        assert result["warnings"] == []

    async def test_the_async_preflight_returns_the_same_contract(self, service: BrainService, tmp_path: Path) -> None:
        result = await service.registry_check_async("demo/brain", local=tmp_path / "registry")

        assert result["ok"] is True
        assert result["hint"] is None

    @pytest.mark.parametrize("operation", ["push", "resolve"])
    def test_a_registry_failure_returns_a_hint(
        self, service: BrainService, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
    ) -> None:
        from boltzmann.distribution.local import LocalLayoutRegistry

        async def refused(*args: Any, **kwargs: Any) -> Any:
            raise OSError("registry access refused")

        monkeypatch.setattr(LocalLayoutRegistry, operation, refused)
        result = service.registry_check("demo/brain", local=tmp_path / "registry")

        assert result["ok"] is False
        assert result["hint"]
        assert result["checks"][-1]["ok"] is False
        assert "registry access refused" in result["checks"][-1]["detail"]


class TestLocalRoundTrip:
    """A filesystem registry, over the SDK's real contract. No network, no credentials, same code path."""

    def test_a_pull_installs_a_verifiable_brain(self, published: tuple[Path, str], tmp_path: Path) -> None:
        registry_root, reference = published
        config = resolve(
            brain=tmp_path / "consumer", actor_id="consumer@example.com", require_layout=False, declaring=True
        )
        consumer = BrainService(config)
        consumer.init()

        consumer.pull(reference, tag="v1", local=registry_root)
        assert consumer.verify()["verified"] is True
        assert "canonical" in consumer.state()["installed"]

    def test_pull_enforces_the_projects_authenticity_policy(self, published: tuple[Path, str], tmp_path: Path) -> None:
        registry_root, reference = published
        config = resolve(
            brain=tmp_path / "strict", actor_id="consumer@example.com", require_layout=False, declaring=True
        )
        config = config.model_copy(
            update={
                "project": config.project.model_copy(
                    update={"authenticity": AuthenticitySpec(unsigned=UnsignedPolicy.REFUSE)}
                )
            }
        )
        consumer = BrainService(config)
        consumer.init()

        with pytest.raises(VitruvioError) as caught:
            consumer.pull(reference, tag="v1", local=registry_root)
        assert caught.value.code == "AUTHENTICITY_FAILED"
        assert consumer.state()["installed"] == []

    def test_pull_refuses_a_signed_unauthorized_head_before_adoption(
        self,
        published: tuple[Path, str],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from boltzmann.brain import Brain

        registry_root, reference = published
        config = resolve(
            brain=tmp_path / "consumer", actor_id="consumer@example.com", require_layout=False, declaring=True
        )
        config = config.model_copy(
            update={
                "project": config.project.model_copy(update={"authenticity": AuthenticitySpec(required_signatures=2)})
            }
        )
        consumer = BrainService(config)
        consumer.init()
        observed_policy: VerificationPolicy | None = None
        pull_called = False

        class Unauthorized:
            state = AuthorshipState.UNAUTHORIZED

            @staticmethod
            def require_authorized() -> None:
                raise AuthenticityError("the signed remote head does not meet the consumer policy")

        def authenticate(
            _brain: Brain, _snapshot: object, *, policy: VerificationPolicy, stance: object
        ) -> Unauthorized:
            nonlocal observed_policy
            observed_policy = policy
            return Unauthorized()

        async def pull(*args: object, **kwargs: object) -> object:
            nonlocal pull_called
            pull_called = True
            raise AssertionError("brain.pull must not run after authenticity preflight refuses the head")

        monkeypatch.setattr(Brain, "authenticate", authenticate)
        monkeypatch.setattr(Brain, "pull", pull)

        with pytest.raises(VitruvioError) as caught:
            consumer.pull(reference, tag="v1", local=registry_root)

        assert caught.value.code == "AUTHENTICITY_FAILED"
        assert pull_called is False
        assert observed_policy is not None
        assert observed_policy.required_signatures == 2
        assert consumer.state()["installed"] == []

    async def test_async_runtime_round_trips_without_owning_the_callers_loop(
        self, tmp_path: Path, source_file: Path
    ) -> None:
        registry_root = tmp_path / "registry"
        registry_root.mkdir()
        producer = BrainService(
            resolve(brain=tmp_path / "producer", actor_id="p@example.com", require_layout=False, declaring=True)
        )
        producer.init()
        producer.register(Evidence.from_path(source_file, media_type="text/markdown"))

        pushed = await producer.push_async("demo/async", tag="v1", local=registry_root)

        consumer = BrainService(
            resolve(brain=tmp_path / "consumer", actor_id="c@example.com", require_layout=False, declaring=True)
        )
        consumer.init()
        plan = await consumer.plan_pull_async("demo/async", tag="v1", local=registry_root)
        pulled = await consumer.pull_async("demo/async", tag="v1", local=registry_root)
        fetched = await consumer.fetch_async("demo/async", tag="v1", reconcile=False, local=registry_root)

        assert pushed["digest"]
        assert plan["is_noop"] is False
        assert pulled["snapshot"]["digest"]
        assert fetched["reconciliation"]["why"] == "not requested"
        assert consumer.verify()["verified"] is True

    async def test_sync_compatibility_methods_are_safe_inside_an_existing_loop(
        self, published: tuple[Path, str], tmp_path: Path
    ) -> None:
        registry_root, reference = published
        consumer = BrainService(
            resolve(brain=tmp_path / "consumer", actor_id="c@example.com", require_layout=False, declaring=True)
        )
        consumer.init()

        plan = consumer.plan_pull(reference, tag="v1", local=registry_root)
        pulled = consumer.pull(reference, tag="v1", local=registry_root)

        assert plan["is_noop"] is False
        assert pulled["snapshot"]["digest"]

    def test_plan_pull_reports_the_transfer_before_paying_for_it(
        self, published: tuple[Path, str], tmp_path: Path
    ) -> None:
        """A canonical layer can be gigabytes, so this has to be answerable without transferring it."""
        registry_root, reference = published
        config = resolve(brain=tmp_path / "consumer", actor_id="c@example.com", require_layout=False, declaring=True)
        consumer = BrainService(config)
        consumer.init()

        plan = consumer.plan_pull(reference, tag="v1", local=registry_root)
        assert plan["fetch_layers"]
        assert plan["fetch_bytes"] > 0
        assert plan["is_noop"] is False

    def test_pulling_twice_is_a_noop(self, published: tuple[Path, str], tmp_path: Path) -> None:
        registry_root, reference = published
        config = resolve(brain=tmp_path / "consumer", actor_id="c@example.com", require_layout=False, declaring=True)
        consumer = BrainService(config)
        consumer.init()
        consumer.pull(reference, tag="v1", local=registry_root)

        assert consumer.plan_pull(reference, tag="v1", local=registry_root)["is_noop"] is True

    def test_a_selective_pull_leaves_the_rest_missing(self, published: tuple[Path, str], tmp_path: Path) -> None:
        """Missing rather than broken, which is what makes selective installation usable."""
        registry_root, reference = published
        config = resolve(brain=tmp_path / "consumer", actor_id="c@example.com", require_layout=False, declaring=True)
        consumer = BrainService(config)
        consumer.init()

        consumer.pull(reference, tag="v1", modules=["canonical"], local=registry_root)
        assert consumer.state()["installed"] == ["canonical"]

    def test_tags_lists_what_was_published(self, published: tuple[Path, str], tmp_path: Path) -> None:
        registry_root, reference = published
        config = resolve(brain=tmp_path / "consumer", actor_id="c@example.com", require_layout=False, declaring=True)
        consumer = BrainService(config)
        consumer.init()
        assert consumer.tags(reference, local=registry_root)["tags"] == ["v1"]

    def test_an_unpublished_repository_has_no_tags_rather_than_an_error(self, tmp_path: Path) -> None:
        """The ordinary state before a first push. Reporting it as a failure made the CLI exit 1."""
        registry_root = tmp_path / "registry"
        registry_root.mkdir()
        config = resolve(brain=tmp_path / "brain", actor_id="c@example.com", require_layout=False, declaring=True)
        service = BrainService(config)
        service.init()

        result = service.tags("demo/nothing", local=registry_root)
        assert result["tags"] == []
        assert result["published"] is False

    def test_the_vector_index_travels(self, published: tuple[Path, str], tmp_path: Path) -> None:
        """The one index a consumer cannot rebuild. If it does not travel, a pulled brain cannot be searched
        semantically -- and the omission is otherwise silent."""
        registry_root, reference = published
        config = resolve(brain=tmp_path / "consumer", actor_id="c@example.com", require_layout=False, declaring=True)
        consumer = BrainService(config)
        consumer.init()

        plan = consumer.plan_pull(reference, tag="v1", local=registry_root)
        assert plan["fetch_vector_indices"], "no vector index was published"
        assert plan["vector_models"]
        assert all("/" in tag for tag in plan["vector_models"].values())

    def test_vector_indices_can_be_ignored_without_omitting_their_modules(
        self, published: tuple[Path, str], tmp_path: Path
    ) -> None:
        registry_root, reference = published
        config = resolve(brain=tmp_path / "consumer", actor_id="c@example.com", require_layout=False, declaring=True)
        consumer = BrainService(config)
        consumer.init()

        plan = consumer.plan_pull(reference, tag="v1", ignore_vector_indices=True, local=registry_root)
        result = consumer.pull(reference, tag="v1", ignore_vector_indices=True, local=registry_root)

        assert plan["fetch_vector_indices"] == []
        # Both modules travel a vector index now: the canonical block's Markdown view embeds, as the semantic block does.
        assert plan["ignored_vector_indices"] == ["canonical", "semantic"]
        assert result["ignored_vector_indices"] == ["canonical", "semantic"]
        assert result["partial"] is False
        assert consumer.verify()["verified"] is True
        assert set(consumer.state()["installed"]) == {"canonical", "semantic", "provenance"}
        assert any("index build --force" in warning for warning in result["warnings"])

    def test_a_reference_that_names_no_repository_is_a_usage_error(self, tmp_path: Path) -> None:
        """Checked on the remote path: a local layout takes the reference verbatim as a directory name, so there is no
        host to resolve and nothing to validate."""
        config = resolve(brain=tmp_path / "brain", actor_id="c@example.com", require_layout=False, declaring=True)
        service = BrainService(config)
        service.init()
        with pytest.raises(CredentialError, match="names no repository"):
            service.tags("docker.io", anonymous=True)


def _docker_available() -> bool:
    """Whether a container runtime is reachable. Installed is not the same as running."""
    if shutil.which("docker") is None:
        return False
    try:
        completed = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    # Not `returncode == 0`: with Docker Desktop installed and its daemon stopped, `docker info` still exits 0 and
    # simply leaves ServerVersion empty (the error goes to stderr). Trusting the exit status is how these tests came to
    # be attempted against a dead daemon, where `docker run` then hangs rather than failing.
    return bool(completed.stdout.strip())


CONTAINER_NAME = "vitruvio-test-registry"
CONTAINER_PORT = 5555


@pytest.fixture(scope="module")
def endpoint() -> Iterator[str]:
    """An ephemeral ``registry:2`` on a high port, removed afterwards.

    Module-scoped and defined at module level: a class-scoped fixture written as an instance method is deprecated, and
    with ``filterwarnings = error`` the deprecation becomes a collection error that fires *before* the skip is consulted.
    """
    import time
    import urllib.error
    import urllib.request

    # Every docker call is bounded. A daemon that is reachable but wedged makes these block indefinitely, and a test
    # suite that hangs is worse than one that fails.
    subprocess.run(["docker", "rm", "-f", CONTAINER_NAME], capture_output=True, check=False, timeout=30)
    subprocess.run(
        ["docker", "run", "-d", "--rm", "--name", CONTAINER_NAME, "-p", f"{CONTAINER_PORT}:5000", "registry:2"],
        capture_output=True,
        check=True,
        timeout=180,  # generous: the first run pulls the registry:2 image.
    )
    # Waited on the *API*, not the container: `docker run -d` returns as soon as the container starts, which is before
    # the registry answers.
    for _ in range(40):
        try:
            urllib.request.urlopen(f"http://localhost:{CONTAINER_PORT}/v2/", timeout=1)
            break
        except urllib.error.HTTPError:
            break  # 401 is an answer: the API is up.
        except OSError:
            time.sleep(0.25)

    yield f"localhost:{CONTAINER_PORT}"
    subprocess.run(["docker", "rm", "-f", CONTAINER_NAME], capture_output=True, check=False, timeout=30)


@pytest.mark.slow
@pytest.mark.registry
@pytest.mark.skipif(not _docker_available(), reason="needs a running Docker daemon")
class TestTwoCallersOnOneLoop:
    """The shape an async adapter has and the CLI never does: one session, two requests, one event loop."""

    async def test_a_second_push_is_refused_while_the_first_is_at_the_registry(
        self, tmp_path: Path, source_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`push_async` holds `session.write()` open across the round trip, so the overlap is the normal case."""
        registry_root = tmp_path / "registry"
        registry_root.mkdir()
        producer = BrainService(
            resolve(brain=tmp_path / "producer", actor_id="p@example.com", require_layout=False, declaring=True)
        )
        producer.init()
        producer.register(Evidence.from_path(source_file, media_type="text/markdown"))

        at_the_registry = asyncio.Event()
        release = asyncio.Event()
        request = RemoteOps._request

        async def gated(self: RemoteOps, operation: Awaitable[Any]) -> Any:
            at_the_registry.set()
            await release.wait()
            return await request(self, operation)

        monkeypatch.setattr(RemoteOps, "_request", gated)
        first = asyncio.create_task(producer.push_async("demo/one", tag="v1", local=registry_root))
        try:
            await asyncio.wait_for(at_the_registry.wait(), timeout=5)
            with pytest.raises(VitruvioError) as caught:
                await producer.push_async("demo/two", tag="v1", local=registry_root)
        finally:
            release.set()
            pushed = await first

        assert caught.value.code == "SESSION_BUSY"
        assert caught.value.retryable is True
        assert pushed["digest"]


@pytest.mark.slow
@pytest.mark.registry
@pytest.mark.skipif(not _docker_available(), reason="needs a running Docker daemon")
class TestContainerRegistry:
    """The real HTTP path, against ``registry:2`` in a container.

    Separate from Docker Hub deliberately. This exercises auth-less HTTP, the insecure flag, resolve/pull/push, the
    fast-forward guard and the media-type preflight -- with no credentials and no rate limit. Docker Hub and ghcr.io are
    only worth touching from a manual workflow with secrets: publishing to a public registry on every test run would
    pollute it and burn quota.
    """

    def test_the_preflight_accepts_a_brain_shaped_artifact(
        self, endpoint: str, tmp_path: Path, source_file: Path
    ) -> None:
        """The question a first push otherwise answers the hard way: is a custom config media type accepted?"""
        config = resolve(brain=tmp_path / "brain", actor_id="p@example.com", require_layout=False, declaring=True)
        service = BrainService(config)
        service.init()
        service.register(Evidence.from_path(source_file, media_type="text/markdown"))

        result = service.registry_check(f"{endpoint}/demo/brain", anonymous=True, insecure=True)
        assert result["ok"] is True, result

    def test_a_full_round_trip_over_http(self, endpoint: str, tmp_path: Path, source_file: Path) -> None:
        config = resolve(brain=tmp_path / "producer", actor_id="p@example.com", require_layout=False, declaring=True)
        producer = BrainService(config)
        producer.init()
        producer.register(Evidence.from_path(source_file, media_type="text/markdown"))
        producer.index_build()
        producer.push(f"{endpoint}/demo/brain", tag="v1", anonymous=True, insecure=True)

        consumer_config = resolve(
            brain=tmp_path / "consumer", actor_id="c@example.com", require_layout=False, declaring=True
        )
        consumer = BrainService(consumer_config)
        consumer.init()
        consumer.pull(f"{endpoint}/demo/brain", tag="v1", anonymous=True, insecure=True)
        assert consumer.verify()["verified"] is True


class TestWhatAPullReplaces:
    """A pull adopts the published composition and moves the head to it, with no fast-forward check.

    That asymmetry is deliberate -- the divergence guard belongs on `push`, where overwriting means overwriting
    somebody *else's* work -- but the loss used to be silent. Blocks committed locally since the last pull stop being
    members of any composition: they do not verify into a root, do not appear in a search, and a pack does not carry
    them. The blobs stay and the snapshot stays in `brain history`, so nothing is destroyed; nothing said it happened
    either, and the discovery came days later when a search returned nothing.
    """

    @pytest.fixture
    def mine(self, tmp_path: Path) -> Path:
        """A file the producer never published, so registering it is a real commit rather than a duplicate."""
        path = tmp_path / "mine.md"
        path.write_text("# Nota mia\n\nEsto no esta en el upstream.\n", encoding="utf-8")
        return path

    @pytest.fixture
    def consumer(self, published: tuple[Path, str], tmp_path: Path) -> BrainService:
        """A brain that pulled the published version and has committed nothing of its own."""
        registry_root, reference = published
        config = resolve(brain=tmp_path / "consumer", actor_id="c@example.com", require_layout=False, declaring=True)
        service = BrainService(config)
        service.init()
        service.pull(reference, tag="v1", local=registry_root)
        return service

    def test_a_clean_copy_reports_nothing_to_lose(self, consumer: BrainService, published: tuple[Path, str]) -> None:
        """The half that matters for noise: a warning on every pull would be ignored by the third one."""
        registry_root, reference = published
        plan = consumer.plan_pull(reference, tag="v1", local=registry_root)
        assert plan["local_work"]["diverged"] is False
        assert plan["local_work"]["blocks"] == 0
        assert plan["impact"]["certainty"] == "exact"

    def test_a_fresh_empty_brain_reports_nothing_to_lose(self, published: tuple[Path, str], tmp_path: Path) -> None:
        """An empty brain has never pulled and has no origin, which is the case that would otherwise be reported as
        "everything you have is at stake" over a brain holding nothing."""
        registry_root, reference = published
        config = resolve(brain=tmp_path / "fresh", actor_id="c@example.com", require_layout=False, declaring=True)
        service = BrainService(config)
        service.init()
        assert service.plan_pull(reference, tag="v1", local=registry_root)["local_work"]["diverged"] is False

    def test_a_local_commit_is_reported_before_the_pull(
        self, consumer: BrainService, published: tuple[Path, str], mine: Path
    ) -> None:
        """`plan-pull` exists to answer "what would this cost" before paying it, and losing local work is a cost."""
        registry_root, reference = published
        consumer.register(Evidence.from_path(mine, media_type="text/markdown", origin="local://mine"))

        work = consumer.plan_pull(reference, tag="v1", local=registry_root)["local_work"]
        assert work["diverged"] is True
        assert work["blocks"] is not None
        assert work["blocks"] > 0
        assert work["certainty"] == "approximate"
        assert work["snapshot"] is not None

    def test_selective_plan_and_pull_count_local_work_in_modules_the_install_omits(
        self, consumer: BrainService, published: tuple[Path, str], mine: Path
    ) -> None:
        registry_root, reference = published
        local = consumer.register(Evidence.from_path(mine, media_type="text/markdown", origin="local://mine"))

        plan = consumer.plan_pull(reference, tag="v1", modules=["semantic"], local=registry_root)
        result = consumer.pull(reference, tag="v1", modules=["semantic"], local=registry_root, allow_rollback=True)

        assert plan["local_work"]["diverged"] is True
        assert plan["impact"]["certainty"] == "approximate"
        assert plan["impact"]["blocks"] > 0
        assert result["impact"]["certainty"] == "exact"
        assert result["impact"]["blocks"] > 0
        assert local["block_id"] in result["impact"]["block_ids"]
        assert "canonical" not in consumer.state()["installed"]

    def test_the_pull_reports_exactly_what_left_the_composition(
        self, consumer: BrainService, published: tuple[Path, str], mine: Path
    ) -> None:
        """Counted here rather than estimated: this is the one moment both compositions are known, so the report can
        say what happened instead of what was likely to."""
        registry_root, reference = published
        registered = consumer.register(Evidence.from_path(mine, media_type="text/markdown", origin="local://mine"))

        result = consumer.pull(reference, tag="v1", local=registry_root, allow_rollback=True)
        assert result["discarded"] > 0
        assert registered["block_id"] in result["discarded_blocks"]
        assert result["impact"]["certainty"] == "exact"

    def test_pull_refuses_to_discard_local_work_without_allow_rollback(
        self, consumer: BrainService, published: tuple[Path, str], mine: Path
    ) -> None:
        registry_root, reference = published
        registered = consumer.register(Evidence.from_path(mine, media_type="text/markdown", origin="local://mine"))
        before = consumer.state()["snapshot"]["digest"]

        with pytest.raises(VitruvioError) as caught:
            consumer.pull(reference, tag="v1", local=registry_root)
        assert caught.value.code == "ROLLBACK_REFUSED"
        assert consumer.state()["snapshot"]["digest"] == before
        assert registered["block_id"] in consumer.module("canonical", limit=100)["block_ids"]

    def test_the_discarded_block_really_is_out_of_the_composition(
        self, consumer: BrainService, published: tuple[Path, str], mine: Path
    ) -> None:
        """The report would be worthless if it were describing something that had not happened. Checked against the
        module rather than against the report."""
        registry_root, reference = published
        registered = consumer.register(Evidence.from_path(mine, media_type="text/markdown", origin="local://mine"))
        consumer.pull(reference, tag="v1", local=registry_root, allow_rollback=True)

        held = consumer.module("canonical", limit=100)["block_ids"]
        assert registered["block_id"] not in held
        page = consumer.history(limit=1, include_snapshots=False)
        assert page["total"] > len(page["reachable"])
        assert page["snapshots"] == []
        assert consumer.verify()["verified"] is True, "and the brain is not broken by it, only narrower"

    def test_the_snapshot_that_held_them_is_still_recoverable(
        self, consumer: BrainService, published: tuple[Path, str], mine: Path
    ) -> None:
        """What makes this a warning rather than an error: the state is still there to go back to by hand. If this
        ever stops being true, the warning has to become a refusal."""
        registry_root, reference = published
        consumer.register(Evidence.from_path(mine, media_type="text/markdown", origin="local://mine"))
        before = str(consumer.state()["snapshot"]["digest"])

        consumer.pull(reference, tag="v1", local=registry_root, allow_rollback=True)
        assert before in [entry["digest"] for entry in consumer.history()["snapshots"]]

    def test_a_pull_that_changes_nothing_discards_nothing(
        self, consumer: BrainService, published: tuple[Path, str]
    ) -> None:
        registry_root, reference = published
        assert consumer.pull(reference, tag="v1", local=registry_root)["discarded"] == 0


@pytest.mark.parametrize("renew", [True, False])
def test_rejected_patch_refreshes_only_its_own_bearer(monkeypatch: pytest.MonkeyPatch, renew: bool) -> None:
    """A stale bearer must never be replayed after a challenge, even if renewal fails."""
    from requests import Response

    from vitruvio.runtime.registry import build_client

    ref = "localhost:5050/a/b"
    client, _ = build_client(ref, credential_for(ref, anonymous=True), insecure=True)
    if hasattr(client, "upload_chunk_size"):
        assert client.upload_chunk_size == 4 * 1024 * 1024
    registry = client.registry
    registry.auth.set_token_auth("expired")
    registry.auth._basic_auth = "test"
    seen = []

    def respond(method: str, url: str, **kwargs: Any) -> Any:
        seen.append((method, kwargs["headers"].get("Authorization"), kwargs["data"]))
        result = Response()
        result.status_code = 401 if len(seen) == 1 else 202
        result.headers["Www-Authenticate"] = (
            'Bearer realm="http://localhost:8000/v2/token",service="empireo-registry",scope="repository:a/b:pull,push"'
        )
        return result

    monkeypatch.setattr(registry.session, "request", respond)
    monkeypatch.setattr(registry.auth, "request_token", lambda header: "new" if renew else None)
    url = "http://localhost:5050/v2/a/b/blobs/uploads/id"
    if renew:
        assert registry.do_request(url, "PATCH", data=b"part").status_code == 202
        assert seen == [("PATCH", "Bearer expired", b"part"), ("PATCH", "Bearer new", b"part")]
    else:
        from oras.auth import AuthenticationException

        with pytest.raises(AuthenticationException, match="authentication"):
            registry.do_request(url, "PATCH", data=b"part")
        assert seen == [("PATCH", "Bearer expired", b"part")]


def test_upload_resume_requires_explicit_host_and_identity(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from types import SimpleNamespace

    from vitruvio.runtime import registry

    ref = "localhost:5050/example/brain"
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("VITRUVIO_RESUME_REGISTRY", "localhost:5050")
    publisher = credential_for(ref, username="alice", token="synthetic")
    client = SimpleNamespace(upload_journal=None)
    for target, account in (
        (ref, credential_for(ref, anonymous=True)),
        ("other.test/example/brain", publisher),
    ):
        assert registry._enable_resume(client, target, account, insecure=False) is None
        assert client.upload_journal is None
    warning = registry._enable_resume(object(), ref, publisher, insecure=False)
    assert warning
    assert "unavailable" in warning
    monkeypatch.setattr(registry, "import_module", lambda name: SimpleNamespace(UploadJournal=lambda d, u: (d, u)))
    assert registry._enable_resume(client, ref, publisher, insecure=False) is None
    assert client.upload_journal == (tmp_path / "vitruvio" / "uploads" / "https", "alice")
    assert registry._enable_resume(client, ref, publisher, insecure=True) is None
    assert client.upload_journal == (tmp_path / "vitruvio" / "uploads" / "http", "alice")
    monkeypatch.delenv("VITRUVIO_RESUME_REGISTRY")
    client.upload_journal = None
    assert registry._enable_resume(client, ref, publisher, insecure=True) is None
    assert client.upload_journal is None


def test_token_transport_retries_only_transient_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import Mock

    from oras.auth import AuthenticationException
    from requests.exceptions import Timeout

    from vitruvio.runtime.registry import _TokenTransport

    monkeypatch.setattr("time.sleep", lambda delay: None)
    session = Mock()
    transport = _TokenTransport(session)
    session.request.side_effect = [Timeout(), Mock(status_code=503), Mock(status_code=200), Mock(status_code=403)]
    assert transport.get("https://example.org/token").status_code == 200
    with pytest.raises(AuthenticationException, match="refused"):
        transport.get("https://example.org/token")
    assert session.request.call_count == 4


def test_device_credentials_never_persist_to_docker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from vitruvio.runtime.registry import build_client

    monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path))
    config = tmp_path / "config.json"
    config.write_text("{}")
    ref = "localhost:5050/example/brain"
    client, _ = build_client(ref, credential_for(ref, username="device", token="synthetic"), insecure=True)
    assert client.registry.auth._basic_auth
    assert config.read_text() == "{}"


def test_upload_plan_and_confirmed_progress() -> None:
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from vitruvio.runtime.registry import _observe_upload

    lines: list[str] = []
    response = SimpleNamespace(status_code=202, headers={"Range": "0-4095"})
    transport = SimpleNamespace(do_request=Mock(return_value=response))
    client = SimpleNamespace(registry=transport, push=AsyncMock(return_value="digest"))
    _observe_upload(client, lines.append)
    manifest = SimpleNamespace(config=SimpleNamespace(size=10), layers=[SimpleNamespace(size=4096)])
    assert asyncio.run(client.push("repo", "tag", manifest, None)) == "digest"
    assert transport.do_request("private-url", "PATCH") is response
    response.headers["Range"] = "9-8191"
    transport.do_request("private-url", "PATCH")
    response.status_code = 403
    transport.do_request("private-url", "PATCH")
    assert lines == ["Push plan: 2 blobs, 4106 bytes before deduplication", "Blob progress: 4096 bytes acknowledged"]


@pytest.fixture
def silent_registry() -> Iterator[str]:
    """A host that completes the TCP handshake and never says a word, which no connect timeout can notice."""
    import socket

    with socket.create_server(("127.0.0.1", 0), backlog=16) as listener:
        yield f"127.0.0.1:{listener.getsockname()[1]}/team/brain"


@pytest.mark.parametrize("delegated", [True, False])
def test_a_silent_registry_fails_within_the_read_timeout(
    silent_registry: str, delegated: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    from vitruvio.kernel import Secret
    from vitruvio.runtime.ops.remote import resolve_artifact
    from vitruvio.runtime.registry import delegated_bearer

    monkeypatch.setenv("VITRUVIO_REGISTRY_TIMEOUT", "0.3")
    scope = delegated_bearer.set((silent_registry, Secret("token", "test")) if delegated else None)
    started = time.monotonic()
    try:
        with pytest.raises(VitruvioError) as caught:
            resolve_artifact(silent_registry, "v1", insecure=True)
    finally:
        delegated_bearer.reset(scope)
    assert time.monotonic() - started < 3
    assert caught.value.code == "REGISTRY_FAILED"
    assert caught.value.retryable


def test_a_quick_registry_failure_is_retried_and_a_persistent_one_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    from io import BytesIO

    from boltzmann.exceptions import DistributionError
    from requests import ConnectionError, ReadTimeout, Response
    from requests.adapters import HTTPAdapter

    from vitruvio.runtime.registry import build_client

    monkeypatch.setattr("time.sleep", lambda delay: None)
    ref, url = "localhost:5050/a/b", "http://localhost:5050/v2/"
    outcomes: list[Any] = []
    seen: list[tuple[str, Any]] = []

    def answer(_adapter: Any, request: Any, timeout: Any = None, **_kwargs: Any) -> Response:
        seen.append((request.method, timeout))
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        response = Response()
        response.status_code = outcome
        response.raw = BytesIO()
        response.request = request
        response.url = request.url
        return response

    monkeypatch.setattr(HTTPAdapter, "send", answer)
    client, _ = build_client(ref, credential_for(ref, anonymous=True), insecure=True)
    outcomes[:] = [ConnectionError("reset"), 500, 200]
    assert client.registry.do_request(url).status_code == 200
    outcomes[:] = [500, 500, 500, 200]
    assert client.registry.do_request(url, "PUT", data=b"x").status_code == 500
    assert outcomes == [200], "three tries, and the last answer is the caller's to read"
    outcomes[:] = [ConnectionError("reset")] * 3
    with pytest.raises(DistributionError, match="reset"):
        client.registry.do_request(url)
    for method in ("POST", "PATCH"):
        for refused in ([429], [503], [500] * 3):
            outcomes[:] = [*refused, 202]
            with pytest.raises(DistributionError, match="refused an upload"):
                client.registry.do_request(url, method, data=b"x")
            assert outcomes == [202]
    outcomes[:] = [ReadTimeout("silent"), 200]
    with pytest.raises(DistributionError, match="silent"):
        client.registry.do_request(url)
    assert outcomes == [200], "a request that used up its silence is not sent again"
    clock = iter(range(0, 10_000, 100))
    monkeypatch.setattr("time.monotonic", lambda: float(next(clock)))
    outcomes[:] = [500, 201]
    assert client.registry.do_request(url, "PUT", data=b"x").status_code == 201, "slow is not silent"
    assert seen[0] == ("GET", (10.0, 30.0))
    assert seen[3] == ("PUT", (300.0, 300.0)), "the first number also bounds sending each block of the body"


@pytest.mark.parametrize("delegated", [True, False])
def test_a_slow_uplink_can_take_longer_than_any_timeout(delegated: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    """The bound is on silence. This upload takes several times every timeout there is, and never stops moving."""
    import socket
    import threading
    import time
    from functools import partialmethod

    from requests.adapters import HTTPAdapter

    from vitruvio.kernel import Secret
    from vitruvio.runtime import registry as module

    monkeypatch.setattr(module, "CONNECT_TIMEOUT", 0.5)
    monkeypatch.setattr(module, "WRITE_TIMEOUT", 0.5)
    monkeypatch.setenv("VITRUVIO_REGISTRY_TIMEOUT", "0.5")
    # Linux would otherwise take the whole upload into the kernel, leaving nothing slow for the client to see.
    pool = partialmethod(
        HTTPAdapter.init_poolmanager, socket_options=[(socket.SOL_SOCKET, socket.SO_SNDBUF, 64 * 1024)]
    )
    monkeypatch.setattr(HTTPAdapter, "init_poolmanager", pool)
    size = 4 * 1024 * 1024
    received: list[int] = []

    def drain(listener: socket.socket) -> None:
        connection, _ = listener.accept()
        with connection:
            head = b""
            while b"\r\n\r\n" not in head:
                head += connection.recv(1024)
            total = len(head.split(b"\r\n\r\n", 1)[1])
            while total < size:
                total += len(connection.recv(min(128 * 1024, size - total), socket.MSG_WAITALL))
                time.sleep(0.05)
            received.append(total)
            connection.sendall(b"HTTP/1.1 201 Created\r\nContent-Length: 0\r\n\r\n")

    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 64 * 1024)
        reference = f"127.0.0.1:{listener.getsockname()[1]}/team/brain"
        threading.Thread(target=drain, args=(listener,), daemon=True).start()
        started = time.monotonic()
        if delegated:
            scope = module.delegated_bearer.set((reference, Secret("token", "test")))
            try:
                client = module.bearer_client(reference, insecure=True)
            finally:
                module.delegated_bearer.reset(scope)
        else:
            client, _ = module.build_client(reference, credential_for(reference, anonymous=True), insecure=True)
        response = client.registry.do_request(f"http://{reference}", "PUT", data=b"x" * size)
    assert response.status_code == 201
    assert received == [size]
    assert time.monotonic() - started > 1, "otherwise this proved nothing"


def test_a_registry_that_goes_silent_during_a_push_is_a_retryable_failure(
    silent_registry: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = BrainService(resolve(brain=tmp_path / "source", actor_id="a@example.org", require_layout=False))
    source.init(write_config=False)
    monkeypatch.setenv("VITRUVIO_REGISTRY_TIMEOUT", "0.3")
    with pytest.raises(VitruvioError) as caught:
        source.push(silent_registry, tag="v1", insecure=True, anonymous=True, force=True)
    assert caught.value.code == "REGISTRY_FAILED"
    assert caught.value.retryable


def test_a_delegated_client_is_released_without_the_garbage_collector(silent_registry: str) -> None:
    """It holds a socket and a tenant's token, so neither may wait for a collection that may be long in coming."""
    import gc
    import weakref

    from vitruvio.kernel import Secret
    from vitruvio.runtime.registry import bearer_client, delegated_bearer

    scope = delegated_bearer.set((silent_registry, Secret("token", "test")))
    gc.disable()
    try:
        client = bearer_client(silent_registry, insecure=True)
        alive = weakref.ref(client.registry)
        del client
        assert alive() is None
    finally:
        gc.enable()
        delegated_bearer.reset(scope)


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "soon"])
def test_a_timeout_that_would_mean_forever_is_refused(value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from vitruvio.kernel import ConfigError
    from vitruvio.runtime.registry import read_timeout

    monkeypatch.setenv("VITRUVIO_REGISTRY_TIMEOUT", value)
    with pytest.raises(ConfigError, match="positive number of seconds"):
        read_timeout()
