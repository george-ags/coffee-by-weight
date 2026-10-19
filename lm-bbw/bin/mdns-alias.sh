#!/bin/bash

# ==============================================================================
# Script Name: mdns-alias.sh
# Description: Publishes an extra mDNS name (default brew-bw.local) for this Pi
#              through avahi, so the web UI is reachable at http://brew-bw.local/
#              without renaming the host. Re-publishes when the IP changes
#              (DHCP renewal, switching between Wi-Fi and Ethernet).
# Usage: ./mdns-alias.sh [name]      name without ".local", default $MDNS_ALIAS or brew-bw
# Needs: avahi-daemon (running) + avahi-utils (for avahi-publish)
# ==============================================================================

NAME="${1:-${MDNS_ALIAS:-brew-bw}}.local"

# First IPv4 address of the default route's interface
current_ip() {
    ip -4 route get 1.1.1.1 2>/dev/null | awk '{for (i = 1; i < NF; i++) if ($i == "src") { print $(i + 1); exit }}'
}

while true; do
    IP="$(current_ip)"
    if [ -z "$IP" ]; then
        sleep 5
        continue
    fi

    echo "Publishing $NAME -> $IP"
    # -R: no reverse (PTR) record; the IP already maps back to the real hostname
    avahi-publish -a -R "$NAME" "$IP" &
    PID=$!

    while sleep 30; do
        kill -0 "$PID" 2>/dev/null || break              # avahi-publish died (daemon restart)
        [ "$(current_ip)" != "$IP" ] && break           # address changed
    done

    kill "$PID" 2>/dev/null
    wait "$PID" 2>/dev/null
    sleep 2
done
