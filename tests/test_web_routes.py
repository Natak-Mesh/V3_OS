"""nucleusd.api — web UI route regression tests.

The UI links to the extension-less path /voice (see web/app.js), but the app
serves static assets via StaticFiles, which only serves voice.html. Without an
explicit /voice route FastAPI returns 404 {"detail":"Not Found"}, which is what
the softPTT page surfaced. These tests pin that /voice (and /) serve the right
HTML so the regression can't return.
"""

from pathlib import Path

from fastapi.testclient import TestClient

from nucleusd.api import app

client = TestClient(app)


def test_voice_route_serves_handset():
    r = client.get("/voice")
    assert r.status_code == 200
    # The soft-PTT handset, built on the standard V3 shell (not the old V2 port).
    assert 'id="ptt-btn"' in r.text
    assert 'id="shell"' in r.text
    assert '<link rel="stylesheet" href="cli.css">' in r.text


def test_index_route_serves_shell():
    r = client.get("/")
    assert r.status_code == 200
    assert 'id="shell"' in r.text


def test_browser_rechecks_ui_files_after_an_update():
    """Regression: no Cache-Control was sent, so browsers kept showing the old UI
    after a node update. An unchanged file must still cost only a 304."""
    for path in ("/", "/voice", "/portal", "/app.js", "/cli.js", "/cli.css", "/terminus.woff2"):
        r = client.get(path)
        assert r.status_code == 200 and r.headers["cache-control"] == "no-cache", path
    r = client.get("/app.js")
    again = client.get("/app.js", headers={"If-None-Match": r.headers["etag"]})
    assert again.status_code == 304 and again.headers["cache-control"] == "no-cache"


def test_web_pages_have_no_flask_template_residue():
    """The web UI is served as static files, not Jinja/Flask templates. A ported
    page carrying `url_for(...)` or `{{ ... }}` renders those literally (broken
    CSS/asset links) — pin that no static page contains such residue."""
    web = Path(__file__).resolve().parent.parent / "nucleusd" / "web"
    for f in web.glob("*.html"):
        text = f.read_text()
        assert "url_for" not in text, f"{f.name} contains Flask url_for()"
        assert "{{" not in text, f"{f.name} contains a Jinja expression"


def test_messaging_log_sticks_to_newest_message():
    """Regression: the messaging log must auto-scroll to the newest message.

    render() only followed the selected row, and the messaging page has no
    selectable rows, so pushed/polled messages landed below the fold and the
    page opened at the top. The fix marks the page `stickBottom` (app.js) and
    pins/forces the viewport to the bottom in render() (cli.js). Node isn't
    installed on this node, so we pin the wiring in the static assets rather
    than executing the JS.
    """
    web = Path(__file__).resolve().parent.parent / "nucleusd" / "web"
    app_js = (web / "app.js").read_text()
    cli_js = (web / "cli.js").read_text()

    # The messaging page opts into stick-to-bottom behaviour.
    assert "stickBottom: true" in app_js, "chat pages lost stickBottom flag"

    # render() honours stickBottom: detect bottom, force a jump, pin the view.
    assert "stickBottom" in cli_js, "render() no longer reads stickBottom"
    assert "state.stickJump" in cli_js, "render() lost the forced-jump flag"
    assert "view.scrollTop = view.scrollHeight" in cli_js, \
        "render() no longer pins the viewport to the newest line"


def test_messaging_log_stays_pinned_when_keyboard_opens():
    """Regression: focusing the compose box on a phone opens the keyboard, which
    shrinks/pans the viewport without a re-render, so the newest messages fell
    out of view above the text entry box. cli.js must re-pin stickBottom pages
    on viewport resize and on compose focus."""
    web = Path(__file__).resolve().parent.parent / "nucleusd" / "web"
    cli_js = (web / "cli.js").read_text()
    assert "function repinLog()" in cli_js, "keyboard re-pin handler removed"
    assert 'window.addEventListener("resize", repinLog)' in cli_js, \
        "no re-pin on window resize"
    assert 'visualViewport.addEventListener("resize", repinLog)' in cli_js, \
        "no re-pin on visualViewport resize (mobile keyboard)"
    assert '"focusin"' in cli_js, "no re-pin when the compose input takes focus"


