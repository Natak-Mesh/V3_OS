"""Tests for the Reticulum/LXMF direct-message lane.

All off-box (no rnsd, no RNS stack started):

  * ``rns_proto`` — the pure contact-card wire format + the lxmf.delivery address
    derivation (pinned to real RNS keys via a committed fixture).
  * ``rns_contacts`` — the persistent contact book (verify-on-import, auto-add of
    inbound senders, key reload).
  * ``rns_lane`` — the safety guard that it NEVER calls RNS.Reticulum() when the
    rnsd shared instance is down (which would promote us to the instance and
    open every interface — a second stack).
  * ``rns_store`` — the per-peer conversation store.
  * schema — the manual/auto announce mode.
"""

import sys
import types

import pytest

from nucleusd.messaging import rns_proto as proto
from nucleusd.messaging.rns_contacts import ContactStore
from nucleusd.messaging.rns_store import ConversationStore
from nucleusd.schema import NucleusConfig


# A real RNS identity key + its true lxmf.delivery hash, generated once with the
# installed RNS 1.5.x so the pure derivation below is pinned to the library's
# actual output (see the generator note in the plan). Do not hand-edit.
FIXTURE_PUB = (
    "7653f440f728eec453f75ec19572d6d259967e48af75cd473478d3865a314a74"
    "890782c2bbbe04501c10ceb9f3a0c03deff175f7f844ab5178660d4056e3fef5"
)
FIXTURE_LXMF = "54f56bb421adbfed2932e2a8973754c5"

# A second real, matching hash/key pair (an lxma-style peer address as supplied
# by an operator). Pins add-by-hash against a genuine destination hash + key.
USER_HASH = "11efea534593c763cd173f7d62123bff"
USER_PUB = (
    "e7d063a4ad737dc3755ceed2960bb1d95d75b4d0e801edc62f75a2065cd86d2f"
    "663389bbe228a8042d35d93d830ba411fd48a3b8813c6c0356f94ba741707818"
)


def _card(**over):
    base = {"v": 1, "name": "0042-nucleus", "id": 42,
            "lxmf_hash": FIXTURE_LXMF, "pubkey": FIXTURE_PUB}
    base.update(over)
    return base


# ── address derivation (pinned to real RNS) ──────────────────────
def test_lxmf_hash_matches_real_rns_fixture():
    assert proto.lxmf_delivery_hash(bytes.fromhex(FIXTURE_PUB)) == FIXTURE_LXMF


def test_lxmf_hash_rejects_bad_key_length():
    with pytest.raises(ValueError):
        proto.lxmf_delivery_hash(b"\x00" * 10)


# ── mesh-pull card verification ──────────────────────────────────
def test_verify_card_matches_and_rejects_mismatch():
    assert proto.verify_card(_card()) is True
    # Flip one nibble of the claimed address: key no longer derives it.
    bad = _card(lxmf_hash="00" + FIXTURE_LXMF[2:])
    assert proto.verify_card(bad) is False


# ── contact store ────────────────────────────────────────────────
def test_contact_add_card_verifies():
    cs = ContactStore()
    # A mesh-pulled card: its advertised name lands in announced_name (network-
    # sourced), never the local nickname, which stays blank until the operator sets it.
    c = cs.add_card(_card(), source="mesh")
    assert c["lxmf_hash"] == FIXTURE_LXMF and c["pubkey"] == FIXTURE_PUB
    assert c["source"] == "mesh"
    assert c["name"] == "" and c["announced_name"] == "0042-nucleus"
    assert [x["lxmf_hash"] for x in cs.as_list()] == [FIXTURE_LXMF]


def test_contact_add_card_rejects_mismatch():
    cs = ContactStore()
    with pytest.raises(ValueError):
        cs.add_card(_card(lxmf_hash="00" + FIXTURE_LXMF[2:]))


def test_contact_inbound_autoadd_then_upgrade():
    cs = ContactStore()
    # First contact from an inbound message with no key yet -> keyless entry.
    c = cs.add_inbound(FIXTURE_LXMF, None, ts=1.0)
    assert c["pubkey"] == "" and c["source"] == "inbound"
    # Later the key is learned -> upgraded in place, added time preserved.
    c2 = cs.add_inbound(FIXTURE_LXMF, FIXTURE_PUB, ts=2.0)
    assert c2["pubkey"] == FIXTURE_PUB and c2["added"] == 1.0
    # Only keyed contacts are offered for RNS preload.
    assert [x["lxmf_hash"] for x in cs.with_keys()] == [FIXTURE_LXMF]


def test_valid_lxmf_hash():
    assert proto.valid_lxmf_hash(FIXTURE_LXMF) is True
    assert proto.valid_lxmf_hash(FIXTURE_LXMF.upper()) is True   # case-insensitive
    assert proto.valid_lxmf_hash("  " + FIXTURE_LXMF + "  ") is True  # trimmed
    assert proto.valid_lxmf_hash(FIXTURE_LXMF[:-1]) is False     # 31 chars
    assert proto.valid_lxmf_hash(FIXTURE_LXMF + "ab") is False   # too long
    assert proto.valid_lxmf_hash("zz" + FIXTURE_LXMF[2:]) is False  # non-hex
    assert proto.valid_lxmf_hash(None) is False
    assert proto.valid_lxmf_hash(b"\x00" * 16) is False          # bytes, not hex str


