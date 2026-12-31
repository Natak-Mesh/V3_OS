# Home screen

The first screen: who is connected, and your conversations with them.
Everything else (voice, radios, configuration, update) is behind **» MENU**.
Refreshes every 5 s; Reticulum messages appear at once.

## Quick help

- **Nodes** — one row per node, with the links it is reachable on: `WIFI`, `HALOW`, `ETH`, `LORA`. `via 0056` = relayed by that node.
- **Bars** — how much gets through on that radio link, both ways. 4 = good, 1 = barely working.
- **LOST 3m** — gone on every link; the time counts up. The row goes away after 15 min.
- Tap a node to choose **MESHTASTIC** or **RETICULUM**. The line under each says whether it can be reached now. Tap the node again, any empty spot, or **BACK** to close it. An empty spot also removes the highlight.
- **RETICULUM: ADD** saves the node as a contact and opens the chat.
- **Messages** — one line per conversation with its last message, newest first. `MT` = Meshtastic, `RNS` = Reticulum. Tap a line to open it; your reply uses the same system.
- **ALL** — everyone on the Meshtastic primary channel. Tap it to message all.
- **● 2** under the time = 2 unread. **FAILED** = your last message was not delivered.
- **MENU** — voice, radios, configuration, update, node settings.

## Nodes

Wi-Fi, HaLow and eth0 links come from Babel; `LORA` means the node's Meshtastic
radio was heard in the last 15 min. A node is `LOST` when Babel has no route to
it and LoRa has not heard it since. Babel takes about a minute to notice a dead
node.

The bars come from Babel's link cost, which counts packet loss in both
directions (256 = none lost; about 256 / cost gets through):

| Bars | Cost | Getting through |
|------|------|-----------------|
| 4 | up to 320 | 80 % or more |
| 3 | up to 512 | 50 % or more |
| 2 | up to 1024 | 25 % or more |
| 1 | above 1024 | less than 25 % |

Babel weighs the last few routing packets (one every 4 s) most, so the bars react
within seconds and move around: a single missed packet takes a perfect link to 3
bars for a moment. Judge a link by what it shows over half a minute.

They measure loss of small routing packets, not speed: use LINK TEST for that.
`ETH` has no loss measurement (up or down only) and Babel doesn't run over LoRa,
so neither shows bars. A relayed node shows `via` instead.

Nucleus nodes are labelled with their node number, plus the radio's name if it
was renamed. Each node is asked for its Meshtastic radio id over the mesh, so a
renamed radio stays on its node's row. Until a node has answered (it is reachable
over LoRa only, or this node just restarted) the default name `NNNN-nucleus` is
used instead, so a renamed radio can show as its own row. Plain Meshtastic radios
are listed by name. Ignored radios are hidden unless the node is also on the mesh.

## Messages

The 6 newest conversations are listed, plus `ALL` and any older one with unread
messages. A node you talk to on both systems has two lines, one `MT` and one
`RNS`. Other Meshtastic channels show as `#name`. For older conversations use
MENU › MESHTASTIC › CHATS or MENU › RETICULUM.

Meshtastic history is cleared on every boot; Reticulum history is kept.
Meshtastic read marks are stored on the node, Reticulum read marks in the browser.
Looking at this screen does not mark anything read; opening the chat does.

## Alerts

Shown above the nodes: a radio that is switched off (see [Monitor](monitor.md)),
Meshtastic or Reticulum messaging not running, or no connection to this node. In
that last case the screen keeps the last data and says how old it is.
