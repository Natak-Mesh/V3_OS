#!/usr/bin/env python3
"""
ATAK CoT Bridge — Stage 7

Bidirectional bridge between ATAK multicast CoT and Meshtastic LoRa.

TX: ATAK multicast (SA + Chat) → compress TAKPacketV2 → LoRa (portnum 257)
RX: LoRa (portnum 257) → decompress TAKPacketV2 → ATAK multicast
    + a copy to a TAK server on this node, if any (UDP 127.0.0.1:8087)

Also relays two voice transports for openvlm-voice.py over localhost UDP
(the bridge owns the Meshtastic radio exclusively):
  - voice-text (portnum 260): one text packet per utterance (STT/TTS)
  - voice stream (portnum 256): live Codec2 3200 bps audio while PTT held

Supports two radio connection modes, selected by MESHTASTICD_ENABLED in
/etc/nucleus/mesh.conf:
  - false/unset: USB serial (SerialInterface, /dev/ttyACM0)
  - true:        TCP via meshtasticd (TCPInterface, localhost:4403)

Standalone daemon — owns the radio connection exclusively.

Usage:
    python3 cot_bridge.py [--port /dev/ttyACM0] [--debug]
"""

import argparse
import ipaddress
import json
import logging
import os
import signal
import socket
import struct
import sys
import threading
import time
from collections import defaultdict

from pubsub import pub

# ── Logging ──────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
    stream=sys.stdout,
)
logger = logging.getLogger("cot_bridge")

# ── Multicast config ────────────────────────────────────────────

SA_MCAST_GROUP = "239.2.3.1"
SA_MCAST_PORT = 6969

CHAT_MCAST_GROUP = "224.10.10.1"
CHAT_MCAST_PORT = 17012

MCAST_IF = "br-lan"

# TAK server on this node: UDP CoT input that gets a copy of LoRa-received CoT.
# Always sent; with no server listening the kernel drops it.
# See docs/manual/takserver.md
TAKSERVER_COT = ("127.0.0.1", 8087)

# ── LoRa config ─────────────────────────────────────────────────

ATAK_FORWARDER_PORTNUM = 257
LORA_MTU = 237

# ── LoRa voice relay (openvlm-voice.py <-> radio) ───────────────
# The bridge owns the Meshtastic serial port exclusively, so it relays
# voice-text packets for the voice daemon over localhost UDP. The relay
# is payload-agnostic; the daemon does STT/TTS on either end.
# See docs/VoIP/lora_voice/lora_voice_text.md
MESH_CONF = os.environ.get("NUCLEUS_CONFIG", "/etc/nucleus/config.yaml")
VOICE_RELAY_LISTEN = ("127.0.0.1", 5558)   # voice daemon -> bridge -> LoRa TX
VOICE_RELAY_FORWARD = ("127.0.0.1", 5559)  # LoRa RX -> bridge -> voice daemon

# ── LoRa voice STREAM relay (live Codec2, VLoRa-compatible) ─────
# Live Codec2 3200 bps voice streamed over LoRa while PTT is held (the
# voice-text relay above sends one text packet per utterance instead).
# Wire format on LoRa portnum VOICE_LORA_STREAM_PORTNUM (default 256) is
# compatible with the VoiceOverLoRa (VLoRa) project's ATAK Vx bridges:
#   header: payload_size(B) seq(>H); seq 0 = stream INIT, 65535 = TERM
#   data:   up to 72 B of raw Codec2 3200 frames (9 x 8 B = 180 ms audio)
# TX in:  raw Codec2 bytes on UDP 127.0.0.1:4245 (openvlm-voice.py; the
#         VLoRa vlora_tx_bridge.py for ATAK Vx uses the same socket)
# RX out: header-stripped Codec2 bytes to UDP 127.0.0.1:4244
#         (openvlm-voice.py; the VLoRa vlora_rx_bridge.py also binds here)
# See docs/VoIP/lora_voice/lora_voice_stream.md
STREAM_RAW_LISTEN = ("127.0.0.1", 4245)   # raw Codec2 in -> LoRa TX
STREAM_FORWARD = ("127.0.0.1", 4244)      # LoRa RX -> Codec2 out
STREAM_MAX_PAYLOAD = 72                   # 9 x 8-byte Codec2 3200 frames
STREAM_HDR = struct.Struct(">BH")         # payload_size(B) seq(H)
STREAM_SEQ_INIT = 0                       # reserved seq: stream start
STREAM_SEQ_TERM = 65535                   # reserved seq: stream end
STREAM_CODEC2_ID = 2                      # codec id carried in INIT
STREAM_SILENCE_TIMEOUT = 0.5              # s of no input = PTT released

# ── LoRa TEXT relay (nucleus-messaging <-> radio) ───────────────
# Standard Meshtastic text messaging (portnum TEXT_MESSAGE_APP = 1) so plain
# Meshtastic radios/phones on the same channel interoperate. The bridge owns
# the radio, so the messaging daemon hands us UTF-8 text over localhost UDP and
# we sendText() it; inbound text packets are forwarded back to the daemon.
# See docs/manual/messaging-internals.md
TEXT_MESSAGE_PORTNUM = 1
TEXT_RELAY_LISTEN = ("127.0.0.1", 5560)    # messaging daemon -> bridge -> LoRa TX
TEXT_RELAY_FORWARD = ("127.0.0.1", 5561)   # LoRa RX -> bridge -> messaging daemon
TEXT_MAX_BYTES = 200                        # keep one utterance in one packet

# ── meshtasticd TCP connection (USB radio or Pi HAT) ─────────────
# When MESHTASTICD_ENABLED=true in mesh.conf the radio is controlled by
# meshtasticd (Docker) and exposes its API over TCP instead of USB serial.
# meshtasticd auto-detects USB serial (/dev/ttyACM0) vs SPI/GPIO (Pi HAT).
MESHTASTICD_HOST = "localhost"
MESHTASTICD_PORT = 4403

# ── Rate limiting ───────────────────────────────────────────────

# Min seconds between LoRa TX of the same CoT UID (0 = no limit). This is the
# starting value only; the live value is read from config.yaml
# (meshtastic.tx_min_interval_secs) each main-loop pass — see _apply_tx_min_interval().
# The default lives solely in the schema so it can't drift.
from nucleusd.schema import MeshtasticConfig, VoiceConfig  # noqa: E402
from nucleusd.meshtastic import meshchat  # noqa: E402
TX_MIN_INTERVAL = MeshtasticConfig.model_fields["tx_min_interval_secs"].default

# Receive-only gate. True = radio may TX; False = RX-only (never transmit). The
# default lives in the schema so it can't drift. The live value is re-read from
# config.yaml (meshtastic.tx_enabled) each main-loop pass — see
# _apply_tx_enabled(). All LoRa send paths check tx_allowed() first.
TX_ENABLED = MeshtasticConfig.model_fields["tx_enabled"].default

# ── Globals (initialized in main) ───────────────────────────────

compressor = None
builder = None
cot_parser = None
mcast_send_sock = None
takserver_sock = None  # separate: mcast_send_sock is bound to br-lan, can't reach lo
iface = None
my_node_num = None
local_subnet = None  # br-lan subnet — only bridge multicast from local ATAK devices
# br-lan subnets of RF-silent nodes on the eth0 wire (eth0.mcast_mode: mesh_relay,
# eth0.mcast_source_node_ids). Also accepted as multicast -> LoRa TX sources.
# Re-read from config.yaml each main-loop pass — see _apply_mcast_source_subnets().
relay_subnets = []
# br-lan gateway IPs (10.20.<id>.1) of those nodes: their own cot-bridge injects
# received LoRa CoT from this address, so it is never re-sent to LoRa here.
relay_exclude_ips = set()

# LoRa voice relay state (initialized in main; None = voice relay disabled)
voice_portnum = None      # int app port for voice packets (VOICE_LORA_PORTNUM)
voice_hop_limit = 0       # hop limit for voice TX (VOICE_LORA_HOP_LIMIT)
voice_port_match = set()  # values decoded["portnum"] may take for that port
voice_fwd_sock = None     # UDP socket for forwarding RX voice to the daemon

# LoRa text relay state (initialized in main; None = text relay disabled)
text_fwd_sock = None      # UDP socket for forwarding RX text to the messaging daemon

# LoRa voice STREAM relay state (None = streaming voice disabled)
stream_portnum = None     # int app port (VOICE_LORA_STREAM_PORTNUM)
stream_hop_limit = 0      # hop limit for stream TX (VOICE_LORA_HOP_LIMIT)
stream_port_match = set() # values decoded["portnum"] may take for that port
stream_fwd_sock = None    # UDP socket for forwarding RX stream audio

# Track last TX time per CoT UID for rate limiting
_tx_last_sent = defaultdict(float)  # uid → timestamp
_tx_lock = threading.Lock()

# Track recently RX'd CoT UIDs to prevent re-TX loop
_rx_recent_uids = {}  # uid → timestamp
_rx_lock = threading.Lock()
RX_UID_EXPIRY = 60  # seconds

# Track last-seen time per node for web dashboard (updated on every RX)
_node_last_seen = {}  # node_num → timestamp

# Names learned from v2 presence heartbeats (payload \x02 short \x00 long), so a
# node heard only via heartbeat shows its real names instead of its hardware id.
# Populated by onReceive(); consumed by _dump_nodes() only for nodes the
# meshtastic library has no NODEINFO entry for.
_node_names = {}  # node_num → {"short_name": str, "long_name": str}

# Set when the radio connection drops; the main loop reconnects
_radio_disconnected = threading.Event()

# Radio connection mode: True = TCP (meshtasticd), False = USB serial
_use_tcp = False

