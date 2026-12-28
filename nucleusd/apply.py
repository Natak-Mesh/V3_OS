"""Render -> diff -> restart engine.

This is the heart of the "config.yaml is the only thing you edit" model. It
renders every Jinja2 template against the validated config, writes only the
files whose content actually changed, and restarts only the systemd units whose
inputs changed. Idempotent: re-running with no config change touches nothing.

Importable as a plain module (used by both the CLI and the REST API), so the
apply logic exists in exactly one place.
"""

from __future__ import annotations

import pwd
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

# Reticulum daemon (rnsd) runs as this user; its config lives in ~/.reticulum.
RETI_USER = "natak"
RETI_CONFIG = Path(f"/home/{RETI_USER}/.reticulum/config")
# modem73 soundmodem launch script (rendered) + its enable/disable-driven unit.
MODEM73_UP_SCRIPT = Path("/opt/nucleus/bin/nucleus-modem73-up.sh")
MODEM73_UNIT = "nucleus-modem73"

# nginx reverse-proxy paths (port-less .local + by-IP access to the :8080 UI).
NGINX_VHOST = Path("/etc/nginx/sites-available/nucleus")
NGINX_ENABLED = Path("/etc/nginx/sites-enabled/nucleus")
NGINX_DEFAULT = Path("/etc/nginx/sites-enabled/default")
NGINX_HTPASSWD = Path("/etc/nginx/nucleus.htpasswd")
# Generated udev rule binding recognised USB devices to /dev/nucleus/<role>.
USB_UDEV_RULE = Path("/etc/udev/rules.d/60-nucleus-usb.rules")
# HaLow (802.11ah) generated artifacts.
HALOW_SUPPLICANT_CONF = Path("/etc/wpa_supplicant/wpa_supplicant-halow.conf")
HALOW_UP_SCRIPT = Path("/opt/nucleus/bin/nucleus-halow-up.sh")
HALOW_MODPROBE_CONF = Path("/etc/modprobe.d/nucleus-morse.conf")
# Local names: DNS for br-lan clients (answers <serial>.local offline) and the
# extra mDNS short name. Both units are static (system/systemd); apply enables
# them and restarts each when its rendered config changes.
DNSMASQ_CONF = Path("/etc/nucleus/dnsmasq-nucleus.conf")
DNS_UNIT = "nucleus-dns"
MDNS_ALIAS_ENV = Path("/etc/nucleus/mdns-alias.env")
MDNS_ALIAS_UNIT = "nucleus-mdns-alias"
# The node's own DNS: global systemd-resolved server, so a mesh-only node (no
# eth0 DHCP DNS; wlan1 DORMANT so per-link DNS is ignored) can still resolve.
RESOLVED_CONF = Path("/etc/systemd/resolved.conf.d/90-nucleus.conf")
RESOLVED_UNIT = "systemd-resolved"
CERT_DIR = Path("/etc/nucleus/certs")
CERT_CRT = CERT_DIR / "nucleus-web.crt"
CERT_KEY = CERT_DIR / "nucleus-web.key"
# eth0 handoff NetworkManager -> systemd-networkd (see _reconcile_eth0_nm).
ETH0_NETWORK = Path("/etc/systemd/network/40-eth0.network")
NM_ETH0_CONF = Path("/etc/NetworkManager/conf.d/nucleus-eth0.conf")
NM_ETH0_CONF_CONTENT = (
    "[device-nucleus-eth0]\n"
    "match-device=interface-name:eth0\n"
    "managed=0\n"
)
NETPLAN_DIR = Path("/etc/netplan")
_NETPLAN_ETH0_RE = re.compile(r"^[ \t]+eth0:[ \t]*$", re.MULTILINE)

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from . import rf, status
from .schema import HALOW_IFACE, NucleusConfig

# Meshtastic daemon exposes its API on localhost; the CLI drives it the same way
# radio_init does. Module-level so tests can monkeypatch subprocess.run.
import sys as _sys
MESHTASTIC_CLI = [_sys.executable, "-m", "meshtastic", "--host", "localhost"]

# Mesh units restarted together on a wlan1 blocked->unblocked transition.
# nucleus-mesh brings wlan1 up; babeld/smcroute route over it.
MESH_UNITS = ["nucleus-mesh", "babeld", "smcroute"]
# Only nucleus-mesh is owned by mesh.enabled. babeld/smcroute also serve HaLow
# and the eth0 hard line, so their on/off comes from _routing_units_wanted().
MESH_RADIO_UNIT = "nucleus-mesh"

