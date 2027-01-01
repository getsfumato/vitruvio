import json
from types import SimpleNamespace

import pytest

from vitruvio.cli.commands import empireo
from vitruvio.cli.main import main
from vitruvio.kernel import CredentialError

CONFIG = {
    "api_url": "https://empireo.studio/api",
    "registry_host": "registry.empireo.studio",
    "client_id": "public",
    "device_authorization_endpoint": "https://identity.example/device",
    "token_endpoint": "https://identity.example/token",
}
DEVICE = {
    "device_code": "never_display_this",
    "user_code": "SHOWCODE",
    "verification_uri": "https://identity.example/go",
    "expires_in": 180,
    "interval": 2,
}


def test_a_login_without_a_host_goes_to_the_public_forge(monkeypatch):
    monkeypatch.delenv("VITRUVIO_EMPIREO_HOST", raising=False)
    assert empireo._origin(None) == "https://empireo.studio"
    assert empireo._saved_profile(None) == empireo._profile("https://empireo.studio")


@pytest.mark.parametrize("offline_logout", [False, True])
@pytest.mark.parametrize("use_keyring", [False, True])
def test_login_logout(tmp_path, monkeypatch, capsys, use_keyring, offline_logout):
    from vitruvio.runtime import registry

    monkeypatch.setenv("VITRUVIO_EMPIREO_HOST", "empireo.studio")
    secrets = {}
    keyring = SimpleNamespace(
        set_password=lambda service, key, value: secrets.update({(service, key): value}),
        get_password=lambda service, key: secrets.get((service, key)),
        delete_password=lambda service, key: secrets.pop((service, key)),
    )
    monkeypatch.setattr(registry, "_keyring", lambda: keyring if use_keyring else None)
    monkeypatch.setattr(registry, "credentials_file", lambda: tmp_path / "credentials.json")
    monkeypatch.setattr(registry, "registry_credentials", lambda: (None, None))
    monkeypatch.setattr(empireo, "credentials_file", lambda: tmp_path / "credentials.json")
    delays: list[int] = []
    monkeypatch.setattr(empireo, "time", SimpleNamespace(monotonic=lambda: 0, sleep=delays.append))
    monkeypatch.setattr(empireo.webbrowser, "open", lambda url: True)
    pat = "empireo_pat_12345678veryprivatevalue"
    replies = iter(
        [
            {**CONFIG, "api_url": "https://Empireo.studio:443/api/"},
            DEVICE,
            {"error": "authorization_pending"},
            {"error": "slow_down"},
            {"access_token": "secret_access"},
            {"token": pat, "registry_host": "registry.empireo.studio", "handle": "alice"},
            {},
        ]
    )
    calls = []

    def call(url, **kwargs):
        calls.append((url, kwargs))
        if offline_logout and kwargs.get("method") == "DELETE":
            raise CredentialError("remote unavailable")
        return next(replies)

    monkeypatch.setattr(empireo, "_call", call)
    for command in ["login", "whoami", "status", "logout"]:
        assert main(["--json", "empireo", command]) == 0
        output = capsys.readouterr()
        assert json.loads(output.out)["ok"]
        if command == "logout":
            assert json.loads(output.out)["data"]["revoked"] is not offline_logout
        for hidden in [pat, "never_display_this", "secret_access"]:
            assert hidden not in output.out + output.err
        if command == "login":
            path = registry.credentials_file()
            if use_keyring:
                assert list(secrets.values()) == [pat]
                ((_, account),) = secrets
                assert "\x00" not in account
                assert json.loads(account) == ["registry.empireo.studio", "alice"]
                assert not path.exists()
            else:
                assert path.stat().st_mode & 0o777 == 0o600
            assert "SHOWCODE" in output.err
            assert registry.credential_for("registry.empireo.studio/a/b").username == "alice"
    assert not secrets
    assert delays == [2, 2, 7]
    assert calls[-1][1] == {"method": "DELETE", "token": pat}
    assert registry.credential_for("registry.empireo.studio/a/b").anonymous


@pytest.mark.parametrize("error", ["expired_token", "access_denied"])
def test_rejected(error, monkeypatch):
    replies = iter([DEVICE, {"error": error}])
    monkeypatch.setattr(empireo, "_call", lambda *args, **kwargs: next(replies))
    monkeypatch.setattr(empireo.webbrowser, "open", lambda url: True)
    monkeypatch.setattr(empireo, "time", SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))
    with pytest.raises(CredentialError, match=r"expired|denied"):
        empireo._authorize(CONFIG)