def test_messaging_log_is_bottom_anchored():
    """Regression: a short log sat at the TOP of the viewport, so when the phone
    keyboard pushed the page up the messages went out of view. stickBottom pages
    must anchor content to the bottom, directly above the compose box."""
    web = Path(__file__).resolve().parent.parent / "nucleusd" / "web"
    cli_js = (web / "cli.js").read_text()
    cli_css = (web / "cli.css").read_text()
    assert 'view.classList.toggle("stick-bottom", !!stick)' in cli_js, \
        "render() no longer marks stickBottom pages"
    assert "#view.stick-bottom > :first-child { margin-top: auto; }" in cli_css, \
        "log is no longer bottom-anchored"


def test_messaging_rns_routes_degrade_cleanly():
    """The RNS direct-message routes relay to the messaging daemon's control
    socket. They must never 500: either the daemon answers (200) or it's
    unreachable (503) — but not an unhandled error. Response shape isn't pinned
    here because the daemon wherever the suite runs may be absent, an older
    snapshot, or the current build."""
    assert client.get("/api/v1/messaging/rns/status").status_code in (200, 503)
    assert client.get("/api/v1/messaging/rns/contacts").status_code in (200, 503)
    assert client.get("/api/v1/messaging/rns/card").status_code in (200, 503)
    # Per-contact path status (read-only) and the explicit path-request POST.
    assert client.get("/api/v1/messaging/rns/contacts/abc/path").status_code in (200, 503)
    assert client.post("/api/v1/messaging/rns/contacts/abc/path").status_code in (200, 400, 503)
    assert client.post("/api/v1/messaging/rns/announce/rnode").status_code in (200, 400, 503)
    # Rename (nickname) and remove a contact — both relay cleanly.
    assert client.patch("/api/v1/messaging/rns/contacts/abc",
                        json={"name": "x"}).status_code in (200, 400, 503)
    assert client.delete("/api/v1/messaging/rns/contacts/abc").status_code in (200, 400, 503)
    assert client.get("/api/v1/messaging/rns/latest").status_code in (200, 503)


def test_reticulum_nodes_route_removed():
    """The announce-driven /reticulum/nodes endpoint is gone — discovery moved to
    the contact book at /messaging/rns/contacts."""
    assert client.get("/api/v1/reticulum/nodes").status_code == 404


def test_modem73_single_page():
    """One modem73 page: no separate CONFIGURE page, one nav entry, one save
    path (POST /api/v1/modem73/save) covering levels, mode and setup."""
    web = Path(__file__).resolve().parent.parent / "nucleusd" / "web"
    app_js = (web / "app.js").read_text()
    assert app_js.count('to: "rns_modem73"') == 1
    assert "rns_modem73_live" not in app_js
    for gone in ("saveModem73", "let MO ", "MO."):
        assert gone not in app_js, gone
    assert "rns_modem73: {" in app_js
    assert '"/api/v1/modem73/ws"' in app_js
    assert 'jget("/api/v1/modem73/status")' in app_js
    for path in ("/api/v1/modem73/test", "/api/v1/modem73/tx_level",
                 "/api/v1/modem73/mixer", "/api/v1/modem73/save"):
        assert f'"{path}"' in app_js, path
    assert "onLeave: () => { m73WsClose();" in app_js
    save = app_js[app_js.index("async function m73Save"):app_js.index("function m73WsOpen")]
    for key in ("mode:", "tx_level:", "rx_gain:", "tx_gain:", "enabled:", "callsign:"):
        assert key in save, key
    # Fixed for the DigiRig: config.yaml only, not on the page.
    for gone in ("audio_device", "ptt_line", '"Audio device"', '"PTT line"'):
        assert gone not in app_js, gone


def test_modem73_page_layout():
    """RECEIVE (readings, RX gain) -> TRANSMIT (readings, Mode, TX level,
    TX gain, test) -> SETUP (on/off, callsign) -> SAVE + APPLY
    -> frames heard. Each setting appears once."""
    web = Path(__file__).resolve().parent.parent / "nucleusd" / "web"
    app_js = (web / "app.js").read_text()
    page = app_js[app_js.index("  rns_modem73: {"):app_js.index("  meshtastic: {")]
    order = ['m73Head("Receive")', 'label: "RX gain (0-35)"', 'm73Head("Transmit")',
             'label: "Mode"', 'label: "TX level (%)"', 'label: "TX gain (0-37)"',
             '"» SEND TEST FRAME"', 'm73Head("Setup")', 'label: "modem73"',
             'label: "Callsign"',
             '"» SAVE + APPLY"', 'm73Head("Frames heard")', '"» CLEAR"']
    idx = [page.index(s) for s in order]
    assert idx == sorted(idx), "modem73 page sections/settings out of order"
    for label in order[1:]:
        if label.startswith("label:"):
            assert page.count(label) == 1, label
    sections = app_js[app_js.index("function m73Sections"):app_js.index("async function m73Test")]
    # tx_frame_count reads 0 regardless of TX; PTT state was clutter.
    for gone in ("— live", "Revert edits", "not saved", "m73Fix", "tx_frame_count", "ptt_on"):
        assert gone not in page and gone not in sections, gone


