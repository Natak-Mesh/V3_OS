# Nucleus V3 OS

A clean re-implementation of the Nucleus mesh-node OS. Design goal: a **single,
validated source of truth** for node configuration, driving every generated
system file, exposed through one API that serves both the self-hosted web UI and
any external app.

Target: Raspberry Pi (aarch64), Debian 13 (trixie), headless, 1 GB nodes —
memory is a first-class concern.

**Subsystems:** Wi-Fi 802.11s mesh (babeld L3 routing, smcroute multicast, HWMP
off), Meshtastic LoRa + ATAK CoT bridge, WiFi+LoRa text messaging, mesh PTT
voice, Reticulum (rnsd), nginx-fronted web UI, UFW host firewall. Optional per
node: Wi-Fi HaLow (802.11ah) second mesh on a Morse MM8108 USB radio
([docs/halow.md](docs/halow.md)),
Tailscale, official TAK Server **or** OpenTAKServer (either/or; see §4).

For connection maps and traffic-flow diagrams, see
[Nucleus architecture and data flows](docs/architecture.md).

---

## 1. Core logic — the config pipeline

Everything flows one direction, from one file:

```
/etc/nucleus/config.yaml         <- the ONLY thing an operator edits
        |
        v   (config.py: load + validate)
   schema.py : NucleusConfig     <- pydantic model; also DERIVES values
        |
        v   (render_context)
   apply.py  : Jinja2 templates  <- dumb substitution only
        |
        v   (write-if-changed)
   networkd/*.network, wpa_supplicant-mesh.conf, nucleus-mesh-up.sh,
   nucleus-firewall.sh, babeld.conf, smcroute.conf, hostapd.conf, meshtasticd config.yaml,
   ~natak/.reticulum/config, nucleus-modem73-up.sh (modem73 soundmodem),
   60-nucleus-usb.rules (udev), nginx vhost + htpasswd,
   resolved.conf.d/90-nucleus.conf (node DNS), dnsmasq-nucleus.conf (AP client DNS),
   mdns-alias.env (<serial>.local),
   wpa_supplicant-halow.conf, nucleus-halow-up.sh, nucleus-morse.conf (HaLow)
        |
        v   (restart / enable / reload only what changed)
   networkd, nucleus-mesh, nucleus-firewall, babeld, smcroute, hostapd,
   brlan-setup, meshtasticd, cot-bridge, rnsd, nucleus-modem73, nucleus-halow,
   nucleus-dns, nucleus-mdns-alias, systemd-resolved, udev, nginx
```

**Rules**

- **One contract.** `schema.py` is the only definition of a valid config. The
  API, CLI, renderer and every daemon consume it — no second place for rules or
  defaults to drift.
- **Operators set primitives; the schema derives the rest.** `node.id` is
  parsed from the hostname (`NNNN-nucleus`); from it the schema computes mesh
  IP, br-lan IP, AP SSID and IPv6 link-locals.
- **Templates are dumb.** They only substitute values from `render_context()`.
  All logic and validation live in Python, testable off-box.
- **Idempotent apply.** A file is written only if its content changed; a unit is
  touched only if one of its inputs changed. Optional services (meshtasticd,
  cot-bridge, rnsd, nucleus-modem73, nucleus-halow) are enabled/disabled to
  match config. `nucleusctl apply` first normalizes `config.yaml` so keys added
  by a code update gain their schema defaults.

---

## 2. Components (`nucleusd/`)

