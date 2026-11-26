"""Reticulum/LXMF direct-message lane for the nucleus-messaging daemon.

This is the live-stack half of the Reticulum messaging feature (the pure wire
format + contact helpers live in ``rns_proto.py``; the persistent contact book in
``rns_contacts.py``). It is imported and started by ``service.py`` ONLY when
``messaging.rns.enabled`` is set, so nodes with the lane off never pay the
~27 MB cost of loading the RNS/LXMF libraries.

Discovery is contact-based, not announce-based
----------------------------------------------
There is no custom flooded ``nucleus.node`` announce any more. A node is
reachable once its contact card (lxmf.delivery address + identity public key) has
been imported into the ContactStore — over the WiFi mesh, by pasting a link, or
by scanning a QR. On ``start`` every stored contact's public key is loaded into
RNS (``Identity.remember``/``recall``) so we can send to it with no path-table or
announce dependency; if a path isn't cached yet LXMF requests it and retries.
The only announce we ever emit is the standard ``lxmf.delivery`` one, and only
when asked — manually via ``announce()`` (operator button / on send) or, in
``auto`` mode, on a timer.

Hard rule — never start a second Reticulum stack
------------------------------------------------
rnsd already runs as the shared transport instance on this node. This lane is a
*client* of it: it calls ``RNS.Reticulum()`` which, when a shared instance is
up, attaches over the local control socket and opens no interfaces of its own.
To make sure we never accidentally become the instance (RNS silently promotes
the first caller to the shared instance and opens every configured interface if
rnsd is down), ``start`` first probes rnsd via ``nucleusd.reticulum`` and refuses
to initialise if it is not reachable — the caller retries later.

Identity
--------
A single NODE identity persisted at ``/var/lib/nucleus/rns/identity`` (created
once, 0600). It is not tied to any phone/user. The lxmf.delivery destination and
this node's own shareable contact card are derived from it.
"""

from __future__ import annotations

import contextlib
import os
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from .. import reticulum as reti
from . import rns_proto as proto

# Node identity + LXMF router storage live under the daemon's StateDirectory.
RNS_STATE_DIR = Path(os.environ.get("NUCLEUS_RNS_DIR", "/var/lib/nucleus/rns"))
IDENTITY_PATH = RNS_STATE_DIR / "identity"
LXMF_STORAGE = RNS_STATE_DIR / "lxmf"

# Cap on the in-memory heard-announces buffer. Oldest entry (by last_heard) is
# evicted past this so a chatty network can't grow it without bound.
HEARD_MAX = 64

# How long send() waits for rnsd to copy a path it already holds into this
# process's own (client-side) RNS path table. rnsd answers a local client's path
# request from its table over the local socket only; measured live at ~0.3 s.
LOCAL_PATH_WAIT_SECS = 3.0

# Manual-announce radios (access_point mode in reticulum-config.j2, so rnsd
# never announces on them by itself): UI key -> rnsd interface name. The names
# must match the [[...]] section names in the template (pinned by tests).
ANNOUNCE_IFACES = {"rnode": "RNode LoRa", "modem73": "MODEM73 Soundmodem"}

# How often the lane refreshes rnsd's path entry for our own lxmf.delivery
# destination (see _path_keepalive_loop). Local-socket only, nothing on air, so
# short enough to recover quickly after an rnsd restart wipes the entry.
PATH_KEEPALIVE_SECS = 600

# How long announce_on() waits after our announce for rnsd to store it before
# asking the control plugin to re-send it (local socket round trip ~0.3 s).
ANNOUNCE_ON_WAIT_SECS = 1.0


def log(msg: str) -> None:
    print(f"[messaging.rns] {msg}", flush=True)


@contextlib.contextmanager
def _signals_noop_off_main_thread():
    """Neutralise signal.signal() while not on the main thread.

    Both RNS.Reticulum and LXMF.LXMRouter unconditionally register SIGINT/SIGTERM
    handlers in __init__, which raises "signal only works in main thread" when we
    build them from the daemon's background setup thread. Those handlers only
    drive a standalone instance's own shutdown — we attach as a shared-instance
    client, so skipping them is safe. On the main thread we leave signals alone.
    """
    import signal
    import threading as _t
    if _t.current_thread() is _t.main_thread():
        yield
        return
    real = signal.signal
    signal.signal = lambda *a, **k: None
    try:
        yield
    finally:
        signal.signal = real


