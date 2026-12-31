"""Home screen data: who is connected, and every conversation's newest message.

One row per NODE, merged from the IP mesh (Babel: Wi-Fi / HaLow / eth0) and the
LoRa radio's node list, the diagram of their links (topology.py), plus one line per
Meshtastic or Reticulum conversation.
Read-only: nothing here marks a chat read or transmits over a radio.

The IP mesh knows a node by address (10.20.1.<id>), LoRa by radio id (!hex) and
Reticulum by lxmf hash. Each node is asked over HTTP for its own radio id and
contact card (cached, in the background), so renaming a radio doesn't split it
into two rows. Until a node has answered, the default name ("0047-nucleus") is
used as a fallback.
"""

from __future__ import annotations

import re
import threading
import time

from . import mesh_peers
from . import status as statusmod

WINDOW_S = statusmod.MESH_MAX_AGE_S   # lost nodes / LoRa "heard" window (15 min)
RNS_UNREAD_SCAN = 50                  # newest DMs looked at to count unread ones
IDENT_TTL_S = 300                     # re-ask a node that answered
IDENT_RETRY_S = 30                    # re-ask a node that didn't

IFACE_TAGS = {"wlan1": "WIFI", "halow0": "HALOW", "eth0": "ETH"}
_TAG_ORDER = ("WIFI", "HALOW", "ETH", "LORA")
BABEL_INFINITY = 65535                # neighbour still listed, link dead

# Babel link cost -> signal-style bars. 256 = no loss either way on a radio link
# (rxcost in babeld.conf); cost grows as 1/delivery, so these are roughly >= 80,
# 50, 25 % getting through both ways. eth0 is a fixed cost without loss
# measurement: up or down only, never bars.
BARS = ((320, 4), (512, 3), (1024, 2))
RADIO_TAGS = ("WIFI", "HALOW")

# Default node names: "0047-nucleus", "0047_nuc". A bare "0047" is not enough:
# stock Meshtastic short names are 4 hex digits and can be all numeric.
_NAME_RE = re.compile(r"^(\d{4})[-_]nuc", re.IGNORECASE)

_lock = threading.Lock()
_idents: dict[int, dict] = {}         # node id -> {"mt_id", "card"}
_tried: dict[int, float] = {}         # node id -> last attempt (monotonic)
_worker_running = False


def _name_id(name: str | None) -> int | None:
    m = _NAME_RE.match(name or "")
    return int(m.group(1)) if m else None


def _custom_name(name: str | None) -> str:
    """The name if an operator chose it, "" for a default/empty one."""
    name = (name or "").strip()
    return "" if _name_id(name) is not None else name


def _node_id(mesh_node: dict) -> int:
    return int(mesh_node["node"].rsplit(".", 1)[1])


def node_ips(mesh_node: dict) -> list[str]:
    """Addresses to try for a node's HTTP API, best first. The mesh IP answers
    for direct neighbours; multi-hop nodes are only routable at their br-lan one."""
    nid = _node_id(mesh_node)
    ips = [f"10.20.1.{nid}", f"10.20.{nid}.1"]
    return ips if mesh_node.get("direct") else ips[::-1]


def link_cost(neighbour: dict) -> int | None:
    try:
        return int(neighbour.get("cost"))
    except (TypeError, ValueError):
        return None


def bars(tag: str, cost: int | None) -> int | None:
    """1-4 bars for a radio link, None where there is no loss measurement."""
    if tag not in RADIO_TAGS or cost is None:
        return None
    return next((b for limit, b in BARS if cost <= limit), 1)


# ── node identities (radio id + contact card, pulled over HTTP) ──

