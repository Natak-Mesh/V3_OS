"""nucleusd.api /api/v1/tak/status — official vs OpenTAKServer detection."""

import subprocess

from fastapi.testclient import TestClient

import nucleusd.api as api

client = TestClient(api.app)

ADDRS = [{"label": "Node Wi-Fi", "ip": "10.20.42.1"}]

# `ip -o` output in the live format of node 0042 (eth0 unplugged in IP_LINK_ETH_DOWN).
IP_LINK = (
    "2: eth0: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 qdisc mq state UP mode DEFAULT group default qlen 1000\n"
    "4: wlan1: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 qdisc mq state DORMANT mode DORMANT group default qlen 1000\n"
    "5: br-lan: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 qdisc noqueue state UP mode DEFAULT group default qlen 1000\n"
    "7: tailscale0: <POINTOPOINT,MULTICAST,NOARP,UP,LOWER_UP> mtu 1280 qdisc fq_codel state UNKNOWN mode DEFAULT group default qlen 500\n"
)
IP_LINK_ETH_DOWN = IP_LINK.replace(
    "eth0: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 qdisc mq state UP",
    "eth0: <NO-CARRIER,BROADCAST,MULTICAST,UP> mtu 1500 qdisc mq state DOWN")
IP_ADDR = (
    "1: lo    inet 127.0.0.1/8 scope host lo\\       valid_lft forever preferred_lft forever\n"
    "2: eth0    inet 192.168.0.14/24 metric 1024 brd 192.168.0.255 scope global dynamic eth0\\       valid_lft 80000sec preferred_lft 80000sec\n"
    "2: eth0    inet6 fe80::2ecf:67ff:fe6d:8bb6/64 scope link \\       valid_lft forever preferred_lft forever\n"
    "4: wlan1    inet 10.20.1.42/24 brd 10.20.1.255 scope global wlan1\\       valid_lft forever preferred_lft forever\n"
    "5: br-lan    inet 10.20.42.1/24 brd 10.20.42.255 scope global br-lan\\       valid_lft forever preferred_lft forever\n"
    "7: tailscale0    inet 100.120.252.105/32 scope global tailscale0\\       valid_lft forever preferred_lft forever\n"
)


def _fake_ip(monkeypatch, link):
    class _R:
        def __init__(self, stdout):
            self.stdout = stdout
    monkeypatch.setattr(subprocess, "run",
                        lambda cmd, **_kw: _R(link if "link" in cmd else IP_ADDR))


def test_reach_addrs_lists_live_ipv4_links(monkeypatch):
    # wlan1 is DORMANT and tailscale0 UNKNOWN while working; halow0 is absent.
    _fake_ip(monkeypatch, IP_LINK)
    assert api.statusmod.reach_addrs() == [
        {"label": "Node Wi-Fi", "ip": "10.20.42.1"},
        {"label": "Mesh", "ip": "10.20.1.42"},
        {"label": "Ethernet", "ip": "192.168.0.14"},
        {"label": "Tailscale", "ip": "100.120.252.105"},
    ]


def test_reach_addrs_skips_link_that_is_down(monkeypatch):
    _fake_ip(monkeypatch, IP_LINK_ETH_DOWN)
    assert "Ethernet" not in [a["label"] for a in api.statusmod.reach_addrs()]


class _Active:
    stdout = "active\n"


def _setup(monkeypatch, tmp_path, official=False, ots=False, certs=()):
    tak_dir = tmp_path / "opt-tak"
    ots_unit = tmp_path / "opentakserver.service"
    cert_dir = tmp_path / "tak-certs"
    if official:
        tak_dir.mkdir()
    if ots:
        ots_unit.write_text("[Unit]\n")
    if certs:
        cert_dir.mkdir()
        for c in certs:
            (cert_dir / c).write_bytes(b"x")
    monkeypatch.setattr(api, "TAK_DIR", tak_dir)
    monkeypatch.setattr(api, "OTS_UNIT", ots_unit)
    monkeypatch.setattr(api, "TAK_CERT_DIR", cert_dir)
    calls = []

    def fake_run(cmd, **_kw):
        calls.append(cmd)
        return _Active()

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(api.statusmod, "reach_addrs", lambda: ADDRS)
    return calls


def test_tak_status_none_installed(monkeypatch, tmp_path):
    calls = _setup(monkeypatch, tmp_path)
    d = client.get("/api/v1/tak/status").json()
    assert d["installed"] is False
    assert d["variant"] is None
    assert d["service"] == "not installed"
    assert calls == []


def test_tak_status_official(monkeypatch, tmp_path):
    calls = _setup(monkeypatch, tmp_path, official=True, certs=("webadmin.p12",))
    d = client.get("/api/v1/tak/status").json()
    assert d["installed"] is True
    assert d["variant"] == "official"
    assert d["unit"] == "takserver"
    assert d["service"] == "active"
    assert d["certs"] == ["webadmin.p12"]
    assert d["addresses"] == ADDRS
    assert calls == [["systemctl", "is-active", "takserver.service"]]


def test_tak_status_opentakserver(monkeypatch, tmp_path):
    calls = _setup(monkeypatch, tmp_path, ots=True, certs=("truststore-root.p12",))
    d = client.get("/api/v1/tak/status").json()
    assert d["installed"] is True
    assert d["variant"] == "opentakserver"
    assert d["unit"] == "opentakserver"
    assert d["service"] == "active"
    assert d["certs"] == ["truststore-root.p12"]
    assert d["addresses"] == []
    assert calls == [["systemctl", "is-active", "opentakserver.service"]]


def test_tak_cert_download_serves_ots_truststore(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path, ots=True, certs=("truststore-root.p12",))
    r = client.get("/api/v1/tak/certs/truststore-root.p12")
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/x-pkcs12"
