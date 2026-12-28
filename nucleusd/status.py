"""Runtime status collection for the API and CLI.

Read-only: queries babeld (via its local monitor port), interface addresses, and
systemd unit states. Never mutates the system.
"""

from __future__ import annotations

import socket
import subprocess
import threading
import time


def _babel_dump(port: int = 33123, timeout: float = 2.0) -> bytes:
    """Fetch Babel's read-only state dump from its local monitor socket.

    babeld exposes a plaintext dump on local-port (33123 in our babeld.conf).
    It emits a header ending in "ok" on connect, then stays quiet until given a
    command. We send "dump" to get the state dump (interfaces/neighbours/routes),
    which ends in a second "ok". Returns b"" on any connection error.
    """
    try:
        with socket.create_connection(("::1", port), timeout=timeout) as s:
            s.settimeout(timeout)
            s.sendall(b"dump\n")
            buf = b""
            oks = 0
            while oks < 2 and len(buf) < 262144:
                try:
                    chunk = s.recv(4096)
                except socket.timeout:
                    break
                if not chunk:
                    break
                buf += chunk
                # Count completed "ok" lines: header ok + end-of-dump ok.
                oks = sum(1 for ln in buf.split(b"\n") if ln.strip() == b"ok")
            return buf
    except OSError:
        return b""


def _via_to_ipv4(buf: bytes) -> dict[str, str]:
    """Map each neighbour's link-local IPv6 -> its mesh IPv4 (10.20.1.<id>).

    A neighbour advertises its br-lan /24 (10.20.<id>.0/24) via its link-local
    address. Only the origin advertises refmetric 0; relayed (multi-hop) routes
    share the same "via" but carry refmetric > 0, so keying on `via` alone would
    collapse multiple neighbours onto one IPv4. We accept only originated routes.
    """
    via_to_ipv4: dict[str, str] = {}
    for line in buf.decode(errors="replace").splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[0] == "add" and parts[1] == "route":
            try:
                prefix = parts[parts.index("prefix") + 1]
                via = parts[parts.index("via") + 1]
                refmetric = parts[parts.index("refmetric") + 1]
            except (ValueError, IndexError):
                continue
            if refmetric != "0":
                continue
            octets = prefix.split("/")[0].split(".")
            if len(octets) == 4 and octets[0] == "10" and octets[1] == "20" \
                    and octets[3] == "0" and octets[2] not in ("1", "0"):
                via_to_ipv4[via] = f"10.20.1.{octets[2]}"
    return via_to_ipv4


def babel_routes(port: int = 33123, timeout: float = 2.0) -> list[dict]:
    """Parse installed Babel routes to every reachable mesh node.

    Unlike babel_neighbours (1-hop only), this covers the whole mesh: one row
    per node's br-lan /24 (10.20.<id>.0/24) that Babel has selected (installed).
    Returns node IPv4, next-hop IPv4 (or None if direct), and raw metric.
    """
    routes: list[dict] = []
    buf = _babel_dump(port, timeout)
    if not buf:
        return routes
    via_to_ipv4 = _via_to_ipv4(buf)
    for line in buf.decode(errors="replace").splitlines():
        parts = line.split()
        if not (len(parts) >= 4 and parts[0] == "add" and parts[1] == "route"):
            continue
        try:
            prefix = parts[parts.index("prefix") + 1]
            via = parts[parts.index("via") + 1]
            metric = parts[parts.index("metric") + 1]
            installed = parts[parts.index("installed") + 1]
            refmetric = parts[parts.index("refmetric") + 1]
        except (ValueError, IndexError):
            continue
        if installed != "yes":
            continue
        # Only mesh node br-lan prefixes (10.20.<id>.0/24), excluding self(1)/0.
        octets = prefix.split("/")[0].split(".")
        if not (len(octets) == 4 and octets[0] == "10" and octets[1] == "20"
                and octets[3] == "0" and octets[2] not in ("1", "0")):
            continue
        try:
            metric_int = int(metric)
        except ValueError:
            continue
        try:
            iface = parts[parts.index("if") + 1]
        except (ValueError, IndexError):
            iface = None
        direct = refmetric == "0"
        routes.append({
            "node": f"10.20.1.{octets[2]}",
            "via": None if direct else via_to_ipv4.get(via, via),
            "metric": metric_int,
            "direct": direct,
            "iface": iface,
        })
    routes.sort(key=lambda r: r["node"])
    return routes


