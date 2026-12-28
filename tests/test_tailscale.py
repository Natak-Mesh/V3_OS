"""Tests for nucleusd.tailscale — CLI wrapper parsing + command construction.

All tests mock `_run`/`shutil.which` so nothing shells out to a real tailscale.
Fixtures use the real `tailscale status --json` / `switch --list` formats.
"""

import json
import subprocess

import pytest
from fastapi.testclient import TestClient

from nucleusd import tailscale as ts
from nucleusd.api import app


def _cp(rc=0, out="", err=""):
    return subprocess.CompletedProcess(["tailscale"], rc, stdout=out, stderr=err)


# Trimmed but real-shape `tailscale status --json` for a connected node.
STATUS_JSON = json.dumps({
    "BackendState": "Running",
    "MagicDNSSuffix": "tail1234.ts.net",
    "CurrentTailnet": {"Name": "example.com", "MagicDNSSuffix": "tail1234.ts.net"},
    "Self": {
        "HostName": "0042-nucleus",
        "TailscaleIPs": ["100.101.102.103", "fd7a:115c:a1e0::1"],
    },
    "Peer": {
        "nodekey:aaa": {"HostName": "phone"},
        "nodekey:bbb": {"HostName": "laptop"},
    },
})


def test_status_connected(monkeypatch):
    monkeypatch.setattr(ts.shutil, "which", lambda _: "/usr/bin/tailscale")
    monkeypatch.setattr(ts, "_run", lambda *a, **k: _cp(out=STATUS_JSON))
    s = ts.status()
    assert s == {
        "installed": True, "running": True, "state": "Running",
        "logged_in": True, "self_ip": "100.101.102.103",
        "tailnet": "example.com", "hostname": "0042-nucleus", "peers": 2,
        "auth_url": "", "adding": False,
    }


def test_status_not_installed(monkeypatch):
    monkeypatch.setattr(ts.shutil, "which", lambda _: None)
    s = ts.status()
    assert s["installed"] is False and s["running"] is False
    assert s["state"] == "NotInstalled"


def test_status_needs_login(monkeypatch):
    monkeypatch.setattr(ts.shutil, "which", lambda _: "/usr/bin/tailscale")
    j = json.dumps({"BackendState": "NeedsLogin", "Self": {}, "Peer": {}})
    monkeypatch.setattr(ts, "_run", lambda *a, **k: _cp(out=j))
    s = ts.status()
    assert s["running"] is False and s["logged_in"] is False
    assert s["state"] == "NeedsLogin" and s["self_ip"] == ""


def test_up_with_authkey(monkeypatch):
    seen = {}

    def fake(args, **k):
        seen["args"] = args
        return _cp(rc=0)

    monkeypatch.setattr(ts.shutil, "which", lambda _: "/usr/bin/tailscale")
    monkeypatch.setattr(ts, "_run", fake)
    r = ts.up(authkey="tskey-abc")
    assert r == {"connected": True, "auth_url": ""}
    assert "--authkey=tskey-abc" in seen["args"] and "up" in seen["args"]


def test_up_interactive_returns_auth_url(monkeypatch):
    url = "https://login.tailscale.com/a/1234deadbeef"
    out = f"\nTo authenticate, visit:\n\n\t{url}\n\n"
    monkeypatch.setattr(ts.shutil, "which", lambda _: "/usr/bin/tailscale")
    monkeypatch.setattr(ts, "_run", lambda *a, **k: _cp(rc=1, out=out))
    r = ts.up()
    assert r == {"connected": False, "auth_url": url}


def test_up_failure_raises(monkeypatch):
    monkeypatch.setattr(ts.shutil, "which", lambda _: "/usr/bin/tailscale")
    monkeypatch.setattr(ts, "_run", lambda *a, **k: _cp(rc=1, err="boom"))
    with pytest.raises(ts.TailscaleError):
        ts.up(authkey="bad")