def test_refresh_keeps_scroll_position():
    """Regression: the modem73 page (dynamic + WS push) snapped back to the
    selected row on every refresh, so the bottom of Frames heard was
    unreadable. Refresh renders keep the scroll; only cursor moves scroll."""
    web = Path(__file__).resolve().parent.parent / "nucleusd" / "web"
    cli_js = (web / "cli.js").read_text()
    app_js = (web / "app.js").read_text()
    assert "function render(keepScroll = false)" in cli_js
    assert "render(isRefresh);" in cli_js, "build(true) no longer keeps scroll"
    assert "if (!keepScroll) scrollSelIntoView();" in cli_js
    assert "view.scrollTop = prevScroll;" in cli_js
    # CLEAR wired to the endpoint.
    assert '"/api/v1/modem73/clear"' in app_js and "onEnter: m73Clear" in app_js


def test_rns_direct_message_ui_wired():
    """The Reticulum landing page IS the contact list (NomadNet-style): each saved
    contact opens a per-peer conversation, which offers req-path when needed.
    Pin that wiring in the static assets (no Node here)."""
    web = Path(__file__).resolve().parent.parent / "nucleusd" / "web"
    app_js = (web / "app.js").read_text()
    cli_js = (web / "cli.js").read_text()
    reti_block = app_js[app_js.index("  reticulum: {"):app_js.index("  rns_node: {")]
    assert "/rns/contacts" in reti_block, "landing page no longer lists contacts"
    assert 'S.go("rns_chat"' in reti_block, "contact row no longer opens a conversation"
    # Path discovery stays operator-triggered, and only where it is needed: in
    # the conversation, when the contact can't be messaged yet.
    assert "rnsRequestPath" not in reti_block, "req-path back on the landing page"
    chat_block = app_js[app_js.index("  rns_chat: {"):app_js.index("  rns_contact: {")]
    cond = chat_block.index('if (reach !== "reachable")')
    assert cond < chat_block.index("rnsRequestPath(S, peer)"), "req-path not conditional"
    assert "rns_chat:" in app_js, "conversation page missing"
    assert "function rnsSend" in app_js, "RNS send handler removed"
    assert "function rnsAddHash" in app_js, "add-by-destination-hash not wired"
    assert "function rnsRequestPath" in app_js, "path request handler removed"
    assert '/path"' in app_js, "contact path endpoint not wired"
    assert 'obj.event === "rns_message"' in app_js, "WS no longer routes rns_message"
    # The shell must support param-passing navigation for the per-peer page.
    assert "go(pageKey, params = null)" in cli_js, "S.go param navigation removed"


def test_rns_landing_shows_only_saved_contacts():
    """The landing page is contacts plus three links. Heard announces must NOT be
    listed there (an internet-connected rnsd could flood it), nor node identity
    and announce buttons, which used to push the contacts down."""
    web = Path(__file__).resolve().parent.parent / "nucleusd" / "web"
    app_js = (web / "app.js").read_text()
    reti_block = app_js[app_js.index("  reticulum: {"):app_js.index("  rns_node: {")]
    for gone in ("rnsHeardAdd", "/rns/heard", "rnsAnnounce", "rnsSetMyName"):
        assert gone not in reti_block, gone
    for page in ("rns_add", "rns_me", "rns_node"):
        assert f'to: "{page}"' in reti_block, page


