# Nucleus Manual

Operator manual for the Nucleus web UI — one page per UI page (see Pages below).
Each UI page's manual file starts with a `## Quick help` section: that section
is what the web UI's **?** control shows on the page (see The shell).

## Quick help

- Tap a page to open it, or pick it with **▲ / ▼** and press **ENTER**.
- **BACK** (Esc) returns to the previous page.
- **?** (top-right, or h key) shows or hides help for the page you are on.
- The header shows this node, its mesh IP and how many mesh nodes it sees.
- Items with **●** have unread messages.

## Overview

A Nucleus node is a Raspberry Pi radio node. Nodes self-form an off-grid network
and carry text messaging and PTT voice across it, and interoperate with plain
Meshtastic / ATAK radios over LoRa. Operated from any phone/laptop on the node's
AP via this web UI (or the same REST API / `nucleusctl`).

## Architecture

```
 RADIOS                     DAEMONS                        API / UI
 wlan1 802.11s ── mesh ──►  babeld (L3) + smcroute ─┐
   2.4GHz backbone          nucleus-mesh            │
 LoRa (Meshtastic) ──────►  cot-bridge ─────────────┤
   long-range interop       (radio owner, relays)   ├─► nucleusd ─► web UI
 wlan0 AP 5GHz ─┐                                    │   (FastAPI     /api/v1
 eth0 wan/lan  ─┴─ operator access                   │    :8080)      + nginx :80/443
                            nucleus-messaging ───────┤
                            nucleus-voice ───────────┘
```

### Radios

| Radio | Role | Characteristics | UI page |
|-------|------|-----------------|---------|
| wlan1 802.11s (2.4GHz) | Mesh backbone; babeld L3 routing, smcroute multicast, HWMP off | High bandwidth, multi-hop, node-to-node | [Monitor](monitor.md) |
| halow0 802.11ah (optional USB) | Second 802.11s mesh, sub-GHz; same routing | Low bandwidth, long range, node-to-node | [HaLow](halow.md) |
| LoRa (Meshtastic) | Long-range interop; owned by cot-bridge | Low bandwidth, long range, plain-Meshtastic/ATAK compatible | [Meshtastic](meshtastic.md) |
| RNode LoRa / modem73 (optional USB) | Reticulum over LoRa or an analog radio | Very low bandwidth, long range | [Reticulum](reticulum.md), [modem73](modem73.md) |
| wlan0 AP (5GHz) + eth0 | Operator/client access (AP, WAN or LAN) | Local — how operators reach the node | [Config](config.md) |

### Services

| Daemon | Function | UI page | Internals |
|--------|----------|---------|-----------|
| nucleus-mesh / babeld / smcroute | Bring up + route the 802.11s mesh | [Monitor](monitor.md) | README §3 |
| nucleus-halow *(optional)* | Brings up the HaLow mesh when the radio is plugged in | [HaLow](halow.md) | [halow.md](../halow.md) |
| nucleus-firewall | Host firewall, eth0 NAT, multicast TTL and mesh relay filter | — | [firewall.md](firewall.md) |
| rnsd | Reticulum transport node | [Reticulum](reticulum.md) | [reticulum.md](reticulum.md) |
| nucleus-modem73 *(optional)* | Soundmodem for an analog radio (DigiRig) | [modem73](modem73.md) | [modem73.md](modem73.md) |
| nucleus-dns / nucleus-mdns-alias | DNS for AP clients; `<serial>.local` names | — | README §3 |
| cot-bridge | Owns the LoRa radio; ATAK CoT bridge, message + heartbeat relay | [Meshtastic](meshtastic.md) | — |
| nucleus-messaging | Message daemon behind the [Reticulum](reticulum.md) DM pages (and the WiFi mcast + LoRa broadcast store, API only) | [Reticulum](reticulum.md) | [messaging-internals.md](messaging-internals.md) |
| nucleus-voice | UDP-mcast PTT voice; optional LoRa STT/TTS | [Voice](voice.md) | [voice-internals.md](voice-internals.md) |
| nucleusd | Always-on FastAPI: config/apply/status, REST API, serves this UI | — | [API.md](../API.md) |
| takserver *(optional)* | Official TAK Server (tak.gov) + MediaMTX; off by default, provisioned per-node | — | [takserver.md](takserver.md) |
| opentakserver *(optional)* | OpenTAKServer — either/or alternative to takserver; off by default, installed per-node | — | [opentakserver.md](opentakserver.md) |