def _neigh_mac_to_ipv6(iface: str) -> dict[str, str]:
    """Map each neighbour's MAC on `iface` -> its link-local IPv6 (fe80::…).

    `ip -6 neigh show dev <iface>` lists the IPv6 (incl. link-locals Babel peers
    on) against the MAC the radio reports in `iw station dump`. We prefer the
    link-local because that is the address Babel keys neighbours by, letting us
    join the radio-link view to the routing view. Best-effort: {} on any error.
    """
    out: dict[str, str] = {}
    try:
        r = subprocess.run(["ip", "-6", "neigh", "show", "dev", iface],
                           capture_output=True, text=True, check=False)
    except FileNotFoundError:
        return out
    for line in r.stdout.splitlines():
        f = line.split()
        # e.g.: "fe80::b7dd:6ba5:30a1:8929 lladdr 0c:bf:74:00:29:07 router STALE"
        if len(f) >= 3 and f[1] == "lladdr":
            ipv6, mac = f[0], f[2].lower()
            # Prefer a link-local (fe80::/10) over any global for the same MAC.
            if mac not in out or ipv6.lower().startswith("fe80"):
                out[mac] = ipv6
    return out


def link_peers(iface: str, port: int = 33123, timeout: float = 2.0) -> list[dict]:
    """Direct 802.11s peers on ONE mesh radio (`wlan1` or `halow0`), one row each.

    Strictly per link: a node is listed only if it is a direct neighbour over
    `iface` itself, never because it is reachable over another radio. A node
    linked over both radios therefore appears in both interfaces' lists.

    Rows come from Babel *neighbours* on `iface` (present regardless of which
    interface Babel installs the route on — route selection hides the costlier
    radio). Each resolves to the node's canonical mesh IPv4 (10.20.1.<id>) from
    the Babel dump. Sources (all read-only):
      * Babel neighbours on `iface` — link-local IPv6, link %, cost, mesh IPv4.
      * `iw dev <iface> station dump` — MAC, mesh plink state, avg signal (dBm),
        inactivity (ms since last frame) and connected time (s).
      * `ip -6 neigh show dev <iface>` — MAC -> link-local IPv6, used only to
        attach the radio fields to a Babel row. This kernel entry is often
        absent (Babel hellos are multicast; no unicast crosses a radio whose
        routes are not installed), so radio fields are None when it is missing.

    A station with no Babel neighbour at all (adjacency not yet formed) is
    still reported, keyed by MAC, but only when every Babel row is matched —
    otherwise it is one of the unmatched Babel rows and would duplicate a node.

    Returns [] when `iface` is absent or iw is unavailable; never raises.
    """
    peers: list[dict] = []
    try:
        r = subprocess.run(["iw", "dev", iface, "station", "dump"],
                           capture_output=True, text=True, check=False)
    except FileNotFoundError:
        return peers
    if r.returncode != 0:
        return peers

    stations: list[dict] = []
    cur: dict | None = None
    for line in r.stdout.splitlines():
        s = line.strip()
        if s.startswith("Station "):
            if cur is not None:
                stations.append(cur)
            cur = {"mac": s.split()[1].lower()}
        elif cur is None:
            continue
        elif s.startswith("inactive time:"):
            cur["inactive_ms"] = _int_before(s, "ms")
        elif s.startswith("signal avg:"):
            # Multi-chain radios (wlan1) append per-chain values in brackets:
            # "signal avg:\t-5 [-5] dBm" — drop them so the combined value parses.
            cur["signal_avg_dbm"] = _int_before(s.split("[", 1)[0] + " dBm", "dBm")
        elif s.startswith("connected time:"):
            cur["connected_s"] = _int_before(s, "seconds")
        elif s.startswith("mesh plink:"):
            cur["plink"] = s.split(":", 1)[1].strip()
    if cur is not None:
        stations.append(cur)

    mac_to_ipv6 = _neigh_mac_to_ipv6(iface)
    station_by_ipv6 = {mac_to_ipv6[s["mac"]]: s for s in stations
                       if s["mac"] in mac_to_ipv6}
    matched_macs: set[str] = set()
    unmatched_babel = 0

    for nb in babel_neighbours(port, timeout):
        if nb.get("if") != iface or not nb.get("address"):
            continue
        ipv6 = nb["address"]
        try:
            cost = int(nb["cost"]) if "cost" in nb else None
        except (ValueError, TypeError):
            cost = None
        st = station_by_ipv6.get(ipv6)
        if st is not None:
            matched_macs.add(st["mac"])
        else:
            unmatched_babel += 1
        peers.append({
            "mac": st["mac"] if st else None,
            "inactive_ms": st.get("inactive_ms") if st else None,
            "signal_avg_dbm": st.get("signal_avg_dbm") if st else None,
            "plink": st.get("plink") if st else None,
            "connected_s": st.get("connected_s") if st else None,
            "ipv6": ipv6,
            "link_pct": nb.get("link_pct"),
            "ipv4": nb.get("ipv4"),
            "cost": cost,
        })

    # Stations Babel has no neighbour for yet. Only safe to list when no Babel
    # row is left unmatched (else the station is one of those rows).
    if unmatched_babel == 0:
        for st in stations:
            if st["mac"] in matched_macs:
                continue
            peers.append({
                "mac": st["mac"],
                "inactive_ms": st.get("inactive_ms"),
                "signal_avg_dbm": st.get("signal_avg_dbm"),
                "plink": st.get("plink"),
                "connected_s": st.get("connected_s"),
                "ipv6": mac_to_ipv6.get(st["mac"]),
                "link_pct": None,
                "ipv4": None,
                "cost": None,
            })
    peers.sort(key=lambda p: p.get("ipv4") or p.get("ipv6") or p.get("mac") or "")
    return peers


