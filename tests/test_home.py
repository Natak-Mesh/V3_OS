"""Home screen: GET /api/v1/home merge logic + web UI wiring. Off-box.

Fixtures are real-format: status.mesh_nodes() / babel_neighbours() entries, the
bridge's client node records and the messaging daemon's contacts, as captured
live on 0042.
"""

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from nucleusd import home, topology
from nucleusd.api import app
from nucleusd.messaging.rns_store import ConversationStore
from nucleusd.messaging.service import MessagingService
from nucleusd.meshtastic import meshchat
from nucleusd.meshtastic import meshtastic_api as mx

NOW = 1798634900.0
WEB = Path(__file__).resolve().parent.parent / "nucleusd" / "web"
H47 = "fa65075c2a28f00976d5542e7c87ebfa"
H56 = "0ac882959246336172fdc3a1168372c5"
CARD56 = {"v": 1, "name": "0056-nucleus", "id": 56, "lxmf_hash": H56, "pubkey": "bc" * 64}
CONTACT47 = {"lxmf_hash": H47, "pubkey": "f0" * 64, "name": "",
             "announced_name": "0047-nucleus", "id": None, "source": "inbound"}


def mesh(nid, reachable=True, last_seen=NOW, iface="wlan1", via=None):
    return {"node": f"10.20.1.{nid}", "via": via, "metric": 256, "direct": via is None,
            "iface": iface, "reachable": reachable, "last_seen": last_seen}


def nbr(nid, iface, cost="256"):
    return {"id": "556bbfe1d0", "address": "fe80::1", "if": iface, "reach": "ffff",
            "cost": cost, "ipv4": f"10.20.1.{nid}", "link_pct": 100}


def radio(mt_id, name, heard=NOW - 60, ignored=False):
    return {"num": int(mt_id[1:], 16), "id": mt_id, "short_name": name[:4], "long_name": name,
            "last_heard": heard, "snr": 8.75, "hops_away": 0, "ignored": ignored}


def merge(mesh_=(), nbrs=(), lora=(), idents=None, contacts=(), unread=None):
    return home.merge_nodes(list(mesh_), list(nbrs), list(lora), idents or {},
                            list(contacts), unread or {}, NOW)


# ── one row per node ─────────────────────────────────────────────

def test_one_row_per_node_with_every_link():
    rows = merge([mesh(47, iface="eth0"), mesh(56)],
                 [nbr(56, "wlan1"), nbr(47, "wlan1"), nbr(47, "eth0", "96")],
                 [radio("!63ea0d0e", "0056-nucleus"), radio("!333159b8", "0047-nucleus")])
    assert [(r["label"], r["links"]) for r in rows] == [
        ("0047", ["WIFI", "ETH", "LORA"]), ("0056", ["WIFI", "LORA"])]
    assert [r["mt"]["id"] for r in rows] == ["!333159b8", "!63ea0d0e"]
    assert [r["bars"] for r in rows] == [{"WIFI": 4}, {"WIFI": 4}]   # none for ETH / LORA


def test_renamed_radio_is_not_a_second_row():
    """The IP mesh knows 0047 by address, LoRa by whatever it was renamed to."""
    rows = merge([mesh(47)], [nbr(47, "wlan1")], [radio("!333159b8", "Medic")],
                 idents={47: {"mt_id": "!333159b8", "card": None}})
    assert [(r["label"], r["name"], r["links"]) for r in rows] == [
        ("0047", "Medic", ["WIFI", "LORA"])]


def test_replaced_radio_with_the_old_name_is_not_attached():
    """0047 reports its own radio id; another radio using its name is not it."""
    rows = merge([mesh(47)], [nbr(47, "wlan1")],
                 [radio("!333159b8", "0047-nucleus", NOW - 100),
                  radio("!aaaaaaaa", "0047-nucleus", NOW - 10)],
                 idents={47: {"mt_id": "!333159b8", "card": None}})
    assert rows[0]["mt"]["id"] == "!333159b8"
    assert [r["key"] for r in rows] == ["n47", "!aaaaaaaa"]


