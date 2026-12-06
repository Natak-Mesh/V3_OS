"""Captive-portal landing-page choice hand-off (ap.portal).

Android's built-in sign-in window (a WebView, no mic) can't open the UI in the
normal browser directly. Its "Continue anyway via browser" link always reopens
the portal URL (the landing page), never the button's target. So the WebView
records the tapped button here, keyed by the phone's IP, and the landing page in
the normal browser takes it once and jumps straight to that target.

In memory only: a pending choice is a transient hand-off, not config.
"""

from __future__ import annotations

import threading

TARGETS = ("ui", "web")

_lock = threading.Lock()
_pending: dict[str, str] = {}


def set_choice(client_ip: str, target: str) -> None:
    """Record the button `client_ip` tapped in the sign-in window."""
    if target not in TARGETS:
        raise ValueError(f"unknown portal target: {target}")
    with _lock:
        _pending[client_ip] = target


def take_choice(client_ip: str) -> str | None:
    """Return and clear `client_ip`'s pending choice (single use), or None."""
    with _lock:
        return _pending.pop(client_ip, None)