# HaLow service, enable/disable-driven by halow.enabled (like meshtasticd/rnsd).
# It's in NET_GROUP_ORDER so the group bounce restarts it when its inputs change,
# but it must be dropped from that bounce when HaLow is disabled (same pattern as
# MESH_UNITS) so a disabled HaLow never comes back up.
HALOW_UNIT = "nucleus-halow"

# Host-firewall unit (UFW + eth0 WAN NAT). Deliberately NOT in NET_GROUP_ORDER:
# it is decoupled from the mesh-radio group so it applies even when wlan1 is
# RF-killed. apply() restarts it directly when nucleus-firewall.sh changes.
FIREWALL_UNIT = "nucleus-firewall"

TEMPLATE_DIR = Path(__file__).parent / "templates"

# Each target maps a rendered template to its destination and the units that
# must restart when it changes. Order matters: networkd first, then mesh join,
# then the routing daemons that depend on the interfaces existing.
@dataclass(frozen=True)
class Target:
    template: str
    dest: Path
    units: tuple[str, ...] = ()
    mode: int = 0o644


# brlan-setup (static unit, system/systemd/brlan-setup.service) enslaves wlan0
# into br-lan after hostapd has put it in AP mode. Reloading networkd or
# restarting hostapd drops wlan0 out of br-lan (no AP DHCP), so every target
# that bounces either of those must also re-run brlan-setup.
TARGETS: list[Target] = [
    Target("networkd/20-br-lan.netdev.j2", Path("/etc/systemd/network/20-br-lan.netdev"), ("systemd-networkd", "brlan-setup")),
    Target("networkd/21-br-lan.network.j2", Path("/etc/systemd/network/21-br-lan.network"), ("systemd-networkd", "brlan-setup")),
    Target("networkd/30-wlan0.network.j2", Path("/etc/systemd/network/30-wlan0.network"), ("systemd-networkd", "brlan-setup")),
    Target("networkd/40-eth0.network.j2", Path("/etc/systemd/network/40-eth0.network"), ("systemd-networkd", "brlan-setup")),
    Target("networkd/10-wlan1.network.j2", Path("/etc/systemd/network/10-wlan1.network"), ("systemd-networkd", "brlan-setup")),
    Target("networkd/12-halow0.network.j2", Path("/etc/systemd/network/12-halow0.network"), ("systemd-networkd", "brlan-setup", "nucleus-halow")),
    Target("wpa_supplicant-mesh.conf.j2", Path("/etc/wpa_supplicant/wpa_supplicant-mesh.conf"), ("nucleus-mesh",), 0o600),
    Target("wpa_supplicant-halow.conf.j2", HALOW_SUPPLICANT_CONF, ("nucleus-halow",), 0o600),
    Target("nucleus-mesh-up.sh.j2", Path("/opt/nucleus/bin/nucleus-mesh-up.sh"), ("nucleus-mesh",), 0o755),
    # Host firewall (UFW) + eth0 WAN NAT. Its unit (nucleus-firewall) is kept OUT
    # of NET_GROUP_ORDER on purpose: it must NOT be coupled to the mesh-radio
    # group bounce (that coupling is the bug this split fixes). apply restarts it
    # directly when this script changes — see the explicit handling in apply().
    Target("nucleus-firewall.sh.j2", Path("/opt/nucleus/bin/nucleus-firewall.sh"), (FIREWALL_UNIT,), 0o755),
    Target("nucleus-halow-up.sh.j2", HALOW_UP_SCRIPT, ("nucleus-halow",), 0o755),
    # modprobe.d conf for the Morse driver country — no unit (modprobe, not systemd).
    Target("nucleus-morse.conf.j2", HALOW_MODPROBE_CONF, ()),
    Target("babeld.conf.j2", Path("/etc/babeld.conf"), ("babeld",)),
    Target("smcroute.conf.j2", Path("/etc/smcroute.conf"), ("smcroute",)),
    Target("hostapd.conf.j2", Path("/etc/hostapd/hostapd.conf"), ("hostapd", "brlan-setup")),
    Target("meshtasticd-config.yaml.j2", Path("/etc/meshtasticd/config.yaml"), ("meshtasticd",)),
    # rnsd is enable/disable-driven like meshtasticd (handled in apply()), and
    # the file must land owned by RETI_USER — see _write_reticulum below.
    Target("reticulum-config.j2", RETI_CONFIG, ("rnsd",)),
    # modem73 launch script. Its unit is enable/disable-driven (handled in apply()
    # via _reconcile_modem73), so no unit is listed here — a plain restart must not
    # start a unit we may be about to disable.
    Target("nucleus-modem73-up.sh.j2", MODEM73_UP_SCRIPT, (), 0o755),
    # USB device → /dev/nucleus/<role> udev rule. udev is not a systemd unit, so
    # a change triggers a udevadm reload/trigger specially in apply() (no units).
    Target("60-nucleus-usb.rules.j2", USB_UDEV_RULE, ()),
    # nginx reverse proxy — reload (not restart) handled specially in apply().
    Target("nginx-nucleus.conf.j2", NGINX_VHOST, ()),
    # HTTP Basic credentials for web UI over eth0 — reload nginx on change.
    Target("nucleus.htpasswd.j2", NGINX_HTPASSWD, ()),
    # Local names — enable/restart handled in apply() via _reconcile_local_names.
    Target("dnsmasq-nucleus.conf.j2", DNSMASQ_CONF, ()),
    Target("nucleus-mdns-alias.env.j2", MDNS_ALIAS_ENV, ()),
    # Node DNS — systemd-resolved restarted directly in apply() on change (it is
    # not in NET_GROUP_ORDER; a DNS change must not bounce the mesh).
    Target("resolved-nucleus.conf.j2", RESOLVED_CONF, (RESOLVED_UNIT,)),
]