### Config pipeline

One file drives everything: `config.yaml → schema (derive) → render templates →
write-if-changed → restart affected units`. The web UI, REST API and
`nucleusctl` are the same operations against the same schema. Edit and apply from
[Config](config.md); update code from [Update](update.md). Full
detail in the [README](../../README.md) and [API.md](../API.md).

## The shell

Every page (except the standalone `/voice` handset) runs inside one CLI/TUI
shell served at `/`.

- **Header** (fixed, top) — always shows:
  - `node` — this node's hostname.
  - `ip` — mesh IPv4 on wlan1 (`10.20.1.<id>`).
  - `mesh` — `N connected` (Babel neighbours, green), `0 connected` (amber),
    `RF OFF` (mesh switched off, amber) or `DOWN` (nucleus-mesh not active). Refreshed every 5s.
  - `?` (top-right) — show/hide this page's help (h key): the `## Quick help`
    section of the page's manual file, or a named `##` section for detail
    pages. Served by `GET /api/v1/manual/{page}` from the copy `install.sh`
    puts in `/opt/nucleus/manual/` — the manual is the only source of the
    help text.
- **View** (scrolls) — the current page's content.
- **Control bar** (fixed, bottom), identical on every page:
  - `▲` / `▼` — move the cursor between selectable items (also ↑/↓ keys).
  - `ENTER` — activate the item / enter edit mode (Enter key).
  - `BACK` — go back one page (Esc key).

Links open on the first tap. Action buttons and fields take two (select, then
activate), so a stray tap changes nothing.

Selectable item types: navigation links, action buttons, and editable fields
(text, number stepper, and cycle-through option pickers). Display-only blocks
(tables, hints) are skipped by the cursor.

## Pages

The UI opens on the [Home screen](home.md) (nodes + messages). **» MENU** there
leads to everything else:

| Menu item | Page |
|-----------|------|
| VOICE (PTT) | [Voice](voice.md) |
| MESH CONNECTIONS | [Monitor](monitor.md) |
| MESHTASTIC | [Meshtastic Radio](meshtastic.md) |
| RADIOS AND INTERFACES | [Radios and Interfaces](radios.md) |
| RETICULUM | [Reticulum](reticulum.md); RADIOS & STATUS › MODEM73: [modem73](modem73.md) |
| TAILSCALE (VPN) | [Tailscale](tailscale.md) — live VPN on/off + add/remove/switch tailnets, outside the config pipeline (README §4). |
| RADIO CONFIGURATION | [Config](config.md) |
| HALOW *(only when a HaLow USB radio is plugged in)* | [HaLow](halow.md) |
| TAK SERVER *(optional)* | [TAK Server](takserver.md) |
| OPENTAKSERVER *(optional)* | [OpenTAKServer](opentakserver.md#web-ui-page) |
| SYSTEM UPDATE | [Update](update.md) |
| NODE SETTINGS | [Node settings](power.md) — display theme, reboot, power off |

The TAK entries appear only when that server is installed (one or the other).

Node-wide reference (not web UI pages): [Firewall](firewall.md) — the host
firewall (UFW), driven from `config.yaml`; [eth0 mesh relay](eth0-mesh-relay.md) —
ATAK multicast from an RF-silent node over a fiber/copper eth0 link onto the
radio meshes + LoRa via a relay node; [USB devices](usb-devices.md) —
recognised USB hardware and the stable `/dev/nucleus/<role>` links.

For subsystem internals see [messaging-internals.md](messaging-internals.md), [voice-internals.md](voice-internals.md)
and [API.md](../API.md). Reticulum transport and client-device setup:
[reticulum.md](reticulum.md).