| Module | Responsibility |
|--------|----------------|
| `schema.py` | Config contract + derived values, incl. the `USB_DEVICES` registry (recognised USB hardware → `/dev/nucleus/<role>`). Pure — no filesystem/hardware. |
| `config.py` | Load / atomically save / normalize `config.yaml`. The only module that should do config YAML I/O. |
| `apply.py` | Render → diff → restart. `TARGETS` maps each template to its dest + affected units. Shared by API and CLI. |
| `status.py` | Read-only runtime status: interfaces, unit states, Babel neighbours/routes (local-port 33123), HaLow radio-link peers (`halow0` via `iw`/`ip`, joined to Babel), mesh-node last-seen (5 s poll, lost nodes kept 15 min, in memory). |
| `home.py` | Home screen data (`GET /api/v1/home`): one row per node merged from Babel and the LoRa node list, the diagram of their links, plus one line per Meshtastic / Reticulum conversation. Read-only. Learns each node's radio id and contact card over HTTP (cached, in memory). |
| `topology.py` | Mesh diagram data (`GET /api/v1/topology`, and `graph` in `/home`): merges every reachable node's own Babel neighbour list, fetched over HTTP only while someone has the home screen open or calls the endpoint. |
| `api.py` | FastAPI app (`nucleusd`, :8080): REST API + web UI, mounts the routers below. |
| `cli.py` | `nucleusctl` — thin wrapper over the same modules. |
| `meshtastic/` | Radio configurator + router, first-boot radio init, CoT bridge daemon, Meshtastic client (`meshchat.py`: chats/nodes; the bridge stays the radio's only client, chat history in `/run`). |
| `messaging/` | Messaging daemon (WiFi mcast + LoRa → one deduped store, history in `/run`) + router. A separate Reticulum/LXMF direct-message lane (`rns_lane`/`rns_proto`/`rns_store`/`rns_contacts`) attaches to the shared `rnsd` as a client. Contacts are added by LXMF address, from a mesh neighbour's **contact card**, or from a heard announce; announces are automatic by default, except on the RNode and modem73 radios. Also sends node notifications to the local ATAK device (`atak_notify.py`). |
| `voice/` | PTT voice daemon (OpenVLM hardware + browser soft PTT) + router. |
| `rf.py` | Per-radio RF control — the **only** module that touches rfkill/`/sys`. Resolves a phy from its interface, soft-blocks/unblocks it, and enforces persistent RF state at boot (`nucleus-rf.service`). Consumed by `apply.py`, `status.py` and the AP toggle. |
| `tailscale.py`, `tailscale_router.py` | Imperative Tailscale control (see §4). |
| `reticulum.py`, `reticulum_router.py` | Read-only rnsd status via the shared-instance control socket. |
| `modem73/` | modem73 live link tuning: one shared control-port connection (`control.py`, status/config/decoded-frame cache), frames heard incl. CRC failures from `/var/log/modem73.log` (`logtail.py`), sound-card mixer (`mixer.py`), router (`/api/v1/modem73`: test frame, live TX level/gains, save + apply of all modem73 settings for the single web page). |
| `linktest.py`, `linktest_router.py` | On-demand link tests: ping + iperf3 over wlan1/halow0 (peer spawns a one-shot `iperf3 -s -1` per test — no daemon), `rnprobe` over Reticulum. |
| `update.py` | Self-update: version check + launches `nucleus-update.sh`. |
| `manual.py` | Per-page help for the web UI: `## Quick help` (or a named section) from the installed manual copy, via `GET /api/v1/manual/{page}`. |
| `power.py` | Imperative node power control (reboot / power off) via `systemctl`; the router/API only relays to it. |
| `meshtastic/lora_freq.py` | Pure LoRa frequency math — region/preset/channel → slot + band edges (MHz); drives the radio-config page's frequency readout. |
| `portal.py` | Captive portal: remembers the landing-page button a phone tapped (in memory, see §3). |
| `mdns_alias.py` | `nucleus-mdns-alias` daemon: publishes `<serial>.local` through avahi. |
| `templates/` | Jinja2 templates, named after their destination. |
| `web/` | Static UI (`index.html`, `cli.js`/`cli.css` shell, `voice.html`, `portal.html`); talks only to `/api/v1/...`. Opens on the home screen (mesh diagram, conversations, message box); tools and configuration are behind its MENU page. The Reticulum pages (contacts landing, conversation, contact, add contact, my address & announce, radios & status) are in `app.js`. Selectable display theme (classic / htop / day / dark / night) with bundled Terminus and Atkinson Hyperlegible Mono fonts. Each page's `help` key names its manual page for the `?` help panel. |
| `mesh_peers.py` | Shared mesh-neighbour discovery helper: Babel neighbours (monitor on `[::1]:33123`) → per-node HTTP pulls. Used to fetch peers' contact cards for one-tap add. |

Routers are thin HTTP layers: logic stays in the module/daemon they wrap.

**Core endpoints** (`/api/v1`) — full reference in [docs/API.md](docs/API.md):

- `GET /config` — current config + `_derived` (web password redacted)
- `PUT /config` — validate + persist (does **not** apply)
- `POST /apply?dry_run=<bool>` — render, write changed files, restart units
- `GET /status` — interfaces / services / Babel / mesh-node last-seen
- `GET /topology` — every link in the mesh, for API clients
- `GET /home` — connected nodes, their diagram + conversations, for the home screen

`PUT` and `apply` are separate so a client can stage and dry-run first.
Cross-origin browser writes are refused (CSRF guard).

---

## 3. Network stack

Bring-up is split between **declarative** (systemd-networkd) and **imperative**
(rendered shell script) work:

1. **systemd-networkd** — `br-lan` bridge, static addresses on `wlan1`/`br-lan`,
   `eth0` wiring (WAN DHCP client or LAN). networkd owns eth0 alone: once
   `40-eth0.network` exists and systemd-resolved is active, `apply` marks eth0
   unmanaged in NetworkManager and removes NM's netplan eth0 file (two DHCP
   clients on eth0 made the address flap). DNS comes via systemd-resolved.
