import json
from types import SimpleNamespace

import pytest

from vitruvio.cli.commands import empireo
from vitruvio.cli.main import main
from vitruvio.kernel import CredentialError

CONFIG = {
    "api_url": "https://empireo.sh/api",
    "registry_host": "registry.empireo.sh",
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


@pytest.mark.parametrize("offline_logout", [False, True])
@pytest.mark.parametrize("use_keyring", [False, True])
def test_login_logout(tmp_path, monkeypatch, capsys, use_keyring, offline_logout):
    from vitruvio.runtime import registry

    monkeypatch.setenv("VITRUVIO_EMPIREO_HOST", "empireo.sh")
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
            CONFIG,
            DEVICE,
            {"error": "authorization_pending"},
            {"error": "slow_down"},
            {"access_token": "secret_access"},
            {"token": pat, "registry_host": "registry.empireo.sh", "handle": "alice"},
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
                assert json.loads(account) == ["registry.empireo.sh", "alice"]
                assert not path.exists()
            else:
                assert path.stat().st_mode & 0o777 == 0o600
            assert "SHOWCODE" in output.err
            assert registry.credential_for("registry.empireo.sh/a/b").username == "alice"
    assert not secrets
    assert delays == [2, 2, 7]
    assert calls[-1][1] == {"method": "DELETE", "token": pat}
    assert registry.credential_for("registry.empireo.sh/a/b").anonymous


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
    assert main(["--json", "empireo", "login", "--host", "empireo.sh"]) == ExitCode.REGISTRY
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