@dataclass
class ApplyResult:
    changed: list[str] = field(default_factory=list)
    units_restarted: list[str] = field(default_factory=list)
    dry_run: bool = False


def _env() -> Environment:
    return Environment(
        loader=FileSystemLoader(str(TEMPLATE_DIR)),
        undefined=StrictUndefined,  # fail loudly on a missing variable
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
    )


def render_all(cfg: NucleusConfig) -> dict[str, str]:
    """Render every template to a {dest_path: content} map. Pure, no writes.

    Used directly by unit tests to assert output off-box.
    """
    env = _env()
    ctx = cfg.render_context()
    return {str(t.dest): env.get_template(t.template).render(**ctx) for t in TARGETS}


def _write_if_changed(dest: Path, content: str, mode: int) -> bool:
    """Write only if content differs. Returns True if the file changed."""
    if dest.exists() and dest.read_text() == content:
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(content)
    dest.chmod(mode)
    return True


# Links reconfigured (not just reloaded) when the network group is rebuilt.
# `networkctl reload` only re-reads files; existing links need `reconfigure` to
# actually re-apply their config.
NETWORKD_LINKS = ("br-lan", "wlan1", "halow0", "eth0", "wlan0")

# The network group: if ANY of these targets change we restart the whole group
# in a fixed order, because bouncing one (wlan1/br-lan/hostapd) leaves the others
# running against stale interfaces and multicast memberships. nucleus-halow runs
# after nucleus-mesh (the HaLow join is independent, but ordered after the primary
# mesh) and before the routing daemons that bind to halow0.
NET_GROUP_ORDER = ["systemd-networkd", "nucleus-mesh", "nucleus-halow", "hostapd", "brlan-setup", "babeld", "smcroute"]


def _restart(units: list[str]) -> None:
    if not units:
        return
    # networkd is reconfigured per-link, everything else restarted.
    for unit in units:
        if unit == "systemd-networkd":
            # reload picks up new/removed .network files; reconfigure re-applies
            # config to existing links (reconfigure alone won't load a new file).
            subprocess.run(["networkctl", "reload"], check=False)
            subprocess.run(["networkctl", "reconfigure", *NETWORKD_LINKS], check=False)
        else:
            subprocess.run(["systemctl", "restart", f"{unit}.service"], check=False)


def _set_service(unit: str, want_on: bool) -> None:
    """Enable+start or stop+disable a unit to match desired state. Idempotent."""
    if want_on:
        subprocess.run(["systemctl", "enable", "--now", f"{unit}.service"], check=False)
    else:
        subprocess.run(["systemctl", "disable", "--now", f"{unit}.service"], check=False)


def _reconcile_meshtastic(cfg: NucleusConfig) -> list[str]:
    """Enable/disable meshtasticd + cot-bridge to match the config flags.

    Runs after templates are written so the units start against fresh config.
    The cot-bridge only runs when meshtasticd is enabled AND cot_bridge is on.
    Returns the list of units whose enabled-state was reconciled.
    """
    m = cfg.meshtastic
    touched: list[str] = []
    _set_service("meshtasticd", m.enabled)
    touched.append("meshtasticd")
    _set_service("nucleus-meshtastic-init", m.enabled)
    touched.append("nucleus-meshtastic-init")
    _set_service("cot-bridge", m.enabled and m.cot_bridge)
    touched.append("cot-bridge")
    return touched


