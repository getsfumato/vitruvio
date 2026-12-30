import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from vitruvio.cli.commands import empireo, signer
from vitruvio.cli.main import main
from vitruvio.kernel import CredentialError

ID = str(uuid4())
STATUS = {"pairing": ID, "pending": False}
CLI = ["--json", "empireo", "signer"]
BASE = "https://example.test/api/cli/signer"
CODE = "A" * 16


@pytest.fixture
def desktop(monkeypatch):
    monkeypatch.setattr(
        empireo, "_inbox", lambda host: ("https://example.test/api/signing-requests", "private", "registry")
    )
    monkeypatch.setenv("VITRUVIO_EMPIREO_HOST", "example.test")
    calls = []
    replies: list[dict[str, object]] = []

    def call(url, **kwargs):
        calls.append((url, kwargs))
        return replies.pop(0)

    monkeypatch.setattr(empireo, "_call", call)
    return calls, replies


def test_signer_commands(desktop, monkeypatch, capsys):
    calls, replies = desktop
    code = "B" * 20
    replies.extend(
        [
            {"code": code},
            {"pending": True, "pairing": None},
            STATUS,
            STATUS,
            STATUS,
            {"codes": [CODE], "more": True},
            {"codes": ["F" * 16], "more": False},
            {"paired": False},
        ]
    )
    visits: list[str] = []
    monkeypatch.setattr(signer.webbrowser, "open", visits.append)
    monkeypatch.setattr(signer.sys.stderr, "isatty", lambda: True)
    monkeypatch.setattr(signer, "time", SimpleNamespace(sleep=lambda _: None, monotonic=lambda: 0))
    for command in [["pair"], ["status"], ["start", "--once"], ["unpair"]]:
        assert main(CLI + command) == 0
        output = capsys.readouterr()
        assert "private" not in output.out + output.err
        assert code not in output.out
        assert json.loads(output.out)["command"] == "empireo.signer." + command[0]
        if command[0] == "pair":
            assert code in output.err
        if command[0] == "start":
            assert json.loads(output.out)["data"] == {"codes": [CODE, "F" * 16]}
    assert visits == ["https://example.test/cli/signer"]
    assert calls[0][0] == BASE + "/pair"
    assert calls[-1][1]["method"] == "DELETE"
    assert calls[-2][0] == BASE + f"/poll?pairing={ID}&wait=0&after={CODE}"
    assert all(call[1]["token"] == "private" for call in calls)


def test_watch_only_notifies_once_per_pending_code(desktop, monkeypatch, capsys):
    calls, replies = desktop
    replies.extend([STATUS, {"codes": [CODE], "more": False}, {"codes": [CODE], "more": False}])
    delays = []

    def sleep(seconds):
        delays.append(seconds)
        if len(delays) == 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(signer, "time", SimpleNamespace(sleep=sleep))
    monkeypatch.setattr(signer.sys.stderr, "isatty", lambda: True)
    monkeypatch.setattr(signer, "current", lambda: SimpleNamespace(console=SimpleNamespace(json_mode=False)))
    with pytest.raises(KeyboardInterrupt):
        signer.start()
    output = capsys.readouterr().err
    assert output.count("Pending signing request") == 1
    assert f"review {CODE} --host example.test" in output
    assert delays == [5, 5]
    assert all(options["method"] == "GET" for _, options in calls)


@pytest.mark.parametrize(
    "reply",
    [{"codes": ["invalid"], "more": False}, {"codes": [], "more": True}, {"codes": [CODE, CODE], "more": False}],
)
def test_bad_notifications_are_refused(desktop, reply):
    _, replies = desktop
    replies.append(reply)
    with pytest.raises(CredentialError):
        signer._scan(("url", "secret"), ID, once=False)


def test_requires_pairing_and_explicit_json_scan(desktop):
    calls, replies = desktop
    assert main([*CLI, "start"]) != 0
    assert not calls
    replies.append({"pairing": None, "pending": False})
    assert main([*CLI, "start", "--once"]) != 0
    assert len(calls) == 1
