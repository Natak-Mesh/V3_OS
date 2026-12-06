#!/bin/bash
# ============================================================
# Nucleus V3 OS — idempotent installer.
#
# Repo is the source of truth (Option A). This script syncs the repo into the
# live system: installs packages, builds the venv, copies static system units,
# installs the nucleusd package, seeds /etc/nucleus/config.yaml (only if absent),
# and enables services. Safe to re-run.
#
# Usage:  sudo ./install.sh
# ============================================================
set -euo pipefail

REPO="$(cd "$(dirname "$0")" && pwd)"
OPT=/opt/nucleus
VENV="$OPT/venv"

if [ "$(id -u)" -ne 0 ]; then
    echo "must run as root (sudo ./install.sh)" >&2
    exit 1
fi

echo "==> apt packages"
apt-get update -qq
# iperf3 is only ever spawned on demand by the link test (nucleusd/linktest.py);
# preseed its debconf answer so the package never installs its always-on daemon.
echo "iperf3 iperf3/start_daemon boolean false" | debconf-set-selections
DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    python3 python3-venv python3-pip git curl gpg \
    build-essential python3-dev libcodec2-dev \
    babeld smcroute hostapd wpasupplicant iw \
    nftables network-manager systemd-resolved ufw \
    nginx avahi-daemon avahi-utils openssl iperf3 alsa-utils dnsmasq-base
# Belt and braces for nodes where iperf3 was installed earlier with the daemon on.
systemctl disable --now iperf3.service 2>/dev/null || true
# systemd-resolved carries systemd-networkd's DHCP DNS into /etc/resolv.conf, so
# DNS survives `nucleusctl apply` handing eth0 from NetworkManager to networkd.
# Reload dbus first: its policy references the systemd-resolve user the package
# just created, and without the reload resolved cannot claim its bus name.
systemctl reload dbus
systemctl enable systemd-resolved
# The package postinst already started resolved under the old dbus policy, so it
# never claimed org.freedesktop.resolve1; restart it so it does.
systemctl restart systemd-resolved
# Resend the uplink DNS servers to resolved.
systemctl reload NetworkManager
for i in $(seq 30); do getent hosts deb.debian.org >/dev/null && break; sleep 1; done
getent hosts deb.debian.org >/dev/null || { echo "ERROR: DNS not available after enabling systemd-resolved"; exit 1; }

echo "==> meshtasticd (native, from the Meshtastic apt repo)"
# Native meshtasticd replaces the V2 Docker container. The repo ships the
# per-slot LoRa configs under /etc/meshtasticd/available.d, but we render the
# full /etc/meshtasticd/config.yaml ourselves (nucleusctl apply), so overlay
# merging is not relied upon.
MESHREPO=/etc/apt/sources.list.d/meshtastic.list
if [ ! -f "$MESHREPO" ]; then
    . /etc/os-release
    # Pick the OBS suite from the running OS — never hardcode. OBS publishes
    # Debian_13 / Raspbian_13 (trixie) etc; a wrong suite pulls a build with
    # unsatisfiable libs (e.g. bookworm's libgpiod2 on trixie).
    DISTRO="Debian"; [ "$ID" = "raspbian" ] && DISTRO="Raspbian"
    SUITE="${DISTRO}_${VERSION_ID}"
    KEYURL="https://download.opensuse.org/repositories/network:/Meshtastic:/beta/${SUITE}/Release.key"
    REPOBASE="https://download.opensuse.org/repositories/network:/Meshtastic:/beta/${SUITE}/"
    mkdir -p /etc/apt/keyrings
    # Remove any key from a previously-failed run so gpg never prompts to
    # overwrite (--yes) and never dearmors a stale/empty file.
    rm -f /etc/apt/keyrings/meshtastic.gpg
    curl -fsSL "$KEYURL" | gpg --dearmor --yes -o /etc/apt/keyrings/meshtastic.gpg
    echo "deb [signed-by=/etc/apt/keyrings/meshtastic.gpg] ${REPOBASE} /" > "$MESHREPO"