def test_rns_add_page_has_all_three_ways():
    """By address, on the mesh and heard announces share one page; the separate
    Network page is gone."""
    web = Path(__file__).resolve().parent.parent / "nucleusd" / "web"
    app_js = (web / "app.js").read_text()
    page = app_js[app_js.index("  rns_add: {"):app_js.index("  rns_chat: {")]
    for wired in ("rnsAddHash", "rnsAddMesh(S, p.card)", "rnsHeardAdd(S, x.lxmf_hash",
                  "rnsHeardDelete(S, x.lxmf_hash"):
        assert wired in page, wired
    assert "rns_heard" not in app_js, "separate Network page is back"


def test_rns_me_page_has_my_name_and_announce():
    """My name (renamable), address and every announce button share one page; a
    radio that is down is marked."""
    web = Path(__file__).resolve().parent.parent / "nucleusd" / "web"
    app_js = (web / "app.js").read_text()
    page = app_js[app_js.index("  rns_me: {"):app_js.index("  rns_add: {")]
    assert "rnsSetMyName(S, me)" in page and "m.address" in page
    assert "onEnter: rnsAnnounce " in page and "rnsAnnounceOn(S, key, label)" in page
    assert "radio down" in page, "down radios no longer marked"
    assert '"/api/v1/messaging/name"' in app_js, "rename not wired to the name API"


def test_back_restores_page_params():
    """Regression: BACK dropped the page params, so contact page -> conversation
    showed "no peer selected". The nav stack must carry them."""
    web = Path(__file__).resolve().parent.parent / "nucleusd" / "web"
    cli_js = (web / "cli.js").read_text()
    assert "state.stack.push({ page: state.page, params: state.params })" in cli_js
    assert "go(prev.page, false, prev.params)" in cli_js
    # As a bare listener, back() would take the click event as its target page.
    assert 'cBack.addEventListener("click", () => back())' in cli_js


def test_navigation_wins_over_a_running_refresh():
    """Regression: opening a page while the previous one was refreshing skipped
    the new page's build and drew the old page's rows under the new title."""
    web = Path(__file__).resolve().parent.parent / "nucleusd" / "web"
    cli_js = (web / "cli.js").read_text()
    assert "if (isRefresh && (state.building || state.editing)) return;" in cli_js
    assert cli_js.count("if (seq !== state.buildSeq) return;") == 2


def test_rns_node_hides_internal_interfaces():
    """Regression: rnsd reports name "Shared Instance[rns/default]" with
    short_name "Reticulum", so filtering on short_name left the row visible."""
    web = Path(__file__).resolve().parent.parent / "nucleusd" / "web"
    app_js = (web / "app.js").read_text()
    page = app_js[app_js.index("  rns_node: {"):app_js.index("  rns_rnode: {")]
    assert '!(i.name || "").startsWith("Shared Instance[")' in page
    assert '!(i.name || "").startsWith("NucleusCtlInterface[")' in page


def test_rns_draft_is_per_conversation():
    """Regression: one shared draft put text typed for one contact into another
    contact's compose box."""
    web = Path(__file__).resolve().parent.parent / "nucleusd" / "web"
    app_js = (web / "app.js").read_text()
    chat_block = app_js[app_js.index("  rns_chat: {"):app_js.index("  rns_contact: {")]
    assert 'value: RNS_DRAFTS[peer] || ""' in chat_block
    assert "onChange: (v) => RNS_DRAFTS[peer] = v" in chat_block
    assert "RNS_DRAFT " not in app_js and "RNS_DRAFT;" not in app_js


def test_rns_contact_admin_lives_on_contact_page():
    """Rename/remove are contact admin, not messaging: they live on the
    per-contact page (rns_contact), reached from the conversation, never on the
    message log itself. The old Modify Contacts / Direct Messages pages are gone."""
    web = Path(__file__).resolve().parent.parent / "nucleusd" / "web"
    app_js = (web / "app.js").read_text()
    chat_block = app_js[app_js.index("  rns_chat: {"):app_js.index("  rns_contact: {")]
    assert "rnsRename" not in chat_block, "rename button back on the message log"
    assert "rnsRemove" not in chat_block, "remove button back on the message log"
    assert 'to: "rns_contact"' in chat_block, "conversation has no link to its contact page"
    contact_block = app_js[app_js.index("  rns_contact: {"):app_js.index("  voice: {")]
    assert "rnsRename(S, peer" in contact_block, "rename not on the contact page"
    assert "rnsRemove(S, peer" in contact_block, "remove not on the contact page"
    assert "rnsClearChat" not in chat_block and "rnsClearChat(S, peer" in contact_block
    for gone in ("rns_nodes:", "rns_edit:", "rns_ifaces:"):
        assert gone not in app_js, f"obsolete page {gone} still defined"


