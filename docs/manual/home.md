# Home screen

The first screen: who is connected and how well, and who sent you a message.
Everything else (voice, radios, configuration, update) is behind **» MENU**.
Refreshes every 5 s; Reticulum messages appear at once.

## Quick help

- **Diagram** — who is linked to whom. `me` = this node. Solid line = good link, dashed = weak, dotted = LoRa only. Tap a node for its radios.
- **Bars** — shown for the selected node: how much gets through on that radio link, both ways. 4 = good, 1 = barely working.
- **Red, struck through** — lost: gone on every link. Tap it to see for how long. It goes away after 15 min.
- **Dot under a node** — it sent you a direct message you have not read. Tap the node: the button with **●** is the system it came in on. Press that button to read it and reply.
- **GROUP CHANNEL (MT)** — opens the group chat: everyone on the Meshtastic primary channel. Read and write there; **BACK** returns here. **● 2** = 2 unread.
- **Message one node** — tap it, then press **MESHTASTIC** or **RETICULUM** to open that conversation. The line under each says whether it can be reached now. **BACK** returns here.
- **RETICULUM: ADD** saves the node as a contact first.
- **no path** under RETICULUM — open the conversation and press **REQ PATH**.
- **A message line above MENU** — an unread message with no node to put a dot under: another channel, or a node no longer in the diagram. `MT` = Meshtastic, `RNS` = Reticulum. Tap it to read and reply.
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
| Dot under the node | Unread direct message from it |

The diagram fills the free height of the screen. From 9 nodes on the text is smaller.

Plain Meshtastic radios are folded into one `+13` entry when there would be more than
about 8 nodes; tap it for the full list. Nucleus nodes and radios with unread messages
are never folded.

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

Direct messages are shown in the diagram, as a dot under the node. Opening the
conversation with the button marked **●** clears it.

Group messages are behind the **GROUP CHANNEL (MT)** bar.

Other Meshtastic channels (`#name`) and direct messages from nodes that are not in the
diagram get a line above MENU while they are unread; `● 2` under the time = 2 unread.
For conversations you have already read use MENU › MESHTASTIC › CHATS or
MENU › RETICULUM.

Meshtastic history is cleared on every boot; Reticulum history is kept.
Meshtastic read marks are stored on the node, Reticulum read marks in the browser.
Looking at this screen does not mark anything read; opening the chat does.

## Alerts

Shown above the nodes: a radio that is switched off (see [Monitor](monitor.md)),
Meshtastic or Reticulum messaging not running, or no connection to this node. In
that last case the screen keeps the last data and says how old it is.