# ── Stats ────────────────────────────────────────────────────────

stats = {
    "tx_mcast_received": 0,
    "tx_parsed": 0,
    "tx_compressed": 0,
    "tx_sent": 0,
    "tx_rate_limited": 0,
    "tx_too_large": 0,
    "tx_errors": 0,
    "rx_total": 0,
    "rx_atak": 0,
    "rx_decompress_ok": 0,
    "rx_inject_ok": 0,
    "rx_errors": 0,
    "voice_tx": 0,
    "voice_rx": 0,
    "voice_errors": 0,
    "text_tx": 0,
    "text_rx": 0,
    "text_errors": 0,
    "stream_tx": 0,
    "stream_rx": 0,
    "stream_errors": 0,
}


# ═══════════════════════════════════════════════════════════════
#  LoRa VOICE RELAY: openvlm-voice.py <-> Meshtastic radio
# ═══════════════════════════════════════════════════════════════

def _read_mesh_conf():
    """Return a legacy-style settings dict sourced from the V3 config.yaml.

    V3 OS replaced the shell-style /etc/nucleus/mesh.conf with a single
    validated YAML config (/etc/nucleus/config.yaml). The rest of this bridge
    was written against the old KEY=value dict, so we load the config through
    the single contract (``nucleusd.config.load`` -> validated schema) and
    expose exactly the keys the bridge consumes — nothing else changes. Loading
    through the schema (not a bespoke YAML read) keeps this bridge on the same
    config contract/defaults/validation as the rest of the system, per the repo
    rule that code loads config through ``config.load()``.

    Native meshtasticd always presents its API over TCP (localhost:4403), so
    MESHTASTICD_ENABLED maps directly to meshtastic.enabled.

    A malformed/unreadable config must not crash the bridge (it is re-read every
    main-loop pass): on failure we log and return {}, which leaves every live
    _apply_* gate at its current value (the schema defaults at startup).
    """
    cfg = {}
    try:
        from .. import config as cfgmod
        full = cfgmod.load(MESH_CONF)
    except Exception as e:  # unreadable/invalid config must not crash the bridge
        logger.warning(f"could not load {MESH_CONF}: {e}")
        return cfg

    m = full.meshtastic
    cfg["MESHTASTICD_ENABLED"] = "true" if m.enabled else "false"
    # Receive-only toggle: when tx_enabled is false the radio still RX's but
    # the bridge must not queue any TX (CoT/text/voice/stream/heartbeat) the
    # firmware would drop. Read live each main-loop pass (no restart needed).
    cfg["TX_ENABLED"] = "true" if m.tx_enabled else "false"
    # Voice-over-LoRa transports (top-level `voice:` section in V3 config;
    # validated by nucleusd.schema.VoiceConfig). Disabled unless configured.
    voice = full.voice
    if voice.lora_enabled:
        cfg["VOICE_LORA_ENABLED"] = "true"
        cfg["VOICE_LORA_PORTNUM"] = str(voice.lora_portnum)
        cfg["VOICE_LORA_HOP_LIMIT"] = str(voice.lora_hop_limit)
    if voice.stream_enabled:
        cfg["VOICE_LORA_STREAM_ENABLED"] = "true"
        cfg["VOICE_LORA_STREAM_PORTNUM"] = str(voice.stream_portnum)
        cfg["VOICE_LORA_HOP_LIMIT"] = str(voice.lora_hop_limit)
    # Presence heartbeat: tiny periodic broadcast so peers stay visible in
    # the node list even without ATAK traffic. Defaults on at 5 min.
    hb = m.heartbeat
    cfg["HEARTBEAT_ENABLED"] = "true" if hb.enabled else "false"
    cfg["HEARTBEAT_INTERVAL"] = str(hb.interval_secs)
    # Per-UID TX rate limit (schema always provides it; surfaced so the live
    # _apply_tx_min_interval picks up changes without a restart).
    cfg["TX_MIN_INTERVAL"] = str(m.tx_min_interval_secs)
    # eth0 mesh_relay: br-lan subnets of RF-silent nodes on the wire, accepted
    # as multicast -> LoRa TX sources. Empty string unless mesh_relay.
    cfg["MCAST_SOURCE_SUBNETS"] = ",".join(full.eth0_mcast_source_subnets)
    cfg["MCAST_SOURCE_EXCLUDE_IPS"] = ",".join(full.eth0_mcast_source_exclude_ips)
    return cfg


def _load_voice_config():
    """Read VOICE_LORA_* from mesh.conf.

    Returns (portnum, hop_limit), or (None, 0) if LoRa voice is disabled.
    """
    cfg = _read_mesh_conf()
    if cfg.get("VOICE_LORA_ENABLED", "false").lower() not in ("true", "1", "yes"):
        return None, 0
    _default_portnum = VoiceConfig.model_fields["lora_portnum"].default
    try:
        portnum = int(cfg.get("VOICE_LORA_PORTNUM", _default_portnum))
    except ValueError:
        portnum = _default_portnum
    try:
        hop = int(cfg.get("VOICE_LORA_HOP_LIMIT", 0))
    except ValueError:
        hop = 0
    return portnum, hop


def _load_stream_config():
    """Read VOICE_LORA_STREAM_* from mesh.conf.

    Returns (portnum, hop_limit), or (None, 0) if the streaming voice
    transport is disabled. The hop limit is shared with the voice-text
    transport (VOICE_LORA_HOP_LIMIT) — both want minimal rebroadcast.
    """
    cfg = _read_mesh_conf()
    if cfg.get("VOICE_LORA_STREAM_ENABLED",
               "false").lower() not in ("true", "1", "yes"):
        return None, 0
    _default_portnum = VoiceConfig.model_fields["stream_portnum"].default
    try:
        portnum = int(cfg.get("VOICE_LORA_STREAM_PORTNUM", _default_portnum))
    except ValueError:
        portnum = _default_portnum
    try:
        hop = int(cfg.get("VOICE_LORA_HOP_LIMIT", 0))
    except ValueError:
        hop = 0
    return portnum, hop


def _voice_port_match_values(portnum):
    """All values decoded['portnum'] may present for this port number.

    The meshtastic lib renders known enum values as their name string
    (e.g. 256 -> 'PRIVATE_APP') and unknown ones as the integer.
    """
    values = {portnum, str(portnum)}
    try:
        from meshtastic.protobuf import portnums_pb2
        values.add(portnums_pb2.PortNum.Name(portnum))
    except Exception:
        pass
    return values


def _voice_relay_loop(sock):
    """Thread loop: voice daemon hands us an encoded clip → send over LoRa."""
    logger.info(
        f"Voice relay: listening on {VOICE_RELAY_LISTEN[0]}:{VOICE_RELAY_LISTEN[1]} "
        f"→ LoRa portnum {voice_portnum} (hop_limit={voice_hop_limit})"
    )
    while True:
        try:
            data, _addr = sock.recvfrom(2048)
        except OSError:
            break
        if not data:
            continue
        if not tx_allowed():
            continue  # receive-only: drop voice clips without TX
        if len(data) > LORA_MTU:
            stats["voice_errors"] += 1
            logger.warning(f"Voice TX dropped ({len(data)}B > {LORA_MTU}B MTU)")
            continue
        try:
            iface.sendData(data, portNum=voice_portnum, wantAck=False,
                           hopLimit=voice_hop_limit)
            stats["voice_tx"] += 1
            logger.info(f"VOICE TX → LoRa | {len(data)}B")
        except Exception as e:
            stats["voice_errors"] += 1
            logger.error(f"Voice TX error: {e}")
    logger.info("Voice relay exiting")


# ═══════════════════════════════════════════════════════════════
#  LoRa TEXT RELAY: nucleus-messaging <-> Meshtastic radio
#  Standard TEXT_MESSAGE_APP so plain Meshtastic radios interoperate.
# ═══════════════════════════════════════════════════════════════

def _text_relay_loop(sock):
    """Thread loop: messaging daemon hands us UTF-8 text → sendText over LoRa.

    The wire payload is raw UTF-8 (no custom header) so the bytes on the air
    are indistinguishable from a message typed on any Meshtastic client.
    """
    logger.info(
        f"Text relay: listening on {TEXT_RELAY_LISTEN[0]}:{TEXT_RELAY_LISTEN[1]} "
        f"→ LoRa TEXT_MESSAGE_APP (portnum {TEXT_MESSAGE_PORTNUM})"
    )
    while True:
        try:
            data, _addr = sock.recvfrom(2048)
        except OSError:
            break
        if not data:
            continue
        if not tx_allowed():
            continue  # receive-only: drop outbound text without TX
        # Truncate on UTF-8 boundary to one packet (never fragment).
        if len(data) > TEXT_MAX_BYTES:
            data = data[:TEXT_MAX_BYTES]
            while data:
                try:
                    data.decode("utf-8")
                    break
                except UnicodeDecodeError:
                    data = data[:-1]
        try:
            text = data.decode("utf-8", "ignore")
        except Exception:
            text = ""
        if not text:
            continue
        try:
            sent = iface.sendText(text, wantAck=False)
            # Show messaging's LoRa sends in the client's primary channel too.
            _chat_store_mine("ch0", text, getattr(sent, "id", None))
            stats["text_tx"] += 1
            logger.info(f"TEXT TX → LoRa | {len(text)} chars")
        except Exception as e:
            stats["text_errors"] += 1
            logger.error(f"Text TX error: {e}")
    logger.info("Text relay exiting")


# ═══════════════════════════════════════════════════════════════
#  LoRa VOICE STREAM RELAY: live Codec2 <-> Meshtastic radio
#  (VLoRa-compatible framing — see the STREAM_* constants above)
# ═══════════════════════════════════════════════════════════════