def wifi_peers(port: int = 33123, timeout: float = 2.0) -> list[dict]:
    """Direct Wi-Fi mesh (wlan1) peers — see link_peers."""
    return link_peers("wlan1", port, timeout)


def halow_peers(port: int = 33123, timeout: float = 2.0) -> list[dict]:
    """Direct HaLow mesh (halow0) peers — see link_peers."""
    return link_peers("halow0", port, timeout)


def _int_before(line: str, unit: str) -> int | None:
    """Return the integer token immediately before `unit` in `line`, or None.

    Tolerant of the `iw station dump` layout ("signal avg:\t-5 dBm") where the
    value and its unit are the last two whitespace-separated tokens.
    """
    toks = line.replace("\t", " ").split()
    if unit in toks:
        i = toks.index(unit)
        if i > 0:
            try:
                return int(toks[i - 1])
            except ValueError:
                return None
    return None


def babel_neighbours(port: int = 33123, timeout: float = 2.0) -> list[dict]:
    """Parse Babel's local read-only monitor socket for current neighbours.

    Returns [] both when there are no neighbours and when the dump failed; use
    babel_neighbours_checked() where those two must be told apart.
    """
    return _parse_neighbours(_babel_dump(port, timeout))


def _dump_complete(buf: bytes) -> bool:
    """True if a dump holds the header "ok" AND the end-of-dump "ok".

    A refused/timed-out/truncated read lacks the second "ok"; treating that as
    an empty neighbour table would look like every link dropping at once.
    """
    return sum(1 for ln in buf.split(b"\n") if ln.strip() == b"ok") >= 2


def babel_neighbours_checked(port: int = 33123, timeout: float = 2.0) -> list[dict] | None:
    """Like babel_neighbours(), but None when the dump failed or was incomplete."""
    buf = _babel_dump(port, timeout)
    if not _dump_complete(buf):
        return None
    return _parse_neighbours(buf)