2. **`nucleus-mesh.service`** runs `nucleus-mesh-up.sh`:
   - `wlan1` into 802.11s mesh mode, SAE/WPA3 join (`wpa_supplicant-mesh.conf`),
   - **HWMP off** (`mesh_fwding=0`) — Babel owns all L3 routing,
   - `mesh_ttl`/`mesh_element_ttl` and RTS threshold.
3. **`nucleus-firewall.service`** runs `nucleus-firewall.sh` — the host firewall,
   **decoupled from the mesh radio** (ordered only after networkd, no wlan1
   dependency) so it applies even when wlan1 is RF-killed:
   - eth0 WAN NAT masquerade (WAN mode; Nucleus nets + multicast exempt),
   - ATAK multicast-TTL bump (nftables, `ip nucleus_mcast`): br-lan ingress, and
     eth0 ingress (TTL=1 only) when `eth0.mcast_mode` is not `off`,
   - mesh relay duplicate filter (nftables, `ip nucleus_relay`),
   - UFW rebuilt every run (`ufw --force reset`, then rules from config;
     `firewall.enabled: false` disables it). Includes the eth0 Reticulum UDP
     ports for wired peering; TAK/OpenTAKServer/MediaMTX ports on eth0 are opened
     only if those are installed (checked at run time). The NAT/mcast-TTL/Tailscale
     nftables rules are untouched. See [Firewall](docs/manual/firewall.md).
4. **babeld** — unicast routes (mesh + br-lan subnets + default route) over
   wlan1, halow0, and eth0 (`eth0.babel`, on for fresh installs, wired cost —
   hard-line node links).
5. **smcroute** — ATAK multicast between `br-lan` and each of `wlan1`,
   `halow0`, `eth0` (`eth0.mcast_mode: br_lan`; default `off`), plus the mesh
   relay: ATAK, PTT voice and messaging groups re-sent on the mesh radio they
   arrived on, so they hop past direct neighbours. Never
   wlan1↔halow0. eth0↔wlan1/halow0 only with `eth0.mcast_mode: mesh_relay`
   (opt-in, one node per eth0 segment, other wired nodes RF-silent; the CoT
   bridge then also sends to LoRa from `eth0.mcast_source_node_ids`' br-lan
   subnets; see [eth0 mesh relay](docs/manual/eth0-mesh-relay.md)).
   babeld/smcroute run whenever any of wlan1 / HaLow / eth0 needs them,
   independent of `mesh.enabled`.
6. **hostapd** — 5 GHz AP on `wlan0`.
7. **brlan-setup** — enslaves `wlan0` into `br-lan` (networkd can't while
   hostapd owns it). `apply` re-runs it whenever networkd or hostapd bounce.
8. **nucleus-halow** (optional) runs `nucleus-halow-up.sh`: brings the Morse
   MM8108 USB radio's `halow0` into an 802.11ah 802.11s mesh (own
   `wpa_supplicant-halow.conf`), joined to Babel. Inert unless the radio is
   present; auto-starts on plug-in. See [docs/halow.md](docs/halow.md).