def test_peer_join_is_a_selectable_item():
    """Regression: the peer Join action was an inline <button onclick> injected
    into a `content` block, which the shell cursor skips (and any rebuild wiped).
    Joinable peers must be rendered as shell `button` items instead."""
    web = Path(__file__).resolve().parent.parent / "nucleusd" / "web"
    app_js = (web / "app.js").read_text()
    assert 'onclick="joinPeer' not in app_js, "Join is an unselectable inline button again"
    assert "peers-slot" not in app_js, "peer results injected into DOM instead of items"
    assert "...peerItems()" in app_js, "meshtastic page no longer renders peer items"
    assert "onEnter: (S) => joinPeer(S, p.ip)" in app_js, "Join button item lost"


def test_mesh_connections_warns_when_a_radio_is_off():
    """Regression: with mesh.enabled false the MESH CONNECTIONS page only said
    "does not see any other node" and the header said DOWN — indistinguishable
    from a broken mesh. The monitor page must surface radio-off alerts (driven
    by the server-derived status.radios fields, not re-derived in JS) with a
    selectable jump to the RADIOS page, and the header must say RF OFF.
    Node isn't installed here, so pin the wiring in the static assets."""
    web = Path(__file__).resolve().parent.parent / "nucleusd" / "web"
    app_js = (web / "app.js").read_text()
    cli_css = (web / "cli.css").read_text()

    assert "function radioOffAlerts(radios)" in app_js, "radio-off alert mapper removed"
    alerts_fn = app_js[app_js.index("function radioOffAlerts"):
                       app_js.index("async function refreshHeaderOnce")]
    # Field -> message mapping only, keyed on the status.radios contract.
    assert "mesh.on === false" in alerts_fn, "no alert for mesh switched off"
    assert "mesh.rf_mismatch === true" in alerts_fn, \
        "mismatch alert must use the server-derived rf_mismatch field"
    assert "mt.receive_only === true" in alerts_fn, "no alert for Meshtastic receive-only"
    assert "hl.present === true && hl.enabled === false" in alerts_fn, \
        "no alert for a plugged-in but disabled HaLow radio"
    # AP is intentionally excluded (live-only, resets ON at boot).
    assert "r.ap" not in alerts_fn, "AP must not raise a radio-off alert"

    monitor = app_js[app_js.index("  monitor: {"):app_js.index("  linktest: {")]
    assert "radioOffAlerts(radios)" in monitor, "monitor page no longer shows alerts"
    assert 'to: "radios"' in monitor, "alert lost its selectable link to RADIOS"
    assert 'class="rf-alert"' in monitor, "alert no longer uses the rf-alert style"
    assert "Wi-Fi mesh is turned off" in monitor, \
        "mesh-off empty state still reads like a broken mesh"

    header = app_js[app_js.index("async function refreshHeader()"):
                    app_js.index("function radioOffAlerts")]
    assert '"RF OFF"' in header, "header no longer distinguishes RF OFF from DOWN"

    assert ".content .rf-alert" in cli_css, "rf-alert style removed"
    rf_css = cli_css[cli_css.index(".content .rf-alert"):]
    rf_css = rf_css[:rf_css.index("}")]
    assert "#" not in rf_css, "rf-alert must use theme variables, not literal colours"