def _parse_neighbours(buf: bytes) -> list[dict]:
    neighbours: list[dict] = []
    if not buf:
        return neighbours

    via_to_ipv4 = _via_to_ipv4(buf)
    for line in buf.decode(errors="replace").splitlines():
        parts = line.split()
        # Format: add neighbour <id> address <ip> if <iface> reach <hex>
        #         ureach <hex> rxcost <n> txcost <n> cost <n>
        if len(parts) >= 4 and parts[0] == "add" and parts[1] == "neighbour":
            entry = {"id": parts[2]}
            for i in range(3, len(parts) - 1, 2):
                entry[parts[i]] = parts[i + 1]
            # Resolve a human-usable IPv4 from the neighbour's advertised route.
            entry["ipv4"] = via_to_ipv4.get(entry.get("address", ""))
            # reach is a 16-bit hex history of recent hellos; expose it as a
            # link-quality percentage (bits set / 16) instead of raw hex.
            try:
                bits = bin(int(entry.get("reach", "0"), 16)).count("1")
                entry["link_pct"] = round(bits / 16 * 100)
            except ValueError:
                entry["link_pct"] = None
            neighbours.append(entry)
    return neighbours


def neighbour_nodes(nbrs: list[dict] | None = None) -> list[dict]:
    """Collapse Babel neighbours to one row per *node*, not per link.

    One node reached over several radios (e.g. wlan1 + halow0) yields several
    Babel neighbour entries — one per interface — all resolving to the same mesh
    IPv4. For the header's "connected" count we want distinct nodes, so we group
    by IPv4 (falling back to the link-local address when no IPv4 is resolved yet)
    and list every interface each node is reached over.

    Returns: [{"node": "10.20.1.52", "ifaces": ["halow0", "wlan1"]}], sorted.
    """
    if nbrs is None:
        nbrs = babel_neighbours()
    by_node: dict[str, set[str]] = {}
    for n in nbrs:
        key = n.get("ipv4") or n.get("address") or n.get("id", "")
        iface = n.get("if")
        ifaces = by_node.setdefault(key, set())
        if iface:
            ifaces.add(iface)
    return [
        {"node": node, "ifaces": sorted(ifaces)}
        for node, ifaces in sorted(by_node.items())
    ]


def _parse_link(out: dict) -> None:
    """Fill oper-state and bridge master from `ip -o link show`.

    Existence/state MUST come from the link table, not the addr table: a bridge
    member like wlan0 (AP enslaved to br-lan) carries no IP, so it never appears
    in `ip addr` and was wrongly reported "absent".
    """
    try:
        r = subprocess.run(["ip", "-o", "link", "show"], capture_output=True, text=True, check=False)
    except FileNotFoundError:
        return
    for line in r.stdout.splitlines():
        f = line.split()
        # e.g.: "3: wlan0: <...,UP,LOWER_UP> mtu 1500 ... master br-lan state UP ..."
        if len(f) < 2:
            continue
        name = f[1].rstrip(":")
        if name not in out:
            continue
        out[name]["state"] = "present"
        if "state" in f:
            oper = f[f.index("state") + 1]
            # 802.11s mesh interfaces sit in DORMANT forever by kernel design,
            # even while fully associated and routing. The link is genuinely
            # carrying traffic when LOWER_UP is set in the flags field (f[2],
            # e.g. "<...,UP,LOWER_UP>"), so report that as UP; a truly down
            # radio lacks LOWER_UP and stays DORMANT.
            if oper == "DORMANT" and len(f) > 2 and "LOWER_UP" in f[2]:
                oper = "UP"
            out[name]["oper_state"] = oper
        if "master" in f:
            out[name]["master"] = f[f.index("master") + 1]


def iface_addrs(names: tuple[str, ...] = ("wlan1", "halow0", "br-lan", "wlan0", "eth0")) -> dict:
    """Return {iface: {state, oper_state, master?, addrs[]}}.

    Merges `ip -o link` (existence/state/bridge master) with `ip -o addr`
    (addresses) so address-less bridge members are reported correctly.
    """
    out: dict[str, dict] = {n: {"state": "absent", "addrs": []} for n in names}
    _parse_link(out)
    try:
        r = subprocess.run(["ip", "-o", "addr", "show"], capture_output=True, text=True, check=False)
    except FileNotFoundError:
        return out
    for line in r.stdout.splitlines():
        f = line.split()
        if len(f) < 4:
            continue
        name = f[1]
        if name in out and f[2] in ("inet", "inet6"):
            out[name]["addrs"].append(f[3])
    return out


