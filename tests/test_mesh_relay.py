"""Multicast relay between mesh nodes: smcroute re-send + nftables dedup.

Regression: mesh_fwding=0 (Babel owns routing) also stops 802.11s relaying
multicast, and smcroute only bridged wlan1 <-> br-lan, so ATAK, PTT voice and
messaging reached direct neighbours only. The older smcroute re-send had no
dedup and stormed at 3+ nodes. The end-to-end tests run the rendered config on
three simulated nodes (network namespaces; skipped where unavailable).
"""

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from nucleusd import apply
from nucleusd.apply import render_all
from nucleusd.schema import NucleusConfig

FIREWALL = "/opt/nucleus/bin/nucleus-firewall.sh"
SMCROUTE = "/etc/smcroute.conf"
ROOT = Path(__file__).resolve().parents[1]
ATAK_GROUPS = ("239.2.3.1", "224.10.10.1", "239.255.255.1", "239.255.255.2", "239.255.255.12")


def cfg(node_id=9, **sections):
    return NucleusConfig.model_validate({
        "node": {"id": node_id}, "mesh": {"password": "52235223"},
        "ap": {"password": "52235223"}, **sections})


def nft_tables(script):
    """The nft heredocs in the firewall script that define multicast tables."""
    return [b for b in re.findall(r"^nft -f - <<'EOF'.*?\n(.*?)^EOF$", script, re.M | re.S)
            if "nucleus_relay" in b or "nucleus_mcast" in b]


# --- render ------------------------------------------------------------------

@pytest.mark.parametrize("halow,ifaces", [(True, ("wlan1", "halow0")), (False, ("wlan1",))])
def test_relay_rendered_per_mesh_iface(halow, ifaces):
    r = render_all(cfg(halow={"enabled": halow}))
    for i in ifaces:
        for g in (*ATAK_GROUPS, "239.10.10.0/24"):
            assert f"mroute from {i} group {g} to {i}\n" in r[SMCROUTE]
        assert f"set seen_{i} {{" in r[FIREWALL]
        assert f"ufw route allow in on {i} out on {i} comment 'mesh relay'" in r[FIREWALL]
    assert ("halow0" in r[SMCROUTE]) is halow
    assert ("halow0" in r[FIREWALL]) is halow


def test_app_groups_never_bridged_to_brlan():
    s = render_all(cfg())[SMCROUTE]
    app = [l for l in s.splitlines() if "239.10.10." in l and not l.startswith("#")]
    assert app and all(re.fullmatch(r"mroute from (\S+) group \S+ to \1", l) for l in app)


def test_every_relayed_group_is_filtered():
    # A relay route for a group missing from the filter is a multicast storm.
    import ipaddress
    r = render_all(cfg(messaging={"wifi_group": "239.77.0.5"}))
    relayed = re.findall(r"^mroute from (\S+) group (\S+) to \1$", r[SMCROUTE], re.M)
    assert ("wlan1", "239.77.0.5") in relayed
    elements = re.search(r"elements = \{ (.*?) \}", r[FIREWALL]).group(1).split(", ")
    nets = [ipaddress.ip_network(e) for e in elements]
    for _, g in relayed:
        assert any(ipaddress.ip_network(g).subnet_of(n) for n in nets), g


def test_ufw_relay_withheld_without_filter():
    f = render_all(cfg())[FIREWALL]
    guard = f.index('if [ "$relay_filter" = 1 ]; then')
    assert guard < f.index("ufw route allow in on wlan1 out on wlan1") < f.index("\nfi\n", guard)


# --- ordering: filter loaded before smcroute relays --------------------------

def test_firewall_starts_before_smcroute_at_boot():
    unit = (ROOT / "system/systemd/nucleus-firewall.service").read_text()
    assert "\nBefore=smcroute.service\n" in unit


def test_apply_restarts_firewall_before_network_group():
    src = Path(apply.__file__).read_text()
    assert src.index("_restart([FIREWALL_UNIT])") < src.index("_restart(ordered)")


# --- end to end --------------------------------------------------------------

def _netns_available():
    if not all(map(shutil.which, ("unshare", "nft", "smcrouted", "ip"))):
        return False
    return subprocess.run(["unshare", "-rnm", "nft", "list", "ruleset"],
                          capture_output=True).returncode == 0


needs_netns = pytest.mark.skipif(
    not _netns_available(), reason="needs unshare, nft, smcrouted, user namespaces")

COUNT = 30
LINE = {"2": [4], "4": [2]}  # 2 and 4 cannot hear each other; 3 is the relay


def simulate(deaf, *, group, sender_dev, src, ttl, count=COUNT, drop_filter=False):
    nodes = {}
    for n in (2, 3, 4):
        r = render_all(cfg(n))
        nft = nft_tables(r[FIREWALL])
        assert len(nft) == 2
        if drop_filter:
            nft = [t for t in nft if "nucleus_relay" not in t]
        nodes[n] = {"nft": nft, "smcroute": r[SMCROUTE]}
    spec = {"nodes": nodes, "deaf": deaf, "group": group, "sender": 2,
            "send_dev": sender_dev, "src": src, "ttl": ttl, "count": count}
    p = subprocess.run(["unshare", "-rnm", sys.executable, str(ROOT / "tests/mesh_relay_netns.py")],
                       input=json.dumps(spec), capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout)


ATAK = dict(group="239.2.3.1", sender_dev="eud", src="10.20.2.20", ttl=1)
PTT = dict(group="239.10.10.7", sender_dev="wlan1", src="10.20.1.2", ttl=8)
ONCE = [COUNT, COUNT]  # [total, unique]


@needs_netns
@pytest.mark.parametrize("deaf", [LINE, {}], ids=["line", "full-mesh"])
def test_atak_reaches_every_eud_exactly_once(deaf):
    out = simulate(deaf, **ATAK)
    assert [out[n]["tx"] for n in "234"] == [ONCE] * 3   # each node sends it once
    assert [out[n]["eud"] for n in "34"] == [ONCE] * 2
    assert out["2"]["eud"] == [0, 0]                     # never back to the sender


@needs_netns
def test_ptt_hops_and_stays_off_brlan():
    out = simulate(LINE, **PTT)
    assert out["3"]["tx"] == out["4"]["tx"] == ONCE      # 4 re-sent it, so it got there
    assert all(out[n]["eud"] == [0, 0] for n in "234")


@needs_netns
def test_simulation_detects_a_storm():
    # Guards the tests above: without the filter the same setup must amplify.
    out = simulate({}, **ATAK, count=3, drop_filter=True)
    assert out["3"]["tx"][0] > 10
