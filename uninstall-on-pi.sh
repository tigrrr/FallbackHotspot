#!/usr/bin/env bash
# Remove FallbackHotspot completely.
set -u
[ "$(id -u)" -eq 0 ] || exec sudo bash "$0" "$@"

systemctl disable --now fallback-hotspot 2>/dev/null
nmcli connection down FallbackHotspot >/dev/null 2>&1
nmcli connection delete FallbackHotspot >/dev/null 2>&1
rm -f /etc/systemd/system/fallback-hotspot.service \
      /etc/NetworkManager/dispatcher.d/90-fallback-hotspot \
      /etc/fallback_hotspot.conf
rm -rf /opt/fallback-hotspot /var/lib/fallback-hotspot
systemctl daemon-reload
echo "FallbackHotspot removed."
