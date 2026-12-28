"""Regression: /api/v1/messaging/ws must relay Reticulum DMs, not only broadcast.

The bridge forwarded only ``message`` events and dropped the daemon's
``rns_message`` pushes, so an open conversation updated only by polling. A fake
daemon (real UDP socket, real frame format) stands in for nucleus-messaging.
"""

import json
import socket
import threading

from fastapi import FastAPI
from fastapi.testclient import TestClient

from nucleusd.messaging import router as mr

# Frame format of MessagingService._notify_rns.
DM = {"event": "rns_message", "message": {
    "peer": "fa65075c2a28f00976d5542e7c87ebfa", "text": "test",
    "ts": 1797702761.6735163, "direction": "in", "state": "", "msg_id": None}}
BROADCAST = {"event": "message", "message": {
    "id": "abc", "sender": "0043-nucleus", "text": "move to OP", "ts": 1000.0}}
UNKNOWN = {"event": "something_else"}


def test_ws_relays_reticulum_dms(monkeypatch):
    daemon = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    daemon.bind(("127.0.0.1", 0))
    daemon.settimeout(5.0)
    monkeypatch.setattr(mr, "CONTROL_ADDR", daemon.getsockname())

    def serve():
        sub = None
        try:
            while True:
                data, addr = daemon.recvfrom(65535)
                cmd = json.loads(data)["cmd"]
                if cmd == "subscribe":
                    sub = addr
                elif cmd == "history":
                    daemon.sendto(json.dumps({"ok": True, "messages": []}).encode(), addr)
                    for frame in (UNKNOWN, DM, BROADCAST):
                        daemon.sendto(json.dumps(frame).encode(), sub)
                    return
        except OSError:
            return

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    app = FastAPI()
    app.include_router(mr.router)
    try:
        with TestClient(app).websocket_connect("/api/v1/messaging/ws") as ws:
            assert ws.receive_json() == {"event": "history", "messages": []}
            # Unknown events are still dropped; the DM is the next frame.
            assert ws.receive_json() == DM
            assert ws.receive_json() == BROADCAST
    finally:
        t.join(5)
        daemon.close()
