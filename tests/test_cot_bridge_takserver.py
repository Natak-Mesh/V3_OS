"""CoT bridge LoRa RX -> multicast (EUDs) + copy to the local TAK server.

Run off-box: `pytest`.
"""

import socket
import sys
import types

if "pubsub" not in sys.modules:
    _pubsub = types.ModuleType("pubsub")
    _pubsub.pub = types.SimpleNamespace(
        subscribe=lambda *a, **k: None,
        sendMessage=lambda *a, **k: None,
        AUTO_TOPIC=object(),
    )
    sys.modules["pubsub"] = _pubsub

import pytest  # noqa: E402

import meshtastic_fixtures as fx  # noqa: E402
from nucleusd.meshtastic import cot_bridge  # noqa: E402


class _FakeSock:
    def __init__(self, fail=False):
        self.fail = fail
        self.sent = []

    def sendto(self, data, addr):
        if self.fail:
            raise OSError("send failed")
        self.sent.append((data, addr))


XML = fx.ATAK_COT_XML.encode()
TO_EUD = (XML, ("239.2.3.1", 6969))
TO_TAK = (XML, ("127.0.0.1", 8087))


@pytest.fixture
def socks(monkeypatch):
    def decompress(payload):
        assert payload == fx.ATAK_COT["decoded"]["payload"]
        return "pkt"

    monkeypatch.setattr(cot_bridge, "compressor", types.SimpleNamespace(decompress=decompress))
    monkeypatch.setattr(cot_bridge, "builder",
                        types.SimpleNamespace(build=lambda pkt: fx.ATAK_COT_XML))
    monkeypatch.setattr(cot_bridge, "my_node_num", fx.ME)
    monkeypatch.setattr(cot_bridge, "stats", dict.fromkeys(cot_bridge.stats, 0))
    monkeypatch.setattr(cot_bridge, "_rx_recent_uids", {})
    monkeypatch.setattr(cot_bridge, "_node_last_seen", {})

    def install(mcast, tak):
        monkeypatch.setattr(cot_bridge, "mcast_send_sock", mcast)
        monkeypatch.setattr(cot_bridge, "takserver_sock", tak)
        return mcast, tak
    return install


def test_lora_cot_goes_to_euds_and_takserver(socks):
    mcast, tak = socks(_FakeSock(), _FakeSock())
    cot_bridge.onReceive(fx.ATAK_COT, None)
    assert mcast.sent == [TO_EUD]
    assert tak.sent == [TO_TAK]


def test_takserver_failure_does_not_affect_euds(socks):
    mcast, _ = socks(_FakeSock(), _FakeSock(fail=True))
    cot_bridge.onReceive(fx.ATAK_COT, None)
    assert mcast.sent == [TO_EUD]
    assert cot_bridge.stats["rx_inject_ok"] == 1
    assert cot_bridge.stats["rx_errors"] == 0


def test_multicast_failure_does_not_affect_takserver(socks):
    _, tak = socks(_FakeSock(fail=True), _FakeSock())
    cot_bridge.onReceive(fx.ATAK_COT, None)
    assert tak.sent == [TO_TAK]


def test_text_message_not_sent_to_takserver(socks, monkeypatch):
    monkeypatch.setattr(cot_bridge, "_chat_store", None)
    monkeypatch.setattr(cot_bridge, "text_fwd_sock", None)
    mcast, tak = socks(_FakeSock(), _FakeSock())
    cot_bridge.onReceive(fx.PRIMARY_BROADCAST, None)
    assert mcast.sent == [] and tak.sent == []


def test_no_server_listening_is_silent(socks, monkeypatch, caplog):
    # Nodes without a TAK server: a real socket to a closed port must stay quiet
    # on repeat sends (ICMP port-unreachable must not surface as an error).
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        closed = probe.getsockname()
    monkeypatch.setattr(cot_bridge, "TAKSERVER_COT", closed)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as real:
        socks(_FakeSock(), real)
        for _ in range(3):
            cot_bridge.onReceive(fx.ATAK_COT, None)
    assert "TAK server send failed" not in caplog.text
