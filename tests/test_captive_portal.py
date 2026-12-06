"""Captive portal (ap.portal) for AP clients.

Android probes http://connectivitycheck.gstatic.com/generate_204 and opens its
sign-in window on a 200-399 answer other than 204 (AOSP NetworkMonitor). The
node must: resolve that host to a NON-private placeholder (a private answer can
make Android report "no internet" instead), DNAT AP HTTP to it onto nginx's
portal port, and 302 to /portal. Old build/lib portal code (DNS-only switching)
was never in git; these pin the replacement.
"""

import ipaddress
from pathlib import Path

from fastapi.testclient import TestClient

from nucleusd.api import app
from nucleusd.apply import render_all
from nucleusd.schema import PORTAL_PROBE_IP, NucleusConfig

DNSMASQ = "/etc/nucleus/dnsmasq-nucleus.conf"
FIREWALL = "/opt/nucleus/bin/nucleus-firewall.sh"
NGINX = "/etc/nginx/sites-available/nucleus"
ROOT = Path(__file__).resolve().parent.parent


def cfg(portal=None, node_id=42):
    ap = {"password": "52235223"}
    if portal is not None:
        ap["portal"] = portal
    return NucleusConfig.model_validate({
        "node": {"id": node_id},
        "mesh": {"password": "52235223"},
        "ap": ap,
    })


def test_portal_on_by_default():
    assert cfg().ap.portal is True


def test_probe_ip_is_not_private():
    a = ipaddress.ip_address(PORTAL_PROBE_IP)
    # Android's hasPrivateIpAddress(): isLinkLocal || isSiteLocal || ULA.
    assert not a.is_link_local
    assert not any(a in ipaddress.ip_network(n)
                   for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def test_dnsmasq_answers_probe_host_when_on():
    d = render_all(cfg())[DNSMASQ]
    assert "address=/connectivitycheck.gstatic.com/192.0.2.1\n" in d
    # Everything else still forwards upstream.
    assert "server=8.8.8.8\n" in d
    assert "address=/#/" not in d


def test_dnsmasq_no_probe_answer_when_off():
    d = render_all(cfg(False))[DNSMASQ]
    assert "connectivitycheck" not in d


def test_firewall_dnat_ap_only():
    f = render_all(cfg())[FIREWALL]
    assert ('iifname "br-lan" ip daddr 192.0.2.1 tcp dport 80 '
            'dnat to 10.20.42.1:8081 comment "nucleus_portal"') in f
    assert "eth0\" ip daddr 192.0.2.1" not in f


def test_firewall_portal_table_removed_when_off():
    f = render_all(cfg(False))[FIREWALL]
    assert "nft delete table ip nucleus_portal" in f
    assert "dnat to" not in f


def test_firewall_portal_before_ufw_reset():
    f = render_all(cfg())[FIREWALL]
    assert f.index("table ip nucleus_portal") < f.index("ufw --force reset")


def test_nginx_portal_server_redirects_to_landing():
    n = render_all(cfg())[NGINX]
    assert "listen 8081;" in n
    assert "return 302 http://10.20.42.1/portal;" in n


def test_nginx_portal_server_absent_when_off():
    n = render_all(cfg(False))[NGINX]
    assert "8081" not in n
    assert "/portal" not in n


def test_portal_route_serves_landing_page():
    r = TestClient(app).get("/portal")
    assert r.status_code == 200
    assert 'id="go-ui"' in r.text
    assert 'id="go-web"' in r.text
    assert 'href="/"' in r.text


def test_landing_page_escapes_android_webview():
    # Built-in sign-in window (UA "; wv)") has no mic: buttons must use a
    # non-http link so Android offers "Continue anyway via browser".
    html = (ROOT / "nucleusd" / "web" / "portal.html").read_text()
    assert "; wv\\)" in html
    assert '"nucleus-portal:open-browser"' in html


def test_choice_handoff_skips_second_landing_page():
    # Regression: "Continue anyway via browser" reopens /portal, so the user had
    # to tap "Go to Nucleus UI" twice. The WebView records the choice; the normal
    # browser takes it once (keyed by the phone IP nginx forwards).
    c = TestClient(app)
    phone = {"X-Real-IP": "10.20.42.23"}
    other = {"X-Real-IP": "10.20.42.24"}
    assert c.post("/api/v1/portal/choice", json={"target": "ui"}, headers=phone).json() == {"ok": True}
    assert c.post("/api/v1/portal/choice/take", headers=other).json() == {"target": None}
    assert c.post("/api/v1/portal/choice/take", headers=phone).json() == {"target": "ui"}
    # Single use: a later visit shows the landing page normally.
    assert c.post("/api/v1/portal/choice/take", headers=phone).json() == {"target": None}


def test_choice_rejects_unknown_target():
    r = TestClient(app).post("/api/v1/portal/choice", json={"target": "evil"},
                             headers={"X-Real-IP": "10.20.42.23"})
    assert r.status_code == 400


def test_landing_page_uses_choice_handoff():
    html = (ROOT / "nucleusd" / "web" / "portal.html").read_text()
    assert '"/api/v1/portal/choice"' in html
    assert '"/api/v1/portal/choice/take"' in html


def test_install_clears_stale_build_dir():
    # A stale build/ re-installed the deleted old portal.py into the venv.
    sh = (ROOT / "install.sh").read_text()
    assert sh.index('rm -rf "$REPO/build"') < sh.index('pip" install -q "$REPO"')