def test_plain_meshtastic_radio_gets_its_own_row():
    """Stock short names are 4 hex digits; an all-numeric one is not a node id."""
    rows = merge(lora=[radio("!21d40047", "0047")])
    assert rows[0]["id"] is None and rows[0]["key"] == "!21d40047"
    assert rows[0]["rns"]["hash"] is None


def test_ignored_and_old_radios_are_hidden():
    assert merge(lora=[radio("!00000001", "Bob", ignored=True),
                       radio("!00000002", "Old", heard=NOW - 901)]) == []


def test_dead_neighbour_link_is_not_shown():
    """Babel lists a dead link at infinite cost until it expires."""
    rows = merge([mesh(47, iface="eth0")], [nbr(47, "eth0", "96"), nbr(47, "wlan1", "65535")])
    assert rows[0]["links"] == ["ETH"]


def test_multi_hop_node_shows_the_relay():
    rows = merge([mesh(58, via="10.20.1.56")])
    assert rows[0]["links"] == ["WIFI"] and rows[0]["via"] == "0056"


# ── lost ─────────────────────────────────────────────────────────

def test_lost_when_gone_on_every_link():
    rows = merge([mesh(47, reachable=False, last_seen=NOW - 180)])
    assert rows[0]["lost"] is True and rows[0]["links"] == []
    assert rows[0]["last_seen"] == NOW - 180


def test_lora_heard_after_the_drop_keeps_it_connected():
    rows = merge([mesh(47, reachable=False, last_seen=NOW - 180)],
                 lora=[radio("!333159b8", "0047-nucleus", NOW - 30)])
    assert rows[0]["lost"] is False and rows[0]["links"] == ["LORA"]


def test_lora_heard_before_the_drop_does_not_hide_the_loss():
    rows = merge([mesh(47, reachable=False, last_seen=NOW - 180)],
                 lora=[radio("!333159b8", "0047-nucleus", NOW - 300)])
    assert rows[0]["lost"] is True


# ── Reticulum side of a row ──────────────────────────────────────

def test_contact_matched_and_card_offered_when_missing():
    rows = merge([mesh(47), mesh(56)], contacts=[CONTACT47],
                 idents={56: {"mt_id": None, "card": CARD56}})
    a, b = rows[0]["rns"], rows[1]["rns"]
    assert (a["hash"], a["contact"], a["has_key"], a["card"]) == (H47, True, True, None)
    assert (b["hash"], b["contact"], b["card"]) == (H56, False, CARD56)


# ── messages ─────────────────────────────────────────────────────

def chats(mt=(), unread=None, latest=None, msgs=(), lora=(), contacts=(), channels=None):
    nodes = merge([mesh(47)], lora=lora, contacts=contacts)
    return home.merge_chats(list(mt), unread or {}, latest or {}, list(msgs), nodes, list(lora),
                            list(contacts), {}, channels or {"ch0": "Natak", "ch1": "Ops"})


def test_one_line_per_conversation_newest_first():
    """The same node on both systems is two lines: the system is never merged."""
    dm = {"peer": H47, "text": "test", "ts": 20.0, "direction": "out", "state": "delivered"}
    out = chats(
        [{"chat": "ch0", "from_id": "!333159b8", "mine": 0, "text": "We p", "ts": 30.0, "state": None},
         {"chat": "!333159b8", "from_id": "!3007771f", "mine": 1, "text": "dm", "ts": 10.0,
          "state": "failed"},
         {"chat": "ch1", "from_id": "!333159b8", "mine": 0, "text": "ops", "ts": 5.0, "state": None}],
        {"ch0": 2}, {H47: dm}, lora=[radio("!333159b8", "0047-nucleus")], contacts=[CONTACT47])
    assert [(c["label"], c["sys"], c["from"], c["text"], c["unread"]) for c in out] == [
        ("ALL", "mt", "0047", "We p", 2), ("0047", "rns", "me", "test", None),
        ("0047", "mt", "me", "dm", 0), ("#Ops", "mt", "0047", "ops", 0)]
    assert out[2]["state"] == "failed" and out[0]["title"] == "Natak"


