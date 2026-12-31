"""Mesh diagram: GET /api/v1/topology and the link-quality bars. Off-box.

Neighbour entries are real-format status.babel_neighbours, captured on 0042,
0047 and 0056.
"""

import threading
import time
from pathlib import Path

import pytest

from nucleusd import home, topology

WEB = Path(__file__).resolve().parent.parent / "nucleusd" / "web"


def nbr(nid, iface="wlan1", cost="256"):
    return {"id": "556bbfe1d0", "address": "fe80::1", "if": iface, "reach": "fff7",
            "rxcost": "256", "txcost": cost, "cost": cost, "ipv4": f"10.20.1.{nid}",
            "link_pct": 94}


def row(nid, links=("WIFI",), lost=False, key=None, label=None):
    return {"id": nid, "key": key or f"n{nid}", "label": label or f"{nid:04d}", "name": "",
            "links": [] if lost else list(links), "lost": lost, "last_seen": 1.0}


def build(mine, reports, rows, waiting=()):
    return topology.build(42, topology.parse_neighbours(mine),
                          {k: topology.parse_neighbours(v) for k, v in reports.items()},
                          set(waiting), rows)


def links(g):
    return [(x["a"], x["b"], x["type"], x["cost"], x["bars"]) for x in g["links"]]


def states(g):
    return {n["label"]: n["state"] for n in g["nodes"]}


@pytest.mark.parametrize("cost,want", [(256, 4), (320, 4), (321, 3), (512, 3), (513, 2),
                                       (1024, 2), (1025, 1), (60000, 1)])
def test_bars_from_babel_cost(cost, want):
    assert home.bars("WIFI", cost) == home.bars("HALOW", cost) == want


def test_no_bars_without_loss_measurement():
    """eth0 is a fixed cost and LoRa has none: bars would claim a measurement."""
    assert home.bars("ETH", 96) is None and home.bars("LORA", None) is None


def test_links_between_other_nodes_are_included():
    g = build([nbr(47), nbr(47, "eth0", "96"), nbr(56, cost="273")],
              {47: [nbr(42), nbr(42, "eth0", "96"), nbr(56)], 56: [nbr(42, cost="268"), nbr(47)]},
              [row(47), row(56)])
    assert links(g) == [("n42", "n47", "ETH", 96, None), ("n42", "n47", "WIFI", 256, 4),
                        ("n42", "n56", "WIFI", 273, 4), ("n47", "n56", "WIFI", 256, 4)]
    assert states(g) == {"0042": "me", "0047": "ok", "0056": "ok"}


def test_worse_end_counts_and_a_dead_end_removes_the_link():
    g = build([nbr(47), nbr(56)], {47: [nbr(42, cost="600")], 56: [nbr(42, cost="65535")]},
              [row(47), row(56)])
    assert links(g) == [("n42", "n47", "WIFI", 600, 2)]


def test_silent_node_keeps_the_links_others_report():
    g = build([nbr(56)], {56: [nbr(42), nbr(58, "halow0", "300")]}, [row(56), row(58)])
    assert states(g)["0058"] == "silent"
    assert ("n56", "n58", "HALOW", 300, 4) in links(g)
    assert states(build([nbr(56)], {}, [row(56)], waiting={56}))["0056"] == "waiting"


def test_lost_node_has_no_links():
    """The others still list it for a while; from here it is gone."""
    g = build([nbr(47)], {47: [nbr(42), nbr(56)], 56: [nbr(42)]}, [row(47), row(56, lost=True)])
    assert states(g)["0056"] == "lost" and links(g) == [("n42", "n47", "WIFI", 256, 4)]


def test_lora_only_nodes_hang_off_this_node():
    g = build([], {}, [row(58, ["LORA"]), row(None, ["LORA"], key="!21d40047", label="Bob")])
    assert links(g) == [("n42", "n58", "LORA", None, None), ("n42", "!21d40047", "LORA", None, None)]


@pytest.mark.parametrize("bad", [None, "x", {}, [None, "x", 3], [{}], [{"ipv4": 5, "if": [], "cost": "1"}],
                                 [nbr(47, cost="abc")], [{**nbr(47), "ipv4": "10.20.1.47\"><b>"}],
                                 [{**nbr(47), "if": "tun0"}]])
def test_malformed_reports_are_ignored(bad):
    assert topology.parse_neighbours(bad) == []


@pytest.fixture
def fresh(monkeypatch):
    monkeypatch.setattr(topology, "_reports", {})
    monkeypatch.setattr(topology, "_asked", {})
    monkeypatch.setattr(topology, "_inflight", set())


def mesh(nid, reachable=True, via=None):
    return {"node": f"10.20.1.{nid}", "via": via, "direct": via is None, "reachable": reachable}


def test_refresh_asks_reachable_nodes_once_per_ttl(fresh, monkeypatch):
    asked = []
    monkeypatch.setattr(topology.mesh_peers, "fetch_peer_json",
                        lambda ip, path: asked.append((ip, path)) or {"babel_neighbours": [nbr(42)]})
    nodes = [mesh(47), mesh(58, via="10.20.1.56"), mesh(99, reachable=False)]
    topology.refresh(nodes)
    topology.refresh(nodes)
    # A multi-hop node is only routable at its br-lan address.
    assert sorted(asked) == [("10.20.1.47", "/api/v1/status"), ("10.20.58.1", "/api/v1/status")]
    assert topology._reports[47]["links"] == [(42, "WIFI", 256)]


def test_reopening_the_page_waits_for_fresh_answers(fresh, monkeypatch):
    """Regression: opened again after a minute, the old answers had expired but
    the picture was drawn at once, without the links between other nodes."""
    monkeypatch.setattr(topology.mesh_peers, "fetch_peer_json",
                        lambda ip, path: time.sleep(0.2) or {"babel_neighbours": [nbr(56)]})
    old = time.monotonic() - topology.REPORT_MAX_AGE_S - 1
    topology._asked[47] = old
    topology._reports[47] = {"at": old, "links": []}
    topology.refresh([mesh(47)])
    assert topology._reports[47]["links"] == [(56, "WIFI", 256)]


def test_a_hanging_node_does_not_hold_up_the_page(fresh, monkeypatch):
    gate = threading.Event()
    monkeypatch.setattr(topology, "FIRST_WAIT_S", 0.1)
    monkeypatch.setattr(topology.mesh_peers, "fetch_peer_json", lambda ip, path: gate.wait(5) and None)
    t = time.monotonic()
    topology.refresh([mesh(47)])
    assert time.monotonic() - t < 1 and topology._inflight == {47}
    gate.set()


def test_diagram_wired_and_never_colour_alone():
    app_js, css = (WEB / "app.js").read_text(), (WEB / "cli.css").read_text()
    monitor = app_js[app_js.index("  monitor: {"):app_js.index("  linktest: {")]
    assert '"/api/v1/topology"' in monitor and "topoItems(tp.d)" in monitor
    assert "return [row, pic, txt];" in app_js, "a tall diagram opens scrolled past this node"
    assert "l.bars <= 2" in app_js, "weak links lost their bars (night theme: colours alike)"
    assert "tapItem.onTap(S, el.getAttribute(" in (WEB / "cli.js").read_text()
    for text in (app_js, css):
        assert "▂" not in text, "block glyphs differ per font; bars are drawn"
    topo = css[css.index("Mesh diagram"):css.index("On/off switch variant")]
    assert "#" not in topo, "diagram must use theme variables only"