def _routing_units_wanted(cfg: NucleusConfig) -> dict[str, bool]:
    """Desired on/off for each MESH_UNITS member.

    nucleus-mesh follows mesh.enabled alone. babeld/smcroute stay up while any
    link needs them (wlan1, HaLow, or the eth0 hard line), so turning the wlan1
    mesh off no longer takes routing/multicast down for the other links.
    """
    return {
        MESH_RADIO_UNIT: cfg.mesh.enabled,
        "babeld": cfg.babeld_enabled,
        "smcroute": cfg.smcroute_enabled,
    }


def _unwanted_net_units(cfg: NucleusConfig) -> set[str]:
    """MESH_UNITS that must NOT be (re)started by the network-group bounce."""
    return {u for u, on in _routing_units_wanted(cfg).items() if not on}


def _unit_active(unit: str) -> bool:
    return subprocess.run(["systemctl", "is-active", "--quiet", f"{unit}.service"],
                          check=False).returncode == 0


def _prime_mesh_neighbours(timeout: float = 30) -> None:
    """Ping each Babel wlan1 neighbour's link-local once after the mesh is re-enabled.

    Babel talks multicast only, so after a mesh off/on nothing sends unicast IPv6
    to peers and `ip -6 neigh` stays empty; status can then not join the `iw`
    signal/seen to the Babel row. One ping per peer creates the entry. Polls for
    `timeout` seconds so peers that rejoin a little later are caught too.
    """
    done: set[str] = set()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for nb in status.babel_neighbours():
            addr = nb.get("address")
            if nb.get("if") != rf.MESH_IFACE or not addr or addr in done:
                continue
            r = subprocess.run(["ping", "-6", "-c1", "-W1", f"{addr}%{rf.MESH_IFACE}"],
                               capture_output=True, check=False)
            if r.returncode == 0:
                done.add(addr)
        time.sleep(2)


def _reconcile_rf(cfg: NucleusConfig) -> list[str]:
    """Reconcile the wlan1 mesh RF + units to match config. Idempotent.

    Two coupled actions, matching nucleus-rf.service's boot behaviour:
      * rfkill phy1 (via rf.py) to block/unblock the mesh radio, and
      * enable/disable nucleus-mesh to match mesh.enabled, and babeld/smcroute
        to match whether any link (wlan1, HaLow, eth0) still needs them.

    Turning the mesh back ON is NOT just an unblock. rfkill-down drops wlan1's
    IPv6 link-local and leaves wpa_supplicant disconnected, so the radio comes
    back but the mesh does not: babeld ignores a link-local-less interface and no
    peer can see this node. `enable --now` is a no-op when the units are already
    running, so coming out of a block we must RESTART the mesh units to redo the
    SAE join (nucleus-mesh) and rebind babeld/smcroute. We only do that on the
    actual blocked->unblocked transition, keeping a steady-state apply idempotent.

    Only the wlan1 mesh is config-driven; the AP (wlan0) is outside the pipeline
    (README §4) and is not touched here. Returns the units whose state was set.
    """
    enabled = cfg.mesh.enabled
    wanted = _routing_units_wanted(cfg)
    was_blocked = rf.is_blocked(rf.phy_for_iface(rf.MESH_IFACE) or "")

    if enabled:
        # Unblock the radio first, then (re)start the mesh units. On a real
        # off->on transition restart them so the join + link-local come back;
        # otherwise just ensure they are enabled and running (idempotent).
        mesh_was_off = not _unit_active(MESH_RADIO_UNIT)
        rf.set_iface_blocked(rf.MESH_IFACE, blocked=False)
        for unit in MESH_UNITS:
            _set_service(unit, wanted[unit])
        if was_blocked:
            _restart([u for u in NET_GROUP_ORDER if u in MESH_UNITS])
        if mesh_was_off:
            # Non-daemon: lets a CLI apply finish priming before it exits.
            threading.Thread(target=_prime_mesh_neighbours).start()
    else:
        # Stop the wlan1 join (and any routing no other link needs) before the
        # radio goes away, then block the phy. babeld/smcroute keep running
        # for HaLow / eth0 when those are enabled.
        for unit in MESH_UNITS:
            _set_service(unit, wanted[unit])
        rf.set_iface_blocked(rf.MESH_IFACE, blocked=True)
    return list(MESH_UNITS)