def test_all_is_listed_before_any_message():
    """It replaced the MESSAGE ALL button, so it can't depend on history."""
    assert [(c["label"], c["chat"], c["ts"]) for c in chats()] == [("ALL", "ch0", None)]


def test_reticulum_incoming_times_are_per_conversation():
    def m(peer, ts, direction):
        return {"peer": peer, "text": "x", "ts": ts, "direction": direction, "state": ""}
    msgs = [m(H47, 1.0, "in"), m(H47, 2.0, "out"), m(H56, 3.0, "in"), m(H47, 4.0, "in")]
    out = chats(latest={H47: msgs[3], H56: msgs[2]}, msgs=msgs, contacts=[CONTACT47])
    assert [(c["label"], c["from"], c["in_ts"]) for c in out[:2]] == [
        ("0047", "", [1.0, 4.0]), (H56[:10], "", [3.0])]


@pytest.fixture
def live(tmp_path, monkeypatch):
    """The endpoint with a real chat store; mesh, bridge and daemon stubbed."""
    db = tmp_path / "chat.db"
    monkeypatch.setattr(meshchat, "CHAT_DB_PATH", str(db))
    monkeypatch.setattr(meshchat, "CLIENT_NODES_PATH", str(tmp_path / "none.json"))
    monkeypatch.setattr(mx, "_prefs", meshchat.Prefs(str(tmp_path / "prefs.json")))
    monkeypatch.setattr(mx, "_service_is_active", lambda: True)
    monkeypatch.setattr(home.statusmod, "mesh_nodes", lambda: [mesh(47)])
    monkeypatch.setattr(home.statusmod, "babel_neighbours", lambda: [nbr(47, "wlan1")])
    monkeypatch.setattr(home.statusmod, "radios", lambda: {})
    monkeypatch.setattr(home, "refresh_identities", lambda m: None)
    monkeypatch.setattr(topology, "refresh", lambda *a, **k: None)   # asks no real node
    monkeypatch.setattr(topology, "_reports", {})
    monkeypatch.setattr(topology, "_inflight", set())
    monkeypatch.setattr("nucleusd.config.load", lambda: SimpleNamespace(node=SimpleNamespace(id=42)))
    monkeypatch.setattr(home, "_rns_data", lambda: {
        "running": False, "enabled": False, "contacts": [], "latest": {}, "messages": []})
    store = meshchat.ChatStore(str(db))
    store.add("ch0", 0x333159b8, "We p", 30.0, 11)
    store.add("ch0", 0x3007771f, "mine", 40.0, 12, mine=True)
    return TestClient(app)


def test_polling_home_never_marks_messages_read(live):
    for _ in range(3):
        d = live.get("/api/v1/home").json()
        assert [(c["label"], c["text"], c["unread"]) for c in d["chats"]] == [("ALL", "mine", 1)]
    live.get("/api/v1/meshtastic/client/messages", params={"chat": "ch0"})   # opening it does
    assert live.get("/api/v1/home").json()["chats"][0]["unread"] == 0


def test_ignored_node_is_not_in_the_conversations(live):
    store = meshchat.ChatStore(meshchat.CHAT_DB_PATH)
    store.add("!333159b8", 0x333159b8, "dm", 50.0, 13)
    store.add("!333159b8", 0x3007771f, "my reply", 55.0, 14, mine=True)
    store.add("ch0", 0x333159b8, "spam", 60.0, 15)
    assert [c["text"] for c in live.get("/api/v1/home").json()["chats"]] == ["spam", "my reply"]
    mx._client_prefs().set_flag("ignored", "!333159b8", True)
    assert [c["text"] for c in live.get("/api/v1/home").json()["chats"]] == ["mine"]


