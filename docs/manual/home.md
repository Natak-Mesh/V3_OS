# Home screen

The first screen: who is connected and how well, your conversations, and a message
box. Everything else (voice, radios, configuration, update) is behind **» MENU**.
Refreshes every 5 s; Reticulum messages appear at once.

## Quick help

- **Diagram** — who is linked to whom. `me` = this node. Solid line = good link, dashed = weak, dotted = LoRa only. Tap a node for its radios.
- **Bars** — shown for the selected node: how much gets through on that radio link, both ways. 4 = good, 1 = barely working.
- **Red, struck through** — lost: gone on every link. Tap it to see for how long. It goes away after 15 min.
- **Message box** — the **TO:** line says who gets it. It starts at **ALL**: everyone on the Meshtastic primary channel.
- **Message one node** — tap it, then choose **MESHTASTIC** or **RETICULUM**. The line under each says whether it can be reached now. **BACK TO ALL** (or **ALL**) returns to everyone.
- **REQ PATH** — with Reticulum chosen: asks the network how to reach that node. Use it when RETICULUM says `no path`.
- **RETICULUM: ADD** saves the node as a contact first.
- **NOT SENT** — the message did not go out. The text is kept: press **SEND** again.
- **Messages** — one line per conversation, newest first. `MT` = Meshtastic, `RNS` = Reticulum. Tap a line to read it all and reply.
- **● 2** under the time = 2 unread. **FAILED** = your last message was not delivered.
- **MENU** — voice, radios, configuration, update, node settings.

## Diagram

Tap a node: its links stand out, and the bar under the diagram shows its radios
(`LORA(2m)` = last heard over LoRa 2 min ago), the relay (`via 0056`) or how long it
has been lost. Tap the node again, any empty spot, or press **BACK** to close it.

This node's links are live. Links between other nodes come from those nodes, asked
every 30 s, and appear a second or two after the screen opens. If the two ends of such
a link report different costs, the worse one counts.

Two nodes linked over several radios still get one line, for the best link (lowest
Babel cost). [MESH CONNECTIONS](monitor.md) has the numbers per radio.

| Shown | Meaning |
|-------|---------|
| Solid line | Good link: 3-4 bars, or eth0 |
| Dashed line (amber) | Weak link: 1-2 bars, less than half gets through |
| Dotted line | Heard over LoRa only |
| Grey number | Heard over LoRa only, or it did not send its list of links |
| Red, struck through | Lost less than 15 min ago |
| Thick border | Selected |

From 9 nodes on the text is smaller.

Plain Meshtastic radios are folded into one `+13` entry when there would be more than
about 8 nodes; tap it for the full list. Nucleus nodes and radios with unread messages
are never folded.

## Message box

Each recipient keeps its own unsent text. While a node is selected but no system is
chosen, nothing can be sent, so text for one node can't go to everyone. Leaving the
screen sets the box back to ALL.

**REQ PATH** sends one path request per press, over every Reticulum interface. The box
says when a path is found, or `no path to 0047 yet` after about 30 s. Over slow radios
the answer can come later: the line under RETICULUM changes to `reachable`. A request
drops the old path first, so don't press it when the node is already reachable.

`sent to` means this node accepted the message, not that it was read. For delivery, see
the conversation. `NO ANSWER from this node` means it may or may not have gone out:
look at the list before sending again.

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
so neither shows bars. A relayed node has no bars of its own to this node.

Nucleus nodes are labelled with their node number, plus the radio's name if it
was renamed. Each node is asked for its Meshtastic radio id over the mesh, so a
renamed radio stays on its node. Until a node has answered (it is reachable
over LoRa only, or this node just restarted) the default name `NNNN-nucleus` is
used instead, so a renamed radio can show as its own node. Plain Meshtastic radios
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