def test_discovery_offline(monkeypatch, capsys):
    from vitruvio.kernel import ExitCode

    def offline(*args, **kwargs):
        raise OSError("private diagnostic")

    monkeypatch.setattr(empireo.HTTPSConnection, "request", offline)
    assert main(["--json", "empireo", "login", "--host", "empireo.studio"]) == ExitCode.REGISTRY
    output = capsys.readouterr()
    assert not json.loads(output.out)["ok"]
    assert "private diagnostic" not in output.out + output.err
    assert "retry" in output.out


def test_local_commands_without_empireo(tmp_path):
    import subprocess
    import sys

    # Start a fresh interpreter so the command registry has not been populated.
    (tmp_path / "sample.txt").write_text("offline fixture")
    (tmp_path / "registry").mkdir()
    program = """
import sys
sys.modules["vitruvio.cli.commands.empireo"] = None
from vitruvio.cli.main import main
for args in [
    ["brain", "init", "sample", "--actor", "tester@example.org"],
    ["--brain", "sample", "brain", "state"],
    ["--brain", "sample", "source", "register", "sample.txt"],
    ["--brain", "sample", "dist", "push", "demo/sample", "--local", "registry"],
]:
    result = main(args)
    if result:
        raise SystemExit(result)
"""
    subprocess.run([sys.executable, "-c", program], cwd=tmp_path, check=True, timeout=30)


def test_approval_refuses_a_pipe_before_contacting_the_forge(monkeypatch):
    monkeypatch.setattr(empireo.sys, "stdin", SimpleNamespace(isatty=lambda: False))
    with pytest.raises(CredentialError, match="interactive"):
        empireo.approve("1234567890ABCDEF", key="fingerprint")


@pytest.mark.parametrize("change", ["repository", "draft_repository", "draft_tag", "snapshot", "code", "status"])
def test_review_refuses_unexpected_request_metadata(change):
    data = review_data()
    empireo.empireo_review.validate(data, "registry.empireo.studio", data["code"])
    data[change] = "unexpected"
    with pytest.raises(CredentialError):
        empireo.empireo_review.validate(data, "registry.empireo.studio", "1234567890ABCDEF")


def review_data():
    return {
        "code": "1234567890ABCDEF",
        "id": "request",
        "status": "pending",
        "confirmation": "ssh",
        "repository": "registry.empireo.studio/alice/book",
        "draft_repository": "registry.empireo.studio/alice/book-draft",
        "draft_tag": "ingest-" + "0" * 32,
        "tag": "latest",
        "draft_digest": "sha256:" + "a" * 64,
        "base_digest": "sha256:" + "b" * 64,
        "snapshot": "sha256:" + "c" * 64,
        "base_token": "private-base",
        "draft_token": "private-draft",
    }


def test_requests_and_rejection_never_emit_bearers(monkeypatch, capsys):
    data = review_data()
    monkeypatch.setattr(
        empireo, "_inbox", lambda *args: ("https://empireo.studio/api", "pat", "registry.empireo.studio")
    )
    monkeypatch.setattr(empireo, "_call", lambda *args, **kwargs: {"requests": [data]})
    assert main(["--json", "empireo", "requests"]) == 0
    assert "private-" not in capsys.readouterr().out
    monkeypatch.setattr(empireo, "_call", lambda *args, **kwargs: {**data, "status": "rejected"})
    assert main(["--json", "empireo", "reject", data["code"]]) == 0
    assert "private-" not in capsys.readouterr().out


def _publish_pair(tmp_path, diverged):
    import shutil

    from vitruvio.ingest.evidence import Evidence
    from vitruvio.kernel import resolve
    from vitruvio.runtime import BrainService

    local = tmp_path / "oci"
    local.mkdir()
    data = review_data()
    service = BrainService(resolve(brain=tmp_path / "source", actor_id="tester@example.org", require_layout=False))
    service.init(write_config=False)
    service.register(Evidence.from_bytes(b"# Original", media_type="text/markdown", origin="test:base"))
    base = service
    if diverged:
        branch = tmp_path / "fork"
        shutil.copytree(tmp_path / "source", branch)
        base = BrainService(resolve(brain=branch, actor_id="tester@example.org"))
        base.register(Evidence.from_bytes(b"# Base only", media_type="text/markdown", origin="test:fork"))
    data["base_digest"] = base.push(data["repository"], tag=data["tag"], local=local)["digest"]
    service.register(Evidence.from_bytes(b"# Test document", media_type="text/markdown", origin="test:notes"))
    data["draft_digest"] = service.push(data["draft_repository"], tag=data["draft_tag"], local=local)["digest"]
    data["snapshot"] = service.state()["snapshot"]["digest"]
    return local, data