def test_contact_add_by_hash_keyless():
    cs = ContactStore()
    c = cs.add_hash(FIXTURE_LXMF.upper(), ts=1.0)   # normalised to lowercase
    assert c["lxmf_hash"] == FIXTURE_LXMF
    assert c["pubkey"] == "" and c["source"] == "hash"
    assert c["added"] == 1.0 and c["last_seen"] is None
    # Keyless -> not offered for RNS preload until a key is learned.
    assert cs.with_keys() == []
    assert [x["lxmf_hash"] for x in cs.as_list()] == [FIXTURE_LXMF]


def test_contact_add_by_hash_with_nickname():
    """The real user-supplied value: an lxma-style contact, added by its hash
    with a nickname so the operator can tell who it is."""
    cs = ContactStore()
    c = cs.add_hash(USER_HASH, name="Alice", ts=5.0)
    assert c["lxmf_hash"] == USER_HASH and c["name"] == "Alice"
    assert c["pubkey"] == "" and c["source"] == "hash"
    # USER_HASH/USER_PUB are a real matching pair (pins the derivation).
    assert proto.lxmf_delivery_hash(bytes.fromhex(USER_PUB)) == USER_HASH


def test_contact_add_by_hash_rejects_bad():
    cs = ContactStore()
    with pytest.raises(ValueError):
        cs.add_hash(FIXTURE_LXMF[:-1])
    assert cs.as_list() == []


def test_contact_add_by_hash_preserves_existing_key():
    cs = ContactStore()
    cs.add_card(_card(), source="mesh")            # keyed contact exists
    cs.set_name(FIXTURE_LXMF, "Bob")               # operator set a nickname
    c = cs.add_hash(FIXTURE_LXMF, ts=99.0)         # re-add by hash must not downgrade
    assert c["pubkey"] == FIXTURE_PUB
    assert c["name"] == "Bob" and c["source"] == "mesh"
    assert c["announced_name"] == "0042-nucleus"


def test_contact_set_name_rename_and_clear():
    cs = ContactStore()
    cs.add_hash(FIXTURE_LXMF)
    assert cs.set_name(FIXTURE_LXMF, "  Charlie  ")["name"] == "Charlie"
    assert cs.set_name(FIXTURE_LXMF, "")["name"] == ""
    assert cs.set_name("deadbeef", "x") is None    # no such contact


def test_contact_set_key_persists_learned_identity():
    cs = ContactStore()
    cs.add_hash(FIXTURE_LXMF)                       # keyless add-by-hash
    c = cs.set_key(FIXTURE_LXMF, FIXTURE_PUB, announced_name="0042-nucleus")
    assert c["pubkey"] == FIXTURE_PUB and c["announced_name"] == "0042-nucleus"
    assert [x["lxmf_hash"] for x in cs.with_keys()] == [FIXTURE_LXMF]
    # Won't downgrade an existing key, and is a no-op for an unknown contact.
    assert cs.set_key(FIXTURE_LXMF, "00" * 64)["pubkey"] == FIXTURE_PUB
    assert cs.set_key("deadbeef", FIXTURE_PUB) is None


def test_display_name_resolution_order():
    from nucleusd.messaging.rns_contacts import display_name
    assert display_name({"name": "Nick", "announced_name": "Ann",
                         "lxmf_hash": FIXTURE_LXMF}) == "Nick"
    assert display_name({"name": "", "announced_name": "Ann",
                         "lxmf_hash": FIXTURE_LXMF}) == "Ann"
    assert display_name({"name": "", "announced_name": "",
                         "lxmf_hash": FIXTURE_LXMF}) == FIXTURE_LXMF[:10]


def test_contact_remove_and_persist(tmp_path):
    p = str(tmp_path / "contacts.json")
    cs = ContactStore(persist_path=p)
    cs.add_card(_card())
    cs2 = ContactStore(persist_path=p)
    assert [x["lxmf_hash"] for x in cs2.as_list()] == [FIXTURE_LXMF]
    assert cs2.remove(FIXTURE_LXMF) is True
    cs3 = ContactStore(persist_path=p)
    assert cs3.as_list() == []


# ── per-peer store ───────────────────────────────────────────────
def test_conversation_store_per_peer():
    cs = ConversationStore(history_limit=10)
    cs.add("peerA", "hi", "out", ts=1.0, state="outbound")
    cs.add("peerA", "yo", "in", ts=2.0)
    cs.add("peerB", "sup", "in", ts=3.0)
    assert [m["text"] for m in cs.history("peerA")] == ["hi", "yo"]
    assert cs.history("peerA")[0]["direction"] == "out"
    assert len(cs.history()) == 3                        # all peers merged
    assert set(cs.peers()) == {"peerA", "peerB"}


def test_conversation_store_persist(tmp_path):
    p = str(tmp_path / "dm.jsonl")
    cs = ConversationStore(history_limit=10, persist_path=p)
    cs.add("peerA", "persisted", "in", ts=5.0)
    cs2 = ConversationStore(history_limit=10, persist_path=p)
    assert [m["text"] for m in cs2.history("peerA")] == ["persisted"]


# ── schema: announce mode ────────────────────────────────────────
def _cfg(**rns):
    raw = {
        "mesh": {"password": "testpass1"},
        "ap": {"password": "appass12"},
        "node": {"id": 42},
    }
    if rns:
        raw["messaging"] = {"rns": rns}
    return NucleusConfig.model_validate(raw)


