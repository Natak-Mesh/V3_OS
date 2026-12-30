"""FastAPI router for text messaging (mounted under /api/v1/messaging).

Thin HTTP layer over the nucleus-messaging daemon's UDP control socket
(127.0.0.1:5562). The daemon owns the single message store and both transports;
this only relays requests and returns its JSON. Mounted by nucleusd.api.
"""

from __future__ import annotations

import asyncio
import json
import socket

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

router = APIRouter(prefix="/api/v1/messaging", tags=["messaging"])

CONTROL_ADDR = ("127.0.0.1", 5562)
TIMEOUT = 2.0


class SendBody(BaseModel):
    text: str = ""


class RnsSendBody(BaseModel):
    dest: str = ""   # recipient lxmf.delivery hash (hex)
    text: str = ""


class RnsImportBody(BaseModel):
    dest: str | None = None    # a bare lxmf.delivery hash (keyless, out-of-band)
    name: str | None = None    # optional local nickname for an add-by-hash
    card: dict | None = None   # or a raw card dict (only from a mesh-peer pull)
    source: str = "hash"       # provenance tag: hash / mesh


class RnsNameBody(BaseModel):
    name: str = ""             # new local nickname ("" clears it)


def _rpc(req: dict, timeout: float = TIMEOUT) -> dict:
    """One-shot request/reply against the daemon's UDP control socket."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        s.sendto(json.dumps(req).encode("utf-8"), CONTROL_ADDR)
        data, _ = s.recvfrom(65535)
        return json.loads(data.decode("utf-8"))
    except (socket.timeout, ConnectionRefusedError, OSError):
        raise HTTPException(status_code=503, detail="messaging daemon unavailable")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        s.close()


@router.get("/status")
def status() -> dict:
    return _rpc({"cmd": "status"})


@router.get("/atak-notify")
def atak_notify_status() -> dict:
    """ATAK node-notification state: discovered device(s), counters, last error."""
    return _rpc({"cmd": "atak_notify_status"})


class NameBody(BaseModel):
    name: str = ""             # "" resets to the hostname


def _name_view(cfg) -> dict:
    return {"ok": True, "name": cfg.messaging_name,
            "display_name": cfg.messaging.display_name,
            "hostname": cfg.node.hostname}


@router.get("/name")
def get_name() -> dict:
    """This node's chat / LXMF display name (display_name, else hostname)."""
    from .. import config as cfgio
    return _name_view(cfgio.load())


@router.put("/name")
def put_name(body: NameBody) -> dict:
    """Set this node's name: persist messaging.display_name, then live-update
    the daemon (WiFi/LoRa sender + LXMF display name). Transmits nothing; the
    new LXMF name goes out on the next announce. Blank resets to the hostname.
    """
    from .. import config as cfgio
    cfg = cfgio.load()
    raw = cfg.model_dump(mode="json", exclude_none=True)
    raw.setdefault("messaging", {})["display_name"] = body.name
    try:
        new = type(cfg).model_validate(raw)
    except Exception as e:  # pydantic ValidationError -> 422
        raise HTTPException(status_code=422, detail=str(e))
    cfgio.save(new)
    out = _name_view(new)
    # Best-effort live update; if the daemon is down it reads the saved name
    # on its next start, so the save above is what counts.
    try:
        out["live"] = bool(_rpc({"cmd": "set_name", "name": new.messaging_name}).get("ok"))
    except HTTPException:
        out["live"] = False
    return out


@router.get("/messages")
def messages(since: float = 0.0) -> dict:
    return _rpc({"cmd": "history", "since": since})


@router.post("/messages")
def send(body: SendBody) -> dict:
    res = _rpc({"cmd": "send", "text": body.text})
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", "send failed"))
    return res


# ── Reticulum/LXMF direct-message lane ───────────────────────────
# Per-contact DMs over LXMF (via rnsd), distinct from the WiFi/LoRa broadcast
# log above. Contacts are explicit now (no custom announce): import a peer's
# card over the mesh / as a link / via QR, or let an inbound message auto-add
# the sender. The daemon owns the lane + stores; these just relay control
# commands. All return cleanly (empty lists / disabled flags) when the lane is
# off, so the UI can render without special-casing.
@router.get("/rns/status")
def rns_status() -> dict:
    return _rpc({"cmd": "status"}).get("rns", {"enabled": False})