def _stream_build_init():
    """Stream INIT packet (seq 0): announces codec (Codec2) to receivers."""
    payload = struct.pack(">HB", 0, STREAM_CODEC2_ID)
    return STREAM_HDR.pack(len(payload), STREAM_SEQ_INIT) + payload


def _stream_build_data(seq, audio):
    """Stream data packet: 3-byte header + raw Codec2 frames."""
    return STREAM_HDR.pack(len(audio), seq) + audio


def _stream_build_term():
    """Stream TERM packet (seq 65535): PTT released, stream over."""
    return STREAM_HDR.pack(0, STREAM_SEQ_TERM)


def _stream_send(pkt, label):
    """Send one voice-stream packet over LoRa."""
    if not tx_allowed():
        return  # receive-only: no stream TX
    try:
        iface.sendData(pkt, portNum=stream_portnum, wantAck=False,
                       hopLimit=stream_hop_limit)
        stats["stream_tx"] += 1
        logger.debug(f"STREAM TX → LoRa | {label} | {len(pkt)}B")
    except Exception as e:
        stats["stream_errors"] += 1
        logger.error(f"Stream TX error ({label}): {e}")


def _stream_raw_loop(sock):
    """Thread loop: raw Codec2 bytes from the voice daemon (UDP 4245) are
    packetized (INIT / seq'd data / TERM) and sent over LoRa LIVE as they
    arrive — this is a streaming transport, not a burst-at-release one.
    First packet after idle = PTT down; STREAM_SILENCE_TIMEOUT with no
    input = PTT up (flush partial packet + TERM)."""
    logger.info(
        f"Voice stream: listening on {STREAM_RAW_LISTEN[0]}:{STREAM_RAW_LISTEN[1]} "
        f"→ LoRa portnum {stream_portnum} (hop_limit={stream_hop_limit})"
    )
    sock.settimeout(0.2)
    buf = bytearray()
    seq = 1
    active = False
    last_rx = 0.0
    pkts = 0
    sent = 0
    while True:
        try:
            data, _addr = sock.recvfrom(2048)
        except socket.timeout:
            if active and time.time() - last_rx > STREAM_SILENCE_TIMEOUT:
                if buf:
                    _stream_send(_stream_build_data(seq, bytes(buf)),
                                 f"DATA seq={seq} [flush]")
                    pkts += 1
                    sent += len(buf)
                    buf.clear()
                _stream_send(_stream_build_term(), "TERM")
                active = False
                logger.info(
                    f"STREAM TX | key-up | packets={pkts} bytes={sent}B")
            continue
        except OSError:
            break
        if not data:
            continue
        if not active:
            active = True
            seq = 1
            pkts = 0
            sent = 0
            buf.clear()
            _stream_send(_stream_build_init(), "INIT")
            logger.info("STREAM TX | key-down")
        last_rx = time.time()
        buf.extend(data)
        while len(buf) >= STREAM_MAX_PAYLOAD:
            chunk = bytes(buf[:STREAM_MAX_PAYLOAD])
            del buf[:STREAM_MAX_PAYLOAD]
            _stream_send(_stream_build_data(seq, chunk), f"DATA seq={seq}")
            seq = (seq % (STREAM_SEQ_TERM - 1)) + 1
            pkts += 1
            sent += len(chunk)
    logger.info("Voice stream relay exiting")


def _handle_stream_rx(packet, decoded):
    """One received LoRa voice-stream packet: strip the 3-byte header and
    forward the raw Codec2 bytes to the voice daemon (UDP 4244) as they
    arrive, so playback starts while the sender is still talking. The
    sender's 4-byte meshtastic node num is prepended (like the voice-text
    relay) so the daemon can attribute the stream to a node. INIT and
    TERM markers carry no audio and are only logged."""
    payload = decoded.get("payload")
    if not payload or len(payload) < STREAM_HDR.size:
        return
    from_id = packet.get("fromId", "?")
    rx_snr = packet.get("rxSnr", "?")
    try:
        size, seq = STREAM_HDR.unpack(payload[:STREAM_HDR.size])
        audio = payload[STREAM_HDR.size:]
        if seq == STREAM_SEQ_INIT:
            logger.info(f"STREAM RX ← LoRa | {from_id} | key-down | SNR={rx_snr}")
            return
        if seq == STREAM_SEQ_TERM:
            logger.info(f"STREAM RX ← LoRa | {from_id} | key-up | SNR={rx_snr}")
            return
        if len(audio) < size:
            stats["stream_errors"] += 1
            logger.warning(f"Stream RX size mismatch "
                           f"(hdr={size}B got={len(audio)}B seq={seq})")
            return
        sender = packet.get("from")
        num = sender if isinstance(sender, int) else 0
        stream_fwd_sock.sendto(
            struct.pack("<I", num & 0xFFFFFFFF) + audio, STREAM_FORWARD)
        stats["stream_rx"] += 1
        logger.debug(f"STREAM RX ← LoRa | {from_id} | seq={seq} | "
                     f"{len(audio)}B | SNR={rx_snr}")
    except Exception as e:
        stats["stream_errors"] += 1
        logger.error(f"Stream RX error: {e}")


# ═══════════════════════════════════════════════════════════════
#  TX SIDE: Multicast → LoRa
# ═══════════════════════════════════════════════════════════════

def _get_local_subnet():
    """Get br-lan's IP network (e.g., 10.20.22.0/24) for source filtering.

    Retries every 2s for up to 30s to handle boot race conditions where
    br-lan may not have an IP assigned yet when the service starts.
    """
    import fcntl
    max_attempts = 15
    for attempt in range(1, max_attempts + 1):
        try:
            ifname = MCAST_IF.encode()
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            # Get IP address
            ip_bytes = fcntl.ioctl(
                s.fileno(), 0x8915,  # SIOCGIFADDR
                struct.pack("256s", ifname[:15])
            )[20:24]
            # Get netmask
            mask_bytes = fcntl.ioctl(
                s.fileno(), 0x891b,  # SIOCGIFNETMASK
                struct.pack("256s", ifname[:15])
            )[20:24]
            s.close()
            ip_str = socket.inet_ntoa(ip_bytes)
            mask_str = socket.inet_ntoa(mask_bytes)
            network = ipaddress.ip_network(f"{ip_str}/{mask_str}", strict=False)
            if attempt > 1:
                logger.info(f"{MCAST_IF} subnet detected on attempt {attempt}/{max_attempts}")
            return network
        except Exception as e:
            if attempt < max_attempts:
                logger.info(f"Waiting for {MCAST_IF} IP (attempt {attempt}/{max_attempts}): {e}")
                time.sleep(2)
            else:
                logger.warning(f"Could not determine {MCAST_IF} subnet after {max_attempts} attempts: {e}")
                return None


def _create_mcast_listener(group, port):
    """Create a UDP socket that joins a multicast group on br-lan."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("", port))
    # Join multicast group on br-lan
    try:
        # Get br-lan IP for IGMP membership
        import fcntl
        ifname = MCAST_IF.encode()
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        ip_bytes = fcntl.ioctl(
            s.fileno(), 0x8915,  # SIOCGIFADDR
            struct.pack("256s", ifname[:15])
        )[20:24]
        s.close()
        mreq = socket.inet_aton(group) + ip_bytes
    except Exception:
        # Fallback: join on all interfaces
        mreq = socket.inet_aton(group) + socket.inet_aton("0.0.0.0")
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
    sock.settimeout(2.0)
    return sock


def _is_chat_event(cot_xml):
    """Check if a CoT XML string is a GeoChat event."""
    return "GeoChat" in cot_xml or "b-t-f" in cot_xml


def _apply_tx_min_interval(cfg):
    """Update the global TX_MIN_INTERVAL from a _read_mesh_conf() dict.

    The value is validated by the schema on write (PUT /api/v1/config), so no
    clamping is done here. A missing key or an unparseable value leaves the
    current interval unchanged. Logs at INFO only when the value actually
    changes, so the ~10s main-loop poll stays quiet.
    """
    global TX_MIN_INTERVAL
    if "TX_MIN_INTERVAL" not in cfg:
        return
    try:
        new = int(cfg["TX_MIN_INTERVAL"])
    except (TypeError, ValueError):
        return
    if new != TX_MIN_INTERVAL:
        logger.info(f"TX rate limit changed: {TX_MIN_INTERVAL}s -> {new}s per UID")
        TX_MIN_INTERVAL = new


def _apply_tx_enabled(cfg):
    """Update the global TX_ENABLED (receive-only gate) from a _read_mesh_conf() dict.

    A missing key leaves the current state unchanged. Logs at INFO only when the
    value actually flips, so the ~10s main-loop poll stays quiet.
    """
    global TX_ENABLED
    if "TX_ENABLED" not in cfg:
        return
    new = cfg["TX_ENABLED"].lower() in ("true", "1", "yes")
    if new != TX_ENABLED:
        logger.info(f"LoRa TX {'enabled' if new else 'disabled (receive-only)'}")
        TX_ENABLED = new


def tx_allowed():
    """True if the radio may transmit. False = receive-only (RX continues)."""
    return TX_ENABLED


def _apply_mcast_source_subnets(cfg):
    """Update relay_subnets from a _read_mesh_conf() dict.

    A missing key leaves the current list unchanged (unreadable config). Logs
    at INFO only when the list changes, so the ~10s main-loop poll stays quiet.
    """
    global relay_subnets, relay_exclude_ips
    if "MCAST_SOURCE_SUBNETS" not in cfg:
        return
    new = []
    for s in cfg["MCAST_SOURCE_SUBNETS"].split(","):
        s = s.strip()
        if not s:
            continue
        try:
            new.append(ipaddress.ip_network(s, strict=False))
        except ValueError:
            logger.warning(f"ignoring invalid relay source subnet: {s!r}")
    excl = set()
    for s in cfg.get("MCAST_SOURCE_EXCLUDE_IPS", "").split(","):
        s = s.strip()
        if not s:
            continue
        try:
            excl.add(ipaddress.ip_address(s))
        except ValueError:
            logger.warning(f"ignoring invalid relay exclude ip: {s!r}")
    if new != relay_subnets or excl != relay_exclude_ips:
        logger.info("TX relay source subnets: "
                    f"{', '.join(map(str, new)) or 'none'}; excluded: "
                    f"{', '.join(sorted(map(str, excl))) or 'none'}")
        relay_subnets = new
        relay_exclude_ips = excl


def _tx_source_ok(src_ip):
    """True if multicast from src_ip may be bridged to LoRa.

    Accepts this node's br-lan subnet plus the relay_subnets of RF-silent nodes
    on the eth0 wire (mesh_relay), minus relay_exclude_ips (those nodes' own
    cot-bridge LoRa injections). Everything else (Wi-Fi/HaLow mesh traffic,
    which other nodes already carry) is skipped. No br-lan subnet detected =
    filter disabled (accept all), as before.
    """
    if local_subnet is None:
        return True
    try:
        ip = ipaddress.ip_address(src_ip)
    except ValueError:
        return False
    if ip in local_subnet:
        return True
    if ip in relay_exclude_ips:
        return False
    return any(ip in n for n in relay_subnets)


def _tx_rate_ok(uid):
    """Check if we're allowed to TX this UID (rate limiting)."""
    now = time.time()
    with _tx_lock:
        last = _tx_last_sent.get(uid, 0)
        if now - last < TX_MIN_INTERVAL:
            return False
        _tx_last_sent[uid] = now
        return True


