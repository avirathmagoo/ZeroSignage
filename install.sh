#!/usr/bin/env bash
# PiSignage installer for Raspberry Pi OS Lite (Bookworm / Trixie) on a Pi Zero 2 W.
# Usage:  sudo bash install.sh [--no-ffprobe] [--no-boot-tweaks] [--no-watchdog]
set -euo pipefail

[ "$(id -u)" -eq 0 ] || { echo "Please run with sudo:  sudo bash install.sh"; exit 1; }

WITH_FFPROBE=1; BOOT_TWEAKS=1; WATCHDOG=1
for a in "$@"; do
  case "$a" in
    --no-ffprobe) WITH_FFPROBE=0 ;;
    --no-boot-tweaks) BOOT_TWEAKS=0 ;;
    --no-watchdog) WATCHDOG=0 ;;
    *) echo "Unknown option: $a"; exit 1 ;;
  esac
done

SRC="$(cd "$(dirname "$0")" && pwd)"
DEST=/opt/pisignage

echo "==> Installing packages"
apt-get update
PKGS="mpv python3-flask python3-pil python3-gpiozero python3-lgpio fonts-dejavu-core"
[ "$WITH_FFPROBE" = 1 ] && PKGS="$PKGS ffmpeg"
# --no-install-recommends keeps this small: no desktop/X11 extras are pulled in
apt-get install -y --no-install-recommends $PKGS

echo "==> Copying program to $DEST (your media and settings in $DEST/data are kept)"
install -d "$DEST/web" "$DEST/data/media"
install -m 755 "$SRC/signage.py" "$DEST/signage.py"
install -m 644 "$SRC/web/index.html" "$DEST/web/index.html"
install -m 644 "$SRC/web/wifi.html" "$DEST/web/wifi.html"
install -m 644 "$SRC/pisignage.service" /etc/systemd/system/pisignage.service

if [ "$BOOT_TWEAKS" = 1 ]; then
  CMDLINE=/boot/firmware/cmdline.txt
  [ -f "$CMDLINE" ] || CMDLINE=/boot/cmdline.txt
  if [ -f "$CMDLINE" ] && ! grep -q "consoleblank=0" "$CMDLINE"; then
    echo "==> Disabling console blanking / blinking cursor (backup: $CMDLINE.pisignage.bak)"
    cp "$CMDLINE" "$CMDLINE.pisignage.bak"
    sed -i '1 s/$/ consoleblank=0 vt.global_cursor_default=0/' "$CMDLINE"
  fi
fi

if [ "$WATCHDOG" = 1 ]; then
  echo "==> Enabling the hardware watchdog (the Pi reboots itself if it ever freezes)"
  install -d /etc/systemd/system.conf.d
  cat > /etc/systemd/system.conf.d/10-pisignage-watchdog.conf <<'CONF'
[Manager]
RuntimeWatchdogSec=15
RebootWatchdogSec=2min
CONF
  systemctl daemon-reexec
  [ -e /dev/watchdog ] || echo "    (note: /dev/watchdog not found; it will appear after a reboot)"
fi

command -v nmcli >/dev/null 2>&1 || echo "NOTE: NetworkManager (nmcli) not found - the Wi-Fi setup hotspot will be disabled."

echo "==> Enabling the service"
systemctl daemon-reload
systemctl enable pisignage.service
systemctl restart pisignage.service

IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
cat <<MSG

PiSignage is installed and running.

  Play mode  : starts automatically on every boot.
  Edit mode  : connect GPIO17 (header pin 11) to GND (pin 9) with a jumper
               wire, reboot, then open  http://${IP:-<pi-ip>}  (or http://$(hostname).local)
  Power button: a button between GPIO3 (pin 5) and GND (pin 6): hold 3 s to shut down,
               press briefly to switch a shut-down Pi back on.

  Logs       : journalctl -u pisignage -f
MSG