def test_schema_rns_defaults_auto_announce():
    cfg = _cfg()
    assert cfg.messaging.rns.enabled is True
    assert cfg.messaging.rns.announce_mode == "auto"
    assert cfg.messaging.rns.announce_interval_secs == 1800
    assert cfg.messaging.rns.propagation_node is False


def test_schema_rns_announce_mode_auto_accepted():
    cfg = _cfg(announce_mode="auto", announce_interval_secs=600)
    assert cfg.messaging.rns.announce_mode == "auto"
    assert cfg.messaging.rns.announce_interval_secs == 600


def test_schema_rns_announce_mode_rejects_garbage():
    with pytest.raises(Exception):
        _cfg(announce_mode="sometimes")


# ── safety guard: never start a second stack when rnsd is down ───
def test_lane_never_inits_reticulum_when_rnsd_down(monkeypatch):
    """If rnsd is unreachable, start() must return False and NEVER construct
    RNS.Reticulum() (doing so would promote us to the shared instance)."""
    from nucleusd.messaging import rns_lane

    # Pretend rnsd is down.
    monkeypatch.setattr(rns_lane, "rnsd_available", lambda: False)

    # Install a fake RNS module whose Reticulum() blows up if ever called.
    called = {"reticulum": False}

    def _boom(*a, **k):
        called["reticulum"] = True
        raise AssertionError("RNS.Reticulum() must not be called when rnsd is down")

    fake_rns = types.ModuleType("RNS")
    fake_rns.Reticulum = _boom
    monkeypatch.setitem(sys.modules, "RNS", fake_rns)

    lane = rns_lane.RnsLane(display_name="0042-nucleus")
    assert lane.start() is False
    assert lane.started is False
    assert called["reticulum"] is False


# ── contact preload: known contacts are taught to RNS on start ───
def test_lane_preloads_contacts_into_rns():
    """_preload_contacts must call Identity.remember for every keyed contact so
    sends resolve without ever hearing an announce (the core of the rework)."""
    from nucleusd.messaging import rns_lane

    remembered = []

    class _FakeIdentity:
        @staticmethod
        def remember(packet_hash, dest_hash, pub, app_data=None):
            remembered.append((dest_hash.hex(), pub.hex()))

    fake_rns = types.ModuleType("RNS")
    fake_rns.Identity = _FakeIdentity
    import sys as _sys
    _sys.modules["RNS"] = fake_rns
    try:
        contacts = ContactStore()
        contacts.add_card(_card())
        lane = rns_lane.RnsLane(display_name="n", contacts=contacts)
        lane._preload_contacts()
    finally:
        del _sys.modules["RNS"]

    assert remembered == [(FIXTURE_LXMF, FIXTURE_PUB)]


# ── path discovery is explicit and send emits nothing on its own ─
class _FakeTransport:
    """Records request_path calls and answers has_path from a fixed set."""

    requested: list = []
    paths: set = set()
    hops_map: dict = {}
    # Ordered record of (op, dest_hex) across drop_path + request_path, so tests
    # can assert the stored path is dropped BEFORE the request is emitted.
    ops: list = []
    # Real rnsd path-table shape: dest_hash(bytes) -> list whose IDX_PT_TIMESTAMP
    # (0) slot is the epoch the path was recorded. path_info reads it for age.
    IDX_PT_TIMESTAMP = 0
    path_table: dict = {}

    @classmethod
    def reset(cls):
        cls.requested = []
        cls.paths = set()
        cls.hops_map = {}
        cls.ops = []
        cls.path_table = {}

    @staticmethod
    def request_path(dest_hash):
        _FakeTransport.requested.append(dest_hash.hex())
        _FakeTransport.ops.append(("request", dest_hash.hex()))

    @staticmethod
    def has_path(dest_hash):
        return dest_hash.hex() in _FakeTransport.paths

    @staticmethod
    def hops_to(dest_hash):
        return _FakeTransport.hops_map.get(dest_hash.hex())

    @staticmethod
    def next_hop_interface(dest_hash):
        return "TCPInterface[Entry Node]"


def _started_lane(monkeypatch):
    """An RnsLane marked started, with RNS.Transport/Identity faked out."""
    from nucleusd.messaging import rns_lane

    _FakeTransport.reset()
    fake_rns = types.ModuleType("RNS")
    fake_rns.Transport = _FakeTransport
    fake_rns.Identity = types.SimpleNamespace(recall=lambda h: object())
    monkeypatch.setitem(sys.modules, "RNS", fake_rns)
    monkeypatch.setitem(sys.modules, "LXMF", types.ModuleType("LXMF"))

    # drop_path is an rnsd RPC; record the call (ordered with request_path) and
    # report a path was dropped, without touching a real control socket.
    def _fake_drop(dest_hex):
        _FakeTransport.ops.append(("drop", dest_hex))
        return True

    monkeypatch.setattr(rns_lane.reti, "drop_path", _fake_drop)
    # path_info() (called at the end of request_path) reads rnsd's path table over
    # its RPC socket, which would import RNS.vendor.umsgpack — unavailable while RNS
    # is faked above. Stub it to an empty table; the path_info-specific test
    # overrides this with a real-shaped reply.
    monkeypatch.setattr(rns_lane.reti, "path_table", lambda *a, **k: [])
    lane = rns_lane.RnsLane(display_name="0042-nucleus")
    lane._started = True
    return lane