def test_accounts_parses_switch_list(monkeypatch):
    out = (
        "ID     Tailnet          Account\n"
        "abc123 example.com      alice@example.com*\n"
        "def456 other.org        bob@other.org\n"
    )
    monkeypatch.setattr(ts.shutil, "which", lambda _: "/usr/bin/tailscale")
    monkeypatch.setattr(ts, "_run", lambda *a, **k: _cp(out=out))
    accts = ts.accounts()
    assert accts == [
        {"id": "abc123", "tailnet": "example.com", "account": "alice@example.com", "active": True},
        {"id": "def456", "tailnet": "other.org", "account": "bob@other.org", "active": False},
    ]


def test_accounts_same_account_multiple_tailnets(monkeypatch):
    # One account logged into two tailnets: the profile ids must stay distinct
    # so the UI can switch to the right one.
    out = (
        "ID     Tailnet          Account\n"
        "abc123 personal.ts.net  alice@example.com*\n"
        "def456 acme-corp.ts.net alice@example.com\n"
    )
    monkeypatch.setattr(ts.shutil, "which", lambda _: "/usr/bin/tailscale")
    monkeypatch.setattr(ts, "_run", lambda *a, **k: _cp(out=out))
    accts = ts.accounts()
    assert accts == [
        {"id": "abc123", "tailnet": "personal.ts.net", "account": "alice@example.com", "active": True},
        {"id": "def456", "tailnet": "acme-corp.ts.net", "account": "alice@example.com", "active": False},
    ]
    assert accts[0]["id"] != accts[1]["id"]


def test_switch_by_profile_id(monkeypatch):
    seen = {}

    def fake(args, **k):
        seen["args"] = args
        return _cp(rc=0)

    monkeypatch.setattr(ts.shutil, "which", lambda _: "/usr/bin/tailscale")
    monkeypatch.setattr(ts, "_run", fake)
    r = ts.switch("def456")
    assert r == {"switched": "def456"}
    assert seen["args"] == ["switch", "def456"]


def test_switch_builds_command(monkeypatch):
    seen = {}

    def fake(args, **k):
        seen["args"] = args
        return _cp(rc=0)

    monkeypatch.setattr(ts.shutil, "which", lambda _: "/usr/bin/tailscale")
    monkeypatch.setattr(ts, "_run", fake)
    r = ts.switch("bob@other.org")
    assert r == {"switched": "bob@other.org"}
    assert seen["args"] == ["switch", "bob@other.org"]


def test_switch_requires_account(monkeypatch):
    monkeypatch.setattr(ts.shutil, "which", lambda _: "/usr/bin/tailscale")
    with pytest.raises(ts.TailscaleError):
        ts.switch("")


def test_run_missing_binary_raises(monkeypatch):
    monkeypatch.setattr(ts.shutil, "which", lambda _: None)
    with pytest.raises(ts.TailscaleError):
        ts._run(["status"])


# --- add / remove / switch tailnets ------------------------------------------

URL = "https://login.tailscale.com/a/1234deadbeef"
TIMEOUT_ERR = ("timeout waiting for Tailscale service to enter a Running state; "
               'check health with "tailscale status"\n')