@pytest.mark.parametrize("diverged", [False, True])
def test_a_human_reviews_the_installed_snapshot_before_signing(tmp_path, monkeypatch, capsys, diverged):
    from vitruvio.runtime import BrainService, registry

    local, data = _publish_pair(tmp_path, diverged)
    pull, fetch = BrainService.pull, BrainService.fetch

    def redirect(fn):
        def read(instance, reference, **kwargs):
            delegated = registry.delegated_bearer.get()
            assert delegated is not None
            assert delegated[0] == reference
            return fn(instance, reference, local=local, **kwargs)

        return read

    monkeypatch.setattr(BrainService, "pull", redirect(pull))

    def read_verified_layout(instance, reference, **kwargs):
        assert reference == "draft/brain"
        assert kwargs["local"] != local
        assert registry.delegated_bearer.get() is None
        return fetch(instance, reference, **kwargs)

    monkeypatch.setattr(BrainService, "fetch", read_verified_layout)
    monkeypatch.setattr(
        empireo, "_inbox", lambda *args: ("https://empireo.studio/api", "pat", "registry.empireo.studio")
    )
    calls = []

    def request(url, **kwargs):
        calls.append(url)
        if url.endswith("/challenge"):
            return {"binding": kwargs["payload"], "nonce": "a" * 43}
        if url.endswith("/signatures"):
            assert kwargs["payload"]["signature"]["snapshot"] == data["snapshot"]
            assert kwargs["payload"]["proof"] == "proof"
            return {**data, "status": "approved"}
        assert url.endswith("/review-access")
        return data

    monkeypatch.setattr(empireo, "_call", request)
    if diverged:
        monkeypatch.setattr(BrainService, "auth_sign", lambda *a, **kw: pytest.fail("unexpected signature"))
        monkeypatch.setattr(empireo.sys, "stdin", SimpleNamespace(isatty=lambda: True, readline=lambda: data["code"]))
        monkeypatch.setattr(empireo.sys.stderr, "isatty", lambda: True)
        assert main(["--json", "empireo", "approve", data["code"], "--key", "test-key"]) != 0
        assert "does not descend" in capsys.readouterr().out
        assert len(calls) == 1
        assert calls[0].endswith("/review-access")
        return
    assert main(["--json", "empireo", "review", data["code"]]) == 0
    report = capsys.readouterr().out
    assert "private-" not in report
    assert json.loads(report)["data"]["snapshot"] == data["snapshot"]
    assert registry.delegated_bearer.get() is None
    _check_signing(monkeypatch, data, calls)


def _check_signing(monkeypatch, data, calls):
    from vitruvio.runtime import BrainService

    monkeypatch.setattr(BrainService, "auth_keys", lambda self: {"keys": [{"fingerprint": "test-key"}]})
    monkeypatch.setattr(BrainService, "auth_sign", lambda self, key, snapshot: {"key": key, "snapshot": snapshot})

    def prove(binding, nonce, record):
        fields = ("id", "code", "snapshot", "repository", "tag", "base_digest", "draft_digest", "confirmation")
        assert binding == {**{field: data[field] for field in fields}, "fingerprint": "test-key"}
        assert nonce == "a" * 43
        assert record == {"key": "test-key", "snapshot": data["snapshot"]}
        if refuse:
            raise CredentialError("proof refused")
        return "proof"

    monkeypatch.setattr(empireo.approval, "approval_proof", prove)
    monkeypatch.setattr(empireo.sys, "stdin", SimpleNamespace(isatty=lambda: True, readline=lambda: data["code"]))
    monkeypatch.setattr(empireo.sys.stderr, "isatty", lambda: True)
    refuse = True
    assert main(["--json", "empireo", "approve", data["code"], "--key", "test-key"]) != 0
    assert calls[-1].endswith("/challenge")
    assert not any(url.endswith("/signatures") for url in calls)
    refuse = False
    assert main(["--json", "empireo", "approve", data["code"], "--key", "test-key"]) == 0
    assert calls[-1].endswith("/signatures")
    data["draft_digest"] = data["base_digest"]
    assert main(["--json", "empireo", "approve", data["code"], "--key", "test-key"]) != 0
    assert calls[-1].endswith("/review-access")