fi
apt-get update -qq
apt-get install -y meshtasticd || echo "WARNING: meshtasticd install failed — check the Meshtastic apt repo"
# We manage meshtasticd via nucleusctl apply (enable/disable per config), so
# disable the packaged unit's default autostart here; apply reconciles it.
systemctl disable meshtasticd 2>/dev/null || true

echo "==> GPS UART prep"
# The RAK hat GPS is a UART GPS on the Pi GPIO header (/dev/ttyS0). Ensure the
# UART is enabled and the serial console is NOT holding the port.
BOOTCFG=/boot/firmware/config.txt
[ -f "$BOOTCFG" ] || BOOTCFG=/boot/config.txt
if [ -f "$BOOTCFG" ] && ! grep -q '^enable_uart=1' "$BOOTCFG"; then
    echo 'enable_uart=1' >> "$BOOTCFG"
    echo "    enabled UART in $BOOTCFG (reboot required)"
fi
CMDLINE=/boot/firmware/cmdline.txt
[ -f "$CMDLINE" ] || CMDLINE=/boot/cmdline.txt
if [ -f "$CMDLINE" ] && grep -q 'console=serial0' "$CMDLINE"; then
    sed -i 's/console=serial0,[0-9]* //g' "$CMDLINE"
    echo "    removed serial console from $CMDLINE (frees /dev/ttyS0 for GPS)"
fi

echo "==> python venv at $VENV"
mkdir -p "$OPT/bin"
python3 -m venv "$VENV"
"$VENV/bin/pip" install -q --upgrade pip
# pip reuses a stale $REPO/build/ (setuptools build dir), which re-installs
# modules already deleted from the repo. Always build from a clean tree.
rm -rf "$REPO/build"
"$VENV/bin/pip" install -q "$REPO"