@router.get("/rns/contacts")
def rns_contacts() -> dict:
    """Imported/known contacts (replaces the old announce-discovered peers)."""
    return _rpc({"cmd": "rns_contacts"})


@router.post("/rns/contacts")
def rns_import(body: RnsImportBody) -> dict:
    """Add a contact by bare lxmf.delivery hash (the normal case; keyless and
    out-of-band — transmits nothing), or from a mesh-pulled card dict."""
    res = _rpc({"cmd": "rns_import", "card": body.card, "dest": body.dest,
                "name": body.name, "source": body.source})
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", "import failed"))
    return res


@router.get("/rns/mesh-peers")
def rns_mesh_peers() -> dict:
    """Nucleus nodes reachable over the WiFi mesh, each with its contact card.

    Mirrors the Meshtastic one-click-join discovery: find neighbours from Babel,
    pull each one's ``/rns/card`` over HTTP, and return the verifiable cards so
    the UI can offer a one-tap "Add". Nodes that don't answer / have the lane off
    are simply omitted. No card is trusted here — import verifies address↔key.
    """
    from .. import mesh_peers
    out = []
    for ip in mesh_peers.babel_peer_ips():
        data = mesh_peers.fetch_peer_json(ip, "/api/v1/messaging/rns/card")
        card = (data or {}).get("card")
        if card:
            out.append({"ip": ip, "card": card})
    return {"ok": True, "peers": out}


@router.patch("/rns/contacts/{dest}")
def rns_set_name(dest: str, body: RnsNameBody) -> dict:
    """Set (or clear) a contact's local nickname. Transmits nothing."""
    res = _rpc({"cmd": "rns_set_name", "dest": dest, "name": body.name})
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", "rename failed"))
    return res


@router.delete("/rns/contacts/{dest}")
def rns_remove(dest: str) -> dict:
    res = _rpc({"cmd": "rns_remove", "dest": dest})
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", "remove failed"))
    return res


@router.get("/rns/card")
def rns_card() -> dict:
    """This node's contact card (hash+key+name) for neighbouring Nucleus nodes to
    pull over the mesh. Not a shareable off-node format — share the plain
    destination hash from ``/rns/status`` instead."""
    return _rpc({"cmd": "rns_card"})


@router.post("/rns/announce")
def rns_announce() -> dict:
    """Emit this node's lxmf.delivery announce once (operator-triggered)."""
    res = _rpc({"cmd": "rns_announce"})
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", "announce failed"))
    return res


@router.post("/rns/announce/{iface}")
def rns_announce_on(iface: str) -> dict:
    """Announce once, then also over one access_point radio (rnode | modem73).

    Those radios never carry automatic announces; this is the only way ours
    goes out on them.
    """
    # Lane sleeps ~1 s for rnsd to store the announce before the radio send.
    res = _rpc({"cmd": "rns_announce_on", "iface": iface}, timeout=8.0)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", "announce failed"))
    return res


@router.get("/rns/contacts/{dest}/path")
def rns_path(dest: str) -> dict:
    """Read-only path-table state for a contact (known/hops/interface).

    Reads rnsd's local path table only — emits no radio traffic. Pair ``known``
    with the contact's last_seen for path age in the UI.
    """
    return _rpc({"cmd": "rns_path", "dest": dest})


@router.post("/rns/contacts/{dest}/path")
def rns_request_path(dest: str) -> dict:
    """Operator-triggered: emit ONE path request for a contact.

    The only thing that makes a contact reachable with announces off. Sends a
    single path request over every RNS interface; does not retry.
    """
    # The daemon drops the stale path, waits 2 s for rnsd to cull it, then
    # requests — so this call blocks longer than the default timeout.
    res = _rpc({"cmd": "rns_request_path", "dest": dest}, timeout=8.0)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", "path request failed"))
    return res