def test_announce_on_announces_then_targets_radio(monkeypatch):
    from nucleusd.messaging import rns_lane
    lane = _started_lane(monkeypatch)
    lane._delivery_hash = bytes.fromhex(FIXTURE_LXMF)
    order = []
    monkeypatch.setattr(lane, "announce", lambda: order.append("announce") or True)
    monkeypatch.setattr(rns_lane, "ANNOUNCE_ON_WAIT_SECS", 0)
    monkeypatch.setattr(rns_lane.reti, "announce_on",
                        lambda name, dest: order.append((name, dest)) or {"ok": True})
    assert lane.announce_on("rnode") == {"ok": True, "interface": "rnode"}
    assert order == ["announce", ("RNode LoRa", FIXTURE_LXMF)]
    order.clear()
    assert lane.announce_on("modem73")["ok"]
    assert order[1] == ("MODEM73 Soundmodem", FIXTURE_LXMF)


def test_announce_on_rejects_unknown_iface_and_reports_errors(monkeypatch):
    from nucleusd.messaging import rns_lane
    lane = _started_lane(monkeypatch)
    lane._delivery_hash = bytes.fromhex(FIXTURE_LXMF)
    called = []
    monkeypatch.setattr(lane, "announce", lambda: called.append(1) or True)
    monkeypatch.setattr(rns_lane, "ANNOUNCE_ON_WAIT_SECS", 0)
    assert lane.announce_on("wlan1")["ok"] is False
    assert called == []   # nothing emitted for a bad iface
    monkeypatch.setattr(rns_lane.reti, "announce_on",
                        lambda n, d: {"ok": False, "error": "interface 'RNode LoRa' is down"})
    res = lane.announce_on("rnode")
    assert res == {"ok": False, "error": "interface 'RNode LoRa' is down"}

    def _boom(n, d):
        raise rns_lane.reti.ReticulumError("rnsd control plugin unreachable")
    monkeypatch.setattr(rns_lane.reti, "announce_on", _boom)
    assert "unreachable" in lane.announce_on("rnode")["error"]


# ── own-path keepalive (regression) ──────────────────────────────
# Bug: with announce_mode=manual, rnsd's path entry for our own lxmf.delivery
# expired (7 days / rnsd restart). rnsd then dropped our answer to a peer's path
# request (it only relays a local client's path response if it already held a
# path), so node 47 never answered node 42's REQ PATH over a working wlan1 link.
class _FakeDelivery:
    def __init__(self):
        self.calls = []

    def announce(self, app_data=None, path_response=False, attached_interface=None,
                 tag=None, send=True):
        self.calls.append({"path_response": path_response,
                           "attached_interface": attached_interface})


def test_refresh_local_path_is_path_response_only(monkeypatch):
    """Must be a path-response announce (stored by rnsd, never rebroadcast) and
    must not go through the LXMF router's broadcast announce."""
    lane = _started_lane(monkeypatch)
    lane._delivery = _FakeDelivery()
    lane._router = types.SimpleNamespace(
        announce=lambda *a, **k: pytest.fail("refresh must not broadcast-announce"))
    assert lane.refresh_local_path() is True
    assert lane._delivery.calls == [{"path_response": True, "attached_interface": None}]


def test_refresh_local_path_noop_when_not_started():
    from nucleusd.messaging import rns_lane
    lane = rns_lane.RnsLane(display_name="0042-nucleus", announce_mode="manual")
    lane._delivery = _FakeDelivery()
    assert lane.refresh_local_path() is False
    assert lane._delivery.calls == []


def test_refresh_local_path_survives_announce_error(monkeypatch):
    lane = _started_lane(monkeypatch)

    def _boom(**k):
        raise OSError("shared instance socket closed")
    lane._delivery = types.SimpleNamespace(announce=_boom)
    assert lane.refresh_local_path() is False


def test_path_keepalive_runs_in_manual_mode_and_repeats(monkeypatch):
    """The keepalive refreshes immediately, then on PATH_KEEPALIVE_SECS, in
    manual mode too (the mode the bug hit)."""
    from nucleusd.messaging import rns_lane
    lane = _started_lane(monkeypatch)
    lane.announce_mode = "manual"
    lane._delivery = _FakeDelivery()
    waits = []

    def _wait(secs):
        waits.append(secs)
        if len(waits) == 3:
            lane._stop.set()
        return lane._stop.is_set()
    monkeypatch.setattr(lane._stop, "wait", _wait)
    lane._path_keepalive_loop()
    assert len(lane._delivery.calls) == 3
    assert all(c["path_response"] for c in lane._delivery.calls)
    assert waits == [rns_lane.PATH_KEEPALIVE_SECS] * 3


def test_request_path_emits_one_request(monkeypatch):
    lane = _started_lane(monkeypatch)
    res = lane.request_path(FIXTURE_LXMF)
    assert res["ok"] is True
    assert _FakeTransport.requested == [FIXTURE_LXMF]


def test_request_path_drops_stored_path_before_requesting(monkeypatch):
    """The stored rnsd path must be dropped BEFORE the request is emitted, or
    rnsd answers from its cached announce and the request never reaches the
    network — reporting a stale/dead path as current."""
    lane = _started_lane(monkeypatch)
    res = lane.request_path(FIXTURE_LXMF)
    assert res["ok"] is True
    assert _FakeTransport.ops == [("drop", FIXTURE_LXMF), ("request", FIXTURE_LXMF)]