def _learn(node: dict) -> None:
    """Ask one mesh node for its Meshtastic radio id and Reticulum card."""
    from .messaging import rns_proto
    nid = _node_id(node)
    for ip in node_ips(node):
        mt = mesh_peers.fetch_peer_json(ip, "/api/v1/meshtastic/client")
        card = mesh_peers.fetch_peer_json(ip, "/api/v1/messaging/rns/card")
        if mt is None and card is None:
            continue
        mt_id = ((mt or {}).get("status") or {}).get("my_id")
        card = (card or {}).get("card")
        if not (isinstance(card, dict) and rns_proto.verify_card(card)):
            card = None
        with _lock:
            old = _idents.get(nid) or {}
            _idents[nid] = {"mt_id": mt_id or old.get("mt_id"),
                            "card": card or old.get("card")}
        return


def _worker(due: list[dict]) -> None:
    global _worker_running
    try:
        for node in due:
            try:
                _learn(node)
            except Exception:  # one bad peer must not stop the others
                pass
    finally:
        with _lock:
            _worker_running = False


def refresh_identities(mesh: list[dict]) -> None:
    """Start a background lookup for reachable nodes that are due; never blocks."""
    global _worker_running
    now = time.monotonic()
    with _lock:
        if _worker_running:
            return
        due = []
        for m in mesh:
            nid = _node_id(m)
            wait = IDENT_TTL_S if nid in _idents else IDENT_RETRY_S
            if m.get("reachable") and now - _tried.get(nid, -1e9) >= wait:
                _tried[nid] = now
                due.append(dict(m))
        if not due:
            return
        _worker_running = True
    threading.Thread(target=_worker, args=(due,), name="home-idents",
                     daemon=True).start()


def identities() -> dict[int, dict]:
    with _lock:
        return {k: dict(v) for k, v in _idents.items()}


# ── merge (pure) ─────────────────────────────────────────────────

def match_radios(lora: list[dict], idents: dict[int, dict]) -> dict[str, int]:
    """{radio id: node id} for every LoRa radio that belongs to a Nucleus node.

    By the radio id the node itself reported; by default name only for nodes
    whose radio id isn't known. One radio per node, the most recently heard.
    """
    by_mt = {i["mt_id"]: nid for nid, i in idents.items() if i.get("mt_id")}
    out: dict[str, int] = {}
    taken: set[int] = set()
    for r in sorted(lora, key=lambda r: -(r.get("last_heard") or 0)):
        nid = by_mt.get(r["id"])
        if nid is None:
            nid = _name_id(r.get("long_name"))
            if nid is None or (idents.get(nid) or {}).get("mt_id"):
                continue
        if nid not in taken:
            taken.add(nid)
            out[r["id"]] = nid
    return out


def _find_contact(nid: int, card: dict | None, contacts: list[dict]) -> dict | None:
    if card:
        return next((c for c in contacts if c["lxmf_hash"] == card["lxmf_hash"]), None)
    return next((c for c in contacts
                 if c.get("id") == nid or _name_id(c.get("announced_name")) == nid), None)


def _ordered(links: set) -> list[str]:
    return sorted(links, key=lambda t: _TAG_ORDER.index(t) if t in _TAG_ORDER else -1)


def _radio_name(r: dict) -> str:
    return r.get("long_name") or r.get("short_name") or r["id"]


def _heard(r: dict | None) -> float:
    return (r or {}).get("last_heard") or 0


def _links(m: dict | None, r: dict | None, direct: dict, now: float) -> dict:
    """{links, bars, via, lost, last_seen} for one node. `direct` = {tag: cost}.

    `lost` = Babel has no route to it and LoRa has not heard it SINCE the route
    went; a LoRa packet from before the loss proves nothing.
    """
    on_lora = now - _heard(r) <= WINDOW_S
    if m and m["reachable"]:
        links = set(direct) or {IFACE_TAGS.get(m.get("iface"), "MESH")}
        if on_lora:
            links.add("LORA")
        hop = re.match(r"^10\.20\.1\.(\d+)$", m.get("via") or "")
        return {"links": _ordered(links),
                "bars": {t: b for t, c in direct.items() if (b := bars(t, c))},
                "via": f"{int(hop.group(1)):04d}" if hop else None,
                "lost": False, "last_seen": m["last_seen"]}
    if m and not (on_lora and _heard(r) > m["last_seen"]):
        return {"links": [], "bars": {}, "via": None, "lost": True, "last_seen": m["last_seen"]}
    return {"links": ["LORA"], "bars": {}, "via": None, "lost": False, "last_seen": _heard(r)}


