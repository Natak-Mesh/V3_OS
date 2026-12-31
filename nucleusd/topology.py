"""Mesh diagram data: which node is linked to which, and how well.

Babel only tells this node about its OWN links. Every node serves its own list
at /api/v1/status, so the whole picture is assembled by asking each reachable
node for it. That happens only while someone has the home screen open or calls
/api/v1/topology (nothing polls in the background), with cached answers. Read-only.
"""

from __future__ import annotations

import re
import threading
import time

from . import home, mesh_peers
from . import status as statusmod

REPORT_TTL_S = 15        # re-ask a node this often while /topology is polled
HOME_TTL_S = 30          # same, for the home screen: it stays open for hours
REPORT_MAX_AGE_S = 100   # older = not answering; one missed HOME_TTL_S answer is not
FIRST_WAIT_S = 1.5       # wait this long for the answers when the page is opened
MAX_PARALLEL = 8

_lock = threading.Lock()
_reports: dict[int, dict] = {}     # node id -> {"at": monotonic, "links": [...]}
_asked: dict[int, float] = {}      # node id -> last attempt (monotonic)
_inflight: set[int] = set()
_slots = threading.Semaphore(MAX_PARALLEL)


# ── collecting ───────────────────────────────────────────────────

def parse_neighbours(neighbours) -> list[tuple[int, str, int]]:
    """status.babel_neighbours -> [(peer node id, link tag, cost)].

    Also fed with what other nodes send, so anything malformed is skipped.
    """
    out = []
    for n in neighbours if isinstance(neighbours, list) else []:
        if not isinstance(n, dict):
            continue
        ip = re.fullmatch(r"10\.20\.1\.(\d{1,3})", str(n.get("ipv4") or ""))
        tag = home.IFACE_TAGS.get(str(n.get("if")))
        cost = home.link_cost(n)
        if ip and tag and cost is not None:
            out.append((int(ip.group(1)), tag, cost))
    return out


def _ask(node: dict) -> None:
    nid = home._node_id(node)
    try:
        with _slots:
            for ip in home.node_ips(node):
                st = mesh_peers.fetch_peer_json(ip, "/api/v1/status")
                if isinstance(st, dict) and "babel_neighbours" in st:
                    with _lock:
                        _reports[nid] = {"at": time.monotonic(),
                                         "links": parse_neighbours(st["babel_neighbours"])}
                    return
    finally:
        with _lock:
            _inflight.discard(nid)


def refresh(mesh: list[dict], ttl: float = REPORT_TTL_S, wait: bool = True) -> None:
    """Ask the reachable nodes that are due. Blocks (briefly) only for nodes not
    asked lately, i.e. when the page is opened, so the first picture is complete.
    A node that keeps failing is asked every `ttl` and never waited for.
    wait=False never blocks."""
    now = time.monotonic()
    threads, first = [], False
    with _lock:
        for m in mesh:
            nid = home._node_id(m)
            if not m.get("reachable") or nid in _inflight \
                    or now - _asked.get(nid, -1e9) < ttl:
                continue
            first = first or now - _asked.get(nid, -1e9) > REPORT_MAX_AGE_S
            _asked[nid] = now
            _inflight.add(nid)
            threads.append(threading.Thread(target=_ask, args=(dict(m),),
                                            name="topology", daemon=True))
    for t in threads:
        t.start()
    if first and wait:
        for t in threads:
            t.join(max(0.0, now + FIRST_WAIT_S - time.monotonic()))


# ── building the graph (pure) ────────────────────────────────────

def build(me: int, mine: list, reports: dict[int, list], waiting: set[int],
          rows: list[dict]) -> dict:
    """{nodes, links} from this node's links, the other nodes' and the home rows.

    A link's cost is the worse of what its two ends report. A link that either
    end calls dead is left out.
    """
    nodes = {me: {"key": f"n{me}", "label": f"{me:04d}", "name": "", "state": "me",
                  "last_seen": None}}
    lora = []
    for r in rows:
        if r["id"] == me:
            continue
        nid = r["id"] if r["id"] is not None else r["key"]
        if r["lost"]:
            state = "lost"
        elif r["links"] == ["LORA"]:
            state = "lora"
            lora.append(r["key"])
        elif nid in reports:
            state = "ok"
        else:
            state = "waiting" if nid in waiting else "silent"
        nodes[nid] = {"key": r["key"], "label": r["label"], "name": r["name"],
                      "state": state, "last_seen": r["last_seen"]}

    costs: dict[tuple, int] = {}
    for a, links in {**reports, me: mine}.items():
        if nodes.get(a, {}).get("state") in (None, "lost"):
            continue
        for b, tag, cost in links:
            if b == a or nodes.get(b, {}).get("state") == "lost":
                continue
            # A node only others can see: no route from here yet.
            nodes.setdefault(b, {"key": f"n{b}", "label": f"{b:04d}", "name": "",
                                 "state": "silent", "last_seen": None})
            pair = (min(a, b), max(a, b), tag)
            costs[pair] = max(cost, costs.get(pair, 0))

    links = [{"a": f"n{a}", "b": f"n{b}", "type": tag, "cost": cost,
              "bars": home.bars(tag, cost)}
             for (a, b, tag), cost in sorted(costs.items()) if cost < home.BABEL_INFINITY]
    links += [{"a": f"n{me}", "b": key, "type": "LORA", "cost": None, "bars": None}
              for key in lora]
    return {"nodes": list(nodes.values()), "links": links}


def _known() -> tuple[dict[int, list], set[int]]:
    """(links per node that answered lately, nodes being asked right now)."""
    mono = time.monotonic()
    with _lock:
        return ({nid: r["links"] for nid, r in _reports.items()
                 if mono - r["at"] <= REPORT_MAX_AGE_S}, set(_inflight))


def for_home(mesh: list[dict], neighbours: list[dict], rows: list[dict]) -> dict:
    """The diagram for the home screen, from what is known now; never waits.

    This node's own links come only from its own live Babel table (its cost
    already counts both directions). The other end's answer can be half a minute
    old, so it must not hide a link that is back or keep a bad value on screen.
    """
    from . import config as cfgio
    refresh(mesh, ttl=HOME_TTL_S, wait=False)
    me = cfgio.load().node.id
    reports, waiting = _known()
    others = {nid: [x for x in links if x[0] != me] for nid, links in reports.items()}
    return build(me, parse_neighbours(neighbours), others, waiting, rows)


def collect() -> dict:
    from . import config as cfgio
    from .meshtastic import meshtastic_api as mx
    mesh = statusmod.mesh_nodes()
    home.refresh_identities(mesh)
    refresh(mesh)
    neighbours = statusmod.babel_neighbours()
    now = time.time()
    rows = home.merge_nodes(mesh, neighbours, mx.client_nodes()["nodes"],
                            home.identities(), [], {}, now)
    reports, waiting = _known()
    return {"now": now, **build(cfgio.load().node.id, parse_neighbours(neighbours),
                                reports, waiting, rows)}
