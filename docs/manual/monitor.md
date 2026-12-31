# Monitor page (MESH CONNECTIONS)

Who is linked to whom, and who this node can currently reach. A diagram of the
whole mesh, then three tables (four when a HaLow radio is
plugged in), auto-refreshed every 5s. Interface addresses live on the
[Radios and Interfaces](radios.md) page.

## Quick help

Who this node can reach right now. Refreshes every 5 s.

- **Diagram** — every link in the mesh. Line style = radio, thickness and colour = quality; weak links show their bars. Tap a node to list its links.
- **Wifi / HaLow mesh peers** — nodes heard directly over that radio. **Link** = share of recent routing hellos received (100% is best). **Signal** in dBm (closer to 0 is stronger).
- **Mesh routes** — every reachable node. **Via** `direct` or the relaying node. **Cost** 1.0 = perfect direct link; each extra hop adds about 1.0.
- **Meshtastic Nodes** — LoRa nodes heard in the last 15 min.
- Empty tables with an amber alert = a radio is switched off. Use **OPEN RADIOS AND INTERFACES**.
- **LINK TEST** runs ping / throughput / traceroute to one peer.

## Diagram

This node is on top. Each reachable node is asked for its own list of links every
15 s while the page is open, so links between other nodes are shown too. Quality
is the same scale as the [home screen](home.md#nodes) bars; if the two ends of a
link report different costs, the worse one counts.

Tap a node, or press ENTER on the first row to step through them: its links are
listed under the diagram with quality and Babel cost, the other links are dimmed.

| Node box | Meaning |
|----------|---------|
| Thick border | This node |
| Solid border | Reachable |
| Dashed, `no answer` | Reachable or reported by others, but did not send its list. Only links that other nodes report are shown. |
| Dashed, no text | Heard over LoRa only; dotted line to this node. Its other links are not known. |
| Red, struck through | Lost less than 15 min ago |

From 9 nodes on the boxes are smaller and show only the number; tap one for the
rest.

## Radio-off alerts

A radio that has been deliberately switched off looks exactly like a broken
mesh from this page (empty tables). So when a radio is off, amber alerts are
shown at the top of the page, followed by a selectable
**» OPEN RADIOS AND INTERFACES** link to the [Radios and Interfaces](radios.md) page where it is
switched back on:

| Alert | Shown when |
|-------|------------|
| Wi-Fi mesh radio is OFF | `mesh.enabled` is `false` (Radios page switch off). |
| Wi-Fi mesh is enabled but the wlan1 radio is still switched off | Config says on, but the live radio disagrees (`radios.mesh.rf_mismatch`) — apply the config or reboot. |
| Meshtastic is receive-only | `meshtastic.tx_enabled` is `false` — LoRa nodes are still heard, but this node does not transmit. |
| HaLow radio is plugged in but turned off | The HaLow radio is present but `halow.enabled` is `false`. |

The access point is not listed: it is live-only and always returns at boot. If
the radio state can't be read, no alert is shown (no false alarms). The header's
`mesh` indicator also reads **`RF OFF`** (amber) instead of `DOWN` while the
Wi-Fi mesh is switched off.

## Wifi mesh peers / HaLow mesh peers

Direct radio-link peers, **one table per radio**: a node is listed under a
radio only if it is linked over that radio itself (Babel neighbour on the
interface + the radio's `iw station dump`). A node linked over both radios
appears in both tables; a HaLow link never shows as a Wi-Fi peer and vice versa.
Babel's route selection does not affect these tables.

The HaLow table is shown **only when a HaLow (802.11ah) radio is plugged in**
(the `halow0` interface is present). If the Wi-Fi mesh is switched off, the
Wi-Fi table is replaced by "Wi-Fi mesh is turned off" (see Radio-off alerts).

| Column | Meaning |
|--------|---------|
| Node | The peer's mesh IPv4 (10.20.1.\<id\>) when Babel has resolved it, otherwise the peer's radio MAC. |
| Link | Share of this neighbour's last 16 Babel hellos received on that interface (Babel's `reach` history). Hellos are sent every 4 s, so it covers roughly the last 64 s. A routing-message loss rate, not a radio measurement. `—` before Babel forms the adjacency. |
| Signal | Average received signal in dBm from the radio (`iw`), or `—`. |
| Seen | Time since the last frame from this peer (from the radio's inactivity timer). |

Empty means the radio sees no other node. HaLow channel/bandwidth and on/off
live on the [HaLow](halow.md) page (the `HALOW` menu entry, also shown
only when the radio is plugged in).

## Mesh routes

Every node this node can reach (direct or multi-hop), over whichever link
Babel selected. A node that is lost keeps its row for 15 min, with `—` for Via,
Iface and Cost. Only Babel-selected (installed) routes to node br-lan /24
prefixes are shown; backup routes and gateway/self prefixes are omitted.

| Column | Meaning |
|--------|---------|
| Node | Mesh IPv4 of the node (10.20.1.\<id\>). |
| Via | `direct` if it is a 1-hop neighbour, otherwise the mesh IPv4 of the next hop used to reach it. |
| Iface | Interface the route is installed on (`wlan1`, `halow0` or `eth0`). |
| Cost | Path cost, normalized so a perfect direct link = 1.0. Each additional perfect hop adds 1.0 (perfect 1-hop path = 2.0). Any excess above the whole number is packet loss on the path. Derived from Babel's route metric (raw metric / 256). |
| Seen | Reachable node: time since the last radio frame from the next hop, or `—` where there is no radio (eth0). Lost node (amber): time since it was last reachable. |

Notes:
- Cost reflects link quality, not a true hop count — Babel does not report hop count, only cumulative metric. A lossy link inflates the cost above the ideal whole number.

## Meshtastic Nodes

Meshtastic nodes heard over RF, from the CoT bridge. If cot-bridge is not
running, LoRa visibility is unavailable. Nodes not heard in the last 15 min are
dropped. When Meshtastic is receive-only, a note under the table says so.

| Column | Meaning |
|--------|---------|
| Node | Long name, else short name, else node id. |
| Heard | Time since last heard (green if within 5 min, else amber). |
| SNR | Signal-to-noise ratio of the last packet, or `—`. |
| Hops | Hops away, or `—`. |


## Link test

**» LINK TEST (ping / throughput)** at the bottom of the page opens on-demand
tests to one peer. Nothing runs until a test button is pressed; the last result
stays on the page.

| Link | Target | Tests |
|------|--------|-------|
| `wifi` | Mesh node (from the tables above) | **PING** (5 ICMP packets over wlan1), **THROUGHPUT SEND** / **RECEIVE** (5 s iperf3, this node → peer / peer → this node). |
| `halow` | Mesh node | Same tests over halow0 (10.30.1.\<id\>). Fails with "No such device" if this node has no HaLow radio. |
| `lora` | Meshtastic node | **TRACEROUTE**: hops, per-hop SNR and round-trip time. The reply can take tens of seconds; the page updates when it arrives. |
| `reticulum` | Reticulum contact | **PROBE**: 3 `rnprobe` packets. Shows loss, average RTT, hops, the interface Reticulum used (RNode LoRa, mesh, eth0) and, over the RNode, RSSI/SNR/link quality. Up to ~40 s. |

Notes:
- Both ends of a Wi-Fi/HaLow test are bound to that radio, so the result is for
  that radio even if Babel routes the node over the other one.
- iperf3 is not a service. For each throughput test this node asks the peer to
  start a one-shot iperf3 server that exits after the test (or after 20 s if the
  test never connects). The peer must be on a version with link tests, otherwise
  the result says "does not support link tests (update it)".
- One test at a time per node. Throughput tests saturate the radio for 5 s, which
  delays voice and other mesh traffic in the meantime.
- Reticulum picks its own path: if the peer is also reachable over eth0 or the
  mesh, the probe reports that interface rather than the RNode.