def _reconcile_halow(cfg: NucleusConfig, changed: list[str]) -> list[str]:
    """Enable/disable nucleus-halow to match halow.enabled; restart on conf change.

    HaLow is an optional plug-in radio. The unit BindsTo/After the halow0 device,
    so STARTING it while the radio is absent blocks on the device job until
    systemd's timeout (~90 s), stalling every apply. So:

      * enabled + halow0 present -> enable --now (and restart if the supplicant
        conf or up-script changed, so a live channel/bandwidth edit rejoins the
        mesh without a reboot or module reload).
      * enabled + halow0 absent  -> enable only (no start). Plugging the radio in
        later starts it via the udev SYSTEMD_WANTS rule, exactly as before.
      * disabled                 -> disable --now (never blocks).

    Returns the units touched.
    """
    if not cfg.halow.enabled:
        _set_service(HALOW_UNIT, False)
        return [HALOW_UNIT]
    if not rf.iface_present(HALOW_IFACE):
        subprocess.run(["systemctl", "enable", f"{HALOW_UNIT}.service"], check=False)
        return [HALOW_UNIT]
    _set_service(HALOW_UNIT, True)
    if str(HALOW_SUPPLICANT_CONF) in changed or str(HALOW_UP_SCRIPT) in changed:
        _restart([HALOW_UNIT])
    return [HALOW_UNIT]