nginx fronts the UI on :80/:443 (self-signed cert, `<serial>.local` and
`<hostname>.local` via avahi + `nucleus-mdns-alias`). br-lan DHCP hands out the
node as DNS (`nucleus-dns`, dnsmasq DNS-only), which answers both names with no
internet and forwards the rest to `br_lan.dns`. The node itself also resolves
via `br_lan.dns` (global systemd-resolved `DNS=` drop-in), so mesh-only nodes
with eth0 down still have DNS — per-link DNS on DORMANT wlan1 is ignored;
requests over eth0 need HTTP Basic auth, trusted nets (mesh, br-lan, Tailscale,
localhost) don't. Only `10.20.1.0/24` and this node's own br-lan count as mesh and
br-lan: HaLow addresses and other nodes' AP clients also get the login.

**Captive portal** (`ap.portal`, default on): nucleus-dns answers Android's
connectivity-check host with a non-private placeholder (192.0.2.1); the firewall
DNATs br-lan HTTP to it onto nginx's portal port (8081), which 302-redirects to
`/portal`. Android shows "Sign in to network" and opens the landing page
(`web/portal.html`): **Go to Nucleus UI** / **Go to web browser**. Inside
Android's built-in sign-in WebView (no mic) the buttons use a non-http link, so
Android offers "Continue anyway via browser" and the page reopens in the normal
browser. The WebView first records the tapped button (`portal.py`, in memory,
keyed by client IP); the reopened page takes it and goes straight to the target.

### Hard-won lessons (ported from Nucleus_OS — keep them)

- **`mesh_fwding=0` also stops 802.11s relaying multicast**, not just HWMP
  unicast. Multi-hop multicast is therefore smcroute's job: it re-sends each
  group out the mesh radio it arrived on. IP TTL is the hop limit.
- **Never relay without the duplicate filter.** Each re-send is a new 802.11s
  frame, so 802.11s dedup misses it and copies multiply at 3+ nodes. The
  nftables table `ip nucleus_relay` makes each node relay a packet once. Every
  relayed group must be in it, and it must load before smcroute starts.
- **Multicast TTL bump on br-lan ingress.** ATAK sends TTL=1; nftables raises it
  to `mesh.mcast_ttl` on br-lan ingress so it can be forwarded. On eth0 ingress
  only TTL=1 packets are raised (an EUD on the wire); traffic already forwarded
  by a peer node keeps its decremented TTL.

---

## 4. Outside the pipeline (intentional)

- **Tailscale** — needs a login link that connects back to Tailscale's servers,
  and its state lives in tailscaled, not `config.yaml`. Controlled live via
  `tailscale.py` / `/api/v1/tailscale`.
- **Wi-Fi AP on/off (wlan0)** — a deliberately non-persistent radio toggle that
  **always resets to ON at boot** (a lockout-recovery path), so it has no
  `config.yaml` key. Driven live via `rf.py` / `POST /api/v1/rf/ap`. The mesh
  (wlan1) and Meshtastic TX radios, by contrast, *are* in the pipeline
  (`mesh.enabled`, `meshtastic.tx_enabled`). See
  [radios.md](docs/manual/radios.md).
- **Official TAK Server (+ MediaMTX)** — **separate, uncommon install**; most
  nodes never run it, so it's kept out of `install.sh`/`apply`. Provisioned once
  with `sudo nucleus-tak-setup.sh` (needs the tak.gov `.deb`). It still reads
  its inputs from the `tak:` block via `nucleusctl tak-config`. See
  [takserver.md](docs/manual/takserver.md).
- **OpenTAKServer** — either/or alternative to the official server (never
  both); same **separate, uncommon install**. Set `tak.variant: opentakserver`,
  then as `natak` over SSH run the upstream installer
  (`curl -s -L https://i.opentakserver.io/raspberry_pi_installer | bash -`),
  then `sudo nucleus-ots-fixup.sh` — moves OTS nginx ports off 8080/443
  (→ 8082/8444), restores the Nucleus nginx site, stages the truststore for
  the web UI. Re-run the fixup after every OTS upgrade. See
  [opentakserver.md](docs/manual/opentakserver.md).

---

## 5. Repo ↔ live system

The **repo is the source of truth.** `install.sh` (idempotent) syncs it to the
node:

- apt packages, incl. meshtasticd (Meshtastic OBS repo) and Tailscale (its repo)
- modem73 soundmodem: pinned `.deb` from its GitHub releases (checksum verified)
- `system/reticulum/NucleusCtlInterface.py` → `~natak/.reticulum/interfaces/`
  (rnsd plugin for manual announces over the RNode / modem73 radios)