def rnsd_available() -> bool:
    """True if the rnsd shared instance answers on its control socket.

    Guard against ever promoting ourselves to the shared instance: we only call
    RNS.Reticulum() once this returns True. Any RPC/socket error -> False.
    """
    try:
        reti._rpc({"get": "interface_stats"}, timeout=2.0)
        return True
    except reti.ReticulumError:
        return False
    except Exception:
        return False


class RnsLane:
    """Owns the RNS instance handle, the node identity and the LXMF router.

    ``on_message(peer_hash, text, ts, pubkey)`` is called for each inbound LXMF
    message (``pubkey`` is the sender's hex public key when known, else None, so
    the service can auto-add the sender as a contact). ``contacts`` is the
    persistent ``ContactStore`` whose keyed entries are loaded into RNS on start.
    The RNS/LXMF imports happen in ``start`` so merely constructing the lane
    (e.g. in a test) pulls in nothing.
    """

    def __init__(self, display_name: str,
                 node_id: Optional[int] = None,
                 announce_mode: str = "auto",
                 announce_interval_secs: int = 1800,
                 propagation_node: bool = False,
                 contacts=None,
                 on_message: Optional[Callable[..., None]] = None,
                 on_state: Optional[Callable[[str, str], None]] = None):
        self.display_name = display_name
        self.node_id = node_id
        self.announce_mode = announce_mode
        self.announce_interval = announce_interval_secs
        self.propagation_node = propagation_node
        self.contacts = contacts
        self.on_message = on_message
        # on_state(msg_id_hex, state) fires when LXMF reports an outbound
        # message delivered (receiver's proof arrived) or failed.
        self.on_state = on_state

        self._rns = None
        self._identity = None
        self._router = None
        self._delivery = None            # our lxmf.delivery destination
        self._delivery_hash: Optional[bytes] = None
        self._pubkey: Optional[bytes] = None   # our identity public key (for the card)
        self._stop = threading.Event()
        self._announce_thread: Optional[threading.Thread] = None
        self._keepalive_thread: Optional[threading.Thread] = None
        self._started = False
        # In-memory buffer of lxmf.delivery announces heard on any interface.
        # Discovery stays out-of-band/contact-based; this only lets the operator
        # *see* the announces peers send (incl. manual ones) and promote or
        # dismiss them. Not persisted — cleared on restart, re-heard on re-announce.
        self._heard: dict[str, dict] = {}
        self._heard_lock = threading.Lock()
        self._announce_handler = None

    # ── identity ────────────────────────────────────────────────
    def _load_or_create_identity(self):
        import RNS
        RNS_STATE_DIR.mkdir(parents=True, exist_ok=True)
        if IDENTITY_PATH.exists():
            ident = RNS.Identity.from_file(str(IDENTITY_PATH))
            if ident is not None:
                return ident
            log(f"identity at {IDENTITY_PATH} unreadable; regenerating")
        ident = RNS.Identity()
        ident.to_file(str(IDENTITY_PATH))
        try:
            os.chmod(IDENTITY_PATH, 0o600)
        except OSError:
            pass
        log(f"created new node identity at {IDENTITY_PATH}")
        return ident

    # ── lifecycle ───────────────────────────────────────────────
    def start(self) -> bool:
        """Attach to rnsd and bring up LXMF. Returns False if rnsd is down.

        Safe to call repeatedly: no-op once started. On a False return the
        service should retry later (rnsd may still be starting).
        """
        if self._started:
            return True
        if not rnsd_available():
            log("rnsd shared instance not reachable; deferring (will retry)")
            return False

        import RNS
        import LXMF

        # require_shared_instance=True: hard-fail rather than silently become the
        # instance ourselves if rnsd vanished between the probe and now. The
        # signal-neutralising context lets this run from the background setup
        # thread (see _signals_noop_off_main_thread).
        self._identity = self._load_or_create_identity()
        LXMF_STORAGE.mkdir(parents=True, exist_ok=True)
        with _signals_noop_off_main_thread():
            self._rns = RNS.Reticulum(require_shared_instance=True)
            self._router = LXMF.LXMRouter(
                identity=self._identity,
                storagepath=str(LXMF_STORAGE),
                autopeer=True,
            )
        self._router.register_delivery_callback(self._on_lxmf)
        self._delivery = self._router.register_delivery_identity(
            self._identity, display_name=self.display_name
        )
        self._delivery_hash = self._delivery.hash
        self._pubkey = self._identity.get_public_key()

        # Listen for lxmf.delivery announces so the operator can see what the
        # network advertises (incl. manual announces) and promote/dismiss them.
        # Receive-only: registering a handler emits nothing.
        self._announce_handler = _LxmfAnnounceHandler(self)
        RNS.Transport.register_announce_handler(self._announce_handler)

        if self.propagation_node:
            try:
                self._router.enable_propagation()
                log("LXMF propagation node enabled")
            except Exception as e:
                log(f"could not enable propagation node: {e}")

        # Load every stored contact's public key into RNS so we can address them
        # with no announce/path dependency (replaces the old announce handler).
        self._preload_contacts()

        self._started = True
        # Both modes: keep rnsd holding a path for our own destination so it
        # can answer peers' path requests (see _path_keepalive_loop).
        self._keepalive_thread = threading.Thread(target=self._path_keepalive_loop, daemon=True)
        self._keepalive_thread.start()
        # Announce timer in auto mode (the default). In manual mode nothing is
        # broadcast until announce() is called explicitly. Either way rnsd keeps
        # these off the access_point radios (RNode/modem73).
        if self.announce_mode == "auto":
            self._announce_thread = threading.Thread(target=self._announce_loop, daemon=True)
            self._announce_thread.start()
        log(f"lane up; lxmf.delivery={RNS.prettyhexrep(self._delivery_hash)} "
            f"display={self.display_name!r} announce_mode={self.announce_mode}")
        return True

    def stop(self) -> None:
        self._stop.set()

    @property
    def started(self) -> bool:
        return self._started

    def set_display_name(self, name: str) -> None:
        """Change the LXMF display name carried in our announces and card.

        LXMF builds announce app_data from ``delivery_destination.display_name``
        at announce time, so updating it here takes effect on the next announce
        with no re-registration. Emits nothing.
        """
        self.display_name = name
        if self._delivery is not None:
            self._delivery.display_name = name

    @property
    def delivery_hash_hex(self) -> Optional[str]:
        if self._delivery_hash is None:
            return None
        return self._delivery_hash.hex()

    @property
    def pubkey_hex(self) -> Optional[str]:
        if self._pubkey is None:
            return None
        return self._pubkey.hex()

    def card(self) -> Optional[dict]:
        """This node's shareable contact card (None until the lane is up).

        The card is everything a peer needs to message us: our lxmf.delivery
        address and identity public key (plus a display name/id). Peers import it
        over the mesh, as a pasted link, or via QR — no announce involved.
        """
        if not (self._delivery_hash and self._pubkey):
            return None
        return {
            "v": proto.CARD_VERSION,
            "name": self.display_name,
            "id": self.node_id,
            "lxmf_hash": self._delivery_hash.hex(),
            "pubkey": self._pubkey.hex(),
        }

    # ── contact preload (replaces the announce handler) ──────────
    def _preload_contacts(self) -> None:
        """Teach RNS every known contact's identity so sends resolve offline.

        As a shared-instance client RNS does not persist learned identities for
        us, so each start we re-register every stored contact's public key with
        ``Identity.remember`` (keyed by its lxmf.delivery hash). After this,
        ``Identity.recall`` returns a usable identity for those peers with no
        announce ever heard — a path request fills in routing on first send.
        """
        if self.contacts is None:
            return
        n = 0
        for c in self.contacts.with_keys():
            if self.remember_contact(c.get("lxmf_hash", ""), c.get("pubkey", "")):
                n += 1
        if n:
            log(f"preloaded {n} contact identit{'y' if n == 1 else 'ies'} into RNS")

    def remember_contact(self, lxmf_hash_hex: str, pubkey_hex: str) -> bool:
        """Register one contact's public key against its lxmf.delivery hash.

        Returns True on success. Safe to call after start for a freshly imported
        contact so it is immediately messageable without a restart.
        """
        import RNS
        try:
            dest_hash = bytes.fromhex(lxmf_hash_hex)
            pub = bytes.fromhex(pubkey_hex)
        except (ValueError, TypeError):
            return False
        try:
            # packet_hash is only used for dedup/age bookkeeping; a hash of the
            # key is a stable, collision-free stand-in since we have no packet.
            RNS.Identity.remember(proto._sha256(pub), dest_hash, pub, app_data=None)
            return True
        except Exception as e:
            log(f"could not remember contact {lxmf_hash_hex[:8]}: {e}")
            return False

    def recall_contact(self, dest_hash_hex: str) -> Optional[dict]:
        """Recall a peer's public key + announced display name from RNS, if known.

        After a path request the shared instance usually holds the peer's identity
        and its latest ``lxmf.delivery`` announce app_data. We read both locally —
        this emits nothing — so the service can persist the key (reply-ready across
        restarts) and a human-readable name. Returns ``{"pubkey","announced_name"}``
        or None if RNS has nothing for this hash yet.
        """
        if not self._started:
            return None
        import RNS
        import LXMF
        try:
            dest_hash = bytes.fromhex(dest_hash_hex)
        except (ValueError, TypeError):
            return None
        try:
            ident = RNS.Identity.recall(dest_hash)
        except Exception:
            ident = None
        if ident is None:
            return None
        name = ""
        try:
            app_data = RNS.Identity.recall_app_data(dest_hash)
            if app_data:
                name = LXMF.display_name_from_app_data(app_data) or ""
        except Exception:
            name = ""
        return {"pubkey": ident.get_public_key().hex(), "announced_name": name}

    # ── announce (lxmf.delivery only, on demand) ─────────────────
    def announce(self) -> bool:
        """Announce our lxmf.delivery destination once. Returns True if emitted.

        Called by the operator "Announce" button and (auto mode only) on the
        interval timer. A send never announces implicitly — under LPI nothing is
        emitted unless the operator asks. There is no custom node announce.
        """
        if not self._started:
            return False
        try:
            self._router.announce(self._delivery_hash)
            return True
        except Exception as e:
            log(f"lxmf.delivery announce error: {e}")
            return False

    def announce_on(self, iface: str) -> dict:
        """Announce lxmf.delivery, then push it out on one access_point radio.

        RNode / modem73 run in access_point mode, so rnsd never broadcasts
        announces on them. This does a normal announce (wifi/eth/halow), waits
        for rnsd to store it, then asks rnsd's Nucleus Control plugin to re-send
        that stored announce on the chosen radio only.
        """
        name = ANNOUNCE_IFACES.get(iface)
        if name is None:
            return {"ok": False, "error": f"unknown interface {iface!r}"}
        if not self._started:
            return {"ok": False, "error": "rns lane not started"}
        if not self.announce():
            return {"ok": False, "error": "announce failed"}
        time.sleep(ANNOUNCE_ON_WAIT_SECS)
        try:
            res = reti.announce_on(name, self._delivery_hash.hex())
        except reti.ReticulumError as e:
            return {"ok": False, "error": str(e)}
        if not res.get("ok"):
            return {"ok": False, "error": res.get("error", "announce failed")}
        return {"ok": True, "interface": iface}

    # ── path discovery (explicit, operator-driven) ──────────────
    def request_path(self, dest_hash_hex: str) -> dict:
        """Emit ONE path request for a contact's lxmf.delivery hash (hex).

        This is the only way the operator makes a contact reachable with
        announces off: the request is carried over every RNS interface and any
        node that knows a path answers with a path-response announce. Sends
        nothing else and does not retry. Returns the post-request path_info.

        rnsd's stored path (if any) is dropped FIRST. Otherwise rnsd answers the
        request from its own cached announce and the request never reaches the
        network, so a stale or dead path would be reported as current. Dropping
        forces a real round-trip: the row then shows the fresh path, or 'no
        path' if the contact is unreachable — the truth either way. A failed
        drop (e.g. rnsd socket hiccup) is non-fatal; we still send the request.
        """
        if not self._started:
            return {"ok": False, "error": "rns lane not started"}
        import RNS
        try:
            dest_hash = bytes.fromhex(dest_hash_hex)
        except (ValueError, TypeError):
            return {"ok": False, "error": "bad destination hash"}
        try:
            reti.drop_path(dest_hash_hex)
        except reti.ReticulumError as e:
            log(f"path drop before request failed (continuing): {e}")
        # Wait a full 2 s after dropping so rnsd has culled the stale entry
        # before we request. Otherwise rnsd still sees the dropped-but-not-yet-
        # removed entry and answers our local request from its cached announce,
        # so the request never reaches the network.
        time.sleep(2)
        try:
            RNS.Transport.request_path(dest_hash)
        except Exception as e:
            return {"ok": False, "error": f"path request failed: {e}"}
        return {"ok": True, "requested": True, "path": self.path_info(dest_hash_hex)}

    def path_info(self, dest_hash_hex: str) -> dict:
        """Read-only path-table state for a contact. Emits nothing.

        Returns ``{known, hops, interface, updated}``. The interface is the
        ACTUAL Reticulum interface the path response came in on (e.g.
        ``AutoInterfacePeer[wlan1/…]``, ``TCPInterface[Entry Node/…]``,
        ``RNodeInterface[…]``), read from rnsd's own path table over its RPC
        control socket — not the lane's client-side table, where every path is
        just ``LocalInterface[rns/default]``. All None when no path is known.
        """
        unknown = {"known": False, "hops": None, "interface": None, "updated": None}
        if not self._started:
            return unknown
        try:
            bytes.fromhex(dest_hash_hex)
        except (ValueError, TypeError):
            return unknown
        # Ask rnsd (the shared transport instance) for its path table. It is the
        # only place that knows which real interface a path was learned on; the
        # client-side RNS.Transport table in this process collapses everything to
        # the local shared-instance socket.
        try:
            entry = self._rnsd_path(dest_hash_hex)
        except reti.ReticulumError:
            return unknown
        if entry is None:
            return unknown
        return {"known": True, "hops": entry.get("hops"),
                "interface": entry.get("interface"),
                "updated": entry.get("timestamp")}

    @staticmethod
    def _rnsd_path(dest_hash_hex: str) -> Optional[dict]:
        """rnsd's path-table entry for a destination, or None. Emits nothing.

        rnsd's table is the authoritative one: it holds every path the node has
        learned and survives restarts. Raises ReticulumError if rnsd's control
        socket is unreachable.
        """
        return next((e for e in reti.path_table() if e.get("hash") == dest_hash_hex), None)

    def refresh_local_path(self) -> bool:
        """Register our lxmf.delivery path with rnsd. Emits nothing on air.

        rnsd only relays a local client's path-request answer back to the
        network if, when the request arrived, its path table already held an
        entry for that destination (RNS Transport.path_request /
        pending_local_path_requests). That entry is created by our announces and
        expires after a week — or immediately on an rnsd restart — so with
        manual announces it goes stale and peers' path requests go unanswered.

        A path-response announce sent from a local client is stored by rnsd but
        never rebroadcast (rnsd skips retransmission for context PATH_RESPONSE),
        so this keeps the entry live without breaking manual/LPI mode.
        """
        if not self._started:
            return False
        try:
            self._delivery.announce(path_response=True)
            return True
        except Exception as e:
            log(f"local path refresh error: {e}")
            return False

    def _path_keepalive_loop(self) -> None:
        # Both modes. First refresh right away, then on the interval.
        while not self._stop.is_set():
            self.refresh_local_path()
            self._stop.wait(PATH_KEEPALIVE_SECS)

    def _announce_loop(self) -> None:
        # Auto mode only. First announce shortly after start, then on the interval.
        time.sleep(5)
        while not self._stop.is_set():
            self.announce()
            self._stop.wait(self.announce_interval)

    # ── inbound LXMF ─────────────────────────────────────────────
    def _on_lxmf(self, message) -> None:
        try:
            text = message.content.decode("utf-8", "ignore") if message.content else ""
            src = message.source_hash
            peer_hex = src.hex() if src else "?"
            ts = getattr(message, "timestamp", None) or time.time()
        except Exception as e:
            log(f"inbound LXMF parse error: {e}")
            return
        # Capture the sender's public key when the message carried a validated
        # source identity (or RNS already knows it), so the service can auto-add
        # the sender as a fully-usable contact for replies.
        pubkey_hex = self._sender_pubkey(src)
        if self.on_message and text:
            self.on_message(peer_hex, text, float(ts), pubkey_hex)

    def _sender_pubkey(self, src_hash) -> Optional[str]:
        """Best-effort hex public key for an inbound sender, or None."""
        if not src_hash:
            return None
        import RNS
        try:
            ident = RNS.Identity.recall(src_hash)
            if ident is not None:
                return ident.get_public_key().hex()
        except Exception:
            pass
        return None

    # ── heard announces (receive-only discovery aid) ─────────────
    def _record_heard(self, dest_hash: bytes, announced_identity,
                      app_data) -> None:
        """Record one heard lxmf.delivery announce into the in-memory buffer.

        Called from the announce handler. Pure bookkeeping — transmits nothing.
        A repeat announce for the same hash bumps ``count``/``last_heard`` rather
        than adding a row; past ``HEARD_MAX`` the oldest entry is evicted.
        """
        try:
            lxmf_hash = dest_hash.hex()
        except Exception:
            return
        import LXMF
        name = ""
        try:
            if app_data:
                name = LXMF.display_name_from_app_data(app_data) or ""
        except Exception:
            name = ""
        pubkey = ""
        try:
            if announced_identity is not None:
                pubkey = announced_identity.get_public_key().hex()
        except Exception:
            pubkey = ""
        now = time.time()
        with self._heard_lock:
            existing = self._heard.get(lxmf_hash)
            if existing:
                existing["last_heard"] = now
                existing["count"] = existing.get("count", 1) + 1
                if name:
                    existing["announced_name"] = name
                if pubkey:
                    existing["pubkey"] = pubkey
            else:
                self._heard[lxmf_hash] = {
                    "lxmf_hash": lxmf_hash,
                    "announced_name": name,
                    "pubkey": pubkey,
                    "first_heard": now,
                    "last_heard": now,
                    "count": 1,
                }
                if len(self._heard) > HEARD_MAX:
                    oldest = min(self._heard.values(),
                                 key=lambda e: e.get("last_heard", 0))
                    self._heard.pop(oldest["lxmf_hash"], None)
        # Backfill a known contact's name/key from this announce/path-response
        # (e.g. a contact auto-added from an inbound message before any name was
        # known). set_key only fills empty fields and never touches the nickname.
        if self.contacts is not None and pubkey and self.contacts.get(lxmf_hash):
            self.contacts.set_key(lxmf_hash, pubkey, name)

    def heard_announces(self) -> list[dict]:
        """Heard lxmf.delivery announces, newest first. Reads only; emits nothing."""
        with self._heard_lock:
            items = [dict(e) for e in self._heard.values()]
        items.sort(key=lambda e: e.get("last_heard", 0), reverse=True)
        return items

    def forget_heard(self, dest_hash_hex: str) -> bool:
        """Drop one heard entry (operator dismiss). True if it existed."""
        key = str(dest_hash_hex or "").strip().lower()
        with self._heard_lock:
            return self._heard.pop(key, None) is not None

    # ── outbound LXMF ────────────────────────────────────────────
    def send(self, dest_hash_hex: str, text: str) -> dict:
        """Send a direct LXMF message to a node's lxmf.delivery hash (hex).

        Returns ``{"ok": True, "state": "..."}`` once handed to the router, or
        ``{"ok": False, "error": ...}``. Path resolution/delivery happen async in
        the router; delivery/failure is reflected later via LXMF state.
        """
        if not self._started:
            return {"ok": False, "error": "rns lane not started"}
        text = (text or "").strip()
        if not text:
            return {"ok": False, "error": "empty message"}
        import RNS
        import LXMF
        try:
            dest_hash = bytes.fromhex(dest_hash_hex)
        except ValueError:
            return {"ok": False, "error": "bad destination hash"}

        # The recipient identity is needed to build an outbound destination. For
        # an imported contact it was loaded by _preload_contacts/remember_contact,
        # so recall() returns it even though we've never heard an announce. If it
        # is genuinely unknown (no contact), bail — we do NOT request a path here.
        recipient_identity = RNS.Identity.recall(dest_hash)
        if recipient_identity is None:
            return {"ok": False, "error": "unknown contact; no key on file — import its card"}

        # LPI: sending must never emit radio traffic the operator did not ask for.
        # A send neither announces us nor requests a path from the network. If
        # rnsd has no path we refuse; the operator requests one explicitly first
        # (request_path / the button).
        #
        # The check reads rnsd's table, the same one the path display shows.
        # This process's own RNS path table is separate: it is in-memory only and
        # starts empty on every restart, so checking it refused sends while rnsd
        # still held a valid path.
        try:
            rnsd_has_path = self._rnsd_path(dest_hash_hex) is not None
        except reti.ReticulumError as e:
            return {"ok": False, "error": f"rnsd unreachable: {e}"}
        if not rnsd_has_path:
            return {"ok": False, "error": "no path to contact — request a path first"}

        # LXMF sends through this process's table. If our copy is missing (e.g.
        # after a restart), ask rnsd for it: rnsd answers a local client from its
        # own table over the local socket, so nothing goes on the radio. Never
        # hand off without it, or LXMF would request the path itself.
        if not RNS.Transport.has_path(dest_hash):
            RNS.Transport.request_path(dest_hash)
            deadline = time.time() + LOCAL_PATH_WAIT_SECS
            while not RNS.Transport.has_path(dest_hash) and time.time() < deadline:
                time.sleep(0.05)
            if not RNS.Transport.has_path(dest_hash):
                return {"ok": False, "error": "rnsd did not hand over its path — try again"}

        dest = RNS.Destination(
            recipient_identity, RNS.Destination.OUT, RNS.Destination.SINGLE,
            proto.LXMF_APP_NAME, proto.LXMF_DELIVERY_ASPECT,
        )
        lxm = LXMF.LXMessage(
            dest, self._delivery, text,
            desired_method=LXMF.LXMessage.DIRECT,
        )
        # The receiver's LXMF proves every message it accepts; LXMF then marks
        # ours DELIVERED and calls the delivery callback. It calls the failed
        # callback when delivery is given up, rejected or cancelled. Register
        # both before handing off so no report can be missed.
        lxm.register_delivery_callback(self._on_lxm_delivered)
        lxm.register_failed_callback(self._on_lxm_failed)
        try:
            self._router.handle_outbound(lxm)
        except Exception as e:
            return {"ok": False, "error": f"send failed: {e}"}
        # handle_outbound packs the message, which sets its LXMF hash (the ID
        # the callbacks report back with).
        msg_id = lxm.hash.hex() if getattr(lxm, "hash", None) else None
        return {"ok": True, "state": "outbound", "msg_id": msg_id}

    def _on_lxm_delivered(self, lxm) -> None:
        import LXMF
        # The same callback also fires for "sent to propagation node"; only a
        # DELIVERED state means the recipient itself proved receipt.
        state = "delivered" if lxm.state == LXMF.LXMessage.DELIVERED else "sent"
        self._emit_state(lxm, state)

    def _on_lxm_failed(self, lxm) -> None:
        self._emit_state(lxm, "failed")

    def _emit_state(self, lxm, state: str) -> None:
        if not (self.on_state and getattr(lxm, "hash", None)):
            return
        try:
            self.on_state(lxm.hash.hex(), state)
        except Exception as e:
            log(f"outbound state callback error: {e}")


class _LxmfAnnounceHandler:
    """RNS announce handler, filtered to the lxmf.delivery aspect.

    RNS calls ``received_announce`` for every announce whose aspect matches
    ``aspect_filter``. We only record it into the lane's heard-buffer — no reply,
    no contact mutation, no transmission. ``aspect_filter`` must match the LXMF
    delivery aspect ("lxmf.delivery") so we see peers' messaging announces.
    """

    aspect_filter = "lxmf.delivery"
    # Ask RNS to hand us the announced identity instance too (3-arg callback).
    receive_path_responses = False

    def __init__(self, lane: "RnsLane"):
        self._lane = lane

    def received_announce(self, destination_hash, announced_identity, app_data):
        try:
            self._lane._record_heard(destination_hash, announced_identity, app_data)
        except Exception as e:
            log(f"heard-announce record error: {e}")