def _meshtastic_cli(args: list[str], timeout: int = 120) -> tuple[int, str]:
    """Run the meshtastic CLI against the local daemon; never raise."""
    try:
        r = subprocess.run(MESHTASTIC_CLI + args, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except Exception as e:  # noqa: BLE001 — best-effort radio control
        return -1, str(e)


def _meshtastic_get_bool(key: str) -> bool | None:
    """Read a boolean firmware setting via `meshtastic --get <key>`.

    Returns True/False, or None if the value can't be read/parsed (radio absent,
    daemon down). Output line looks like 'lora.tx_enabled: True'.
    """
    rc, out = _meshtastic_cli(["--get", key], timeout=30)
    if rc != 0:
        return None
    for line in out.splitlines():
        if key in line:
            val = line.split(":", 1)[-1].strip().lower()
            if val in ("true", "1"):
                return True
            if val in ("false", "0"):
                return False
    return None


def _reconcile_meshtastic_tx(cfg: NucleusConfig) -> bool:
    """Push lora.tx_enabled to the radio only when it differs from config.

    "Off" is receive-only: the radio stays powered and keeps RX, only TX stops.
    Best-effort and only runs when meshtasticd is enabled (no daemon = nothing to
    set). Returns True if a change was pushed (caller may need to wait for the
    radio to reboot, like a region change). A `lora.*` change can reboot the
    radio; callers handle that as the init path does.
    """
    if not cfg.meshtastic.enabled:
        return False
    want = cfg.meshtastic.tx_enabled
    current = _meshtastic_get_bool("lora.tx_enabled")
    if current is None or current == want:
        return False  # unreadable (leave alone) or already correct
    _meshtastic_cli(["--set", "lora.tx_enabled", "true" if want else "false"])
    return True


def _chown_reticulum() -> None:
    """Give the rnsd config (and its dir) back to RETI_USER.

    apply() runs as root, but rnsd runs as RETI_USER and must own its config
    directory (0700) and file, or it refuses to read them. Idempotent.
    """
    try:
        ent = pwd.getpwnam(RETI_USER)
    except KeyError:
        return  # user absent (e.g. off-box test host); nothing to own
    import os
    d = RETI_CONFIG.parent
    d.mkdir(parents=True, exist_ok=True)
    os.chown(d, ent.pw_uid, ent.pw_gid)
    d.chmod(0o700)
    if RETI_CONFIG.exists():
        os.chown(RETI_CONFIG, ent.pw_uid, ent.pw_gid)


def _reconcile_reticulum(cfg: NucleusConfig) -> list[str]:
    """Enable/disable rnsd to match reticulum.enabled. Returns units touched."""
    _set_service("rnsd", cfg.reticulum.enabled)
    return ["rnsd"]


def _reconcile_modem73(cfg: NucleusConfig, changed: list[str]) -> list[str]:
    """Enable/disable nucleus-modem73 to match reticulum.modem73_enabled; restart
    it if its launch script changed.

    Mirrors _reconcile_meshtastic/_reconcile_halow: enable-driven, not a plain
    restart. The modem73 process opens the USB sound card + serial PTT; on a node
    without the adapter it just fails and systemd retries (harmless), the same
    posture as rnsd's RNode port. Returns the units touched.
    """
    want = cfg.reticulum.modem73_enabled
    _set_service(MODEM73_UNIT, want)
    if want and str(MODEM73_UP_SCRIPT) in changed:
        _restart([MODEM73_UNIT])
    return [MODEM73_UNIT]


def _reconcile_eth0_nm() -> list[str]:
    """Hand eth0 from NetworkManager to systemd-networkd. Idempotent.

    NetworkManager (netplan-eth0) and networkd (40-eth0.network) both running a
    DHCP client on eth0 makes the address flap between two leases. Only acts once
    networkd has its eth0 config AND systemd-resolved is active — resolved is what
    carries networkd's DHCP DNS into /etc/resolv.conf; without it, taking NM off
    eth0 leaves the node with no DNS. Otherwise NM keeps eth0 as before.

    Writes a [device] NM conf marking eth0 unmanaged (a separate keyfile
    unmanaged-devices= key would be overridden by unmanaged-devices.conf),
    removes NM's netplan file for eth0 so it is not regenerated, and only when
    something changed tells NM/networkd to apply it. Returns the paths changed.
    """
    if not ETH0_NETWORK.exists():
        return []
    if subprocess.run(["systemctl", "is-active", "--quiet", "systemd-resolved"],
                      check=False).returncode != 0:
        return []
    changed: list[str] = []
    if _write_if_changed(NM_ETH0_CONF, NM_ETH0_CONF_CONTENT, 0o644):
        changed.append(str(NM_ETH0_CONF))
    for f in sorted(NETPLAN_DIR.glob("90-NM-*.yaml")):
        if _NETPLAN_ETH0_RE.search(f.read_text()):
            f.unlink()
            changed.append(str(f))
    if changed:
        subprocess.run(["nmcli", "general", "reload", "conf"], check=False)
        subprocess.run(["nmcli", "device", "set", "eth0", "managed", "no"], check=False)
        subprocess.run(["networkctl", "reconfigure", "eth0"], check=False)
    return changed


def _global_ipv4s() -> list[str]:
    """Every global-scope IPv4 on the box, read live (not from config).

    Phones frequently reach a node by IP rather than the .local name, so the
    cert must carry IP SANs too or HTTPS-by-IP fails validation.
    """
    out = subprocess.run(
        ["ip", "-4", "-o", "addr", "show", "scope", "global"],
        capture_output=True, text=True, check=False,
    ).stdout
    ips: list[str] = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[2] == "inet":
            ip = parts[3].split("/")[0]
            if ip not in ips:
                ips.append(ip)
    return ips


def _reconcile_local_names(changed: list[str]) -> list[str]:
    """Keep nucleus-dns + nucleus-mdns-alias enabled and running; restart a
    unit when its rendered config changed. Idempotent."""
    restarted: list[str] = []
    for unit, conf in ((DNS_UNIT, DNSMASQ_CONF), (MDNS_ALIAS_UNIT, MDNS_ALIAS_ENV)):
        if str(conf) in changed:
            subprocess.run(["systemctl", "enable", f"{unit}.service"], check=False)
            _restart([unit])
            restarted.append(unit)
        else:
            _set_service(unit, True)
    return restarted


def _wanted_sans(names: list[str]) -> list[str]:
    """SAN set for the web cert: every .local name plus every global IPv4."""
    sans = [f"DNS:{n}" for n in names]
    sans += [f"IP:{ip}" for ip in _global_ipv4s()]
    return sans


def _cert_sans(path: Path) -> list[str]:
    """Read the SAN list from an existing cert, or [] if unreadable/missing."""
    if not path.exists():
        return []
    out = subprocess.run(
        ["openssl", "x509", "-in", str(path), "-noout", "-text"],
        capture_output=True, text=True, check=False,
    ).stdout
    sans: list[str] = []
    grab = False
    for line in out.splitlines():
        s = line.strip()
        if grab:
            for tok in s.split(","):
                tok = tok.strip()
                if tok.startswith(("DNS:", "IP Address:", "IP:")):
                    sans.append(tok.replace("IP Address:", "IP:"))
            break
        if "Subject Alternative Name" in s:
            grab = True
    return sans


def _ensure_web_cert(names: list[str]) -> bool:
    """Generate the self-signed web cert when missing or when SANs changed.

    Idempotent: leaves an up-to-date cert untouched. Returns True if it
    (re)generated the cert (so nginx should reload).
    """
    wanted = _wanted_sans(names)
    if CERT_CRT.exists() and CERT_KEY.exists():
        if sorted(_cert_sans(CERT_CRT)) == sorted(wanted):
            return False
    CERT_DIR.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "openssl", "req", "-x509", "-nodes", "-newkey", "rsa:2048",
            "-days", "3650",
            "-keyout", str(CERT_KEY),
            "-out", str(CERT_CRT),
            "-subj", f"/CN={names[0]}",
            "-addext", "subjectAltName=" + ",".join(wanted),
        ],
        check=False,
    )
    CERT_KEY.chmod(0o600)
    return True