# Interfaces a client can reach this node on, with the label shown in the web UI.
REACH_IFACES = (
    ("br-lan", "Node Wi-Fi"),
    ("wlan1", "Mesh"),
    ("halow0", "HaLow mesh"),
    ("eth0", "Ethernet"),
    ("tailscale0", "Tailscale"),
)


def reach_addrs() -> list[dict]:
    """Return [{label, ip}] — this node's IPv4 address on each link that is up."""
    ifaces = iface_addrs(tuple(n for n, _ in REACH_IFACES))
    out: list[dict] = []
    for name, label in REACH_IFACES:
        # tailscale0 is a tun device: its oper-state is UNKNOWN while working.
        if ifaces[name].get("oper_state") not in ("UP", "UNKNOWN"):
            continue
        out += [{"label": label, "ip": a.split("/")[0]}
                for a in ifaces[name]["addrs"] if ":" not in a]
    return out


def unit_states(units: tuple[str, ...] = ("systemd-networkd", "nucleus-mesh", "babeld", "smcroute", "hostapd")) -> dict:
    """Return {unit: active|inactive|failed|...} via systemctl is-active."""
    states: dict[str, str] = {}
    for u in units:
        r = subprocess.run(["systemctl", "is-active", f"{u}.service"], capture_output=True, text=True, check=False)
        states[u] = r.stdout.strip() or "unknown"
    return states


# ── Mesh node last-seen tracker ────────────────────────────────
# Babel only reports who is reachable *now*; it keeps no history. This records
# when each mesh node (direct or multi-hop) was last in the installed route
# table, so a lost node stays listed with its age instead of vanishing.
# In-memory only: nucleusd's background thread feeds it every MESH_POLL_S, and
# every collect() folds in its own snapshot too.
MESH_POLL_S = 5
MESH_MAX_AGE_S = 900  # 15 min, same as the LoRa node list

_mesh_lock = threading.Lock()
_mesh_nodes: dict[str, dict] = {}
_mesh_started = False


def _mesh_update(routes: list[dict], now: float) -> None:
    """Fold one babel_routes() snapshot into the last-seen table.

    Nodes in the snapshot are reachable and seen `now`. Nodes missing from it
    are lost (including when babeld is unreachable: no babel, no connection) and
    keep their last route + time until MESH_MAX_AGE_S, then are dropped.
    """
    with _mesh_lock:
        present = set()
        for r in routes:
            _mesh_nodes[r["node"]] = {**r, "reachable": True, "last_seen": now}
            present.add(r["node"])
        for node, n in list(_mesh_nodes.items()):
            if node in present:
                continue
            if now - n["last_seen"] > MESH_MAX_AGE_S:
                del _mesh_nodes[node]
            else:
                n["reachable"] = False


def mesh_nodes() -> list[dict]:
    """Every mesh node seen in the last MESH_MAX_AGE_S, sorted by node IP.

    Each entry: node, via, metric, direct (last known route), reachable,
    last_seen (epoch seconds).
    """
    with _mesh_lock:
        return sorted((dict(n) for n in _mesh_nodes.values()), key=lambda n: n["node"])


def _mesh_loop() -> None:
    while True:
        try:
            _mesh_update(babel_routes(), time.time())
        except Exception:  # never let one bad poll kill the tracker
            pass
        time.sleep(MESH_POLL_S)


def start_mesh_tracker() -> None:
    """Start the background last-seen poller (idempotent). Called by nucleusd."""
    global _mesh_started
    with _mesh_lock:
        if _mesh_started:
            return
        _mesh_started = True
    threading.Thread(target=_mesh_loop, name="mesh-tracker", daemon=True).start()


def mesh_rf_mismatch(enabled: bool | None, blocked: bool | None) -> bool | None:
    """True when the wlan1 radio's live rfkill state disagrees with mesh.enabled.

    mesh.enabled is the source of truth and apply / nucleus-rf.service enforce it,
    so normally enabled == (not blocked). A mismatch means the live radio drifted
    from config (e.g. config flipped on but apply hasn't run yet, or the radio was
    rfkill'd outside nucleusd) and the operator should apply or reboot. Returns
    None when either side is unknown, so the UI never raises a false alarm.
    """
    if enabled is None or blocked is None:
        return None
    return enabled == blocked