def test_menus_show_new_message_dots():
    """Main menu MESHTASTIC/RETICULUM and the Meshtastic CHATS entry carry a
    `● ` marker when there are unread messages, live (dynamic refresh). The
    helpers must swallow failures so the menu still renders. No Node here, so
    pin the wiring in the static app.js."""
    web = Path(__file__).resolve().parent.parent / "nucleusd" / "web"
    app_js = (web / "app.js").read_text()

    mc_fn = app_js[app_js.index("async function mcHasUnread()"):
                   app_js.index("async function rnsHasUnread()")]
    assert "jget(MC)" in mc_fn and "c.unread > 0" in mc_fn
    assert "catch (e) { return false; }" in mc_fn, "mcHasUnread can throw"
    rns_fn = app_js[app_js.index("async function rnsHasUnread()"):]
    rns_fn = rns_fn[:rns_fn.index("\n}\n")]
    assert '"/api/v1/messaging/rns/latest"' in rns_fn and "rnsReadMap()" in rns_fn
    assert 'l.direction === "in" && l.ts > (read[hash] || 0)' in rns_fn, \
        "unread rule diverged from the contacts page"
    assert "catch (e) { return false; }" in rns_fn, "rnsHasUnread can throw"

    home = app_js[app_js.index("  home: {"):app_js.index("  monitor: {")]
    assert "dynamic: 5000" in home, "main menu no longer refreshes live"
    assert "mcHasUnread(), rnsHasUnread()" in home
    assert '`${mcNew ? "● " : ""}MESHTASTIC`' in home
    assert '`${rnsNew ? "● " : ""}RETICULUM`' in home

    mt = app_js[app_js.index("  meshtastic: {"):app_js.index("  mc_chats: {")]
    assert "dynamic: 5000" in mt, "Meshtastic menu no longer refreshes live"
    assert "mcHasUnread()" in mt
    assert '`${mcNew ? "● " : ""}CHATS`' in mt



def test_link_test_page_wiring():
    """MESH CONNECTIONS links to LINK TEST; the page calls the linktest API and
    the Meshtastic traceroute, never anything that leaves a process running."""
    web = Path(__file__).resolve().parent.parent / "nucleusd" / "web"
    app_js = (web / "app.js").read_text()
    monitor = app_js[app_js.index("  monitor: {"):app_js.index("  linktest: {")]
    assert 'to: "linktest"' in monitor, "monitor lost its LINK TEST entry"
    page = app_js[app_js.index("  linktest: {"):app_js.index("  tak: {")]
    for link in ("wifi", "halow", "lora"):
        assert f'LT.link === "{link}"' in page
    run = app_js[app_js.index("async function ltRun("):app_js.index("async function mcFlag(")]
    for path in ('"/api/v1/linktest/ping"', '"/api/v1/linktest/iperf"',
                 '"/api/v1/linktest/rnprobe"'):
        assert path in run, f"ltRun no longer calls {path}"
    assert 'mcAction(S, arg.id, "traceroute")' in run
    # The peer-side server endpoint is node-to-node only, never called by the UI.
    assert "iperf-server" not in app_js


def test_broadcast_messaging_page_removed():
    """The broadcast MESSAGING page duplicated the Meshtastic + Reticulum pages
    and was removed with its client code. The Reticulum pages still use the
    messaging daemon WebSocket (msgWsOpen) for DM pushes."""
    web = Path(__file__).resolve().parent.parent / "nucleusd" / "web"
    app_js = (web / "app.js").read_text()
    for gone in ('to: "messaging"', "  messaging: {", "function sendMessage",
                 "MSG_CACHE", "MSG_DRAFT", "msgUpsert", '"/api/v1/messaging/messages"'):
        assert gone not in app_js, gone
    assert "function msgWsOpen" in app_js and "rnsUpsert(obj.message)" in app_js


def test_system_page_merged_into_radios():
    """INTERFACES AND SERVICES merged into the radios page: one menu entry,
    interface table kept, services list dropped."""
    web = Path(__file__).resolve().parent.parent / "nucleusd" / "web"
    app_js = (web / "app.js").read_text()
    assert "  system: {" not in app_js and 'to: "system"' not in app_js
    assert app_js.count('label: "RADIOS AND INTERFACES", to: "radios"') == 1
    radios = app_js[app_js.index("  radios: {"):app_js.index("  halow: {")]
    assert "st.interfaces" in radios, "interface table missing from radios page"
    assert "Object.entries(st.services" not in app_js, "services list should be gone"


def test_radios_page_has_eth0_dhcp_switch():
    """eth0 DHCP server switch: driven by status.radios.eth0_dhcp, persisted as
    eth0.mode (lan/wan) through the config pipeline — no separate endpoint."""
    web = Path(__file__).resolve().parent.parent / "nucleusd" / "web"
    app_js = (web / "app.js").read_text()
    radios = app_js[app_js.index("  radios: {"):app_js.index("  halow: {")]
    assert "r.eth0_dhcp" in radios
    assert 'label: "eth0 DHCP server"' in radios
    fn = app_js[app_js.index("async function setEth0Dhcp"):]
    fn = fn[:fn.index("\n}\n")]
    assert 'rfSaveAndApply(S, "eth0", "mode", on ? "lan" : "wan"' in fn
    assert "confirm(" in fn