def merge_nodes(mesh: list[dict], neighbours: list[dict], lora: list[dict],
                idents: dict[int, dict], contacts: list[dict],
                mt_unread: dict[str, int], now: float) -> list[dict]:
    """One row per node, in a stable order (node id, then other radios by name)."""
    direct: dict[str, dict] = {}
    for n in neighbours:
        tag, cost = IFACE_TAGS.get(n.get("if")), link_cost(n)
        if tag and n.get("ipv4") and cost != BABEL_INFINITY:
            direct.setdefault(n["ipv4"], {})[tag] = cost

    radio_node = match_radios(lora, idents)
    radio_of = {radio_node[r["id"]]: r for r in lora if r["id"] in radio_node}
    mesh_of = {_node_id(m): m for m in mesh}

    def shown(r) -> bool:
        return now - _heard(r) <= WINDOW_S and not r.get("ignored")

    def mt_part(mt_id, r) -> dict:
        return {"id": mt_id, "last_heard": _heard(r) or None,
                "unread": mt_unread.get(mt_id, 0)}

    rows = []
    for nid in sorted(set(mesh_of) | {n for n, r in radio_of.items() if shown(r)}):
        m, r = mesh_of.get(nid), radio_of.get(nid)
        ident = idents.get(nid) or {}
        card = ident.get("card")
        contact = _find_contact(nid, card, contacts)
        rns_hash = contact["lxmf_hash"] if contact else (card or {}).get("lxmf_hash")
        rows.append({
            "key": f"n{nid}", "id": nid, "label": f"{nid:04d}",
            "name": _custom_name((r or {}).get("long_name"))
                    or _custom_name((card or {}).get("name")),
            **_links(m, r, direct.get(m["node"], {}) if m else {}, now),
            "mt": mt_part((r or {}).get("id") or ident.get("mt_id"), r),
            "rns": {"hash": rns_hash, "contact": contact is not None,
                    "has_key": bool((contact or {}).get("pubkey")),
                    # Only needed to add the node; the import re-verifies it.
                    "card": None if contact else card},
        })

    others = [r for r in lora if r["id"] not in radio_node and shown(r)]
    for r in sorted(others, key=lambda r: (_radio_name(r).lower(), r["id"])):
        rows.append({
            "key": r["id"], "id": None, "label": _radio_name(r), "name": "",
            "links": ["LORA"], "bars": {}, "via": None, "lost": False,
            "last_seen": _heard(r),
            "mt": mt_part(r["id"], r),
            "rns": {"hash": None, "contact": False, "has_key": False, "card": None},
        })
    return rows