class FakeCLI:
    """Stateful stand-in for tailscale 1.106 profile handling.

    `login` moves to an unsaved profile at once (no row is active), and
    `switch remove` on the active profile exits 0 without removing it.
    """

    def __init__(self, profiles, active):
        self.profiles = dict(profiles)  # id -> (tailnet, account)
        self.active = active
        self.calls = []
        self.auth_url = ""
        self.login = "url"  # url | late_url | key_ok | key_slow | fail
        self.switch_rc = 0
        self.switch_works = True
        self.list_rc = 0

    def __call__(self, args, **k):
        self.calls.append(args)
        if args == ["switch", "--list"]:
            if self.list_rc:
                return _cp(rc=1, err="Failed to connect to local Tailscale daemon\n")
            rows = ["ID    Tailnet      Account"] + [
                f"{i}  {t}  {a}{'*' if i == self.active else ''}"
                for i, (t, a) in self.profiles.items()]
            return _cp(out="\n".join(rows) + "\n")
        if args[:2] == ["switch", "remove"]:
            if args[2] == self.active:
                return _cp(out=f'Already on account "{args[2]}"\n')
            del self.profiles[args[2]]
            return _cp()
        if args[0] == "switch":
            if self.switch_works:
                self.active, self.auth_url = args[1], ""
            return _cp(rc=self.switch_rc, out="Tailscale is stopped.\n")
        if args[0] == "login":
            self.active = None
            if self.login in ("key_ok", "key_slow"):
                self.profiles["new1"] = ("new.org", "bob@new.org")
                self.active = "new1"
                return _cp() if self.login == "key_ok" else _cp(rc=1, err=TIMEOUT_ERR)
            if self.login == "fail":
                return _cp(rc=1, err="backend error: invalid key\n")
            self.auth_url = URL
            shown = f"\nTo authenticate, visit:\n\n\t{URL}\n\n"
            return _cp(rc=1, err=(shown if self.login == "url" else "") + TIMEOUT_ERR)
        if args[0] == "logout":
            self.profiles.pop(self.active, None)
            self.active = None
            return _cp()
        if args == ["status", "--json"]:
            return _cp(out=json.dumps({
                "BackendState": "Running" if self.active else "NeedsLogin",
                "AuthURL": self.auth_url, "Self": {}, "Peer": {}}))
        raise AssertionError(f"unexpected call {args}")


TWO = {"abc1": ("example.com", "alice@example.com"),
       "def4": ("other.org", "bob@other.org")}


@pytest.fixture
def cli(monkeypatch):
    fake = FakeCLI(TWO, "abc1")
    monkeypatch.setattr(ts.shutil, "which", lambda _: "/usr/bin/tailscale")
    monkeypatch.setattr(ts, "_run", fake)
    yield fake
    ts._clear_pending()


def test_add_browser_login_keeps_profiles_and_reports_link(cli):
    assert ts.add() == {"connected": False, "auth_url": URL}
    assert set(cli.profiles) == {"abc1", "def4"}
    s = ts.status()
    assert s["adding"] is True and s["auth_url"] == URL
    assert ts._pending["prev"] == "abc1"


def test_add_finds_link_issued_after_cli_timeout(cli):
    cli.login = "late_url"
    assert ts.add()["auth_url"] == URL


def test_add_completed_in_browser_is_no_longer_adding(cli):
    ts.add()
    cli.profiles["new1"] = ("new.org", "bob@new.org")
    cli.active = "new1"
    assert ts.status()["adding"] is False
    ts._expire(ts._pending)  # timer fires later: must not switch back
    assert cli.active == "new1" and ts._pending is None


def test_add_with_key(cli):
    cli.login = "key_ok"
    assert ts.add(authkey="tskey-x") == {"connected": True, "auth_url": ""}
    login = next(c for c in cli.calls if c[0] == "login")
    assert "--auth-key=tskey-x" in login
    assert set(cli.profiles) == {"abc1", "def4", "new1"} and ts._pending is None


def test_add_with_key_accepted_but_slow_is_not_undone(cli):
    cli.login = "key_slow"
    assert ts.add(authkey="tskey-x") == {"connected": False, "auth_url": ""}
    assert cli.active == "new1"


def test_add_failure_returns_to_previous_tailnet(cli):
    cli.login = "fail"
    with pytest.raises(ts.TailscaleError, match="invalid key"):
        ts.add(authkey="tskey-bad")
    assert cli.active == "abc1" and ts._pending is None


def test_add_failure_retries_when_return_fails(cli):
    cli.login, cli.switch_rc, cli.switch_works = "fail", 1, False
    with pytest.raises(ts.TailscaleError, match="previous tailnet failed"):
        ts.add(authkey="tskey-bad")
    assert ts._pending["prev"] == "abc1"


def test_add_twice_is_refused(cli):
    ts.add()
    with pytest.raises(ts.TailscaleError, match="already adding"):
        ts.add()
    assert ts._pending["prev"] == "abc1"


def test_add_refused_when_profiles_unreadable(cli):
    # Without the list there is no tailnet to return to: don't drop this one.
    cli.list_rc = 1
    with pytest.raises(ts.TailscaleError):
        ts.add()
    assert not any(c[0] == "login" for c in cli.calls)