def test_request_path_continues_when_drop_fails(monkeypatch):
    """A failed drop (rnsd socket hiccup) is non-fatal: the request is still
    emitted so the operator isn't blocked."""
    from nucleusd.messaging import rns_lane
    lane = _started_lane(monkeypatch)

    def _boom(_dest_hex):
        raise rns_lane.reti.ReticulumError("socket down")

    monkeypatch.setattr(rns_lane.reti, "drop_path", _boom)
    res = lane.request_path(FIXTURE_LXMF)
    assert res["ok"] is True
    assert _FakeTransport.requested == [FIXTURE_LXMF]


def test_request_path_rejects_bad_hash(monkeypatch):
    lane = _started_lane(monkeypatch)
    res = lane.request_path("nothex")
    assert res["ok"] is False
    assert _FakeTransport.requested == []
    assert _FakeTransport.ops == []


def test_path_info_reports_real_interface_from_rnsd(monkeypatch):
    """path_info must read rnsd's OWN path table (over its RPC socket) so it
    reports the ACTUAL interface a path was learned on — any transport, not an
    assumed WiFi "mesh". The lane's client-side table only ever shows the local
    shared-instance socket, so it must not be used."""
    lane = _started_lane(monkeypatch)
    from nucleusd.messaging import rns_lane
    # Real rnsd path_table() reply shape: list of dicts keyed by hex hash. Include
    # an unrelated entry to prove we match on hash, plus the AutoInterfacePeer
    # format rnsd actually emits for a wlan1-learned path.
    monkeypatch.setattr(rns_lane.reti, "path_table", lambda: [
        {"hash": "deadbeef" * 4, "via": "aa", "hops": 9,
         "interface": "TCPInterface[Entry Node/1.2.3.4:4243]", "timestamp": 1.0},
        {"hash": FIXTURE_LXMF, "via": "34dd0a1dd2aae0d5c90c9b6a6879b458", "hops": 1,
         "interface": "AutoInterfacePeer[wlan1/fe80::8ae5:2ce0:5629:f96e]",
         "timestamp": 1700000000.0},
    ])
    info = lane.path_info(FIXTURE_LXMF)
    assert info == {"known": True, "hops": 1,
                    "interface": "AutoInterfacePeer[wlan1/fe80::8ae5:2ce0:5629:f96e]",
                    "updated": 1700000000.0}
    # Reading the path table must never request a path.
    assert _FakeTransport.requested == []


def test_path_info_unknown_when_not_in_rnsd_table(monkeypatch):
    lane = _started_lane(monkeypatch)
    from nucleusd.messaging import rns_lane
    monkeypatch.setattr(rns_lane.reti, "path_table", lambda: [])
    info = lane.path_info(FIXTURE_LXMF)
    assert info == {"known": False, "hops": None, "interface": None, "updated": None}


def test_path_info_unknown_when_rnsd_unreachable(monkeypatch):
    """If the rnsd RPC socket errors, path_info degrades to 'no path', never
    raising — the contact row must still render."""
    lane = _started_lane(monkeypatch)
    from nucleusd.messaging import rns_lane

    def _boom():
        raise rns_lane.reti.ReticulumError("socket down")

    monkeypatch.setattr(rns_lane.reti, "path_table", _boom)
    info = lane.path_info(FIXTURE_LXMF)
    assert info == {"known": False, "hops": None, "interface": None, "updated": None}


def test_send_without_path_refuses_and_emits_nothing(monkeypatch):
    """LPI: a send with no known path must NOT announce or request a path; it
    refuses so LXMF never fires its own path requests on delivery attempts."""
    lane = _started_lane(monkeypatch)
    res = lane.send(FIXTURE_LXMF, "hi")
    assert res["ok"] is False
    assert "no path" in res["error"]
    assert _FakeTransport.requested == []


def test_send_unknown_contact_does_not_request_path(monkeypatch):
    """A send to a contact with no recalled key refuses without emitting."""
    lane = _started_lane(monkeypatch)
    sys.modules["RNS"].Identity = types.SimpleNamespace(recall=lambda h: None)
    res = lane.send(FIXTURE_LXMF, "hi")
    assert res["ok"] is False
    assert _FakeTransport.requested == []


# ── heard announces (receive-only discovery aid) ─────────────────
# Real lxmf.delivery announce app_data as emitted by LXMF 1.x: a msgpack list
# whose first element is the display-name bytes. Decoded live off 0054 on the
# modem73 link, committed here so the handler is pinned to the real wire format.
HEARD_APP_DATA = b"\x93\xc4\x0c0054-nucleus\xc0\x91\x00"


class _FakeIdentity:
    """Minimal stand-in for an RNS announced_identity: just the public key."""

    def __init__(self, pub_hex):
        self._pub = bytes.fromhex(pub_hex)

    def get_public_key(self):
        return self._pub


def _heard_lane(monkeypatch):
    """A lane with just the heard-buffer machinery usable (no RNS start).

    _record_heard imports LXMF internally; the real installed LXMF decodes the
    committed app_data fixture, so nothing is faked there.
    """
    from nucleusd.messaging import rns_lane
    return rns_lane.RnsLane(display_name="0042-nucleus")


def test_heard_announce_recorded_with_name_and_key(monkeypatch):
    lane = _heard_lane(monkeypatch)
    lane._record_heard(bytes.fromhex(USER_HASH), _FakeIdentity(USER_PUB),
                       HEARD_APP_DATA)
    heard = lane.heard_announces()
    assert len(heard) == 1
    e = heard[0]
    assert e["lxmf_hash"] == USER_HASH
    assert e["announced_name"] == "0054-nucleus"   # pinned to real LXMF decode
    assert e["pubkey"] == USER_PUB
    assert e["count"] == 1