def test_home_still_shows_nodes_when_messaging_is_down(live):
    d = live.get("/api/v1/home").json()
    assert d["rns"]["running"] is False and [n["label"] for n in d["nodes"]] == ["0047"]


# ── identities ───────────────────────────────────────────────────

def test_learn_uses_br_lan_address_for_multi_hop(monkeypatch):
    asked = []
    def fetch(ip, path):
        asked.append(ip)
        return {"status": {"my_id": "!63ea0d0e"}} if path.endswith("/client") else None
    monkeypatch.setattr(home, "_idents", {})
    monkeypatch.setattr(home.mesh_peers, "fetch_peer_json", fetch)
    home._learn(mesh(58, via="10.20.1.56"))
    assert asked[0] == "10.20.58.1" and home._idents[58]["mt_id"] == "!63ea0d0e"


def test_learn_rejects_a_card_that_does_not_verify(monkeypatch):
    monkeypatch.setattr(home, "_idents", {})
    monkeypatch.setattr(home.mesh_peers, "fetch_peer_json",
                        lambda ip, path: {"card": CARD56} if path.endswith("/card") else {})
    home._learn(mesh(56))
    assert home._idents[56]["card"] is None


# ── daemon history reply size ────────────────────────────────────

def test_rns_history_limit_and_fits_one_datagram():
    """Replies are one UDP datagram: a long history used to exceed 64 KB, was
    never sent, and the page said the messaging service was unavailable."""
    import json
    svc = MessagingService.__new__(MessagingService)
    svc.rns_enabled, svc._rns_store = True, ConversationStore(history_limit=500)
    for i in range(500):
        svc._rns_store.add(H47, f"{i} " + "x" * 200, "in", ts=float(i))
    got = svc._rns_history(H47, 0.0)
    assert len(json.dumps(got)) < 65507 and got["messages"][-1]["ts"] == 499.0
    assert [m["ts"] for m in svc._rns_history(None, 0.0, 2)["messages"]] == [498.0, 499.0]


# ── web UI wiring (no JS engine on the node: pin the static assets) ──

def _page(app_js, key, nxt):
    return app_js[app_js.index(f"  {key}: {{"):app_js.index(f"  {nxt}: {{")]


def _items():
    app_js = (WEB / "app.js").read_text()
    return app_js[app_js.index("function homeItems("):app_js.index("async function homeAddRns(")]


def test_config_lives_behind_menu_not_on_home():
    app_js = (WEB / "app.js").read_text()
    menu = _page(app_js, "menu", "monitor")
    for page in ("voice", "monitor", "meshtastic", "radios", "reticulum", "tailscale",
                 "config", "halow", "tak", "update", "node"):
        assert f'to: "{page}"' in menu or (page == "tak" and "to: \"tak\"" in menu), page
    items = _items()
    assert 'to: "menu"' in items
    for page in ("config", "tailscale", "update", "node"):
        assert f'to: "{page}"' not in items, page


def test_home_never_picks_the_messaging_system():
    """The operator chooses Meshtastic or Reticulum; both are always offered."""
    items = _items()
    assert "`MESHTASTIC${" in items and "`RETICULUM${" in items
    assert '"/api/v1/meshtastic/client/messages"' not in items


def test_unread_direct_message_is_a_dot_under_its_node():
    """The dot and the ● on the two buttons come from one rule, so they agree."""
    app_js, items = (WEB / "app.js").read_text(), _items()
    assert "return { mt: n.mt.unread > 0, rns: homeRnsUnread(d, n.rns.hash) };" in app_js
    assert "topoSvg(graph, HOME_SEL, dots)" in items and "return u.mt || u.rns;" in items
    assert 'dots.has(n.key) ? `<circle class="dot"' in app_js
    assert ".tn .dot {" in (WEB / "cli.css").read_text()
    assert 'MESHTASTIC${unread.mt ? " ●"' in items and 'RETICULUM${unread.rns ? " ●"' in items


