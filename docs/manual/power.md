# Node settings page (NODE SETTINGS)

Display theme, and reboot / power off. Both power actions hit the node
immediately and take its mesh links down with it.

## Quick help

Display theme and power control.

- **Theme** — colour scheme for this browser only. **Night** = red on black for dark use.
- **Reboot** — restarts the node; the UI returns when it is back.
- **Power off** — shuts down. Needs someone at the node to turn it back on.

## Theme

Saved in this browser only; it does not touch the node's config.

| Theme | Look |
|-------|------|
| classic | Neon green terminal. |
| htop | Muted ANSI colours, Terminus console font. |
| day | Dark on light, for sunlight. |
| dark | Low-glare grey. |
| night | Red on black; turn the screen brightness down. |

Day, dark and night use the Atkinson Hyperlegible Mono font.

## Power actions

- **Reboot** — prompts for confirmation, then reboots the node. The web UI drops
  while the node restarts and returns on its own once nucleusd is back.
- **Power off** — prompts for confirmation, then shuts the node down. It will
  **not** come back without physical access to power-cycle it.

Each action returns as soon as systemd has queued the transition, so the "node
going down" message appears just before connectivity is lost. There is no
progress log — unlike an update, the node does not stay up to report back.

## How it works

The power buttons call `POST /api/v1/power/reboot` / `POST /api/v1/power/poweroff`. The
API relays to `nucleusd/power.py`, which runs `systemctl reboot` / `poweroff`.
nucleusd runs as root, so no sudo is needed.