def test_heard_announce_duplicate_bumps_count_not_rows(monkeypatch):
    lane = _heard_lane(monkeypatch)
    for _ in range(3):
        lane._record_heard(bytes.fromhex(USER_HASH), _FakeIdentity(USER_PUB),
                           HEARD_APP_DATA)
    heard = lane.heard_announces()
    assert len(heard) == 1
    assert heard[0]["count"] == 3


def test_heard_announce_cap_evicts_oldest(monkeypatch):
    from nucleusd.messaging import rns_lane
    lane = _heard_lane(monkeypatch)
    # One over the cap; the first-inserted (oldest last_heard) must be evicted.
    for i in range(rns_lane.HEARD_MAX + 1):
        h = f"{i:032x}"
        lane._record_heard(bytes.fromhex(h), None, HEARD_APP_DATA)
    heard = lane.heard_announces()
    assert len(heard) == rns_lane.HEARD_MAX
    hashes = {e["lxmf_hash"] for e in heard}
    assert f"{0:032x}" not in hashes          # oldest gone
    assert f"{rns_lane.HEARD_MAX:032x}" in hashes  # newest kept


def test_forget_heard_removes_entry(monkeypatch):
    lane = _heard_lane(monkeypatch)
    lane._record_heard(bytes.fromhex(USER_HASH), _FakeIdentity(USER_PUB),
                       HEARD_APP_DATA)
    assert lane.forget_heard(USER_HASH) is True
    assert lane.heard_announces() == []
    assert lane.forget_heard(USER_HASH) is False   # already gone


# Regression: a contact auto-added from an inbound message (before any announce)
# had no name and showed a hash slice. A later path-response/announce for that
# hash must backfill announced_name (and key), never the local nickname.
def _contact_lane(contacts):
    from nucleusd.messaging import rns_lane
    return rns_lane.RnsLane(display_name="0042-nucleus", contacts=contacts)


def test_heard_backfills_nameless_inbound_contact():
    cs = ContactStore()
    cs.add_inbound(USER_HASH, None)
    assert cs.get(USER_HASH)["announced_name"] == ""
    lane = _contact_lane(cs)
    lane._record_heard(bytes.fromhex(USER_HASH), _FakeIdentity(USER_PUB),
                       HEARD_APP_DATA)
    c = cs.get(USER_HASH)
    assert c["announced_name"] == "0054-nucleus"
    assert c["pubkey"] == USER_PUB


def test_heard_backfill_keeps_nickname():
    cs = ContactStore()
    cs.add_inbound(USER_HASH, None)
    cs.set_name(USER_HASH, "Bob")
    lane = _contact_lane(cs)
    lane._record_heard(bytes.fromhex(USER_HASH), _FakeIdentity(USER_PUB),
                       HEARD_APP_DATA)
    assert cs.get(USER_HASH)["name"] == "Bob"


def test_heard_does_not_create_contact():
    cs = ContactStore()
    lane = _contact_lane(cs)
    lane._record_heard(bytes.fromhex(USER_HASH), _FakeIdentity(USER_PUB),
                       HEARD_APP_DATA)
    assert cs.get(USER_HASH) is None



# Regression: the State column stuck at "outbound" forever. send() never
# registered LXMF's per-message delivery/failed callbacks and the store kept no
# LXMF message id, so the receiver's proof could never update the message.
# These use the REAL installed LXMF (LXMessage + LXMRouter.fail_message) so the
# callbacks fire with the library's actual hash/state values.
def _real_lxmf_lane(monkeypatch, on_state):
    import RNS
    import LXMF
    from nucleusd.messaging import rns_lane

    # Destinations register with Transport on construction; no stack here.
    monkeypatch.setattr(RNS.Transport, "register_destination", staticmethod(lambda d: None))
    monkeypatch.setattr(RNS.Transport, "has_path", staticmethod(lambda h: True))
    monkeypatch.setattr(rns_lane.reti, "path_table",
                        lambda *a, **k: [_rnsd_entry(FIXTURE_LXMF)])
    peer_id = RNS.Identity()
    monkeypatch.setattr(RNS.Identity, "recall", staticmethod(lambda h: peer_id))

    class _Router:
        """Stands in for LXMRouter.handle_outbound: packs (sets lxm.hash)."""
        sent: list = []

        def handle_outbound(self, lxm):
            lxm.state = LXMF.LXMessage.OUTBOUND
            lxm.pack()
            _Router.sent.append(lxm)

    lane = rns_lane.RnsLane(display_name="0042-nucleus", on_state=on_state)
    lane._router = _Router()
    lane._delivery = RNS.Destination(RNS.Identity(), RNS.Destination.IN,
                                     RNS.Destination.SINGLE, "lxmf", "delivery")
    lane._started = True
    return lane, _Router.sent


def test_send_reports_delivered_when_receiver_proves(monkeypatch):
    got = []
    lane, sent = _real_lxmf_lane(monkeypatch, lambda mid, st: got.append((mid, st)))
    res = lane.send(FIXTURE_LXMF, "hi")
    assert res["ok"] is True and res["state"] == "outbound"
    lxm = sent[0]
    assert res["msg_id"] == lxm.hash.hex()
    # What LXMF runs when the receiver's proof arrives.
    lxm._LXMessage__mark_delivered()
    assert got == [(res["msg_id"], "delivered")]