def test_message_buttons_open_the_conversation():
    """One tap to the log, with or without an unread message."""
    app_js, items = (WEB / "app.js").read_text(), _items()
    assert 'onEnter: (S) => n.mt.id ? S.go("mc_chat", { chat: n.mt.id, title: name })' in items
    assert 'unread.rns || n.rns.contact ? S.go("rns_chat", { hash: n.rns.hash, host: name })' in items
    add = app_js[app_js.index("async function homeAddRns("):app_js.index("// ── Mesh diagram (home screen)")]
    assert add.index("if (!ok)") < add.index('S.go("rns_chat"'), "opened although the add failed"
    assert add.index("if (HOME_SEL !== n.key) return;") < add.index('S.go("rns_chat"')


def test_only_unread_messages_that_show_nowhere_else_are_listed():
    """A node that is gone has no dot, so its unread message must stay listed."""
    items = _items()
    assert "if (!n || c.chat === HOME_GROUP || hasDot(c)) return;" in items
    assert '(c.sys === "mt" ? x.mt.id : x.rns.hash) === c.chat' in items
    assert 'head("Messages"' not in items


def test_group_channel_is_one_bar_that_opens_its_chat():
    """Always there, and the home screen has no message box of its own."""
    items = _items()
    assert 'label: "GROUP CHANNEL (MT)"' in items and 'type: "compose"' not in items
    assert 'badge: all.unread ? `● ${all.unread}` : ""' in items
    assert 'S.go("mc_chat", { chat: all.chat, title: all.title })' in items


def test_diagram_takes_the_free_height():
    app_js, css = (WEB / "app.js").read_text(), (WEB / "cli.css").read_text()
    assert "fill: true," in _page(app_js, "home", "menu")
    assert 'view.classList.toggle("fill", !!(PAGES[state.page] || {}).fill);' in (WEB / "cli.js").read_text()
    assert "#view.fill > .topo-box { flex-grow: 1; }" in css
    assert '<div class="topo-box" style="min-height:' in app_js, "labels overlap on a short screen"


def test_unread_belongs_to_the_node_that_sent_it():
    rows = merge([mesh(47), mesh(56)], unread={"!63ea0d0e": 2, "ch0": 5},
                 lora=[radio("!63ea0d0e", "0056-nucleus"), radio("!333159b8", "0047-nucleus")])
    assert [(r["label"], r["mt"]["unread"]) for r in rows] == [("0047", 0), ("0056", 2)]


def test_links_open_on_first_tap_buttons_do_not():
    cli_js = (WEB / "cli.js").read_text()
    assert 'if (state.items[idx].type === "nav") return activate();' in cli_js


def test_refresh_keeps_cursor_on_the_same_item_and_waits_for_a_tap():
    cli_js = (WEB / "cli.js").read_text()
    assert "state.items.findIndex((x) => x.key === prevKey)" in cli_js
    assert "if (isRefresh && Date.now() < touchUntil) return;" in cli_js


def test_meshtastic_draft_is_per_chat():
    """Regression: one shared draft put text typed for one node into another's chat."""
    app_js = (WEB / "app.js").read_text()
    assert 'value: MC_DRAFTS[p.chat] || ""' in app_js and "MC_DRAFT " not in app_js


def test_unread_count_is_not_in_the_message_text():
    """Regression: "● 2 Need pickup" read as two people needing pickup."""
    items = _items()
    assert 'label: `${c.from ? c.from + ": " : ""}${c.text}`,' in items
    assert 'badge: `● ${n}`' in items