def test_cancel_add_returns_to_previous(cli):
    ts.add()
    assert ts.cancel_add() == {"cancelled": True}
    assert cli.active == "abc1" and ts._pending is None
    assert ts.cancel_add() == {"cancelled": False}


def test_abandoned_add_reverts_by_timer(cli, monkeypatch):
    monkeypatch.setattr(ts, "ADD_TIMEOUT", 0.05)
    ts.add()
    timer = ts._pending["timer"]
    timer.join(5)
    assert cli.active == "abc1" and ts._pending is None


def test_revert_timer_retries_on_failure(cli):
    ts.add()
    first = ts._pending
    cli.switch_rc, cli.switch_works = 1, False
    ts._expire(first)
    assert ts._pending is not None and ts._pending is not first
    assert ts._pending["prev"] == "abc1"


def test_remove_inactive(cli):
    assert ts.remove("def4") == {"removed": "def4", "switched_to": ""}
    assert set(cli.profiles) == {"abc1"} and cli.active == "abc1"


def test_remove_active_switches_first(cli):
    # The CLI exits 0 without removing the active profile.
    assert ts.remove("abc1") == {"removed": "abc1", "switched_to": "def4"}
    assert set(cli.profiles) == {"def4"} and cli.active == "def4"


def test_remove_only_tailnet_logs_out(cli):
    del cli.profiles["def4"]
    assert ts.remove("abc1") == {"removed": "abc1", "switched_to": ""}
    assert cli.profiles == {} and ["logout"] in cli.calls


def test_remove_refused_while_adding_or_unknown(cli):
    with pytest.raises(ts.TailscaleError, match="unknown"):
        ts.remove("nope")
    ts.add()
    with pytest.raises(ts.TailscaleError, match="cancel"):
        ts.remove("def4")
    assert set(cli.profiles) == {"abc1", "def4"}


def test_switch_to_disconnected_profile_succeeds(cli):
    # Real CLI: switches, then exits 1 because that profile is `down`.
    cli.switch_rc = 1
    assert ts.switch("def4") == {"switched": "def4"}


def test_switch_failure_raises(cli):
    cli.switch_rc, cli.switch_works = 1, False
    with pytest.raises(ts.TailscaleError):
        ts.switch("def4")


def test_accounts_tailnet_name_with_spaces(monkeypatch):
    out = "ID    Tailnet     Account\nabc1  Acme Corp   alice@example.com*\n"
    monkeypatch.setattr(ts, "_run", lambda *a, **k: _cp(out=out))
    assert ts.accounts()[0]["tailnet"] == "Acme Corp"


def test_up_slower_than_timeout_is_not_an_error(monkeypatch):
    def fake(args, **k):
        if args[0] == "up":
            return _cp(rc=1, err=TIMEOUT_ERR)
        return _cp(out=json.dumps({"BackendState": "Starting"}))

    monkeypatch.setattr(ts.shutil, "which", lambda _: "/usr/bin/tailscale")
    monkeypatch.setattr(ts, "_run", fake)
    assert ts.up() == {"connected": False, "auth_url": ""}


def test_timeout_error_does_not_leak_auth_key(monkeypatch):
    def boom(*a, **k):
        raise subprocess.TimeoutExpired("tailscale", 1)

    monkeypatch.setattr(ts.shutil, "which", lambda _: "/usr/bin/tailscale")
    monkeypatch.setattr(ts.subprocess, "run", boom)
    with pytest.raises(ts.TailscaleError) as e:
        ts._run(["login", "--auth-key=tskey-secret"])
    assert "tskey" not in str(e.value)


def test_api_add_cancel_remove(cli):
    client = TestClient(app)
    base = "/api/v1/tailscale"
    assert client.post(f"{base}/add").json() == {"connected": False, "auth_url": URL}
    assert client.post(f"{base}/remove", json={"id": "def4"}).status_code == 503
    assert client.post(f"{base}/add/cancel").json() == {"cancelled": True}
    r = client.post(f"{base}/remove", json={"id": "def4"})
    assert r.json() == {"removed": "def4", "switched_to": ""}