def test_send_reports_failed_when_lxmf_gives_up(monkeypatch):
    from LXMF.LXMRouter import LXMRouter
    got = []
    lane, sent = _real_lxmf_lane(monkeypatch, lambda mid, st: got.append((mid, st)))
    res = lane.send(FIXTURE_LXMF, "hi")
    router = LXMRouter.__new__(LXMRouter)   # only fail_message is exercised
    router.pending_outbound = [sent[0]]
    router.fail_message(sent[0])
    assert got == [(res["msg_id"], "failed")]


def test_conversation_store_set_state_persists(tmp_path):
    p = str(tmp_path / "dm.jsonl")
    cs = ConversationStore(history_limit=10, persist_path=p)
    cs.add("peerA", "hi", "out", ts=1.0, state="outbound", msg_id="ab12")
    cs.add("peerA", "yo", "in", ts=2.0)
    m = cs.set_state("ab12", "delivered")
    assert m["state"] == "delivered" and m["text"] == "hi"
    assert cs.set_state("nope", "delivered") is None
    cs2 = ConversationStore(history_limit=10, persist_path=p)
    assert cs2.history("peerA")[0]["state"] == "delivered"


def _rns_service():
    import socket
    import threading
    from nucleusd.messaging.service import MessagingService
    svc = MessagingService.__new__(MessagingService)
    svc.rns_enabled = True
    svc._rns_store = ConversationStore(history_limit=10)
    svc._rns_state_lock = threading.Lock()
    svc._rns_early_state = {}
    svc._notify_tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    svc._subs = {}
    svc._subs_lock = threading.Lock()
    return svc


class _SendLane:
    started = True

    def __init__(self, svc=None, early=None):
        self.svc, self.early = svc, early

    def send(self, dest, text):
        if self.early:   # proof lands on LXMF's thread before send() returns
            self.svc._on_rns_state("ab12", self.early)
        return {"ok": True, "state": "outbound", "msg_id": "ab12"}


def test_service_state_report_updates_message_and_pushes():
    import json
    import socket
    svc = _rns_service()
    svc._rns_lane = _SendLane()
    sub = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sub.bind(("127.0.0.1", 0))
    sub.settimeout(2.0)
    svc._subscribe(sub.getsockname())
    svc._rns_send(FIXTURE_LXMF, "hi")
    first = json.loads(sub.recvfrom(65535)[0])
    assert first["message"]["state"] == "outbound"
    svc._on_rns_state("ab12", "delivered")
    upd = json.loads(sub.recvfrom(65535)[0])
    assert upd["event"] == "rns_message"
    assert upd["message"]["state"] == "delivered"
    # Same peer/ts/direction/text as the original, so the UI replaces it in place.
    for k in ("peer", "ts", "direction", "text"):
        assert upd["message"][k] == first["message"][k]
    sub.close()


def test_service_state_report_before_store_is_not_lost():
    svc = _rns_service()
    svc._rns_lane = _SendLane(svc, early="delivered")
    svc._rns_send(FIXTURE_LXMF, "hi")
    assert svc._rns_store.history(FIXTURE_LXMF)[0]["state"] == "delivered"
    assert svc._rns_early_state == {}


# Regression: after the messaging service restarted, sends were refused with
# "no path to contact" while rnsd still held a valid path (and the UI showed
# it). send() checked this process's own RNS path table, which is in-memory
# only and starts empty on every restart, instead of rnsd's table.
def _rnsd_entry(dest_hex):
    """An rnsd path-table entry as returned by nucleusd.reticulum.path_table(),
    captured live from rnsd on 0042 (2026-11-08) for the 0047 contact."""
    return {"hash": dest_hex, "via": "34dd0a1dd2aae0d5c90c9b6a6879b458", "hops": 1,
            "interface": "AutoInterfacePeer[eth0/fe80::8aa2:9eff:fee1:c8f2]",
            "timestamp": 1794161462.152714, "expires": 1794766255.2788665}


class _SentinelHandoff(Exception):
    """Raised by the fake RNS.Destination so a test can stop send() at the point
    it would build the outbound message, i.e. after every path check passed."""


def _path_check_lane(monkeypatch, rnsd_entries, rnsd_hands_over=True):
    from nucleusd.messaging import rns_lane
    lane = _started_lane(monkeypatch)
    monkeypatch.setattr(rns_lane.reti, "path_table", lambda *a, **k: rnsd_entries)
    monkeypatch.setattr(rns_lane, "LOCAL_PATH_WAIT_SECS", 0.2)

    def _request(dest_hash):
        _FakeTransport.requested.append(dest_hash.hex())
        # rnsd answering a local client from its own table fills our copy.
        if rnsd_hands_over:
            _FakeTransport.paths.add(dest_hash.hex())

    monkeypatch.setattr(_FakeTransport, "request_path", staticmethod(_request))

    class _Dest:
        OUT = SINGLE = None

        def __init__(self, *a, **k):
            raise _SentinelHandoff()

    sys.modules["RNS"].Destination = _Dest
    return lane


def test_send_after_restart_uses_rnsd_path(monkeypatch):
    """Our copy empty (restart), rnsd has the path: send proceeds, after one
    local request that rnsd answers."""
    lane = _path_check_lane(monkeypatch, [_rnsd_entry(FIXTURE_LXMF)])
    with pytest.raises(_SentinelHandoff):
        lane.send(FIXTURE_LXMF, "hi")
    assert _FakeTransport.requested == [FIXTURE_LXMF]