@pytest.mark.parametrize("field", ["id", "code", "snapshot", "repository", "tag", "base_digest", "draft_digest"])
def test_even_the_last_poll_must_identify_the_reviewed_publication(monkeypatch, field):
    report = review_data()
    pending = {**report, "status": "publishing"}
    replies = iter([pending] * 9 + [{**report, "status": "approved", field: "another"}])
    monkeypatch.setattr(empireo, "_call", lambda *args, **kwargs: next(replies))
    monkeypatch.setattr(empireo, "time", SimpleNamespace(sleep=lambda _: None))
    with pytest.raises(CredentialError, match="unexpected publication"):
        empireo._publication("https://empireo.studio/api", "pat", report, pending)


@pytest.mark.parametrize("scopes", [["propose"], ["commit"], ["ingest"]])
def test_one_key_must_authorize_every_required_scope_before_confirmation(scopes):
    from unittest.mock import Mock

    from vitruvio.runtime import BrainService

    root = {
        "trust_root": {"revision": 1},
        "governed": True,
        "keys": [{"active": True, "fingerprint": "chosen", "scopes": scopes}],
    }
    service = Mock(
        spec=BrainService,
        auth_trust_root=lambda **kwargs: root,
        auth_keys=lambda: pytest.fail("the SSH agent should not be contacted"),
    )
    report = {
        "snapshot": "head",
        "plan": {"is_clean": True, "is_blocked": False, "is_noop": False},
        "base_authenticity": {"state": "authorized"},
        "authenticity": {"required_scopes": ["ingest", "commit"]},
    }
    with pytest.raises(CredentialError, match="not authorized"):
        empireo.empireo_review.confirm(service, report, "chosen")


@pytest.mark.parametrize("nonce", [None, True, 1, [], {}, "", " ", "a" * 42, "a" * 44, "!" * 43])
def test_malformed_challenges_stop_before_signing(monkeypatch, nonce):
    data = review_data()
    calls = []

    def request(url, **kwargs):
        calls.append(url)
        if url.endswith("/review-access"):
            return data
        assert url.endswith("/challenge")
        return {"binding": kwargs["payload"], "nonce": nonce}

    service = SimpleNamespace(auth_sign=lambda *args, **kwargs: pytest.fail("unexpected signature"))
    monkeypatch.setattr(
        empireo, "_inbox", lambda *args: ("https://empireo.studio/api", "pat", "registry.empireo.studio")
    )
    monkeypatch.setattr(empireo, "_call", request)
    monkeypatch.setattr(empireo.empireo_review, "inspect", lambda *args: (service, data))
    monkeypatch.setattr(empireo.empireo_review, "confirm", lambda *args: None)
    with pytest.raises(CredentialError, match="signing request changed"):
        empireo._review(data["code"], None, "test-key")
    assert len(calls) == 2


@pytest.mark.parametrize("response", [{}, {"requests": None}, {"requests": [True]}, {"requests": {}}])
def test_malformed_inboxes_raise_a_credential_error(monkeypatch, response):
    monkeypatch.setattr(
        empireo, "_inbox", lambda *args: ("https://empireo.studio/api", "pat", "registry.empireo.studio")
    )
    monkeypatch.setattr(empireo, "_call", lambda *args, **kwargs: response)
    with pytest.raises(CredentialError, match="inbox"):
        empireo.requests()


def test_pre_upgrade_device_profile_can_still_revoke_the_original_token(tmp_path, monkeypatch):
    from vitruvio.runtime import registry

    monkeypatch.setattr(empireo, "credentials_file", lambda: tmp_path / "credentials.json")
    legacy = empireo._profile("https://Example.test:443")
    legacy.write_text(
        json.dumps({"api": "https://Example.test:443/api", "registry": "registry.example.test", "prefix": "example1"})
    )
    device = SimpleNamespace(source="file", token=SimpleNamespace(reveal=lambda: "empireo_pat_example1"))
    monkeypatch.setattr(registry, "credential_for", lambda _: device)
    monkeypatch.setattr(registry, "forget", lambda _: None)
    revoked = []
    monkeypatch.setattr(empireo, "_call", lambda url, **kwargs: revoked.append((url, kwargs["method"])))
    assert main(["--json", "empireo", "logout", "--host", "Example.test:443"]) == 0
    assert revoked == [("https://example.test/api/cli/tokens/current", "DELETE")]
    assert not legacy.exists()


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://example.test/api",
        "https://other.test/api",
        "https://example.test:8443/api",
        "https://example.test/api?q=1",
        "https://example.test/api#secret",
    ],
)
def test_discovery_cannot_redirect_a_device_token(endpoint):
    with pytest.raises(CredentialError):
        empireo._api_origin("https://example.test", endpoint)
