# Tailscale page (TAILSCALE (VPN))

Live Tailscale VPN control. Outside the config pipeline (README §4): state
lives in tailscaled, not `config.yaml`; driven by `/api/v1/tailscale`.

## Quick help

Remote access to this node over Tailscale (VPN). Needs internet.

- **Connect** / **Disconnect** — turn the VPN on or off.
- **Tailnets** — the tailnets saved on this node; ● is the active one. Select
  one to switch to it.
- **remove** — forget a saved tailnet. Removing the active one switches to
  another saved tailnet, or logs out if it is the only one.
- **Add tailnet** — shows a login link; open it on any device. Saved tailnets
  are kept. Do this over the LAN or mesh: the current tailnet disconnects
  during login.
- **Auth key** — optional; joins without a browser. Create one in the Tailscale
  admin console (Settings > Keys > Generate auth key).
- **Cancel** — stop adding and return to the previous tailnet. This happens by
  itself after 10 minutes.
- **Log out** — log out of the current tailnet and forget it.

## Notes

- Only one tailnet is active at a time.
- **remove** only affects this node. Unless it was the only tailnet (which logs
  out), the node stays listed in that tailnet's admin console; delete it there
  too.
- The 10-minute return is held in memory. If nucleusd restarts during a login,
  select a saved tailnet to go back.