def _was_recently_rxd(uid):
    """Check if this UID was recently received from LoRa (loop prevention)."""
    now = time.time()
    with _rx_lock:
        ts = _rx_recent_uids.get(uid)
        if ts and (now - ts) < RX_UID_EXPIRY:
            return True
        return False


def _tx_process_packet(data):
    """Process a multicast TAK Protocol V1 packet for TX over LoRa."""
    stats["tx_mcast_received"] += 1

    # Receive-only: drop before any parse/compress work (and before importing the
    # TAK libs) so we don't queue a packet the firmware would refuse to transmit.
    if not tx_allowed():
        return

    import takproto
    from nucleusd.meshtastic.takmessage_to_xml import takmessage_to_xml

    try:
        # Step 1: Parse TAK Protocol V1 → TakMessage
        tak_msg = takproto.parse_proto(bytearray(data))
        if tak_msg is None:
            return
        stats["tx_parsed"] += 1

        # Step 2: TakMessage → CoT XML
        cot_xml = takmessage_to_xml(tak_msg)
        uid = tak_msg.cotEvent.uid

        # Loop prevention: don't re-TX packets we just received from LoRa
        if _was_recently_rxd(uid):
            logger.debug(f"TX skip (from LoRa): {uid}")
            return

        # Rate limiting
        if not _tx_rate_ok(uid):
            stats["tx_rate_limited"] += 1
            logger.debug(f"TX rate limited: {uid}")
            return

        # Step 3: CoT XML → TAKPacketV2 → compress
        tak_packet = cot_parser.parse(cot_xml)
        wire_bytes = compressor.compress(tak_packet)
        stats["tx_compressed"] += 1

        if len(wire_bytes) > LORA_MTU:
            stats["tx_too_large"] += 1
            logger.warning(f"TX too large ({len(wire_bytes)}B > {LORA_MTU}B): {uid}")
            return

        # Step 4: Send over LoRa
        iface.sendData(wire_bytes, portNum=ATAK_FORWARDER_PORTNUM, wantAck=False)
        stats["tx_sent"] += 1

        if uid:
            cot_type = tak_msg.cotEvent.type
            logger.info(f"TX → LoRa | {uid} | {cot_type} | {len(wire_bytes)}B")
        else:
            logger.info(f"TX → LoRa | [discovery] | {len(wire_bytes)}B")

    except Exception as e:
        stats["tx_errors"] += 1
        logger.error(f"TX error: {e}")


def _mcast_listener_loop(sock, name):
    """Thread loop: listen on a multicast socket, process packets for TX."""
    logger.info(f"TX listener started: {name}")
    while True:
        try:
            data, addr = sock.recvfrom(4096)
        except socket.timeout:
            continue
        except OSError:
            break

        # Only bridge multicast from local ATAK devices and RF-silent nodes on
        # the eth0 wire (not WiFi/HaLow mesh traffic)
        if not _tx_source_ok(addr[0]):
            logger.debug(f"TX skip (non-local src {addr[0]}): {name}")
            continue

        try:
            _tx_process_packet(data)
        except Exception as e:
            logger.error(f"TX listener ({name}) error: {e}")

    logger.info(f"TX listener exiting: {name}")


# ═══════════════════════════════════════════════════════════════
#  RX SIDE: LoRa → Multicast
# ═══════════════════════════════════════════════════════════════