def radios() -> dict:
    """Per-radio on/off state for the Radios UI page (Phase 4/5).

    Combines the config source-of-truth with live hardware/unit state:
      * mesh (wlan1) — config mesh.enabled + live phy1 rfkill soft-block.
      * meshtastic   — config tx_enabled (receive-only when false) + meshtasticd unit.
      * ap (wlan0)   — live only (outside the pipeline): phy0 rfkill + hostapd unit.
      * eth0_dhcp    — config eth0.mode: lan = DHCP server, wan = DHCP client.

    Each radio reports `on` as the operator-facing state. `rf_blocked` is the live
    rfkill view (None = unknown, e.g. off-box or phy absent). `mesh.rf_mismatch`
    flags the live wlan1 radio disagreeing with mesh.enabled. All best-effort:
    config-load or rfkill failures degrade to None rather than raising.
    """
    from . import rf
    try:
        from . import config as cfgio
        cfg = cfgio.load()
    except Exception:  # noqa: BLE001 — status must never raise
        cfg = None

    def _blocked(iface: str):
        phy = rf.phy_for_iface(iface)
        return rf.is_blocked(phy) if phy else None

    units = unit_states(("meshtasticd", "hostapd", "nucleus-halow"))
    mesh_enabled = cfg.mesh.enabled if cfg else None
    tx_enabled = cfg.meshtastic.tx_enabled if cfg else None
    mesh_blocked = _blocked(rf.MESH_IFACE)
    ap_blocked = _blocked(rf.AP_IFACE)

    # HaLow: operator-facing on = config halow.enabled AND the halow0 interface is
    # live. Report the REAL S1G channel/bandwidth from config (the driver only ever
    # shows the 5 GHz stand-ins to iw — see docs/halow.md §6), never a stand-in.
    halow_enabled = cfg.halow.enabled if cfg else None
    halow_present = iface_addrs(("halow0",))["halow0"].get("state") != "absent"

    return {
        "mesh": {
            "on": mesh_enabled,
            "rf_blocked": mesh_blocked,
            # Live radio disagrees with config (apply/reboot needed); None = unknown.
            "rf_mismatch": mesh_rf_mismatch(mesh_enabled, mesh_blocked),
            "persistent": True,
        },
        "halow": {
            # on = enabled in config AND the radio's interface exists.
            "on": (bool(halow_enabled) and halow_present) if cfg else None,
            "enabled": halow_enabled,
            "present": halow_present,
            "channel": cfg.halow.channel if cfg else None,
            "bandwidth_mhz": cfg.halow.bandwidth_mhz if cfg else None,
            "freq_mhz": cfg.halow_freq_mhz if cfg else None,
            "service": units.get("nucleus-halow"),
            "persistent": True,
        },
        "meshtastic": {
            # "on" here means TX allowed; off = receive-only (radio still RX's).
            "on": tx_enabled,
            "receive_only": (tx_enabled is False),
            "daemon": units.get("meshtasticd"),
            "persistent": True,
        },
        "ap": {
            # Live only: on when hostapd is active AND phy0 isn't soft-blocked.
            "on": (units.get("hostapd") == "active" and ap_blocked is False),
            "rf_blocked": ap_blocked,
            "hostapd": units.get("hostapd"),
            "persistent": False,  # resets ON at boot (README §4)
        },
        "eth0_dhcp": {
            # on = eth0 serves DHCP (mode lan); off = DHCP client (mode wan).
            "on": (cfg.eth0.mode == "lan") if cfg else None,
            "persistent": True,
        },
    }


def collect() -> dict:
    routes = babel_routes()
    _mesh_update(routes, time.time())
    nbrs = babel_neighbours()
    return {
        "interfaces": iface_addrs(),
        "services": unit_states(),
        "babel_neighbours": nbrs,
        "neighbour_nodes": neighbour_nodes(nbrs),
        "babel_routes": routes,
        "mesh_nodes": mesh_nodes(),
        "wifi_peers": wifi_peers(),
        "halow_peers": halow_peers(),
        "meshtastic": {"services": unit_states(
            ("meshtasticd", "cot-bridge", "nucleus-meshtastic-init"))},
        "radios": radios(),
    }