- Python package → `/opt/nucleus/venv`; `nucleusctl` + Reticulum CLIs →
  `/usr/local/bin`
- `docs/manual/*.md` → `/opt/nucleus/manual/` (replaced each run): the web
  UI's per-page help (`?`) shows each page's `## Quick help` section from it
- `system/` → systemd units, NetworkManager conf, sudoers,
  `nucleus-update.sh`, `nucleus-tak-setup.sh`, `nucleus-ots-fixup.sh` (inert
  unless used). The USB udev rule (`60-nucleus-usb.rules`) is **generated** by
  `apply`, not a static file.
- `nucleus-halow-build.sh` → builds + installs the out-of-tree Morse HaLow
  driver (via DKMS) + firmware; a no-op on non-HaLow nodes.
- GPS UART prep (boot config/cmdline)
- `config/config.yaml` → `/etc/nucleus/config.yaml` **only if absent**
- enables services, restarts the app daemons to pick up new code

Generated files are **artifacts** of `nucleusctl apply`, never hand-edited or
git-tracked in place. Workflow: edit repo → `install.sh` → `nucleusctl apply`.
Nodes self-update from the web UI (`nucleus-update.sh`: pull `main` → install →
apply → restart).

---

## 6. Configuration

Edit `/etc/nucleus/config.yaml`, then apply. A fresh node needs **no identity
edits** — `node.id` comes from the hostname (`0009-nucleus` → 9). Mostly just
set passwords:

```yaml
node:
  # id: 9            # optional override
mesh:
  password: "..."    # SAE/WPA3 (>= 8 chars)
ap:
  password: "..."    # AP WPA2
web:
  password: "..."    # eth0 web login — CHANGE the default 52235223
```

Derived from id `9`: mesh IP `10.20.1.9`, br-lan IP `10.20.9.1`, AP SSID
`0009-nucleus-ap`, deterministic IPv6 link-locals.

Other sections: `br_lan`, `eth0`, `meshtastic`, `messaging`, `voice`,
`reticulum`, `web`, `firewall`, `tak`, `halow` (optional 802.11ah USB radio;
inert unless the radio is plugged in — see [docs/halow.md](docs/halow.md)).
Defaults and comments are in
[config/config.yaml](config/config.yaml); per-page detail in the
[manual](docs/manual/README.md).

```bash
sudo nucleusctl validate        # check config.yaml
sudo nucleusctl apply --dry-run # preview changed files + units
sudo nucleusctl apply           # render + restart affected units
nucleusctl status               # live status (JSON)
```

Or the web UI at `http://<hostname>.local` (fallback `http://<node-ip>:8080`) —
same operations, same API.

---

## 7. Directory layout

```
V3_OS/
├── nucleusd/            # Python package (see §2)
│   ├── meshtastic/  messaging/  modem73/  voice/
│   ├── templates/       # Jinja2, named after destination files
│   └── web/             # static UI
├── system/              # static (non-rendered) system files
│   ├── systemd/         # nucleusd, nucleus-mesh, nucleus-firewall, nucleus-rf,
│   │                    # nucleus-halow, brlan-setup, cot-bridge, nucleus-meshtastic-init,
│   │                    # nucleus-messaging, nucleus-voice, rnsd,
│   │                    # nucleus-modem73, nucleus-dns, nucleus-mdns-alias,
│   │                    # takserver.service.d/
│   ├── bin/             # nucleus-update.sh, nucleus-tak-setup.sh,
│   │                    # nucleus-ots-fixup.sh, nucleus-halow-build.sh
│   ├── reticulum/       # rnsd plugin (NucleusCtlInterface.py)
│   └── networkmanager/  sudoers.d/
├── config/config.yaml   # default config, seeded to /etc on install
├── docs/                # API.md, architecture.md, design records, manual/ (operator manual)
├── tests/               # off-box tests
├── install.sh           # idempotent installer
├── pyproject.toml       # package + nucleusctl entry point
└── VERSION              # single version source
```

---

## 8. Development

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
pytest                          # no hardware needed
```

Deploy to a node only with `cd /home/natak/V3_OS && sudo ./install.sh` — the
same path self-update uses. Never `pip install` into `/opt/nucleus/venv`
directly: it skips the manual copy, units and the other syncs above.