def test_send_refuses_when_rnsd_has_no_path(monkeypatch):
    """rnsd has no path: refuse, and emit no path request at all."""
    lane = _path_check_lane(monkeypatch, [_rnsd_entry(USER_HASH)])
    res = lane.send(FIXTURE_LXMF, "hi")
    assert res["ok"] is False and "no path" in res["error"]
    assert _FakeTransport.requested == []


def test_send_refuses_if_rnsd_does_not_hand_over_path(monkeypatch):
    """rnsd listed a path but our copy never filled (e.g. it expired between
    the check and the request): refuse instead of handing off, so LXMF never
    requests the path itself."""
    lane = _path_check_lane(monkeypatch, [_rnsd_entry(FIXTURE_LXMF)],
                            rnsd_hands_over=False)
    res = lane.send(FIXTURE_LXMF, "hi")
    assert res["ok"] is False and "try again" in res["error"]


def test_send_with_both_paths_known_makes_no_request(monkeypatch):
    lane = _path_check_lane(monkeypatch, [_rnsd_entry(FIXTURE_LXMF)])
    _FakeTransport.paths.add(FIXTURE_LXMF)
    with pytest.raises(_SentinelHandoff):
        lane.send(FIXTURE_LXMF, "hi")
    assert _FakeTransport.requested == []


def test_send_refuses_when_rnsd_unreachable(monkeypatch):
    from nucleusd.messaging import rns_lane
    lane = _path_check_lane(monkeypatch, [])

    def _boom(*a, **k):
        raise rns_lane.reti.ReticulumError("socket down")

    monkeypatch.setattr(rns_lane.reti, "path_table", _boom)
    res = lane.send(FIXTURE_LXMF, "hi")
    assert res["ok"] is False and "rnsd unreachable" in res["error"]
    assert _FakeTransport.requested == []


# Real on-disk line format from /var/lib/nucleus/rns_messages.jsonl.
def _dm_line(peer, text, ts):
    import json
    return json.dumps({"peer": peer, "text": text, "ts": ts,
                       "direction": "in", "state": ""}) + "\n"


def test_conversation_store_drop_persists(tmp_path):
    p = tmp_path / "rns_messages.jsonl"
    p.write_text(_dm_line(USER_HASH, "still good", 1791672135.49)
                 + _dm_line(FIXTURE_LXMF, "hi", 1794165677.41))
    cs = ConversationStore(history_limit=10, persist_path=str(p))
    assert cs.drop(USER_HASH) is True
    assert cs.drop(USER_HASH) is False
    cs2 = ConversationStore(history_limit=10, persist_path=str(p))
    assert cs2.peers() == [FIXTURE_LXMF]


def test_conversation_store_prune_drops_non_contacts(tmp_path):
    """Regression: history of removed contacts lingered on disk, invisible in
    the UI but still in /rns/latest (stuck unread dot). prune() keeps only
    peers that are still contacts."""
    p = tmp_path / "rns_messages.jsonl"
    p.write_text(_dm_line(USER_HASH, "still good", 1791672135.49)
                 + _dm_line(FIXTURE_LXMF, "hi", 1794165677.41))
    cs = ConversationStore(history_limit=10, persist_path=str(p))
    assert cs.prune([FIXTURE_LXMF.upper()]) == [USER_HASH]
    assert cs.prune([FIXTURE_LXMF]) == []
    cs2 = ConversationStore(history_limit=10, persist_path=str(p))
    assert list(cs2.latest()) == [FIXTURE_LXMF]


def test_service_remove_contact_drops_its_history(tmp_path):
    svc = _rns_service()
    svc._rns_contacts = ContactStore(persist_path=str(tmp_path / "contacts.json"))
    svc._rns_contacts.add_inbound(USER_HASH, USER_PUB, ts=1.0)
    svc._rns_contacts.add_inbound(FIXTURE_LXMF, FIXTURE_PUB, ts=1.0)
    svc._rns_store.add(USER_HASH, "still good", "in", ts=2.0)
    svc._rns_store.add(FIXTURE_LXMF, "hi", "in", ts=3.0)
    assert svc._rns_remove(USER_HASH.upper()) == {"ok": True, "removed": True}
    assert svc._rns_store.history(USER_HASH) == []
    assert svc._rns_store.peers() == [FIXTURE_LXMF]


def test_service_clear_chat_keeps_contact(tmp_path):
    """Clearing a chat log drops only that peer's history (also on disk);
    the contact and other conversations are kept."""
    p = tmp_path / "rns_messages.jsonl"
    p.write_text(_dm_line(USER_HASH, "still good", 1791672135.49)
                 + _dm_line(FIXTURE_LXMF, "hi", 1794165677.41))
    svc = _rns_service()
    svc._rns_store = ConversationStore(history_limit=10, persist_path=str(p))
    svc._rns_contacts = ContactStore(persist_path=str(tmp_path / "contacts.json"))
    svc._rns_contacts.add_inbound(USER_HASH, USER_PUB, ts=1.0)
    assert svc._handle({"cmd": "rns_clear", "dest": USER_HASH.upper()}) == \
        {"ok": True, "cleared": True}
    assert svc._rns_store.history(USER_HASH) == []
    assert svc._rns_contacts.get(USER_HASH) is not None
    assert ConversationStore(history_limit=10, persist_path=str(p)).peers() == [FIXTURE_LXMF]
    assert svc._rns_clear(USER_HASH) == {"ok": True, "cleared": False}
    assert svc._rns_clear("")["ok"] is False