def _setup_mcast_send_socket():
    """Create a UDP socket for multicast injection on br-lan."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 32)
    try:
        sock.setsockopt(
            socket.SOL_SOCKET, socket.SO_BINDTODEVICE,
            MCAST_IF.encode() + b"\0",
        )
    except OSError as e:
        logger.warning(f"Could not bind send socket to {MCAST_IF}: {e}")
    return sock


def _inject_multicast(cot_xml):
    """Send CoT XML to the appropriate multicast group."""
    if _is_chat_event(cot_xml):
        group, port = CHAT_MCAST_GROUP, CHAT_MCAST_PORT
    else:
        group, port = SA_MCAST_GROUP, SA_MCAST_PORT

    xml_bytes = cot_xml.encode("utf-8") if isinstance(cot_xml, str) else cot_xml
    try:
        mcast_send_sock.sendto(xml_bytes, (group, port))
        stats["rx_inject_ok"] += 1
        return group, port
    except Exception as e:
        logger.error(f"Multicast inject failed: {e}")
        stats["rx_errors"] += 1
        return None, None


def _send_to_takserver(cot_xml):
    """Send a copy of LoRa-received CoT to the TAK server on this node, if any.

    Never raises, so a failure here can't affect the multicast path to EUDs.
    """
    try:
        takserver_sock.sendto(cot_xml.encode("utf-8"), TAKSERVER_COT)
    except Exception as e:
        logger.warning(f"TAK server send failed: {e}")


def onReceive(packet, interface):
    """pypubsub callback: handle all received mesh packets."""
    stats["rx_total"] += 1

    sender = packet.get("from", "?")
    from_id = packet.get("fromId", "?")

    # Routing ACK/NAK → delivery state of a client DM. Checked before the
    # self-skip: a NAK (e.g. MAX_RETRANSMIT) comes from our own radio.
    if _chat_store is not None and (packet.get("decoded") or {}).get("portnum") == "ROUTING_APP":
        ack = meshchat.dm_ack(packet, my_node_num)
        if ack:
            try:
                _chat_store.set_state(*ack)
            except Exception as e:
                logger.warning(f"Chat store ACK error: {e}")

    # Skip self-originated packets
    if sender == my_node_num:
        return

    # Track last-seen time for web dashboard (updates on ALL packet types)
    if isinstance(sender, int):
        _node_last_seen[sender] = int(time.time())

    decoded = packet.get("decoded", {})
    portnum = decoded.get("portnum", "")

    # Presence heartbeat (HEARTBEAT_PORTNUM). A v2 heartbeat carries this node's
    # names (\x02 short \x00 long) so peers can show them without a NODEINFO_APP
    # packet; a v1 heartbeat is a bare \x01 and carries no names. Record the
    # names (if any) and stop — a heartbeat is only a presence beacon.
    if portnum in (HEARTBEAT_PORTNUM, str(HEARTBEAT_PORTNUM)):
        if isinstance(sender, int):
            _parse_heartbeat_names(sender, decoded.get("payload"))
        return

    # LoRa voice stream chunk → forward to the voice daemon (localhost UDP)
    if stream_portnum is not None and portnum in stream_port_match:
        _handle_stream_rx(packet, decoded)
        return

    # LoRa voice text → forward to the openvlm-voice daemon (localhost UDP)
    if voice_portnum is not None and portnum in voice_port_match:
        payload = decoded.get("payload")
        if payload:
            try:
                num = sender if isinstance(sender, int) else 0
                voice_fwd_sock.sendto(
                    struct.pack("<I", num & 0xFFFFFFFF) + payload,
                    VOICE_RELAY_FORWARD,
                )
                stats["voice_rx"] += 1
                logger.info(f"VOICE RX ← LoRa | {from_id} | {len(payload)}B")
            except Exception as e:
                stats["voice_errors"] += 1
                logger.error(f"Voice RX forward error: {e}")
        return

    # LoRa standard text message → Meshtastic client chat store (every channel,
    # DMs, reactions); only plain primary-channel broadcasts are also forwarded
    # to the messaging daemon. Covers other Nucleus nodes AND plain radios.
    if portnum in ("TEXT_MESSAGE_APP", TEXT_MESSAGE_PORTNUM, str(TEXT_MESSAGE_PORTNUM)):
        rec = meshchat.parse_rx_text(packet, my_node_num)
        if rec is None:
            return
        _chat_store_rx(rec)
        if text_fwd_sock is None or not meshchat.forward_to_messaging(rec):
            return
        payload = decoded.get("payload")
        if payload:
            # Resolve a human sender name from the node DB (falls back to id).
            sender_name = from_id
            try:
                node_info = iface.nodes.get(f"{from_id}")
                if node_info:
                    u = node_info.get("user", {})
                    sender_name = u.get("longName") or u.get("shortName") or from_id
            except Exception:
                pass
            try:
                name_b = sender_name.encode("utf-8")[:63]
                text_fwd_sock.sendto(
                    struct.pack("<B", len(name_b)) + name_b + payload,
                    TEXT_RELAY_FORWARD,
                )
                stats["text_rx"] += 1
                logger.info(f"TEXT RX ← LoRa | {sender_name} | {len(payload)}B")
            except Exception as e:
                stats["text_errors"] += 1
                logger.error(f"Text RX forward error: {e}")
        return

    if portnum != "ATAK_FORWARDER":
        return

    payload = decoded.get("payload")
    if not payload:
        return

    stats["rx_atak"] += 1
    rx_snr = packet.get("rxSnr", "?")

    # Look up sender's short name from node database
    sender_name = from_id
    try:
        node_info = iface.nodes.get(f"{from_id}")
        if node_info:
            sender_name = node_info.get("user", {}).get("shortName", from_id)
    except Exception:
        pass

    try:
        # Step 1: Decompress
        tak_packet = compressor.decompress(payload)
        stats["rx_decompress_ok"] += 1

        # Step 2: Build CoT XML
        cot_xml = builder.build(tak_packet)

        # Track UID to prevent re-TX loop
        _track_rx_uid(cot_xml)

        # Step 3: Inject CoT XML as multicast
        group, port = _inject_multicast(cot_xml)

        # Step 4: Copy to the local TAK server
        _send_to_takserver(cot_xml)

        if group:
            uid, _ = _extract_uid_callsign(cot_xml)
            if uid and uid != "unknown" and uid != "?":
                logger.info(
                    f"RX ← LoRa | {sender_name} | {uid} | "
                    f"{len(payload)}B | SNR={rx_snr}"
                )
            else:
                logger.info(
                    f"RX ← LoRa | {sender_name} | [discovery] | "
                    f"{len(payload)}B | SNR={rx_snr}"
                )

    except Exception as e:
        stats["rx_errors"] += 1
        logger.error(f"RX error from {from_id}: {e}")


def _track_rx_uid(cot_xml):
    """Track recently received CoT UIDs to prevent re-TX loop."""
    try:
        import xml.etree.ElementTree as ET
        root = ET.fromstring(cot_xml)
        uid = root.get("uid", "")
        if uid:
            with _rx_lock:
                _rx_recent_uids[uid] = time.time()
    except Exception:
        pass


def _extract_uid_callsign(cot_xml):
    """Extract uid and callsign from CoT XML for logging."""
    try:
        import xml.etree.ElementTree as ET
        root = ET.fromstring(cot_xml)
        uid = root.get("uid", "?")
        detail = root.find("detail")
        callsign = "?"
        if detail is not None:
            contact = detail.find("contact")
            if contact is not None:
                callsign = contact.get("callsign", "?")
        return uid, callsign
    except Exception:
        return "?", "?"


# ═══════════════════════════════════════════════════════════════
#  NODE DUMP: Periodically write iface.nodes to JSON for web UI
# ═══════════════════════════════════════════════════════════════

NODE_DUMP_PATH = "/tmp/meshtastic_nodes.json"
NODE_DUMP_INTERVAL = 15  # seconds
NODE_MAX_AGE = 900  # seconds (15 min) — exclude nodes not heard in this long

# Presence heartbeat: tiny broadcast on a PRIVATE_APP portnum so peers keep
# seeing this node in their list without any ATAK traffic. onReceive() records
# every packet's sender in _node_last_seen, and _dump_nodes() lists every node
# in _node_last_seen — including ones the meshtastic library never added to
# iface.nodes (that only happens on a NODEINFO_APP packet). So a heartbeat alone
# is enough to make a node appear and stay visible; no NODEINFO_APP is required.
HEARTBEAT_PORTNUM = 258

# Heartbeat payload formats:
#   v1: b"\x01"                        — bare presence beacon, no names
#   v2: b"\x02" + short + b"\x00" + long  (both UTF-8) — carries this node's names
# v2 lets a peer heard only via heartbeat show real names instead of its
# hardware id, without ever sending a NODEINFO_APP packet. Bounds keep the
# payload small (still well under a NODEINFO packet, which also carries a
# 32-byte public key and more).
HEARTBEAT_V1 = b"\x01"
HEARTBEAT_V2 = 0x02
HB_SHORT_MAX = 16   # bytes; firmware short_name is <= 4, allow headroom
HB_LONG_MAX = 40    # bytes; firmware long_name is <= 40

# Manual "send heartbeat now" control socket. The bridge owns the radio, so a
# web/CLI request cannot send a heartbeat itself; it asks the bridge over this
# localhost UDP socket (one JSON request -> one JSON reply), the same pattern the
# messaging daemon uses for its control port. Sends even when the periodic
# heartbeat is disabled, and resets the periodic timer so the next automatic one
# is a full interval away. See meshtastic_api.send_heartbeat().
HEARTBEAT_CONTROL_LISTEN = ("127.0.0.1", 5563)

# Epoch seconds of the last heartbeat sent (automatic or manual). Module-level so
# the control thread and the main loop share one timer.
_last_heartbeat = 0.0
_last_heartbeat_lock = threading.Lock()


def _parse_heartbeat_names(num, payload):
    """Record names from a v2 presence heartbeat; ignore v1/malformed ones.

    v2 payload is b"\\x02" + short_utf8 + b"\\x00" + long_utf8. Anything that
    doesn't match (v1 bare beacon, missing separator, decode error) is ignored
    so the node still appears by hardware id via _node_last_seen.
    """
    if not payload or payload[0] != HEARTBEAT_V2:
        return
    try:
        body = payload[1:]
        sep = body.index(0x00)
        short = body[:sep].decode("utf-8", "replace")[:HB_SHORT_MAX]
        long_name = body[sep + 1:].decode("utf-8", "replace")[:HB_LONG_MAX]
    except ValueError:
        return  # no NUL separator
    if short or long_name:
        _node_names[num] = {"short_name": short, "long_name": long_name}


def _build_heartbeat_payload():
    """Build the v2 heartbeat payload from this node's owner names.

    Falls back to the v1 bare beacon if names can't be read, so a heartbeat is
    always sent.
    """
    if iface is None:
        return HEARTBEAT_V1
    try:
        short = (iface.getShortName() or "").encode("utf-8")[:HB_SHORT_MAX]
        long_name = (iface.getLongName() or "").encode("utf-8")[:HB_LONG_MAX]
    except Exception:
        return HEARTBEAT_V1
    if not short and not long_name:
        return HEARTBEAT_V1
    return bytes([HEARTBEAT_V2]) + short + b"\x00" + long_name


def _dump_nodes():
    """Write the heard-node list to a JSON file for the web dashboard.

    The list is the union of two sources, keyed by node number:
      - iface.nodes: nodes the meshtastic library knows. It only adds a node
        here when it receives that node's NODEINFO_APP packet (or the radio
        replays its saved node DB at connect), so this carries the real name,
        SNR and hop count.
      - _node_last_seen: updated by onReceive() for EVERY received packet,
        including bare presence heartbeats (HEARTBEAT_PORTNUM). A node that has
        only sent heartbeats never appears in iface.nodes, so without this it
        would be invisible despite being heard. For those we synthesize a
        minimal entry (id/name from the node number) the same way the library
        does in _getOrCreateByNum.

    Writes atomically (tmp file + rename) to avoid partial reads.
    Excludes the local node (my_node_num) from the list.
    """
    if iface is None or not hasattr(iface, 'nodes') or iface.nodes is None:
        return

    try:
        now = int(time.time())

        # Get local node's long name to filter ghost entries (e.g. phantom
        # client nodes created by meshtastic CLI connections that share the
        # radio's owner name but have a different node number).
        local_long_name = None
        try:
            local_long_name = iface.getLongName()
        except Exception:
            pass

        # Snapshot both sources to avoid RuntimeError from concurrent
        # modification (the meshtastic library and onReceive() both run on
        # their own threads). Build a node_num -> library-node map; a heartbeat-
        # only node has no library entry, so we fall back to a synthetic one.
        by_num = {}
        for node in dict(iface.nodes).values():
            num = node.get("num")
            if num is not None:
                by_num[num] = node
        seen_snapshot = dict(_node_last_seen)

        nodes_list = []
        for num in set(by_num) | set(seen_snapshot):
            # Skip our own node (by num below; by long name after we have user)
            if num == my_node_num:
                continue

            node = by_num.get(num)
            presumptive_id = f"!{num:08x}"
            if node is None:
                # Heard over RF but the meshtastic library has no entry at all.
                user = {"id": presumptive_id}
                node = {}
            else:
                user = dict(node.get("user", {}))

            # Prefer names from a v2 presence heartbeat. The library synthesizes a
            # placeholder entry ("Meshtastic <hex>") for any node it has heard a
            # packet from but never a NODEINFO_APP, so a heartbeat-only node is in
            # iface.nodes yet carries no real name. The heartbeat does, so it wins
            # whenever we have it; SNR/hops/lastHeard still come from the library.
            # A node that also sent NODEINFO has identical names (same radio
            # setting), so this is a no-op for it.
            hb_names = _node_names.get(num)
            if hb_names:
                if hb_names.get("short_name"):
                    user["shortName"] = hb_names["short_name"]
                if hb_names.get("long_name"):
                    user["longName"] = hb_names["long_name"]

            # Fall back to the same minimal identity the library would synthesize
            # (!<hex>, last 4 hex digits) when we still have no real name.
            user.setdefault("id", presumptive_id)
            user.setdefault("shortName", presumptive_id[-4:])
            user.setdefault("longName", f"Meshtastic {presumptive_id[-4:]}")

            if local_long_name and user.get("longName") == local_long_name:
                continue

            last_heard = node.get("lastHeard") or 0
            # Use our own tracking if more recent than firmware's lastHeard
            our_seen = seen_snapshot.get(num, 0)
            last_heard = max(last_heard, our_seen)
            # Skip nodes never heard or too old
            if not last_heard or (now - last_heard) > NODE_MAX_AGE:
                continue

            nodes_list.append({
                "id": user.get("id", f"!{num:08x}"),
                "short_name": user.get("shortName", "?"),
                "long_name": user.get("longName", ""),
                "last_heard": last_heard,
                "snr": node.get("snr"),
                "hops_away": node.get("hopsAway"),
            })

        # Sort by most recently heard
        nodes_list.sort(key=lambda n: n["last_heard"], reverse=True)

        dump = {
            "timestamp": int(time.time()),
            "nodes": nodes_list,
        }

        tmp_path = NODE_DUMP_PATH + ".tmp"
        with open(tmp_path, "w") as f:
            json.dump(dump, f)
        os.replace(tmp_path, NODE_DUMP_PATH)

    except Exception as e:
        logger.warning(f"Node dump error: {e}")


def _send_heartbeat():
    """Broadcast a tiny presence packet so peers keep us in their node list.

    Sent on HEARTBEAT_PORTNUM with no ACK. The payload is the v2 format
    (b"\\x02" + short + b"\\x00" + long) carrying our owner names, falling back
    to the v1 bare beacon (b"\\x01") if names can't be read — still cheap airtime
    and far smaller than a NODEINFO_APP packet. On the receiving bridge,
    onReceive() records the sender in _node_last_seen (and the names, if v2, in
    _node_names) and _dump_nodes() lists every node in _node_last_seen, so this
    packet alone makes this node appear and stay visible in peers' lists — with
    real names — with no ATAK traffic and without ever sending a NODEINFO_APP.
    """
    if iface is None:
        raise RuntimeError("radio interface not connected")
    if not tx_allowed():
        logger.debug("Heartbeat skipped (receive-only)")
        return  # receive-only: the firmware would drop it anyway
    try:
        iface.sendData(_build_heartbeat_payload(),
                       portNum=HEARTBEAT_PORTNUM, wantAck=False)
        logger.info("Presence heartbeat sent")
    except Exception as e:
        # A send failure means the link to meshtasticd is broken (e.g. it
        # restarted). Flag it so the main loop reconnects instead of silently
        # writing heartbeats into a dead socket.
        logger.warning(f"Heartbeat TX error, flagging radio disconnect: {e}")
        _radio_disconnected.set()
        raise
    # Reset the shared periodic timer so the next automatic heartbeat is a full
    # interval away from this send (whether this was automatic or manual).
    with _last_heartbeat_lock:
        global _last_heartbeat
        _last_heartbeat = time.time()


def _heartbeat_control_loop(sock):
    """Thread loop: a localhost JSON request asks us to send a heartbeat now.

    One datagram in, one JSON reply out. The only command is
    ``{"cmd": "heartbeat"}``; it sends a presence heartbeat immediately,
    regardless of whether the periodic heartbeat is enabled. The reply is
    ``{"ok": true}`` on success or ``{"ok": false, "error": "..."}`` so the
    caller (meshtastic_api.send_heartbeat) can report the real result.
    """
    logger.info(
        f"Heartbeat control: listening on "
        f"{HEARTBEAT_CONTROL_LISTEN[0]}:{HEARTBEAT_CONTROL_LISTEN[1]}"
    )
    while True:
        try:
            data, addr = sock.recvfrom(512)
        except OSError:
            break
        try:
            req = json.loads(data.decode("utf-8")) if data else {}
        except Exception:
            req = {}
        reply = {"ok": False, "error": "unknown command"}
        if req.get("cmd") == "heartbeat":
            try:
                _send_heartbeat()
                reply = {"ok": True}
            except Exception as e:
                reply = {"ok": False, "error": str(e)}
        try:
            sock.sendto(json.dumps(reply).encode("utf-8"), addr)
        except Exception:
            pass
    logger.info("Heartbeat control exiting")


# ═══════════════════════════════════════════════════════════════
#  MESHTASTIC CLIENT: chat store + node file + control socket
#  The bridge is the only radio client (a 2nd TCP client knocks it off
#  meshtasticd), so the web Meshtastic client works entirely through here.
# ═══════════════════════════════════════════════════════════════

CLIENT_CONTROL_LISTEN = ("127.0.0.1", 5564)

_chat_store = None    # meshchat.ChatStore (None = /run dir unavailable)
_traceroutes = {}     # dest node id -> {"ts", "route"|"error"|"pending"}


def _chat_store_rx(rec):
    """Store a parsed RX text (message or reaction)."""
    if _chat_store is None:
        return
    try:
        if rec["emoji"]:
            if rec["reply_id"]:
                _chat_store.react(rec["reply_id"], rec["sender"], rec["text"], rec["ts"])
        else:
            _chat_store.add(rec["chat"], rec["sender"], rec["text"], rec["ts"],
                            rec["pkt_id"], reply_id=rec["reply_id"])
    except Exception as e:
        logger.warning(f"Chat store RX error: {e}")


def _chat_store_mine(chat, text, pkt_id, reply_id=None, state=None):
    """Store a message this node sent."""
    if _chat_store is None:
        return
    try:
        _chat_store.add(chat, my_node_num or 0, text, time.time(), pkt_id,
                        mine=True, reply_id=reply_id, state=state)
    except Exception as e:
        logger.warning(f"Chat store TX error: {e}")


def _client_send_packet(data, dest, portnum, channel=0, reply_id=None,
                        emoji=False, want_ack=False, want_response=False,
                        on_response=None):
    """Build + send one MeshPacket. sendData() has no emoji field, so the
    packet is built here the same way sendData() builds it."""
    from meshtastic.protobuf import mesh_pb2
    if getattr(data, "SerializeToString", None):
        data = data.SerializeToString()
    pkt = mesh_pb2.MeshPacket()
    pkt.channel = channel
    pkt.decoded.payload = data
    pkt.decoded.portnum = portnum
    pkt.decoded.want_response = want_response
    if reply_id:
        pkt.decoded.reply_id = reply_id
    if emoji:
        pkt.decoded.emoji = 1
    pkt.id = iface._generatePacketId()
    if on_response is not None:
        iface._addResponseHandler(pkt.id, on_response)
    iface._sendPacket(pkt, dest, wantAck=want_ack)
    return pkt.id


def _client_send(req):
    from meshtastic.protobuf import portnums_pb2
    dest, channel = meshchat.chat_dest(req.get("chat"))
    text = str(req.get("text") or "").strip()
    data = text.encode("utf-8")
    if not data or len(data) > TEXT_MAX_BYTES:
        return {"ok": False, "error": f"text must be 1-{TEXT_MAX_BYTES} bytes"}
    reply_id = int(req.get("reply_id") or 0) or None
    is_dm = dest != meshchat.BROADCAST_NUM
    # DM delivery state is updated from ROUTING_APP packets in onReceive().
    pkt_id = _client_send_packet(
        data, dest, portnums_pb2.PortNum.TEXT_MESSAGE_APP, channel,
        reply_id=reply_id, want_ack=is_dm)
    _chat_store_mine(req["chat"], text, pkt_id, reply_id, "sending" if is_dm else None)
    stats["text_tx"] += 1
    return {"ok": True, "id": pkt_id}


def _client_react(req):
    from meshtastic.protobuf import portnums_pb2
    dest, channel = meshchat.chat_dest(req.get("chat"))
    reply_id = int(req.get("reply_id") or 0)
    emoji = str(req.get("emoji") or "")[:8]
    if not reply_id or not emoji:
        return {"ok": False, "error": "reply_id and emoji required"}
    _client_send_packet(emoji.encode("utf-8"), dest,
                        portnums_pb2.PortNum.TEXT_MESSAGE_APP, channel,
                        reply_id=reply_id, emoji=True)
    if _chat_store is not None:
        _chat_store.react(reply_id, my_node_num or 0, emoji, time.time())
    return {"ok": True}


def _client_traceroute(nid, dest):
    from meshtastic.protobuf import mesh_pb2, portnums_pb2
    sent = time.time()

    def on_route(p):
        d = p.get("decoded") or {}
        if d.get("portnum") == "TRACEROUTE_APP":
            # Round trip request -> reply: the LoRa "ping" time for this node.
            res = {"route": meshchat.parse_traceroute(d, my_node_num or 0, dest),
                   "rtt_s": round(time.time() - sent, 2)}
        else:
            res = {"error": (d.get("routing") or {}).get("errorReason", "failed")}
        _traceroutes[nid] = dict(res, ts=int(time.time()))
        _dump_client_nodes()

    _traceroutes[nid] = {"ts": int(time.time()), "pending": True}
    _client_send_packet(mesh_pb2.RouteDiscovery(), dest,
                        portnums_pb2.PortNum.TRACEROUTE_APP,
                        want_response=True, on_response=on_route)
    return {"ok": True}


def _client_request(cmd, dest):
    """Ask a node for its position or device telemetry (reply lands in NodeDB)."""
    from meshtastic.protobuf import mesh_pb2, portnums_pb2, telemetry_pb2
    if cmd == "request_position":
        _client_send_packet(mesh_pb2.Position(), dest,
                            portnums_pb2.PortNum.POSITION_APP, want_response=True)
    else:
        t = telemetry_pb2.Telemetry()
        t.device_metrics.CopyFrom(telemetry_pb2.DeviceMetrics())
        _client_send_packet(t, dest, portnums_pb2.PortNum.TELEMETRY_APP,
                            want_response=True)
    return {"ok": True}


def _client_handle(req):
    """Execute one client control request; returns the JSON reply dict."""
    cmd = req.get("cmd")
    if cmd not in ("send", "react", "traceroute", "request_position",
                   "request_telemetry"):
        return {"ok": False, "error": "unknown command"}
    if iface is None:
        return {"ok": False, "error": "radio interface not connected"}
    if not tx_allowed():
        return {"ok": False, "error": "radio is receive-only"}
    try:
        if cmd == "send":
            return _client_send(req)
        if cmd == "react":
            return _client_react(req)
        nid = str(req.get("node") or "")
        dest = meshchat.parse_node_id(nid)
        if cmd == "traceroute":
            return _client_traceroute(nid, dest)
        return _client_request(cmd, dest)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:
        logger.warning(f"Client {cmd} TX error, flagging radio disconnect: {e}")
        _radio_disconnected.set()
        return {"ok": False, "error": str(e)}


def _dump_client_nodes():
    """Write the client node file: me, channels, every known node, traceroutes.

    Unlike _dump_nodes() (15-min heard list for the monitor page) this keeps
    every node in the radio's NodeDB, like the Meshtastic app.
    """
    if iface is None or getattr(iface, "nodes", None) is None:
        return
    try:
        seen = dict(_node_last_seen)
        by_num = {n["num"]: n for n in dict(iface.nodes).values()
                  if n.get("num") is not None}
        me, nodes = None, []
        for num in set(by_num) | set(seen):
            node = by_num.get(num, {})
            user = dict(node.get("user", {}))
            names = _node_names.get(num) or {}
            if names.get("short_name"):
                user["shortName"] = names["short_name"]
            if names.get("long_name"):
                user["longName"] = names["long_name"]
            user.setdefault("shortName", meshchat.node_id(num)[-4:])
            user.setdefault("longName", f"Meshtastic {meshchat.node_id(num)[-4:]}")
            heard = max(node.get("lastHeard") or 0, seen.get(num, 0))
            entry = meshchat.node_entry(num, node, user, heard)
            if num == my_node_num:
                me = entry
            else:
                nodes.append(entry)
        channels = []
        local = getattr(iface, "localNode", None)
        for ch in (getattr(local, "channels", None) or []):
            if ch.role:  # 0 = DISABLED
                channels.append({"index": ch.index, "name": ch.settings.name})
        dump = {"timestamp": int(time.time()), "my_num": my_node_num, "me": me,
                "channels": channels, "nodes": nodes,
                "traceroutes": dict(_traceroutes), "tx_enabled": tx_allowed()}
        tmp = meshchat.CLIENT_NODES_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(dump, f)
        os.replace(tmp, meshchat.CLIENT_NODES_PATH)
    except Exception as e:
        logger.warning(f"Client node dump error: {e}")


def _client_control_loop(sock):
    """Thread loop: one JSON request datagram in, one JSON reply out."""
    logger.info(f"Client control: listening on "
                f"{CLIENT_CONTROL_LISTEN[0]}:{CLIENT_CONTROL_LISTEN[1]}")
    while True:
        try:
            data, addr = sock.recvfrom(2048)
        except OSError:
            break
        try:
            req = json.loads(data.decode("utf-8")) if data else {}
        except Exception:
            req = {}
        reply = _client_handle(req if isinstance(req, dict) else {})
        try:
            sock.sendto(json.dumps(reply).encode("utf-8"), addr)
        except Exception:
            pass
    logger.info("Client control exiting")


def _radio_is_alive():
    """Cheap, read-only liveness check for the meshtasticd connection.

    The meshtastic library does not reliably publish 'connection.lost' when
    meshtasticd restarts under a TCP link — writes can succeed into a dead
    socket without raising. We inspect the library's own local state only (no
    traffic over the wire): the TCP socket must exist and the receive thread
    must still be running. Serial links have no socket, so they are treated as
    alive here and rely on the library's own disconnect signalling.
    """
    if iface is None:
        return False
    # TCP link: the interface exposes a `.socket` attribute (None once dropped).
    if _use_tcp:
        if getattr(iface, "socket", None) is None:
            return False
    # Both transports: the background reader thread must still be alive.
    rx = getattr(iface, "_rxThread", None)
    if rx is not None and not rx.is_alive():
        return False
    return True


def onConnection(interface, topic=pub.AUTO_TOPIC):
    """Called when radio connection is established."""
    global my_node_num
    my_node_num = interface.myInfo.my_node_num
    logger.info(f"Radio connected: {interface.getLongName()} (node {my_node_num})")


def onDisconnect(interface, topic=pub.AUTO_TOPIC):
    """Called when radio connection is lost."""
    logger.warning("Radio connection lost!")
    _radio_disconnected.set()


def _open_interface(dev_path):
    """Open the Meshtastic interface (TCP or serial based on _use_tcp).

    Returns the opened interface object. Raises on failure.
    """
    if _use_tcp:
        from meshtastic.tcp_interface import TCPInterface
        return TCPInterface(hostname=MESHTASTICD_HOST, portNumber=MESHTASTICD_PORT)
    else:
        from meshtastic.serial_interface import SerialInterface
        return SerialInterface(devPath=dev_path)


def _reconnect_radio(dev_path):
    """Re-open the radio interface after the connection drops (e.g. the
    radio reboots itself a few seconds after a config change). Retries
    every 5s until the radio comes back."""
    global iface
    try:
        iface.close()
    except Exception:
        pass
    mode = "TCP" if _use_tcp else "serial"
    while True:
        time.sleep(5)
        try:
            iface = _open_interface(dev_path)
            _radio_disconnected.clear()
            if _use_tcp:
                logger.info(f"Radio reconnected via TCP "
                            f"({MESHTASTICD_HOST}:{MESHTASTICD_PORT})")
            else:
                logger.info(f"Radio reconnected on {iface.devPath}")
            return
        except Exception as e:
            logger.warning(f"Radio reconnect ({mode}) failed, retrying in 5s: {e}")


# ═══════════════════════════════════════════════════════════════
#  MAIN
# ═══════════════════════════════════════════════════════════════

def main():
    global compressor, builder, cot_parser, mcast_send_sock, iface, local_subnet
    global voice_portnum, voice_hop_limit, voice_port_match, voice_fwd_sock
    global stream_portnum, stream_hop_limit, stream_port_match, stream_fwd_sock
    global text_fwd_sock, takserver_sock

    parser = argparse.ArgumentParser(description="ATAK CoT Bridge (Stage 7)")
    parser.add_argument("--port", default=None, help="Serial port (default: auto-detect)")
    parser.add_argument("--debug", action="store_true", help="Enable verbose logging")
    args = parser.parse_args()

    if args.debug:
        logging.getLogger("meshtastic").setLevel(logging.DEBUG)
        logger.setLevel(logging.DEBUG)
    else:
        logging.getLogger("meshtastic").setLevel(logging.WARNING)

    # ── Initialize pipeline objects ──────────────────────────
    from meshtastic_tak.cot_xml_parser import CotXmlParser
    from meshtastic_tak.tak_compressor import TakCompressor
    from meshtastic_tak.cot_xml_builder import CotXmlBuilder

    compressor = TakCompressor()
    builder = CotXmlBuilder()
    cot_parser = CotXmlParser()
    logger.info("Pipeline initialized (TakCompressor + CotXmlBuilder + CotXmlParser)")

    # ── Detect local subnet for TX source filtering ──────────
    local_subnet = _get_local_subnet()
    if local_subnet:
        logger.info(f"TX source filter: only bridging multicast from {local_subnet}")
    else:
        logger.warning("TX source filter DISABLED — could not detect br-lan subnet")

    # ── Setup multicast sockets ──────────────────────────────
    mcast_send_sock = _setup_mcast_send_socket()
    logger.info(f"Multicast send socket ready on {MCAST_IF}")
    takserver_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    # ── Subscribe to pypubsub BEFORE opening the radio ───────
    pub.subscribe(onReceive, "meshtastic.receive")
    pub.subscribe(onConnection, "meshtastic.connection.established")
    pub.subscribe(onDisconnect, "meshtastic.connection.lost")

    # ── Determine radio connection mode from mesh.conf ───────
    # MESHTASTICD_ENABLED=true  → TCP via meshtasticd (localhost:4403)
    # MESHTASTICD_ENABLED=false → USB serial (SerialInterface)
    global _use_tcp
    cfg = _read_mesh_conf()
    _use_tcp = cfg.get("MESHTASTICD_ENABLED",
                       "false").lower() in ("true", "1", "yes")
    # Pick up the configured TX rate limit before the startup banner prints it.
    _apply_tx_min_interval(cfg)
    # Pick up the receive-only gate at startup too, so the bridge honours it
    # immediately instead of only after the first main-loop pass.
    _apply_tx_enabled(cfg)
    _apply_mcast_source_subnets(cfg)

    # ── Open radio interface (TCP or serial) ─────────────────
    if _use_tcp:
        logger.info(f"Opening TCPInterface "
                    f"({MESHTASTICD_HOST}:{MESHTASTICD_PORT})...")
    else:
        logger.info(f"Opening SerialInterface(devPath={args.port})...")
    try:
        iface = _open_interface(args.port)
    except Exception as e:
        mode = "TCP" if _use_tcp else "serial"
        logger.error(f"Failed to open {mode} interface: {e}")
        sys.exit(1)
    if _use_tcp:
        logger.info(f"Radio open via TCP "
                    f"({MESHTASTICD_HOST}:{MESHTASTICD_PORT})")
    else:
        logger.info(f"Radio open on {iface.devPath}")

    # ── Start TX multicast listeners ─────────────────────────
    try:
        sa_sock = _create_mcast_listener(SA_MCAST_GROUP, SA_MCAST_PORT)
        sa_thread = threading.Thread(
            target=_mcast_listener_loop, args=(sa_sock, "SA"),
            daemon=True,
        )
        sa_thread.start()
        logger.info(f"TX: Listening on {SA_MCAST_GROUP}:{SA_MCAST_PORT} (SA)")
    except Exception as e:
        logger.error(f"Could not start SA listener: {e}")
        sa_sock = None

    try:
        chat_sock = _create_mcast_listener(CHAT_MCAST_GROUP, CHAT_MCAST_PORT)
        chat_thread = threading.Thread(
            target=_mcast_listener_loop, args=(chat_sock, "Chat"),
            daemon=True,
        )
        chat_thread.start()
        logger.info(f"TX: Listening on {CHAT_MCAST_GROUP}:{CHAT_MCAST_PORT} (Chat)")
    except Exception as e:
        logger.error(f"Could not start Chat listener: {e}")
        chat_sock = None

    # ── LoRa voice relay for openvlm-voice.py ────────────────
    voice_portnum, voice_hop_limit = _load_voice_config()
    voice_relay_sock = None
    if voice_portnum is not None:
        voice_port_match = _voice_port_match_values(voice_portnum)
        voice_fwd_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            voice_relay_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            voice_relay_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            voice_relay_sock.bind(VOICE_RELAY_LISTEN)
            threading.Thread(
                target=_voice_relay_loop, args=(voice_relay_sock,), daemon=True,
            ).start()
        except Exception as e:
            logger.error(f"Could not start voice relay: {e}")
            voice_relay_sock = None
    else:
        logger.info("LoRa voice relay disabled (VOICE_LORA_ENABLED != true)")

    # ── LoRa text relay for nucleus-messaging ────────────────
    # Always on: standard Meshtastic text is universal. The daemon simply
    # doesn't connect these sockets if messaging.lora is disabled.
    text_relay_sock = None
    text_fwd_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        text_relay_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        text_relay_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        text_relay_sock.bind(TEXT_RELAY_LISTEN)
        threading.Thread(
            target=_text_relay_loop, args=(text_relay_sock,), daemon=True,
        ).start()
    except Exception as e:
        logger.error(f"Could not start text relay: {e}")
        text_relay_sock = None
        text_fwd_sock = None

    # ── Manual heartbeat control socket ──────────────────────
    hb_control_sock = None
    try:
        hb_control_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        hb_control_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        hb_control_sock.bind(HEARTBEAT_CONTROL_LISTEN)
        threading.Thread(
            target=_heartbeat_control_loop, args=(hb_control_sock,), daemon=True,
        ).start()
    except Exception as e:
        logger.error(f"Could not start heartbeat control: {e}")
        hb_control_sock = None

    # ── Meshtastic client: chat store (/run) + control socket ─
    global _chat_store
    try:
        _chat_store = meshchat.ChatStore(meshchat.CHAT_DB_PATH)
    except Exception as e:
        logger.error(f"Could not open chat store {meshchat.CHAT_DB_PATH}: {e}")
        _chat_store = None
    client_control_sock = None
    try:
        client_control_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        client_control_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        client_control_sock.bind(CLIENT_CONTROL_LISTEN)
        threading.Thread(
            target=_client_control_loop, args=(client_control_sock,), daemon=True,
        ).start()
    except Exception as e:
        logger.error(f"Could not start client control: {e}")
        client_control_sock = None

    # ── LoRa voice stream relay (live Codec2) ────────────────
    stream_portnum, stream_hop_limit = _load_stream_config()
    stream_raw_sock = None
    if stream_portnum is not None:
        stream_port_match = _voice_port_match_values(stream_portnum)
        stream_fwd_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            stream_raw_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            stream_raw_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            stream_raw_sock.bind(STREAM_RAW_LISTEN)
            threading.Thread(
                target=_stream_raw_loop, args=(stream_raw_sock,), daemon=True,
            ).start()
        except Exception as e:
            logger.error(f"Could not start voice stream relay: {e}")
            stream_raw_sock = None
    else:
        logger.info("LoRa voice stream relay disabled "
                    "(VOICE_LORA_STREAM_ENABLED != true)")

    radio_desc = (f"TCP ({MESHTASTICD_HOST}:{MESHTASTICD_PORT})"
                  if _use_tcp else "USB serial")
    print()
    print("=" * 60)
    print("  ATAK CoT Bridge — Bidirectional LoRa ↔ Multicast")
    print(f"  Radio: {radio_desc}")
    print(f"  TX: {SA_MCAST_GROUP}:{SA_MCAST_PORT} + {CHAT_MCAST_GROUP}:{CHAT_MCAST_PORT} → LoRa")
    print(f"  RX: LoRa → multicast on {MCAST_IF} + "
          f"TAK server {TAKSERVER_COT[0]}:{TAKSERVER_COT[1]}/udp")
    print(f"  Rate limit: {TX_MIN_INTERVAL}s per UID")
    print("=" * 60)
    print()

    # ── Shutdown handler (works for both SIGTERM and KeyboardInterrupt) ──
    def _shutdown(signum=None, frame=None):
        sig_name = signal.Signals(signum).name if signum else "KeyboardInterrupt"
        logger.info(f"Shutting down ({sig_name})...")
        logger.info(f"TX stats: mcast={stats['tx_mcast_received']} parsed={stats['tx_parsed']} "
                     f"sent={stats['tx_sent']} rate_limited={stats['tx_rate_limited']} "
                     f"too_large={stats['tx_too_large']} errors={stats['tx_errors']}")
        logger.info(f"RX stats: total={stats['rx_total']} atak={stats['rx_atak']} "
                     f"decompress={stats['rx_decompress_ok']} inject={stats['rx_inject_ok']} "
                     f"errors={stats['rx_errors']}")
        if voice_portnum is not None:
            logger.info(f"Voice stats: tx={stats['voice_tx']} rx={stats['voice_rx']} "
                         f"errors={stats['voice_errors']}")
        if stream_portnum is not None:
            logger.info(f"Stream stats: tx={stats['stream_tx']} "
                         f"rx={stats['stream_rx']} errors={stats['stream_errors']}")
        if text_relay_sock:
            try:
                text_relay_sock.close()
            except Exception:
                pass
        if hb_control_sock:
            try:
                hb_control_sock.close()
            except Exception:
                pass
        if client_control_sock:
            try:
                client_control_sock.close()
            except Exception:
                pass
        if voice_relay_sock:
            try:
                voice_relay_sock.close()
            except Exception:
                pass
        if stream_raw_sock:
            try:
                stream_raw_sock.close()
            except Exception:
                pass
        try:
            iface.close()
        except Exception:
            pass
        try:
            mcast_send_sock.close()
        except Exception:
            pass
        if sa_sock:
            try:
                sa_sock.close()
            except Exception:
                pass
        if chat_sock:
            try:
                chat_sock.close()
            except Exception:
                pass
        logger.info("Radio interface closed — radio released")
        sys.exit(0)

    signal.signal(signal.SIGTERM, _shutdown)

    # ── Keep alive ───────────────────────────────────────────
    last_node_dump = 0
    try:
        while True:
            time.sleep(10)
            try:
                now = time.time()

                # Reconnect if the radio connection dropped. The library's
                # 'connection.lost' event is unreliable when meshtasticd
                # restarts under TCP, so also probe local link state directly.
                if not _radio_is_alive():
                    _radio_disconnected.set()
                if _radio_disconnected.is_set():
                    _reconnect_radio(args.port)

                # Dump node database for web dashboard
                if now - last_node_dump >= NODE_DUMP_INTERVAL:
                    _dump_nodes()
                    _dump_client_nodes()
                    last_node_dump = now

                # Presence heartbeat (re-read config each pass so a UI change
                # takes effect without restarting the bridge).
                _hb = _read_mesh_conf()
                # Live TX rate limit (reuses the same read; no restart needed).
                _apply_tx_min_interval(_hb)
                # Live receive-only gate (same read): flip TX on/off without a restart.
                _apply_tx_enabled(_hb)
                # Live eth0 mesh_relay source subnets (same read).
                _apply_mcast_source_subnets(_hb)
                if _hb.get("HEARTBEAT_ENABLED", "true").lower() in ("true", "1", "yes"):
                    try:
                        _hb_iv = max(60, int(_hb.get("HEARTBEAT_INTERVAL", "300")))
                    except ValueError:
                        _hb_iv = 300
                    # _send_heartbeat() updates _last_heartbeat; a manual send
                    # (control socket) resets it too, so it defers the next auto.
                    with _last_heartbeat_lock:
                        due = now - _last_heartbeat >= _hb_iv
                    if due:
                        try:
                            _send_heartbeat()
                        except Exception:
                            pass  # already logged + flagged for reconnect

                # Periodic cleanup of expired RX UIDs
                with _rx_lock:
                    expired = [u for u, t in _rx_recent_uids.items() if now - t > RX_UID_EXPIRY]
                    for u in expired:
                        del _rx_recent_uids[u]
                with _tx_lock:
                    expired = [u for u, t in _tx_last_sent.items() if now - t > max(TX_MIN_INTERVAL * 2, 60)]
                    for u in expired:
                        del _tx_last_sent[u]
            except Exception as e:
                logger.warning(f"Main loop error (continuing): {e}")
    except KeyboardInterrupt:
        _shutdown()


if __name__ == "__main__":
    main()
