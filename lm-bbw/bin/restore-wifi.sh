#!/bin/bash
# Restore the home-wifi NetworkManager profile if it is missing, empty or broken,
# and make sure the Wi-Fi connection is up. Run as root (cron).
# Logs go to the journal: journalctl -t wifi-restore
#
# sudo nano /usr/local/sbin/restore-wifi.sh
# sudo chmod 755 /usr/local/sbin/restore-wifi.sh
#
# run sudo crontab -e and add these two lines:
# 0 3 * * * /usr/local/sbin/restore-wifi.sh >/dev/null 2>&1
# @reboot sleep 60 && /usr/local/sbin/restore-wifi.sh >/dev/null 2>&1
#
#

set -u

NAME="home-wifi"
TARGET="/etc/NetworkManager/system-connections/${NAME}.nmconnection"
BACKUP="/root/${NAME}.nmconnection"
TAG="wifi-restore"

log() { logger -t "$TAG" "$*"; }

if [ "$(id -u)" -ne 0 ]; then
  echo "Must be run as root" >&2
  exit 1
fi

# Never "restore" from a bad backup
if [ ! -s "$BACKUP" ] || ! grep -q '^ssid=' "$BACKUP"; then
  log "Backup $BACKUP is missing or invalid, aborting"
  exit 1
fi

changed=0

# Restore the profile if it is missing, empty, or has no SSID line
if [ ! -s "$TARGET" ] || ! grep -q '^ssid=' "$TARGET"; then
  log "$TARGET is missing, empty or invalid, restoring from $BACKUP"
  install -m 600 -o root -g root "$BACKUP" "$TARGET"
  sync
  changed=1
fi

# An empty netplan file can break netplan config generation, so move it aside
for f in /etc/netplan/*.yaml; do
  [ -e "$f" ] || continue
  if [ ! -s "$f" ]; then
    dest="/root/$(basename "$f").empty.$(date +%Y%m%d%H%M%S)"
    log "Moving empty netplan file $f to $dest"
    mv "$f" "$dest"
    changed=1
  fi
done

if [ "$changed" -eq 1 ]; then
  nmcli connection reload
fi

# Bring the connection up if it is not already active
if ! nmcli -t -f NAME connection show --active | grep -qx "$NAME"; then
  if nmcli connection up "$NAME" >/dev/null 2>&1; then
    log "Connection $NAME was down, brought it up"
  else
    log "Failed to bring up $NAME"
    exit 2
  fi
fi

exit 0