def merge_chats(mt_latest: list[dict], mt_unread: dict[str, int], rns_latest: dict,
                rns_msgs: list[dict], nodes: list[dict], lora: list[dict],
                contacts: list[dict], idents: dict[int, dict],
                channels: dict[str, str]) -> list[dict]:
    """One entry per conversation with its newest message, newest first.

    ALL (the Meshtastic primary channel) is always there, so there is always a
    way to message everyone. Reticulum read marks live in the browser: `unread`
    is None and `in_ts` holds the times of recent incoming messages to count.
    """
    from .messaging.rns_contacts import display_name

    radio_node = match_radios(lora, idents)
    mt_names = {r["id"]: _custom_name(r.get("long_name")) or
                (f"{radio_node[r['id']]:04d}" if r["id"] in radio_node else _radio_name(r))
                for r in lora}
    rns_names = {c["lxmf_hash"]: display_name(c) for c in contacts}
    for n in nodes:
        # A nickname the operator gave a contact wins over the node number.
        h = n["rns"]["hash"]
        if h and _name_id(rns_names.get(h)) is not None:
            rns_names[h] = n["label"]

    out = []
    empty = {"text": "", "ts": None, "mine": 0, "from_id": None, "state": None}
    for chat, m in ({"ch0": empty} | {m["chat"]: m for m in mt_latest}).items():
        dm, mine = not chat.startswith("ch"), bool(m["mine"])
        title = mt_names.get(chat, chat) if dm else channels.get(chat, chat)
        out.append({
            "sys": "mt", "chat": chat, "title": title,
            "label": title if dm else "ALL" if chat == "ch0" else "#" + title,
            # In a direct chat the label already says who the other side is.
            "from": "me" if mine else "" if dm else mt_names.get(m["from_id"], m["from_id"] or ""),
            "text": m["text"], "ts": m["ts"], "mine": mine, "state": m["state"] or "",
            "unread": mt_unread.get(chat, 0), "in_ts": [],
        })
    for peer, m in rns_latest.items():
        mine = m["direction"] == "out"
        title = rns_names.get(peer, peer[:10])
        out.append({
            "sys": "rns", "chat": peer, "title": title, "label": title,
            "from": "me" if mine else "",
            "text": m["text"], "ts": m["ts"], "mine": mine, "state": m.get("state") or "",
            "unread": None,
            "in_ts": [x["ts"] for x in rns_msgs
                      if x["peer"] == peer and x["direction"] == "in"],
        })
    out.sort(key=lambda c: -(c["ts"] or 0))
    return out


# ── collect ──────────────────────────────────────────────────────

def _rns_data() -> dict:
    """Contacts, newest message per peer and recent DMs from the daemon."""
    from fastapi import HTTPException
    from .messaging.router import _rpc
    out = {"running": False, "enabled": False, "contacts": [], "latest": {}, "messages": []}
    try:
        # First call decides: a dead daemon costs one timeout, not four.
        out["enabled"] = bool((_rpc({"cmd": "status"}).get("rns") or {}).get("enabled"))
        if out["enabled"]:
            out["contacts"] = _rpc({"cmd": "rns_contacts"}).get("contacts", [])
            out["latest"] = _rpc({"cmd": "rns_latest"}).get("latest", {})
            out["messages"] = _rpc({"cmd": "rns_history", "peer": None,
                                    "limit": RNS_UNREAD_SCAN}).get("messages", [])
        out["running"] = True
    except HTTPException:
        pass
    return out


def collect() -> dict:
    """Everything the home screen shows, in one read-only call."""
    from . import topology   # imports this module
    from .meshtastic import meshtastic_api as mx
    mesh = statusmod.mesh_nodes()
    refresh_identities(mesh)
    idents = identities()
    overview = mx.client_overview()
    lora = mx.client_nodes()["nodes"]
    rns = _rns_data()
    channels = {c["chat"]: c["title"] for c in overview["chats"] if c["chat"].startswith("ch")}
    mt_unread = {c["chat"]: c["unread"] for c in overview["chats"]}
    now = time.time()
    neighbours = statusmod.babel_neighbours()
    nodes = merge_nodes(mesh, neighbours, lora, idents, rns["contacts"], mt_unread, now)
    return {
        # Ages are shown against this clock: a phone off-grid may be hours out.
        "now": now,
        "nodes": nodes,
        "graph": topology.for_home(mesh, neighbours, nodes),
        "chats": merge_chats(mx.client_latest(), mt_unread, rns["latest"], rns["messages"],
                             nodes, lora, rns["contacts"], idents, channels),
        "mt": {"running": overview["status"]["bridge_running"]},
        "rns": {"running": rns["running"], "enabled": rns["enabled"],
                "latest": rns["latest"]},
        "radios": statusmod.radios(),
    }
