# Text Messaging — one store, two parallel transports

Text messaging on a Nucleus node delivers over **two independent transports in
parallel**, both landing in a **single message store** that the web UI reads:

```
WiFi UDP mcast ─┐
                ├─► MessageStore (dedupe) ─► /api/v1/messaging ─► chat page
LoRa (portnum 1)┘         ▲
 via cot_bridge relay     │
                          └─ send(text): fan out to BOTH transports
```

## Transports

- **WiFi** — UDP multicast on the wlan1 802.11s mesh and, when enabled and
  available, the halow0 mesh (default `239.10.10.60:17020`). Fast, free,
  multi-hop via the smcroute mesh relay. Wire frame is a tiny JSON line `{sender,text,ts}`; only
  Nucleus nodes speak it.
- **LoRa** — **standard Meshtastic `TEXT_MESSAGE_APP` (portnum 1)** on the
  primary channel, relayed through the CoT bridge (which owns the radio). Because
  it is ordinary Meshtastic text with **no custom header**, plain Meshtastic
  radios/phones on the same channel interoperate: they see Nucleus messages and
  their messages appear in the Nucleus chat. Only **plain primary-channel
  broadcasts** are relayed in; DMs, secondary channels and emoji reactions go
  only to the [Meshtastic client](meshtastic.md#meshtastic-client).

## History

The WiFi+LoRa log is saved to `/run/nucleus-messaging/messages.jsonl` (RAM): it
survives a service restart but is **cleared on every boot**.

## Single store + de-duplication

Every inbound message — from either transport, including Meshtastic-only radios —
is ingested into one `MessageStore`. The WiFi and LoRa copies of the same
utterance collapse into **one entry** tagged with both transports. Since the LoRa
copy carries no id (interop constraint), messages are matched by
`(sender, text)` within `dedupe_window_secs` (default 60s). The UI shows a
per-message badge of the transport(s) that delivered it (`wifi`, `lora`, or
`wifi+lora`).

## Components

- `nucleusd/messaging/store.py` — pure, unit-tested store + dedupe.
- `nucleusd/messaging/service.py` — daemon (`nucleus-messaging.service`): both
  transports + a UDP control socket (127.0.0.1:5562).
- `nucleusd/messaging/router.py` — FastAPI layer at `/api/v1/messaging`.
- Web: no broadcast page (removed — Meshtastic and Reticulum pages cover chat);
  the broadcast store remains reachable via `/api/v1/messaging/messages`.
- CoT bridge text relay: localhost UDP 5560 (TX) / 5561 (RX).

## Third lane — Reticulum/LXMF direct messages

Unlike WiFi and LoRa, which broadcast into the one deduped store, the Reticulum
lane sends **addressed, one-to-one** LXMF messages to a specific node, so it has
its own **per-peer conversation store** (`rns_store.ConversationStore`,
persisted to `/var/lib/nucleus/rns_messages.jsonl`) rather than the shared log.
It is enabled by default (`messaging.rns.enabled`); the RNS/LXMF libraries
(~27 MB) are imported only when it is on.

```
  address / mesh card / heard ─► ContactStore ─► Identity.remember (RNS)
rnsd (shared instance) ◄──── lxmf.delivery  ───────► ConversationStore ─► /api/v1/messaging/rns/*
   ▲ client, not a 2nd stack        (LXMRouter)              ▲
   └─ RnsLane attaches as a client of the already-running rnsd
```

- **Identity** — one NODE identity at `/var/lib/nucleus/rns/identity` (created
  once, 0600, survives redeploys). Not tied to any phone/user. The lxmf.delivery
  destination and this node's shareable contact card derive from it.
- **Contacts are identified by their lxmf.delivery destination hash** — the
  standard Reticulum/LXMF address (32 hex chars). There is no `nucleus.node`
  announce and no custom share format. The usual add is by hash alone
  (`ContactStore.add_hash`, `proto.valid_lxmf_hash`): keyless, out-of-band, and
  it transmits nothing. The address derivation (`lxmf_delivery_hash`) reproduces
  `RNS.Destination.hash(identity,"lxmf","delivery")` purely and is pinned to the
  real library by a fixture test.
- **A key makes a contact messageable.** It is learned three ways, all local
  reads that persist via `ContactStore.set_key`: pulled over the mesh (card), or
  recalled from RNS after an operator **req path** (`RnsLane.recall_contact`
  reads `Identity.recall` + the announce's display name), or captured from a
  signed inbound message. On start the lane calls `RNS.Identity.remember(pubkey)`
  for every keyed contact so `recall()` returns a usable identity. The only thing
  ever announced is the standard `lxmf.delivery` destination: on a timer by
  default (`announce_mode: auto`), or only when the operator presses **ANNOUNCE**
  (`manual`). Never on the RNode or modem73 radios unless announced over them.
- **Mesh discovery (Nucleus-only convenience)** reuses `nucleusd.mesh_peers`
  (Babel next-hops + per-peer HTTP), the same path as Meshtastic channel sharing:
  `GET /rns/mesh-peers` pulls each neighbour's `/rns/card` (`{v,name,id,lxmf_hash,
  pubkey}`) and `verify_card` recomputes `lxmf_hash` from `pubkey`, rejecting any
  mismatch. This card is an internal HTTP payload, never a shareable off-node
  format.
- **Naming.** A contact carries a local `name` (nickname, operator-set via
  `set_name`, always wins for display) and an `announced_name` (the peer's LXMF
  display name, network-sourced). `display_name()` resolves nickname → announced
  → short hash.
- **Heard announces** are listed on the Add Contact page (in memory only) and can be
  saved as contacts, keyed if the key was recovered. Hearing one never adds a contact by itself.
- **Unknown senders are auto-added** as contacts (`ContactStore.add_inbound`).
  The sender's public key is captured from the message/`Identity.recall` when
  available (reply-ready), else the contact is keyless until the key is learned.
- **Never a second stack** — `RnsLane.start()` first probes rnsd
  (`nucleusd.reticulum._rpc`) and only calls `RNS.Reticulum()` once rnsd answers,
  then with `require_shared_instance=True`. If rnsd is down the lane defers and
  retries every 30 s; the WiFi/LoRa lanes are unaffected.
- **Components:** `rns_proto.py` (pure card wire format + address derivation,
  unit-tested off-box), `rns_contacts.py` (persistent `ContactStore`),
  `rns_lane.py` (live RNS/LXMF wiring), `rns_store.py` (per-peer message store),
  `mesh_peers.py` (shared Babel/HTTP discovery).
- **API:** `/api/v1/messaging/rns/...` (contacts, heard announces, paths, announces,
  messages); see [API.md](../API.md). Live inbound DMs push
  over the existing WS as `{"event":"rns_message"}`.

## Config (`/etc/nucleus/config.yaml`, `messaging:` section)

`enabled`, `wifi_group`, `wifi_port`, `lora`, `dedupe_window_secs`,
`history_limit`, `display_name`, `rns:` (`enabled`, `announce_mode` [`manual`/`auto`],
`announce_interval_secs`, `propagation_node`), and `atak_notify:` (`enabled`,
`link_loss`, `link_ifaces`, `link_hold_secs`, `rns_message`,
`device_stale_secs`). Validated by `nucleusd.schema.MessagingConfig` /
`RnsMessagingConfig` / `AtakNotifyConfig`.

## ATAK node notifications

`atak_notify.py` sends node events to the ATAK device on this node's br-lan as
a direct GeoChat from `NUCLEUS-<id>` (callsign `<id:04d> Nucleus notifications`): mesh neighbour
link lost/restored, and inbound Reticulum message (sender name only, never the
text). Unicast only to the device's advertised endpoint; dropped (and counted)
when no device is known. Details: [atak-node-notifications.md](../atak-node-notifications.md).

## Limitations

- No delivery receipts/threading beyond stock Meshtastic.
- Messages from Meshtastic-only radios arrive via LoRa only (never on the WiFi
  lane), so nucleus nodes out of RF range won't see them.
- Reticulum lane: direct messages only (no group chat). You can only message a
  saved contact whose key is known. A send never requests a path from the network:
  with no known path it is refused until the operator presses **REQ PATH**. An LXMF propagation node
  (store-and-forward for offline peers) is opt-in
  (`messaging.rns.propagation_node`) and costs extra memory/disk.
