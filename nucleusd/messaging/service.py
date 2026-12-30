#!/usr/bin/env python3
"""nucleus-messaging — text messaging over WiFi + LoRa into one store.

Single daemon per node. Owns ONE MessageStore; two transports deliver into it
and one send path fans out to both:

    WiFi UDP mcast ─┐
                    ├─► MessageStore (dedupe) ─► control socket ─► FastAPI/UI
    LoRa (portnum 1)┘         ▲
     via cot_bridge relay     │
                              └─ send(text): fan out to BOTH transports

- WiFi transport: UDP multicast on the wlan1 802.11s mesh. The wire frame is a
  tiny JSON line {sender, text, ts}; only Nucleus nodes speak it.
- LoRa transport: standard Meshtastic TEXT_MESSAGE_APP via the CoT bridge's
  localhost UDP relay (bridge owns the radio). Plain Meshtastic radios on the
  same channel interoperate — their messages arrive here via the same relay.

Control socket (UDP 127.0.0.1:5562, one JSON request per datagram, JSON reply):
    {"cmd":"send","text":"..."}          -> {"ok":true,"id":"..."}
    {"cmd":"history","since":<epoch>}    -> {"ok":true,"messages":[...]}
    {"cmd":"status"}                     -> {"ok":true,...}

Config comes from /etc/nucleus/config.yaml (messaging.* + node identity).
Run via nucleus-messaging.service. See docs/manual/messaging-internals.md.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time

from .store import MessageStore

CONFIG_PATH = os.environ.get("NUCLEUS_CONFIG", "/etc/nucleus/config.yaml")

# CoT-bridge LoRa text relay endpoints (must match cot_bridge.py).
LORA_TX_ADDR = ("127.0.0.1", 5560)   # us -> bridge -> LoRa TX
LORA_RX_ADDR = ("127.0.0.1", 5561)   # bridge -> us (we bind here)

CONTROL_ADDR = ("127.0.0.1", 5562)   # API/CLI -> us (we bind here)

MCAST_IF = "wlan1"                    # WiFi transport egresses the mesh iface
# Mesh transport interfaces the WiFi lane fans out over. wlan1 is always present;
# halow0 is appended when HaLow is enabled (schema NucleusConfig.mesh_ifaces).
# A re-check loop re-joins/re-pins as interfaces come and go (halow0 is
# device-started, so it may appear after this daemon). Default keeps MCAST_IF for
# back-compat / off-box tests.
MESH_IFACES = [MCAST_IF]
IFACE_RECHECK_SECS = 5               # re-pin TX / re-join RX as ifaces appear
# WiFi+LoRa history: /run (RAM) -> cleared on every boot (RuntimeDirectory= in
# nucleus-messaging.service).
PERSIST_PATH = "/run/nucleus-messaging/messages.jsonl"
RNS_PERSIST_PATH = "/var/lib/nucleus/rns_messages.jsonl"
RNS_CONTACTS_PATH = "/var/lib/nucleus/rns/contacts.json"
RNS_RETRY_SECS = 30                   # retry attaching to rnsd while it's down


def log(msg: str) -> None:
    print(f"[messaging] {msg}", flush=True)


def iface_ipv4(ifname: str) -> str | None:
    """Return the primary IPv4 address of ``ifname``, or None if unavailable.

    Used to scope multicast TX/join to the mesh interface without needing
    CAP_NET_RAW (SO_BINDTODEVICE requires it; IP_MULTICAST_IF / the join's
    interface address do not, so this works for the unprivileged daemon).
    """
    import fcntl
    import struct
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        packed = struct.pack("256s", ifname.encode("utf-8")[:15])
        return socket.inet_ntoa(fcntl.ioctl(s.fileno(), 0x8915, packed)[20:24])
    except OSError:
        return None
    finally:
        s.close()


def load_config() -> dict:
    """Load messaging.* + derived identity via the validated schema.

    Goes through ``nucleusd.config.load`` (not a bespoke YAML read) so this
    daemon shares the single config contract and derived values — per the repo
    rule that new code loads config through ``config.load()``. The returned flat
    dict keeps the shape the rest of the service already consumes; the validated
    model is stashed under ``_cfg`` so the RNS lane can derive its announce
    app_data (node id/host/IPs/version/caps) from the same source of truth.

    Falls back to safe defaults only if the config is unreadable/invalid, so the
    daemon still starts (WiFi lane) on a half-provisioned node.
    """
    defaults = {
        "enabled": True,
        "wifi_group": "239.10.10.60",
        "wifi_port": 17020,
        "lora": True,
        "dedupe_window_secs": 60,
        "history_limit": 500,
        "node_id": 0,
        "sender": socket.gethostname().split(".")[0],
        "mesh_ttl": 8,
        "rns_enabled": False,
        "rns_announce_mode": "auto",
        "rns_announce_interval_secs": 1800,
        "rns_propagation_node": False,
        "mesh_ifaces": list(MESH_IFACES),
        "_cfg": None,
    }
    try:
        from .. import config as cfgmod
        cfg = cfgmod.load()
    except Exception as e:
        log(f"config load error ({e}); using defaults")
        return defaults

    m = cfg.messaging
    out = dict(defaults)
    out.update({
        "enabled": m.enabled,
        "wifi_group": m.wifi_group,
        "wifi_port": m.wifi_port,
        "lora": m.lora,
        "dedupe_window_secs": m.dedupe_window_secs,
        "history_limit": m.history_limit,
        "node_id": cfg.node.id,
        "sender": cfg.messaging_name,
        "mesh_ttl": cfg.mesh.mesh_802_ttl,
        "rns_enabled": m.rns.enabled,
        "rns_announce_mode": m.rns.announce_mode,
        "rns_announce_interval_secs": m.rns.announce_interval_secs,
        "rns_propagation_node": m.rns.propagation_node,
        "mesh_ifaces": cfg.mesh_ifaces,
        "atak_notify": m.atak_notify.enabled,
        "br_lan_ip": cfg.br_lan_ip,
        "br_lan_subnet": cfg.br_lan_subnet,
        "_cfg": cfg,
    })
    return out


def build_atak_notifier(cfg: dict):
    """AtakNotifier from load_config() output, or None when off/unconfigured."""
    model = cfg.get("_cfg")
    if not cfg.get("atak_notify") or model is None:
        return None
    from .atak_notify import AtakNotifier
    a = model.messaging.atak_notify
    return AtakNotifier(
        node_id=int(cfg["node_id"]),
        callsign=model.atak_notify_callsign,
        br_lan_ip=cfg["br_lan_ip"],
        br_lan_subnet=cfg["br_lan_subnet"],
        link_loss=a.link_loss,
        link_ifaces=list(a.link_ifaces),
        link_hold_secs=a.link_hold_secs,
        rns_message=a.rns_message,
        device_stale_secs=a.device_stale_secs,
    )


class MessagingService:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.sender = cfg["sender"]
        self.store = MessageStore(
            dedupe_window_secs=cfg["dedupe_window_secs"],
            history_limit=cfg["history_limit"],
            persist_path=PERSIST_PATH,
        )
        self.wifi_group = cfg["wifi_group"]
        self.wifi_port = int(cfg["wifi_port"])
        self.lora_enabled = bool(cfg["lora"])
        # Mesh interfaces the WiFi lane fans out over (wlan1 [+ halow0]). One TX
        # socket is pinned per interface and the RX socket joins the group on each;
        # a recheck loop keeps both in step as interfaces appear/vanish.
        self.mesh_ifaces = list(cfg.get("mesh_ifaces") or MESH_IFACES)
        self._wifi_tx = None                 # kept: first/primary TX sock (tests)
        self._wifi_tx_socks: dict = {}       # iface -> pinned TX socket
        self._wifi_rx_sock = None            # the single joined RX socket
        self._wifi_joined: set = set()       # ifaces whose RX join succeeded
        self._lora_tx = None
        self._notify_tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        # Local push subscribers (API WS bridges): addr -> expiry epoch.
        self._subs: dict = {}
        self._subs_lock = threading.Lock()
        self._stop = threading.Event()

        # ── Reticulum/LXMF direct-message lane (optional) ────────────
        # Off unless messaging.rns.enabled. Built lazily in run() so the
        # RNS/LXMF libraries are never imported on nodes with the lane off.
        self.rns_enabled = bool(cfg.get("rns_enabled", False))
        self._rns_lane = None
        self._rns_store = None
        self._rns_contacts = None
        # Outbound delivery reports: lock serialises send+store against the
        # LXMF callback thread; early_state parks a report that arrives before
        # its message is stored (msg_id -> state).
        self._rns_state_lock = threading.Lock()
        self._rns_early_state: dict[str, str] = {}
        # Node notifications -> local ATAK device (direct GeoChat, unicast only).
        self._atak = build_atak_notifier(cfg)
        if self.rns_enabled:
            from .rns_store import ConversationStore
            from .rns_contacts import ContactStore
            self._rns_store = ConversationStore(
                history_limit=cfg["history_limit"],
                persist_path=RNS_PERSIST_PATH,
            )
            # Persistent contact book (replaces the old announce-driven peer
            # table). Loaded here so imports work even before the lane attaches.
            self._rns_contacts = ContactStore(persist_path=RNS_CONTACTS_PATH)
            # History of removed contacts is not kept (older builds left it behind).
            self._rns_store.prune(c["lxmf_hash"] for c in self._rns_contacts.as_list())

    # ── local push subscribers (for live UI over WS) ────────────
    SUB_TTL = 20.0  # a subscriber must re-subscribe within this window

    def _subscribe(self, addr) -> None:
        with self._subs_lock:
            self._subs[addr] = time.time() + self.SUB_TTL

    def _notify(self, msg: dict) -> None:
        """Push a new message to all live subscribers (best-effort)."""
        now = time.time()
        frame = json.dumps({"event": "message", "message": msg}).encode("utf-8")
        with self._subs_lock:
            dead = [a for a, exp in self._subs.items() if exp < now]
            for a in dead:
                del self._subs[a]
            targets = list(self._subs.keys())
        for a in targets:
            try:
                self._notify_tx.sendto(frame, a)
            except OSError:
                pass

    def _ingest(self, sender, text, transport, ts=None, mine=False):
        """store.ingest + push to subscribers when the message is new."""
        msg, is_new = self.store.ingest(sender, text, transport, ts=ts, mine=mine)
        if is_new:
            self._notify(msg)
        return msg, is_new

    # ── send: fan out to BOTH transports ────────────────────────
    def send(self, text: str) -> dict:
        text = (text or "").strip()
        if not text:
            return {"ok": False, "error": "empty message"}
        # Local echo into the store first so the UI shows it immediately.
        msg, _ = self._ingest(self.sender, text, "wifi", mine=True)
        self._send_wifi(text)
        if self.lora_enabled:
            self._send_lora(text)
        return {"ok": True, "id": msg["id"]}

    def _mesh_ifaces(self) -> list:
        """Mesh interfaces to fan out over, falling back to the module default.

        Reads MCAST_IF live (not the import-time MESH_IFACES) so tests that
        monkeypatch service.MCAST_IF still work on a bare, __init__-less object.
        """
        ifaces = getattr(self, "mesh_ifaces", None)
        return list(ifaces) if ifaces else [MCAST_IF]

    def _send_wifi(self, text: str) -> None:
        frame = json.dumps(
            {"sender": self.sender, "text": text, "ts": time.time()}
        ).encode("utf-8")
        # Fan out over every mesh interface (wlan1 [+ halow0]). A WiFi-only peer
        # is reachable over wlan1; a HaLow-only peer over halow0. Sending on both
        # covers either without the daemon tracking which peer lives where.
        for iface, sock in list(self._wifi_tx_socks.items()):
            try:
                sock.sendto(frame, (self.wifi_group, self.wifi_port))
            except Exception as e:
                log(f"wifi TX error on {iface}: {e}")

    def _send_lora(self, text: str) -> None:
        try:
            self._lora_tx.sendto(text.encode("utf-8"), LORA_TX_ADDR)
        except Exception as e:
            log(f"lora TX error: {e}")

    # ── WiFi transport ──────────────────────────────────────────
    def _wifi_join_ifaces(self) -> None:
        """Join the WiFi multicast group on each mesh iface that has an IPv4.

        Joins are per-interface-address (not INADDR_ANY): with 0.0.0.0 the kernel
        joins on the default-route iface (eth0 here), so mesh multicast never
        reaches us. Idempotent — only ifaces not already joined are attempted, so
        this is safe to call repeatedly as halow0 appears after the daemon starts.
        """
        sock = self._wifi_rx_sock
        if sock is None:
            return
        for iface in self._mesh_ifaces():
            if iface in self._wifi_joined:
                continue
            if_ip = iface_ipv4(iface)
            if if_ip is None:
                continue
            try:
                mreq = socket.inet_aton(self.wifi_group) + socket.inet_aton(if_ip)
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
                self._wifi_joined.add(iface)
                log(f"WiFi RX joined {self.wifi_group} on {iface} ({if_ip})")
            except OSError as e:
                log(f"WiFi RX join on {iface} failed: {e}")

    def _wifi_rx_loop(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("", self.wifi_port))
        sock.settimeout(1.0)
        self._wifi_rx_sock = sock
        self._wifi_join_ifaces()
        if not self._wifi_joined:
            log(f"WARNING: no mesh iface has an IPv4 addr yet; "
                f"joining as they appear (RX may not work until then)")
        log(f"WiFi RX on {self.wifi_group}:{self.wifi_port}")
        while not self._stop.is_set():
            try:
                data, _ = sock.recvfrom(4096)
            except socket.timeout:
                # Periodic re-check so a HaLow iface that appeared after startup
                # (device-started) gets its join without a daemon restart.
                self._wifi_join_ifaces()
                continue
            except OSError:
                break
            try:
                obj = json.loads(data.decode("utf-8"))
                sender = str(obj.get("sender", "?"))
                text = str(obj.get("text", ""))
                ts = float(obj.get("ts", time.time()))
            except Exception:
                continue
            if not text:
                continue
            # Skip our own multicast echo (we already stored it on send).
            if sender == self.sender:
                continue
            self._ingest(sender, text, "wifi", ts=ts)
        sock.close()

    def _setup_wifi_tx(self) -> None:
        """Create one egress-pinned TX socket per mesh iface that has an IPv4.

        SO_BINDTODEVICE needs CAP_NET_RAW (we run unprivileged as User=natak, so
        it silently fails and TX follows the default route out eth0). IP_MULTICAST_IF,
        set to the iface address, pins egress without any capability. Re-callable:
        a new iface (halow0 appearing later) gets its socket on the next call.
        """
        ttl = int(self.cfg.get("mesh_ttl", 8))
        for iface in self._mesh_ifaces():
            if iface in self._wifi_tx_socks:
                continue
            if_ip = iface_ipv4(iface)
            if if_ip is None:
                if iface == MCAST_IF:
                    log(f"WARNING: {iface} has no IPv4 addr; "
                        f"multicast TX will follow the default route (may not reach mesh)")
                continue
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, ttl)
            s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF,
                         socket.inet_aton(if_ip))
            self._wifi_tx_socks[iface] = s
            # Keep the primary iface's socket on the legacy attribute (tests + any
            # single-socket callers still read _wifi_tx).
            if self._wifi_tx is None:
                self._wifi_tx = s
            log(f"WiFi TX pinned to {iface} ({if_ip})")

    # ── LoRa transport (via cot_bridge relay) ───────────────────
    def _lora_rx_loop(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(LORA_RX_ADDR)
        except OSError as e:
            log(f"LoRa RX bind failed ({e}) — LoRa receive disabled")
            return
        sock.settimeout(1.0)
        log(f"LoRa RX on {LORA_RX_ADDR[0]}:{LORA_RX_ADDR[1]}")
        while not self._stop.is_set():
            try:
                data, _ = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            # Frame from bridge: len(name)(B) + name + utf-8 text payload.
            if len(data) < 1:
                continue
            nlen = data[0]
            sender = data[1:1 + nlen].decode("utf-8", "ignore") or "?"
            text = data[1 + nlen:].decode("utf-8", "ignore")
            if not text:
                continue
            self._ingest(sender, text, "lora")
        sock.close()

    # ── Control socket (API/CLI) ────────────────────────────────
    def _control_loop(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(CONTROL_ADDR)
        sock.settimeout(1.0)
        log(f"Control on {CONTROL_ADDR[0]}:{CONTROL_ADDR[1]}")
        while not self._stop.is_set():
            try:
                data, addr = sock.recvfrom(8192)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                req = json.loads(data.decode("utf-8"))
            except Exception:
                self._reply(sock, addr, {"ok": False, "error": "bad json"})
                continue
            # subscribe: remember the caller's addr for live push notifications.
            if req.get("cmd") == "subscribe":
                self._subscribe(addr)
                self._reply(sock, addr, {"ok": True, "ttl": self.SUB_TTL})
                continue
            self._reply(sock, addr, self._handle(req))
        sock.close()

    def _handle(self, req: dict) -> dict:
        cmd = req.get("cmd")
        if cmd == "send":
            return self.send(req.get("text", ""))
        if cmd == "history":
            since = float(req.get("since", 0) or 0)
            return {"ok": True, "messages": self.store.history(since)}
        if cmd == "status":
            return {
                "ok": True,
                "sender": self.sender,
                "wifi_group": self.wifi_group,
                "wifi_port": self.wifi_port,
                "lora": self.lora_enabled,
                "count": len(self.store.history()),
                "rns": self._rns_status(),
            }
        if cmd == "set_name":
            return self._set_name(req.get("name", ""))
        if cmd == "atak_notify_status":
            atak = getattr(self, "_atak", None)
            return {"ok": True, "atak_notify": atak.status() if atak else {"enabled": False}}
        # ── Reticulum/LXMF direct-message commands ───────────────
        if cmd == "rns_contacts":
            return self._rns_contacts_list()
        if cmd == "rns_history":
            return self._rns_history(req.get("peer"), float(req.get("since", 0) or 0),
                                     int(req.get("limit", 0) or 0))
        if cmd == "rns_latest":
            if not (self.rns_enabled and self._rns_store):
                return {"ok": True, "latest": {}}
            return {"ok": True, "latest": self._rns_store.latest()}
        if cmd == "rns_send":
            return self._rns_send(req.get("dest", ""), req.get("text", ""))
        if cmd == "rns_card":
            return self._rns_card()
        if cmd == "rns_import":
            return self._rns_import(req.get("card"), req.get("source", "hash"),
                                    req.get("dest"), req.get("name", ""))
        if cmd == "rns_set_name":
            return self._rns_set_name(req.get("dest", ""), req.get("name", ""))
        if cmd == "rns_remove":
            return self._rns_remove(req.get("dest", ""))
        if cmd == "rns_clear":
            return self._rns_clear(req.get("dest", ""))
        if cmd == "rns_announce":
            return self._rns_announce()
        if cmd == "rns_announce_on":
            return self._rns_announce_on(req.get("iface", ""))
        if cmd == "rns_path":
            return self._rns_path(req.get("dest", ""))
        if cmd == "rns_request_path":
            return self._rns_request_path(req.get("dest", ""))
        if cmd == "rns_heard":
            return self._rns_heard_list()
        if cmd == "rns_heard_add":
            return self._rns_heard_add(req.get("dest", ""))
        if cmd == "rns_heard_delete":
            return self._rns_heard_delete(req.get("dest", ""))
        return {"ok": False, "error": f"unknown cmd {cmd!r}"}

    def _set_name(self, name: str) -> dict:
        """Live-rename this node (chat sender + LXMF display name).

        The API persists messaging.display_name first; this only makes the
        running daemon use it without a restart. The new LXMF name goes out on
        the next announce. Transmits nothing itself.
        """
        name = str(name or "").strip()
        if not name:
            return {"ok": False, "error": "empty name"}
        self.sender = name
        self.cfg["sender"] = name
        if self._rns_lane is not None:
            self._rns_lane.set_display_name(name)
        log(f"renamed to sender={name!r}")
        return {"ok": True, "name": name}

    # ── Reticulum/LXMF lane helpers ──────────────────────────────
    def _rns_status(self) -> dict:
        if not self.rns_enabled:
            return {"enabled": False}
        lane = self._rns_lane
        return {
            "enabled": True,
            "started": bool(lane and lane.started),
            "address": lane.delivery_hash_hex if lane else None,
            "name": self.sender,
            "announce_mode": self.cfg.get("rns_announce_mode", "auto"),
        }

    def _rns_contacts_list(self) -> dict:
        """Imported contacts (replaces the old announce-discovered peer list)."""
        if not (self.rns_enabled and self._rns_contacts):
            return {"ok": True, "contacts": []}
        return {"ok": True, "contacts": self._rns_contacts.as_list()}

    def _rns_card(self) -> dict:
        """This node's contact card (hash + key + name), for mesh-peer pulls.

        Served over the local HTTP API so a neighbouring Nucleus node can one-tap
        add us (see ``/rns/mesh-peers``). It is NOT a shareable off-node format —
        what we hand out by hand is the plain destination hash from ``/rns/status``.
        """
        if not (self.rns_enabled and self._rns_lane and self._rns_lane.started):
            return {"ok": False, "error": "rns lane not available"}
        card = self._rns_lane.card()
        if not card:
            return {"ok": False, "error": "card not ready"}
        return {"ok": True, "card": card}

    def _rns_import(self, card, source: str, dest=None, name="") -> dict:
        """Add a contact by bare lxmf.delivery hash, or from a mesh-pulled card.

        A bare ``dest`` hash (the normal case) is stored keyless and out-of-band —
        no verification is possible without a key and NOTHING is transmitted; the
        contact becomes messageable once its key is learned (operator-triggered
        req path, or an inbound message). An optional ``name`` is stored as the
        local nickname. A ``card`` dict (only produced by a mesh pull over our own
        HTTP API) is verified (address must match key) and its key loaded into RNS
        straight away so the contact is messageable with no restart.
        """
        if not (self.rns_enabled and self._rns_contacts):
            return {"ok": False, "error": "rns lane not available"}
        from . import rns_proto as proto
        # Add-by-hash: no card, just a destination hash. Stored silently.
        if dest and not card:
            try:
                contact = self._rns_contacts.add_hash(dest, name=name or "")
            except ValueError as e:
                return {"ok": False, "error": str(e)}
            return {"ok": True, "contact": contact}
        if not isinstance(card, dict):
            return {"ok": False, "error": "no destination hash or card provided"}
        if not proto.verify_card(card):
            return {"ok": False, "error": "card failed verification (address/key mismatch)"}
        try:
            contact = self._rns_contacts.add_card(card, source=source)
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        if self._rns_lane and self._rns_lane.started and contact.get("pubkey"):
            self._rns_lane.remember_contact(contact["lxmf_hash"], contact["pubkey"])
        return {"ok": True, "contact": contact}

    def _rns_set_name(self, dest: str, name: str) -> dict:
        """Set a contact's local nickname (operator rename). Transmits nothing."""
        if not (self.rns_enabled and self._rns_contacts):
            return {"ok": False, "error": "rns lane not available"}
        contact = self._rns_contacts.set_name(dest, name)
        if contact is None:
            return {"ok": False, "error": "no such contact"}
        return {"ok": True, "contact": contact}

    def _rns_remove(self, dest: str) -> dict:
        if not (self.rns_enabled and self._rns_contacts):
            return {"ok": False, "error": "rns lane not available"}
        removed = self._rns_contacts.remove(dest)
        if removed and self._rns_store:
            self._rns_store.drop(str(dest).lower())
        return {"ok": True, "removed": removed}

    def _rns_clear(self, dest: str) -> dict:
        """Clear one peer's chat log. The contact is kept. Transmits nothing."""
        if not (self.rns_enabled and self._rns_store):
            return {"ok": False, "error": "rns lane not available"}
        peer = str(dest or "").strip().lower()
        if not peer:
            return {"ok": False, "error": "no peer"}
        return {"ok": True, "cleared": self._rns_store.drop(peer)}

    def _rns_heard_list(self) -> dict:
        """lxmf.delivery announces heard on-air (receive-only discovery aid)."""
        if not (self.rns_enabled and self._rns_lane and self._rns_lane.started):
            return {"ok": True, "heard": []}
        return {"ok": True, "heard": self._rns_lane.heard_announces()}

    def _rns_heard_add(self, dest: str) -> dict:
        """Promote a heard announce to a contact, then drop it from the buffer.

        Uses the announce's recovered key (when present) so the contact is
        immediately messageable; otherwise it is added keyless (like add-by-hash).
        Transmits nothing.
        """
        if not (self.rns_enabled and self._rns_contacts and self._rns_lane):
            return {"ok": False, "error": "rns lane not available"}
        entry = next((h for h in self._rns_lane.heard_announces()
                      if h.get("lxmf_hash") == str(dest or "").strip().lower()), None)
        if entry is None:
            return {"ok": False, "error": "no such heard announce"}
        try:
            contact = self._rns_contacts.add_hash(
                entry["lxmf_hash"], name="")
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        pub = entry.get("pubkey") or ""
        if pub:
            self._rns_contacts.set_key(entry["lxmf_hash"], pub,
                                       announced_name=entry.get("announced_name", ""))
            if self._rns_lane.started:
                self._rns_lane.remember_contact(entry["lxmf_hash"], pub)
            contact = self._rns_contacts.get(entry["lxmf_hash"]) or contact
        self._rns_lane.forget_heard(entry["lxmf_hash"])
        return {"ok": True, "contact": contact}

    def _rns_heard_delete(self, dest: str) -> dict:
        """Dismiss a heard announce from the buffer."""
        if not (self.rns_enabled and self._rns_lane):
            return {"ok": False, "error": "rns lane not available"}
        return {"ok": True, "removed": self._rns_lane.forget_heard(dest)}

    def _rns_announce(self) -> dict:
        """Emit our lxmf.delivery announce once (operator-triggered)."""
        if not (self.rns_enabled and self._rns_lane and self._rns_lane.started):
            return {"ok": False, "error": "rns lane not available"}
        return {"ok": True, "announced": self._rns_lane.announce()}

    def _rns_announce_on(self, iface: str) -> dict:
        """Operator-triggered announce over one access_point radio (rnode/modem73)."""
        if not (self.rns_enabled and self._rns_lane and self._rns_lane.started):
            return {"ok": False, "error": "rns lane not available"}
        return self._rns_lane.announce_on(iface)

    def _rns_path(self, dest: str) -> dict:
        """Read-only path-table state for one contact (emits nothing)."""
        if not (self.rns_enabled and self._rns_lane and self._rns_lane.started):
            return {"ok": False, "error": "rns lane not available"}
        return {"ok": True, "path": self._rns_lane.path_info(dest)}

    def _rns_request_path(self, dest: str) -> dict:
        """Operator-triggered: emit ONE path request for a contact.

        After the request, try to recall the peer's identity locally (the path
        response typically carries it) and persist the key + announced name to the
        contact book, so the contact survives a restart and gets a human label.
        This is a local read/write only — it transmits nothing beyond the single
        path request the lane already made.
        """
        if not (self.rns_enabled and self._rns_lane and self._rns_lane.started):
            return {"ok": False, "error": "rns lane not available"}
        res = self._rns_lane.request_path(dest)
        if res.get("ok") and self._rns_contacts:
            learned = self._rns_lane.recall_contact(dest)
            if learned and learned.get("pubkey"):
                self._rns_contacts.set_key(dest, learned["pubkey"],
                                           learned.get("announced_name", ""))
        return res

    # The reply is one UDP datagram (max 65507 bytes); a bigger one is never
    # sent and the caller times out. Leave room for the envelope.
    HISTORY_MAX_BYTES = 60000

    def _rns_history(self, peer, since: float, limit: int = 0) -> dict:
        """Newest messages (oldest first): at most ``limit`` (0 = no limit), and
        never more than fits in one reply."""
        if not (self.rns_enabled and self._rns_store):
            return {"ok": True, "messages": []}
        msgs = self._rns_store.history(peer, since)
        if limit > 0:
            msgs = msgs[-limit:]
        size, start = 0, len(msgs)
        while start > 0:
            size += len(json.dumps(msgs[start - 1])) + 2
            if size > self.HISTORY_MAX_BYTES:
                break
            start -= 1
        return {"ok": True, "messages": msgs[start:]}

    def _rns_send(self, dest: str, text: str) -> dict:
        if not (self.rns_enabled and self._rns_lane and self._rns_lane.started):
            return {"ok": False, "error": "rns lane not available"}
        res = self._rns_lane.send(dest, text)
        if not res.get("ok"):
            return res
        msg_id = res.get("msg_id")
        # A delivery/failure report can arrive (on an LXMF thread) before the
        # message is stored; _on_rns_state parks it and it is applied here. The
        # lock is NOT held across send(): LXMF may block on its own lock there
        # while its worker thread waits on ours.
        with self._rns_state_lock:
            state = self._rns_early_state.pop(msg_id, None) or res.get("state", "outbound")
            msg = self._rns_store.add(dest, text.strip(), "out",
                                      state=state, msg_id=msg_id)
        self._notify_rns(msg)
        res["id"] = f"{msg['peer']}:{msg['ts']}"
        return res

    def _on_rns_state(self, msg_id: str, state: str) -> None:
        """LXMF outbound report: set the stored message's state, push to UI."""
        if not self._rns_store:
            return
        with self._rns_state_lock:
            msg = self._rns_store.set_state(msg_id, state)
            if msg is None:
                # Report beat the store write in _rns_send; applied there.
                self._rns_early_state[msg_id] = state
                return
        self._notify_rns(msg)

    def _on_rns_message(self, peer_hex: str, text: str, ts: float,
                        pubkey_hex: str | None = None) -> None:
        """Inbound LXMF callback: auto-add the sender, store, push to subscribers.

        Unknown senders are added as contacts automatically — if a node has our
        address it got the card on purpose, so a reply path should just work. If
        the sender's public key was recovered it is stored (reply-ready); if not,
        the contact is keyless until the key is learned.
        """
        if not self._rns_store:
            return
        if self._rns_contacts:
            self._rns_contacts.add_inbound(peer_hex, pubkey_hex, ts=ts)
        msg = self._rns_store.add(peer_hex, text, "in", ts=ts)
        self._notify_rns(msg)
        self._atak_rns_notify(peer_hex)

    def _atak_rns_notify(self, peer_hex: str) -> None:
        """ATAK notification for an inbound DM: sender name only, never the text."""
        atak = getattr(self, "_atak", None)
        if atak is None:
            return
        try:
            from .rns_contacts import display_name
            contact = self._rns_contacts.get(peer_hex) if self._rns_contacts else None
            atak.on_rns_message(display_name(contact or {"lxmf_hash": peer_hex}))
        except Exception as e:  # a notification must never break message intake
            log(f"atak notify error: {e}")

    def _notify_rns(self, msg: dict) -> None:
        """Push a new DM to live subscribers (same channel as broadcast)."""
        now = time.time()
        frame = json.dumps({"event": "rns_message", "message": msg}).encode("utf-8")
        with self._subs_lock:
            targets = [a for a, exp in self._subs.items() if exp >= now]
        for a in targets:
            try:
                self._notify_tx.sendto(frame, a)
            except OSError:
                pass

    def _rns_setup_loop(self) -> None:
        """Build + attach the RNS lane, retrying until rnsd is reachable."""
        from .rns_lane import RnsLane
        self._rns_lane = RnsLane(
            display_name=self.sender,
            node_id=self.cfg.get("node_id"),
            announce_mode=self.cfg.get("rns_announce_mode", "auto"),
            announce_interval_secs=self.cfg.get("rns_announce_interval_secs", 1800),
            propagation_node=self.cfg.get("rns_propagation_node", False),
            contacts=self._rns_contacts,
            on_message=self._on_rns_message,
            on_state=self._on_rns_state,
        )
        while not self._stop.is_set():
            if self._rns_lane.start():
                log("rns lane attached to rnsd shared instance")
                return
            self._stop.wait(RNS_RETRY_SECS)

    @staticmethod
    def _reply(sock, addr, obj) -> None:
        try:
            sock.sendto(json.dumps(obj).encode("utf-8"), addr)
        except Exception:
            pass

    # ── lifecycle ───────────────────────────────────────────────
    def run(self) -> None:
        self._setup_wifi_tx()
        self._lora_tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        threads = [
            threading.Thread(target=self._wifi_rx_loop, daemon=True),
            threading.Thread(target=self._control_loop, daemon=True),
        ]
        if self.lora_enabled:
            threads.append(threading.Thread(target=self._lora_rx_loop, daemon=True))
        if self.rns_enabled:
            # Attaches to rnsd in the background (retries if rnsd isn't up yet),
            # so a down/slow-to-start rnsd never blocks the WiFi/LoRa lanes.
            threads.append(threading.Thread(target=self._rns_setup_loop, daemon=True))
        for t in threads:
            t.start()
        if self._atak is not None:
            self._atak.start(self._stop)
        log(f"messaging up as sender={self.sender!r} "
            f"(wifi={self.wifi_group}:{self.wifi_port}, lora={self.lora_enabled}, "
            f"rns={self.rns_enabled})")
        try:
            while not self._stop.is_set():
                time.sleep(IFACE_RECHECK_SECS)
                # Re-pin TX for any mesh iface that appeared after startup (halow0
                # is device-started, so it may enumerate after this daemon). The RX
                # loop re-joins on its own timeout; this keeps TX in step.
                self._setup_wifi_tx()
        except KeyboardInterrupt:
            pass
        self._stop.set()


def main() -> None:
    cfg = load_config()
    if not cfg.get("enabled", True):
        log("messaging disabled in config; exiting")
        sys.exit(0)
    MessagingService(cfg).run()


if __name__ == "__main__":
    main()