echo "==> operator manual (web UI help) -> $OPT/manual"
# The web UI's per-page help reads the `## Quick help` sections from this copy
# (nucleusd/manual.py). Replaced wholesale so pages removed from the repo go too.
rm -rf "$OPT/manual"
install -d -m 755 "$OPT/manual"
install -m 644 "$REPO"/docs/manual/*.md "$OPT/manual/"

echo "==> nucleusctl launcher"
cat > /usr/local/bin/nucleusctl <<EOF
#!/bin/bash
exec "$VENV/bin/python" -m nucleusd.cli "\$@"
EOF
chmod +x /usr/local/bin/nucleusctl

echo "==> Reticulum CLI launchers"
# rns ships its tools in the venv; symlink them onto PATH so operators can run
# `rnstatus` etc. directly instead of the full venv path.
for t in rnstatus rnpath rnprobe rnid rncp rnx rnsd; do
    ln -sf "$VENV/bin/$t" "/usr/local/bin/$t"
done

echo "==> static system files"
install -m 644 "$REPO/system/systemd/nucleus-mesh.service" /etc/systemd/system/
install -m 644 "$REPO/system/systemd/nucleus-firewall.service" /etc/systemd/system/
install -m 644 "$REPO/system/systemd/nucleus-halow.service" /etc/systemd/system/
install -m 644 "$REPO/system/systemd/nucleus-rf.service" /etc/systemd/system/
install -m 644 "$REPO/system/systemd/brlan-setup.service" /etc/systemd/system/
install -m 644 "$REPO/system/systemd/nucleusd.service" /etc/systemd/system/
install -m 644 "$REPO/system/systemd/cot-bridge.service" /etc/systemd/system/
install -m 644 "$REPO/system/systemd/nucleus-meshtastic-init.service" /etc/systemd/system/
install -m 644 "$REPO/system/systemd/nucleus-messaging.service" /etc/systemd/system/
install -m 644 "$REPO/system/systemd/nucleus-voice.service" /etc/systemd/system/
install -m 644 "$REPO/system/systemd/rnsd.service" /etc/systemd/system/
install -m 644 "$REPO/system/systemd/nucleus-modem73.service" /etc/systemd/system/
install -m 644 "$REPO/system/systemd/nucleus-dns.service" /etc/systemd/system/
install -m 644 "$REPO/system/systemd/nucleus-mdns-alias.service" /etc/systemd/system/
# The USB udev rule (/etc/udev/rules.d/60-nucleus-usb.rules) is a generated
# artifact of `nucleusctl apply`, not a static file. Remove the obsolete
# Meshtastic rule it supersedes if an older install left it behind.
rm -f /etc/udev/rules.d/60-meshtastic.rules
mkdir -p /etc/NetworkManager/conf.d
install -m 644 "$REPO/system/networkmanager/unmanaged-devices.conf" \
    /etc/NetworkManager/conf.d/unmanaged-devices.conf

# The web UI (running as user 'natak') pauses/restarts cot-bridge during radio
# config ops. Allow only those specific systemctl actions without a password.
cat > /etc/sudoers.d/nucleus-meshtastic <<'EOF'
natak ALL=(root) NOPASSWD: /usr/bin/systemctl stop cot-bridge.service, /usr/bin/systemctl start cot-bridge.service, /usr/bin/systemctl restart cot-bridge.service, /usr/bin/systemctl is-active cot-bridge.service
EOF
chmod 440 /etc/sudoers.d/nucleus-meshtastic

echo "==> node update tooling"
# Update script the web UI (UPDATE page) launches to pull + reinstall + restart.
install -m 755 "$REPO/system/bin/nucleus-update.sh" "$OPT/bin/nucleus-update.sh"
# Let the web UI user launch it detached, as root, without a password.
install -m 440 "$REPO/system/sudoers.d/nucleus-update" /etc/sudoers.d/nucleus-update

echo "==> TAK Server provisioning tooling (inert unless tak.variant=official)"
# One-shot official TAK Server provisioner. NOT wired into apply — it's a manual
# per-node action (see README §4). Copied to every node so it's ready when
# needed; it no-ops unless config.yaml sets tak.variant=official.
install -m 755 "$REPO/system/bin/nucleus-tak-setup.sh" "$OPT/bin/nucleus-tak-setup.sh"
ln -sf "$OPT/bin/nucleus-tak-setup.sh" /usr/local/bin/nucleus-tak-setup.sh
# Boot-ordering drop-in for takserver.service. Inert on nodes without takserver
# installed — systemd only applies a drop-in whose base unit exists.
mkdir -p /etc/systemd/system/takserver.service.d
install -m 644 "$REPO/system/systemd/takserver.service.d/override.conf" \
    /etc/systemd/system/takserver.service.d/override.conf

echo "==> OpenTAKServer fixup tooling (inert unless tak.variant=opentakserver)"
# Post-install fixup for a manually-installed OpenTAKServer (moves its nginx
# ports off 8080/443 so it coexists with the Nucleus UI). NOT wired into apply;
# copied to every node so it's ready when needed; no-ops unless
# config.yaml sets tak.variant=opentakserver.
install -m 755 "$REPO/system/bin/nucleus-ots-fixup.sh" "$OPT/bin/nucleus-ots-fixup.sh"
ln -sf "$OPT/bin/nucleus-ots-fixup.sh" /usr/local/bin/nucleus-ots-fixup.sh

echo "==> Wi-Fi HaLow driver/firmware/supplicant (Morse MM8108)"
# Build + install the out-of-tree Morse driver (via DKMS), firmware and the Morse
# wpa_supplicant_s1g. The script is a fast no-op when its stamp matches the pinned
# tags + running kernel, so it only does real work on a first install on a HaLow
# node or when a tag/kernel changed. DKMS independently rebuilds the driver on
# kernel bumps. See docs/halow.md §10.6. Failure is non-fatal: a node without the
# radio still installs cleanly (the HaLow service is inert without halow0).
install -m 755 "$REPO/system/bin/nucleus-halow-build.sh" "$OPT/bin/nucleus-halow-build.sh"
"$OPT/bin/nucleus-halow-build.sh" || echo "WARNING: HaLow build failed — HaLow mesh will be unavailable until it succeeds"

echo "==> modem73 soundmodem (KISS TNC for the aicodix OFDM modem)"
# modem73 drives an analogue radio over a USB sound card + serial PTT (e.g. a
# DigiRig) and exposes a KISS socket that Reticulum attaches to. It is NOT in any
# apt repo; upstream ships per-distro .debs on GitHub releases. Pick the asset that
# matches THIS machine's Debian version + dpkg architecture, verify its sha256,
# and apt-install it (apt resolves libhamlib4/libncurses6/etc.). Non-fatal: a node
# without the adapter still installs cleanly (the service is enable-driven and
# simply retries). Pin the version so every node converges on the same build.
MODEM73_VER="2.4.2"
. /etc/os-release
DEB_ARCH="$(dpkg --print-architecture)"            # arm64 on a Pi, amd64 on x86
MODEM73_ASSET="modem73_${MODEM73_VER}_debian-${VERSION_ID}_${DEB_ARCH}.deb"
MODEM73_URL="https://github.com/RFnexus/modem73/releases/download/v${MODEM73_VER}/${MODEM73_ASSET}"
if dpkg-query -W -f='${Version}' modem73 2>/dev/null | grep -qx "$MODEM73_VER"; then
    echo "    modem73 $MODEM73_VER already installed — skipping"
else
    MODEM73_TMP="$(mktemp -d)"
    if curl -fsSL -o "$MODEM73_TMP/$MODEM73_ASSET" "$MODEM73_URL" \
        && curl -fsSL -o "$MODEM73_TMP/$MODEM73_ASSET.sha256" "$MODEM73_URL.sha256" \
        && ( cd "$MODEM73_TMP" && sha256sum -c "$MODEM73_ASSET.sha256" ); then
        apt-get install -y -o DPkg::Lock::Timeout=120 "$MODEM73_TMP/$MODEM73_ASSET" \
            || echo "WARNING: modem73 install failed — soundmodem link unavailable until fixed"
    else
        echo "WARNING: could not download/verify $MODEM73_ASSET — soundmodem link unavailable"
        echo "         (no prebuilt asset for debian-${VERSION_ID}_${DEB_ARCH}? check the release)"
    fi
    rm -rf "$MODEM73_TMP"
fi
# modem73 runs as 'natak'; it needs the USB sound card (audio) and the CP210x
# serial PTT line (dialout). Idempotent.
usermod -aG audio,dialout natak 2>/dev/null || true

echo "==> seed config (only if missing)"
mkdir -p /etc/nucleus
if [ ! -f /etc/nucleus/config.yaml ]; then
    install -m 644 "$REPO/config/config.yaml" /etc/nucleus/config.yaml
    echo "    seeded /etc/nucleus/config.yaml — EDIT node.id before applying"
else
    echo "    /etc/nucleus/config.yaml exists — left untouched"
fi

echo "==> Reticulum control plugin -> ~natak/.reticulum/interfaces"
# rnsd loads it via the [[Nucleus Control]] entry in the rendered config; it lets
# nucleus-messaging send manual announces on the access_point radios.
install -d -m 700 -o natak -g natak /home/natak/.reticulum
install -d -m 755 -o natak -g natak /home/natak/.reticulum/interfaces
install -m 644 -o natak -g natak "$REPO/system/reticulum/NucleusCtlInterface.py" \
    /home/natak/.reticulum/interfaces/NucleusCtlInterface.py

echo "==> Reticulum config is rendered by 'nucleusctl apply'"
# rnsd runs as user 'natak' and reads ~natak/.reticulum/config. That file is a
# rendered artifact now (templates/reticulum-config.j2), produced from the one
# config.yaml like every other generated file — no seeding here.

echo "==> Tailscale (installed from Tailscale's apt repo, left logged-out)"
# Tailscale ships its own apt repo (pkgs.tailscale.com), one suite per Debian
# codename. We add it directly here — same pattern as the meshtastic repo above —
# rather than piping their curl|sh installer, which spawns its OWN apt-get and
# collides with this script over the dpkg lock. All package installs stay in one
# apt sequence. Run 'tailscale up' (or use the web UI) to activate.
TSREPO=/etc/apt/sources.list.d/tailscale.list
if [ ! -f "$TSREPO" ]; then
    . /etc/os-release
    CODENAME="${VERSION_CODENAME:-trixie}"
    mkdir -p /usr/share/keyrings
    curl -fsSL "https://pkgs.tailscale.com/stable/debian/${CODENAME}.noarmor.gpg" \
        -o /usr/share/keyrings/tailscale-archive-keyring.gpg
    curl -fsSL "https://pkgs.tailscale.com/stable/debian/${CODENAME}.tailscale-keyring.list" \
        -o "$TSREPO"
fi
apt-get update -qq
apt-get install -y -o DPkg::Lock::Timeout=120 tailscale
systemctl enable tailscaled

echo "==> enable services"
systemctl daemon-reload
# Debian ships hostapd masked by default; unmask before enabling (idempotent).
# Global wpa_supplicant conflicts with hostapd (wedges brcmfmac firmware so the
# AP beacons but silently drops all auth). v2 disabled it; keep it dead.
systemctl disable --now wpa_supplicant.service 2>/dev/null || true
systemctl mask wpa_supplicant.service 2>/dev/null || true
systemctl unmask hostapd
# hostapd's ExecStart uses ${DAEMON_CONF}; point it at our rendered config.
if ! grep -q '^DAEMON_CONF="/etc/hostapd/hostapd.conf"' /etc/default/hostapd 2>/dev/null; then
    sed -i '/^DAEMON_CONF=/d' /etc/default/hostapd 2>/dev/null || true
    echo 'DAEMON_CONF="/etc/hostapd/hostapd.conf"' >> /etc/default/hostapd
fi
# avahi advertises <serial>-nucleus.local over mDNS (nucleus-mdns-alias adds
# <serial>.local; nucleus-dns answers both offline — enabled by `nucleusctl
# apply` once their config is rendered); nginx reverse-proxies
# :80/:443 -> the uvicorn web UI on :8080 (rendered by `nucleusctl apply`).
systemctl enable avahi-daemon nginx
systemctl enable systemd-networkd nucleus-rf.service nucleus-mesh.service nucleus-firewall.service nucleus-halow.service babeld smcroute hostapd brlan-setup.service nucleusd.service nucleus-messaging.service nucleus-voice.service rnsd.service
# nucleus-modem73 is enable/disable-driven by `nucleusctl apply`
# (reticulum.modem73_enabled), like meshtasticd — disable the default autostart
# here so apply owns its lifecycle and a node without the adapter doesn't flap.
systemctl disable nucleus-modem73.service 2>/dev/null || true

# Restart the always-on app daemons so a code-only re-install (new package in the
# venv) actually takes effect — enabling alone won't reload a running process.
# These own the API/web UI, messaging and voice; the mesh/network units are
# reconciled by `nucleusctl apply`, so they're deliberately left to that path.
echo "==> restart app daemons (pick up new code)"
systemctl restart nucleusd.service nucleus-messaging.service nucleus-voice.service

# cot-bridge also runs the new venv code but is enabled/disabled by `nucleusctl
# apply` (it depends on meshtastic config), not here. try-restart picks up the
# new code only when it's already running, so nodes with the bridge disabled are
# left untouched and their enabled-state is still owned by apply.
systemctl try-restart cot-bridge.service

# WiFi+LoRa messaging history moved to /run (cleared every boot); drop the old
# persistent copy.
rm -f /var/lib/nucleus/messages.jsonl

echo
echo "Install complete. Next:"
echo "  1. edit /etc/nucleus/config.yaml  (set node.id etc.)"
echo "  2. sudo nucleusctl apply           (render configs + start units)"
echo "  3. browse http://<serial>-nucleus.local  (web UI, no port; via nginx+avahi)"
echo "     or http://<node-ip>:8080             (direct fallback)"