@router.get("/rns/heard")
def rns_heard() -> dict:
    """lxmf.delivery announces heard on-air (receive-only discovery aid).

    In-memory, cleared on daemon restart. Each entry: lxmf_hash, announced_name,
    pubkey, first_heard, last_heard, count. The operator can promote one to a
    contact or dismiss it — neither transmits anything.
    """
    return _rpc({"cmd": "rns_heard"})


@router.post("/rns/heard/{dest}/add")
def rns_heard_add(dest: str) -> dict:
    """Promote a heard announce to a contact (keyed when the key was recovered)."""
    res = _rpc({"cmd": "rns_heard_add", "dest": dest})
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", "add failed"))
    return res


@router.delete("/rns/heard/{dest}")
def rns_heard_delete(dest: str) -> dict:
    """Dismiss a heard announce from the buffer."""
    return _rpc({"cmd": "rns_heard_delete", "dest": dest})


@router.get("/rns/latest")
def rns_latest() -> dict:
    """Newest message per peer: ``{"ok":true,"latest":{<hash>: msg}}``."""
    return _rpc({"cmd": "rns_latest"})


@router.get("/rns/messages")
def rns_messages(peer: str | None = None, since: float = 0.0, limit: int = 0) -> dict:
    """Newest DMs, oldest first. ``limit`` 0 = as many as fit in one reply."""
    return _rpc({"cmd": "rns_history", "peer": peer, "since": since, "limit": limit})


@router.delete("/rns/messages")
def rns_clear(peer: str) -> dict:
    """Clear one peer's chat log (contact is kept). Transmits nothing."""
    res = _rpc({"cmd": "rns_clear", "dest": peer})
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", "clear failed"))
    return res


@router.post("/rns/messages")
def rns_send(body: RnsSendBody) -> dict:
    # The daemon may wait up to rns_lane.LOCAL_PATH_WAIT_SECS (3 s) for rnsd to
    # hand its path to the lane, so allow longer than the default timeout.
    res = _rpc({"cmd": "rns_send", "dest": body.dest, "text": body.text}, timeout=6.0)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", "send failed"))
    return res


# How often we re-subscribe to the daemon (must stay under its SUB_TTL of 20s).
RESUBSCRIBE_SECS = 10.0


@router.websocket("/ws")
async def messages_ws(ws: WebSocket) -> None:
    """Live message push.

    Bridges the daemon's UDP push (see MessagingService._notify) to a browser
    WebSocket. We bind a UDP socket, subscribe to the daemon, forward its
    ``{"event":"message",...}`` (broadcast) and ``{"event":"rns_message",...}``
    (Reticulum DM) datagrams, and re-subscribe periodically so the daemon
    keeps us in its subscriber set. On connect we also send the current history
    so the client can render immediately without a separate poll.
    """
    await ws.accept()
    loop = asyncio.get_event_loop()

    sub = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sub.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sub.bind(("127.0.0.1", 0))          # ephemeral local port; daemon replies here
    sub.settimeout(0.0)                 # non-blocking; we await readability

    def _do_subscribe() -> None:
        try:
            sub.sendto(json.dumps({"cmd": "subscribe"}).encode("utf-8"), CONTROL_ADDR)
        except OSError:
            pass

    try:
        _do_subscribe()
        # Prime the client with existing history.
        try:
            hist = _rpc({"cmd": "history", "since": 0.0})
            await ws.send_text(json.dumps({"event": "history",
                                           "messages": hist.get("messages", [])}))
        except HTTPException:
            await ws.send_text(json.dumps({"event": "history", "messages": []}))

        last_sub = loop.time()
        while True:
            if loop.time() - last_sub >= RESUBSCRIBE_SECS:
                _do_subscribe()
                last_sub = loop.time()
            try:
                data = await asyncio.wait_for(loop.sock_recv(sub, 65535), timeout=1.0)
            except asyncio.TimeoutError:
                continue
            try:
                obj = json.loads(data.decode("utf-8"))
            except Exception:
                continue
            if obj.get("event") in ("message", "rns_message"):
                await ws.send_text(json.dumps(obj))
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        sub.close()