def test_open_node_can_be_closed():
    """Regression: the two message buttons could not be put away. Tapping the
    node again was ignored whenever it landed during the 5 s refresh."""
    app_js, cli_js = (WEB / "app.js").read_text(), (WEB / "cli.js").read_text()
    page = _page(app_js, "home", "menu")
    assert "onBlank: (S) => { homeSelect(S, null); S.deselect(); }" in page
    assert "onBack: (S) => homeBack(S)" in page
    assert "HOME_SEL = null;" in page[page.index("onLeave"):page.index("onBlank")], "still open after a chat"
    assert "homeSelect(S, key === HOME_SEL ||" in _items(), "tapping the node again must close it"
    assert "page.onBlank(S)" in cli_js and "page.onBack(S)" in cli_js
    # show() drops a running refresh instead of being refused by it.
    show = cli_js[cli_js.index("    show(items, selKey) {"):]
    show = show[:show.index("\n    },")]
    assert "state.buildSeq++" in show and "state.building = false" in show


def test_blank_tap_never_counts_a_row_as_empty():
    cli_js = (WEB / "cli.js").read_text()
    assert 'ev.target.closest(".row, .row-wrap, [data-tap], button, a, input")' in cli_js


def test_empty_tap_removes_the_highlight_and_refresh_keeps_it_off():
    cli_js = (WEB / "cli.js").read_text()
    assert "deselect() { state.sel = -1; render(true); }" in cli_js
    assert "prevSel < 0 && state.items.some(selectable)" in cli_js
    apply = cli_js[cli_js.index("  function applyItems("):]
    assert apply.index("if (cleared)") < apply.index("firstSelectable()")


# ── diagram ───────────────────────────────────────

def test_home_answer_carries_the_diagram(live):
    g = live.get("/api/v1/home").json()["graph"]
    assert [(n["key"], n["state"]) for n in g["nodes"]] == [("n42", "me"), ("n47", "silent")]
    assert [(x["a"], x["b"], x["type"], x["bars"]) for x in g["links"]] == [("n42", "n47", "WIFI", 4)]


def test_busy_lora_area_is_folded_but_never_unread_or_nucleus_nodes():
    app_js = (WEB / "app.js").read_text()
    fn = app_js[app_js.index("function homeGraph("):app_js.index("function homeItems(")]
    assert "rows[g.key].id != null || rows[g.key].mt.unread > 0" in fn
    assert "HOME_SHOWN - d.graph.nodes.filter(always).length" in fn


def test_node_bar_only_displays():
    """Nodes are picked in the diagram; the bar under it shows the picked one."""
    items = _items()
    assert '{ type: "content", html: `<div class="row home-node">' in items
    assert "SELECT A NODE" not in items and '"SELECTED NODE: " + esc(' in items
    for gone in ("next node", "step through", 'key: "node"'):
        assert gone not in items, gone


def test_selecting_a_node_moves_nothing():
    """Regression: the two buttons pushed the messages down, and MESHTASTIC lit up as if it had been chosen."""
    app_js, css = (WEB / "app.js").read_text(), (WEB / "cli.css").read_text()
    assert 'if (!n) items.push({ type: "content", html: `<div class="row-half home-slot"' in _items()
    assert ".home-slot { visibility: hidden; }" in css
    # A wrapped "✓ MESHTASTIC" made the buttons taller (htop theme, 360 px).
    assert ".row-half .row .label, .row-half .row .sub { overflow: hidden;" in css
    assert "#view .row-half .row { border:" in css, "htop theme drops the bottom border"
    select = app_js[app_js.index("function homeSelect("):app_js.index("function homeBack(")]
    assert "S.deselect();" in select and '"mt:"' not in select


def test_lora_shows_when_it_was_last_heard():
    """LORA stays listed for 15 min after the last packet, so it needs its age."""
    assert 't === "LORA" ? `(${ago(n.mt.last_heard, now)})`' in _items()
    row = merge(lora=[radio("!21d40047", "Bob", NOW - 120)])[0]
    assert row["links"] == ["LORA"] and row["mt"]["last_heard"] == NOW - 120
