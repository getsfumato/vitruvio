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


def test_login_logout(tmp_path, monkeypatch, capsys):
    from vitruvio.runtime import registry

    monkeypatch.setenv("VITRUVIO_EMPIREO_HOST", "empireo.sh")
    monkeypatch.setattr(registry, "_keyring", lambda: None)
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
        return next(replies)

    monkeypatch.setattr(empireo, "_call", call)
    for command in ["login", "whoami", "status", "logout"]:
        assert main(["--json", "empireo", command]) == 0
        output = capsys.readouterr()
        assert json.loads(output.out)["ok"]
        for hidden in [pat, "never_display_this", "secret_access"]:
            assert hidden not in output.out + output.err
        if command == "login":
            assert "SHOWCODE" in output.err
            assert registry.credential_for("registry.empireo.sh/a/b").username == "alice"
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