def _reload_nginx() -> None:
    """Validate + reload nginx so the vhost/cert changes take effect."""
    if subprocess.run(["nginx", "-t"], capture_output=True).returncode == 0:
        subprocess.run(["systemctl", "reload", "nginx"], check=False)


def _reload_udev() -> None:
    """Reload udev rules and re-apply them so a changed rule file takes effect
    on already-attached devices (udev is not a systemd unit)."""
    subprocess.run(["udevadm", "control", "--reload"], check=False)
    subprocess.run(["udevadm", "trigger", "--subsystem-match=tty"], check=False)


def apply(cfg: NucleusConfig, dry_run: bool = False) -> ApplyResult:
    """Render, write changed files, restart affected units. Idempotent."""
    env = _env()
    ctx = cfg.render_context()
    result = ApplyResult(dry_run=dry_run)
    units_to_restart: set[str] = set()

    for t in TARGETS:
        content = env.get_template(t.template).render(**ctx)
        if dry_run:
            if not (t.dest.exists() and t.dest.read_text() == content):
                result.changed.append(str(t.dest))
                units_to_restart.update(t.units)
            continue
        if _write_if_changed(t.dest, content, t.mode):
            result.changed.append(str(t.dest))
            units_to_restart.update(t.units)

    # meshtasticd is enable/disable-driven (not just restart): reconcile its
    # unit state via _reconcile_meshtastic below, so drop it from the plain
    # restart set to avoid starting a unit we're about to disable.
    units_to_restart.discard("meshtasticd")
    # rnsd is enable/disable-driven too; reconcile below after chowning its
    # config so we never start it against a root-owned file it can't read.
    units_to_restart.discard("rnsd")
    # nucleus-halow is enable/disable-driven and restart-on-conf-change via
    # _reconcile_halow below (it's device-started by udev). Drop it from the plain
    # restart set so a group bounce doesn't start it against a stale conf or when
    # HaLow is disabled; _reconcile_halow owns its lifecycle.
    units_to_restart.discard(HALOW_UNIT)
    # nucleus-modem73 is enable/disable-driven and restart-on-script-change via
    # _reconcile_modem73 below. Its Target lists no units, so it should never be in
    # this set, but discard defensively (same posture as rnsd/halow above).
    units_to_restart.discard(MODEM73_UNIT)

    # Mesh units that config turns off are stopped by _reconcile_rf below and
    # must NOT be (re)started by the network-group bounce, or a disabled unit
    # would come straight back up. With the mesh off, only nucleus-mesh is
    # dropped while babeld/smcroute still serve HaLow / the eth0 hard line.
    units_to_restart -= _unwanted_net_units(cfg)

    if dry_run:
        return result

    # Mesh radio must be live before nucleus-mesh starts, so unblock phy1 before
    # the group restart. (Blocking on disable is done by _reconcile_rf, after the
    # units are stopped.) Idempotent — safe to also run inside _reconcile_rf.
    if cfg.mesh.enabled:
        rf.set_iface_blocked(rf.MESH_IFACE, blocked=False)

    # Host firewall: restart it on its own whenever nucleus-firewall.sh changed.
    # It is intentionally outside NET_GROUP_ORDER (so it never rides the mesh
    # bounce and applies even with wlan1 RF-killed), so the group logic below
    # won't touch it. Runs first: its duplicate filter must be loaded before
    # smcroute installs the mesh relay routes.
    if FIREWALL_UNIT in units_to_restart:
        _restart([FIREWALL_UNIT])
        result.units_restarted.append(FIREWALL_UNIT)

    if units_to_restart:
        # If any member of the network group changed, bounce the WHOLE group in a
        # fixed order — restarting only the changed unit leaves the others (babeld,
        # smcroute, hostapd, brlan-setup) bound to stale interfaces and multicast
        # memberships, the half-broken-until-reboot symptom. brlan-setup runs after
        # hostapd: it re-enslaves wlan0 into br-lan once the AP is up.
        if units_to_restart & set(NET_GROUP_ORDER):
            ordered = list(NET_GROUP_ORDER)
        else:
            ordered = [u for u in NET_GROUP_ORDER if u in units_to_restart]
        # Never start mesh units that config turns off (see the discard above).
        unwanted = _unwanted_net_units(cfg)
        ordered = [u for u in ordered if u not in unwanted]
        # Never (re)start nucleus-halow from the group bounce when HaLow is
        # disabled or its radio isn't plugged in: restarting a device-bound unit
        # with halow0 absent blocks on the device job until systemd's timeout.
        # _reconcile_halow owns its lifecycle; udev starts it on plug-in.
        if not (cfg.halow.enabled and rf.iface_present(HALOW_IFACE)):
            ordered = [u for u in ordered if u != HALOW_UNIT]
        _restart(ordered)
        result.units_restarted += ordered

    # Hand eth0 from NetworkManager to networkd once networkd has its config and
    # systemd-resolved is up to carry DNS (no-op otherwise / when already done).
    result.changed += _reconcile_eth0_nm()

    # Node DNS: restart systemd-resolved when its drop-in changed (outside the
    # network group, so a DNS change never bounces the mesh).
    if RESOLVED_UNIT in units_to_restart:
        _restart([RESOLVED_UNIT])
        result.units_restarted.append(RESOLVED_UNIT)

    # Local names: br-lan DNS (nucleus-dns) + mDNS short name. After the group
    # bounce so br-lan exists when dnsmasq binds to it.
    result.units_restarted += _reconcile_local_names(result.changed)

    # Reconcile the wlan1 mesh RF + units every apply (idempotent): rfkill phy1,
    # nucleus-mesh per mesh.enabled, babeld/smcroute per any link needing them.
    result.units_restarted += _reconcile_rf(cfg)

    # Reconcile the HaLow service to match halow.enabled every apply (idempotent),
    # and restart it if its supplicant conf / up-script changed (live re-join).
    result.units_restarted += _reconcile_halow(cfg, result.changed)

    # Reconcile meshtasticd + cot-bridge enabled-state every apply (cheap and
    # idempotent), then restart meshtasticd if its rendered config changed.
    result.units_restarted += _reconcile_meshtastic(cfg)
    if str(Path("/etc/meshtasticd/config.yaml")) in result.changed and cfg.meshtastic.enabled:
        _restart(["meshtasticd"])
    # Push lora.tx_enabled to the radio when it differs from config ("off" =
    # receive-only). Best-effort; only acts on a delta so it stays idempotent.
    _reconcile_meshtastic_tx(cfg)

    # modem73 soundmodem: reconcile its enabled-state (and restart on script
    # change) BEFORE rnsd, so its KISS socket is up when the Reticulum
    # TCPClientInterface attaches. Enable-driven; inert on nodes without the adapter.
    result.units_restarted += _reconcile_modem73(cfg, result.changed)

    # Reticulum: ensure rnsd owns its config, reconcile enabled-state, and
    # restart it if its rendered config changed (and it's enabled).
    _chown_reticulum()
    result.units_restarted += _reconcile_reticulum(cfg)
    if str(RETI_CONFIG) in result.changed and cfg.reticulum.enabled:
        _restart(["rnsd"])

    # USB udev rule: if the generated rule changed, reload udev and re-trigger so
    # /dev/nucleus/<role> links are (re)created for already-attached devices.
    if str(USB_UDEV_RULE) in result.changed:
        _reload_udev()
        result.units_restarted.append("udev")

    # nginx reverse proxy: ensure the self-signed cert matches current SANs,
    # enable our vhost, drop the stock default site, and reload if anything
    # changed. All idempotent.
    cert_changed = _ensure_web_cert(cfg.node.local_names)
    NGINX_ENABLED.parent.mkdir(parents=True, exist_ok=True)
    symlink_changed = False
    if not NGINX_ENABLED.is_symlink() or NGINX_ENABLED.resolve() != NGINX_VHOST:
        if NGINX_ENABLED.exists() or NGINX_ENABLED.is_symlink():
            NGINX_ENABLED.unlink()
        NGINX_ENABLED.symlink_to(NGINX_VHOST)
        symlink_changed = True
    default_removed = False
    if NGINX_DEFAULT.is_symlink() or NGINX_DEFAULT.exists():
        NGINX_DEFAULT.unlink()
        default_removed = True
    if (str(NGINX_VHOST) in result.changed or str(NGINX_HTPASSWD) in result.changed
            or cert_changed or symlink_changed or default_removed):
        _reload_nginx()
        result.units_restarted.append("nginx")

    return result
