"""Imperative Tailscale control — a thin wrapper over the `tailscale` CLI.

Tailscale is deliberately NOT part of the config.yaml -> apply pipeline: its
state (which tailnet, logged-in/out, advertised routes) lives in tailscaled's
own state store, not in our declarative config. The web UI drives it directly
through the small set of verbs below, so there is exactly one place that shells
out to the CLI and one place that parses its JSON.

Pure-ish: every function shells out to `tailscale`, but each returns plain data
(or raises TailscaleError), so the router/tests can exercise them with a mocked
`_run`.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
import time

# tailscaled runs system-wide; nucleusd runs as root (no User= in its unit), so
# the CLI needs no sudo. Fixed binary name keeps the mock surface tiny.
TAILSCALE = "tailscale"
_TIMEOUT = 30.0  # `tailscale up` can block on the control plane; keep generous.
_KEY_LOGIN_TIMEOUT = 20  # s, auth-key login; below _TIMEOUT so the CLI reports why.
_URL_WAIT = 10.0  # s to wait for the control plane to issue a login link.
ADD_TIMEOUT = 600.0  # s an unfinished browser login may hold the node offline.
_REVERT_RETRY = 60.0  # s between attempts if the automatic switch back fails.


class TailscaleError(RuntimeError):
    """A tailscale CLI invocation failed (non-zero exit or missing binary)."""


def _run(args: list[str], timeout: float = _TIMEOUT) -> subprocess.CompletedProcess:
    """Run `tailscale <args>`; raise TailscaleError if the binary is absent.

    Never raises on a non-zero exit (callers inspect returncode/stderr), but a
    missing binary or timeout is a hard error the caller can surface as 503.
    """
    if shutil.which(TAILSCALE) is None:
        raise TailscaleError("tailscale is not installed")
    try:
        return subprocess.run(
            [TAILSCALE, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as e:
        # Verb only: the other args can hold an auth key and this reaches the UI.
        raise TailscaleError(f"tailscale {args[0]} timed out") from e
    except OSError as e:
        raise TailscaleError(str(e)) from e


def _stopped(installed: bool) -> dict:
    return {"installed": installed, "running": False,
            "state": "NotInstalled" if not installed else "Stopped",
            "logged_in": False, "self_ip": "", "tailnet": "",
            "hostname": "", "peers": 0, "auth_url": "", "adding": False}


def status() -> dict:
    """Return a compact connection summary parsed from `tailscale status --json`.

    Shape (stable contract for the UI): installed, running, state (BackendState),
    logged_in, self_ip (100.x), tailnet, hostname, peers, auth_url (pending
    browser-login link), adding (an add is waiting for login and can be cancelled).
    """
    if shutil.which(TAILSCALE) is None:
        return _stopped(False)

    cp = _run(["status", "--json"])
    if cp.returncode != 0 or not cp.stdout.strip():
        return _stopped(True)
    try:
        data = json.loads(cp.stdout)
    except json.JSONDecodeError:
        return _stopped(True)

    state = data.get("BackendState", "") or ""
    self_ = data.get("Self") or {}
    ips = self_.get("TailscaleIPs") or []
    self_ip = next((ip for ip in ips if ip.startswith("100.")), ips[0] if ips else "")
    # CurrentTailnet is present when logged in; MagicDNSSuffix is a good fallback.
    tailnet = ""
    ct = data.get("CurrentTailnet")
    if isinstance(ct, dict):
        tailnet = ct.get("Name", "") or ct.get("MagicDNSSuffix", "") or ""
    if not tailnet:
        tailnet = data.get("MagicDNSSuffix", "") or ""
    return {
        "installed": True,
        "running": state == "Running",
        "state": state or "Unknown",
        "logged_in": state not in ("NeedsLogin", "NoState", ""),
        "self_ip": self_ip,
        "tailnet": tailnet,
        "hostname": self_.get("HostName", "") or "",
        "peers": len(data.get("Peer") or {}),
        "auth_url": "" if state == "Running" else data.get("AuthURL", "") or "",
        "adding": _pending is not None and _is_adding(accounts()),
    }


def up(authkey: str | None = None, login_server: str | None = None) -> dict:
    """Bring the connection up.

    With an authkey we join non-interactively. Without one, `tailscale up` prints
    a login URL to stderr and (with --timeout) returns; we surface that URL so the
    UI can show it for browser login.

    Returns {"connected": bool, "auth_url": str | ""}.
    """
    args = ["up"]
    if login_server:
        args.append(f"--login-server={login_server}")
    if authkey:
        args.append(f"--authkey={authkey}")
    else:
        # Don't block the request forever waiting for a browser login; return the
        # URL instead. tailscale prints the URL, then exits non-zero on timeout.
        args.append("--timeout=1s")

    cp = _run(args)
    if cp.returncode == 0:
        return {"connected": True, "auth_url": ""}

    url = _extract_auth_url(cp.stdout + "\n" + cp.stderr)
    if url:
        return {"connected": False, "auth_url": url}
    state = status()["state"]
    if state in ("Starting", "Running"):  # just slower than the 1s timeout
        return {"connected": state == "Running", "auth_url": ""}
    raise TailscaleError((cp.stderr or cp.stdout or "tailscale up failed").strip())


def down() -> dict:
    """Disconnect from the tailnet (stays logged in). Idempotent."""
    cp = _run(["down"])
    if cp.returncode != 0:
        raise TailscaleError((cp.stderr or "tailscale down failed").strip())
    return {"connected": False}


def logout() -> dict:
    """Log out of the current tailnet (expires its node key, drops the profile)."""
    with _lock:
        cp = _run(["logout"])
        if cp.returncode != 0:
            raise TailscaleError((cp.stderr or "tailscale logout failed").strip())
        _clear_pending()
        return {"logged_in": False}


def accounts(strict: bool = False) -> list[dict]:
    """List saved tailnet profiles from `tailscale switch --list`.

    Output is a fixed-width table with a header row, e.g.:
        ID     Tailnet          Account
        abc123 example.com      user@example.com*
    A trailing '*' on the account marks the active profile. Returns
    [{"id","tailnet","account","active"}]. A CLI failure gives an empty list, or
    raises with strict=True (callers that would act on "no profiles").
    """
    cp = _run(["switch", "--list"])
    if cp.returncode != 0:
        if strict:
            raise TailscaleError((cp.stderr or "cannot list tailnets").strip())
        return []
    out = []
    for ln in cp.stdout.splitlines():
        if not ln.strip():
            continue
        parts = ln.split()
        if not parts or parts[0].upper() == "ID":  # skip header
            continue
        acct = parts[-1]
        active = acct.endswith("*")
        if active:
            acct = acct[:-1]
        out.append({
            "id": parts[0],
            "tailnet": " ".join(parts[1:-1]),  # display names can hold spaces
            "account": acct,
            "active": active,
        })
    return out


def switch(account: str) -> dict:
    """Switch to a saved tailnet profile by id or account name."""
    if not account:
        raise TailscaleError("account is required")
    with _lock:
        _switch_to(account)
        _clear_pending()
        return {"switched": account}


def _switch_to(account: str) -> None:
    """Run `tailscale switch`; succeed if the profile ends up active.

    The CLI waits for the new profile to connect, so it fails on one that is
    disconnected (exit 1, "Tailscale is stopped.") or has no internet (timeout)
    although the switch itself worked.
    """
    try:
        cp = _run(["switch", account])
        if cp.returncode == 0:
            return
        err = TailscaleError(
            (cp.stderr or cp.stdout or "tailscale switch failed").strip())
    except TailscaleError as e:
        err = e
    active = _active(accounts())
    if active is None or account not in (active["id"], active["account"]):
        raise err


def remove(account_id: str) -> dict:
    """Forget a saved tailnet profile by id.

    `tailscale switch remove` exits 0 without doing anything on the active
    profile, so move to another saved one first, or log out if it is the only
    one. Returns {"removed": id, "switched_to": id | ""}.
    """
    with _lock:
        accts = accounts(strict=True)
        if _is_adding(accts):
            raise TailscaleError("finish or cancel adding a tailnet first")
        target = next((a for a in accts if a["id"] == account_id), None)
        if target is None:
            raise TailscaleError("unknown tailnet profile")
        switched_to = ""
        if target["active"]:
            other = next((a for a in accts if a["id"] != account_id), None)
            if other is None:
                logout()
                return {"removed": account_id, "switched_to": ""}
            _switch_to(other["id"])
            switched_to = other["id"]
        cp = _run(["switch", "remove", account_id])
        if cp.returncode != 0:
            raise TailscaleError(
                (cp.stderr or cp.stdout or "tailscale switch remove failed").strip())
        _clear_pending()
        return {"removed": account_id, "switched_to": switched_to}


# --- adding a tailnet -------------------------------------------------------
# `tailscale login` moves to a new, unsaved profile at once: the current tailnet
# drops and no saved profile is active until the login completes. _pending
# remembers the tailnet to return to, so an abandoned login can't leave a remote
# node off its VPN. It is only set when there is one to return to.
_lock = threading.RLock()  # serialises the verbs that change the active profile
_pending: dict | None = None  # {"prev": profile id, "timer": threading.Timer}


def _active(accts: list[dict]) -> dict | None:
    return next((a for a in accts if a["active"]), None)


def _is_adding(accts: list[dict]) -> bool:
    return _pending is not None and _active(accts) is None


def _clear_pending() -> None:
    global _pending
    if _pending is not None:
        _pending["timer"].cancel()
        _pending = None


def _set_pending(prev: str, delay: float) -> None:
    global _pending
    _clear_pending()
    entry: dict = {"prev": prev}
    entry["timer"] = threading.Timer(delay, _expire, args=(entry,))
    entry["timer"].daemon = True
    _pending = entry
    entry["timer"].start()


def _expire(entry: dict) -> None:
    """Timer: return to the previous tailnet if the login never completed."""
    with _lock:
        if _pending is not entry:  # superseded while waiting for the lock
            return
        try:
            if _is_adding(accounts(strict=True)):
                _switch_to(entry["prev"])
            _clear_pending()
        except TailscaleError:
            _set_pending(entry["prev"], _REVERT_RETRY)


def add(authkey: str | None = None, login_server: str | None = None) -> dict:
    """Log in to another tailnet, keeping the saved ones.

    With an authkey this joins directly. Without one it returns a browser-login
    link; the login then completes in tailscaled. On failure the previous
    tailnet is restored, and an unfinished login is undone after ADD_TIMEOUT.

    Returns {"connected": bool, "auth_url": str | ""}.
    """
    with _lock:
        accts = accounts(strict=True)
        if _is_adding(accts):
            raise TailscaleError("already adding a tailnet: finish or cancel it first")
        _clear_pending()
        active = _active(accts)
        prev = active["id"] if active else ""
        try:
            result = _login(prev, authkey, login_server)
        except TailscaleError as e:
            if prev:
                try:
                    _switch_to(prev)
                except TailscaleError as e2:
                    _set_pending(prev, _REVERT_RETRY)
                    raise TailscaleError(
                        f"{e} (returning to the previous tailnet failed: {e2})") from e
            raise
        if result["auth_url"] and prev:
            _set_pending(prev, ADD_TIMEOUT)
        return result


def _login(prev: str, authkey: str | None, login_server: str | None) -> dict:
    args = ["login"]
    if login_server:
        args.append(f"--login-server={login_server}")
    if authkey:
        args += [f"--auth-key={authkey}", f"--timeout={_KEY_LOGIN_TIMEOUT}s"]
    else:
        args.append("--timeout=1s")  # don't wait for the browser; see up()

    cp = _run(args)
    if cp.returncode == 0:
        return {"connected": True, "auth_url": ""}
    if authkey:
        # Accepted but not Running yet (slow link, or waiting for admin approval).
        active = _active(accounts())
        if active and active["id"] != prev:
            return {"connected": False, "auth_url": ""}
    else:
        url = _extract_auth_url(cp.stdout + "\n" + cp.stderr) or _wait_auth_url()
        if url:
            return {"connected": False, "auth_url": url}
    raise TailscaleError((cp.stderr or cp.stdout or "tailscale login failed").strip())


def _wait_auth_url() -> str:
    """Poll tailscaled for the login link when it came after the CLI gave up."""
    deadline = time.monotonic() + _URL_WAIT
    while time.monotonic() < deadline:
        url = status()["auth_url"]
        if url:
            return url
        time.sleep(0.5)
    return ""


def cancel_add() -> dict:
    """Abandon an unfinished add and return to the previous tailnet."""
    with _lock:
        if not _is_adding(accounts(strict=True)):
            _clear_pending()
            return {"cancelled": False}
        _switch_to(_pending["prev"])
        _clear_pending()
        return {"cancelled": True}


def _extract_auth_url(text: str) -> str:
    """Pull the https login URL out of `tailscale up` output, if present."""
    for tok in text.split():
        if tok.startswith("https://") and (
            "login" in tok or "/a/" in tok or "controlplane" in tok or "tailscale" in tok
        ):
            return tok.strip().rstrip(".")
    return ""

