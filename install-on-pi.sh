#!/usr/bin/env bash
# Install the patched FallbackHotspot on Raspberry Pi OS (NetworkManager).
# Run on the Pi from the copied folder:  bash /tmp/fallback-hotspot/install-on-pi.sh
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONF=/etc/fallback_hotspot.conf
APP=/opt/fallback-hotspot/fallback_hotspot.py

say()  { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m!!  %s\033[0m\n' "$*"; }
die()  { printf '\n\033[1;31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }
# Never exit silently: report the command that failed.
trap 'printf "\n\033[1;31mERROR: line %s failed: %s\033[0m\n" "$LINENO" "$BASH_COMMAND" >&2' ERR

# Work out which interface this SSH session uses, then re-run as root.
# (Purely informational, so it must never abort the install. With an IPv6
# link-local client address `ip route get` fails.)
if [ "$(id -u)" -ne 0 ]; then
  ssh_if=""
  if [ -n "${SSH_CONNECTION:-}" ]; then
    ssh_if=$(ip route get "${SSH_CONNECTION%% *}" 2>/dev/null | awk '{for(i=1;i<NF;i++) if($i=="dev"){print $(i+1); exit}}') || ssh_if=""
  fi
  exec sudo bash "$0" "${ssh_if:-unknown}"
fi
SSH_IF="${1:-unknown}"

say "Pre-flight checks"
[ -f "$SRC/fallback_hotspot.py" ] && [ -d "$SRC/templates" ] && [ -d "$SRC/static" ] \
  || die "fallback_hotspot.py/templates/static not found next to this script."
command -v apt-get >/dev/null || die "apt-get not found. This needs Raspberry Pi OS/Debian (HiFiBerryOS is not supported)."
. /etc/os-release && echo "OS:            $PRETTY_NAME"
systemctl is-active --quiet NetworkManager \
  || die "NetworkManager is not running (older Raspberry Pi OS uses dhcpcd). Switch with: sudo raspi-config -> Advanced -> Network Config -> NetworkManager"
ip link show wlan0 >/dev/null 2>&1 || die "No wlan0 interface found."
echo "SSH session:   via ${SSH_IF}"
echo "Active connections:"
nmcli -f NAME,TYPE,DEVICE,STATE connection show --active | sed 's/^/   /'

PORT=80
if [ -n "$(ss -Hltn 'sport = :80' || true)" ]; then
  warn "Port 80 is already in use on this Pi:"
  ss -Hltnp 'sport = :80' | sed 's/^/   /'
  [ -z "$(ss -Hltn 'sport = :8080' || true)" ] || die "Ports 80 and 8080 are both in use. Set portal_port in $CONF manually."
  PORT=8080
  warn "The hotspot portal will use port 8080 instead."
fi

say "Hotspot settings (press Enter to accept the suggestion)"
ask() { # ask VAR "prompt" "default"
  local reply=""
  if [ -t 0 ]; then read -r -p "$2 [$3]: " reply || true; fi
  printf -v "$1" '%s' "${reply:-$3}"
}
rand() { python3 -c 'import secrets; print(secrets.token_urlsafe(9))'; }

EXISTING=0; [ -f "$CONF" ] && EXISTING=1
if [ "$EXISTING" = 1 ]; then
  echo "$CONF already exists; keeping its SSID and passwords."
  FH_SSID=""; FH_HOTSPOT_PASSWORD=""; FH_PORTAL_PASSWORD=""
else
  ask FH_SSID "Hotspot name (SSID)" "$(hostname)-setup"
  ask FH_HOTSPOT_PASSWORD "Hotspot Wi-Fi password (8-63 chars)" "$(rand)"
  ask FH_PORTAL_PASSWORD "Web portal password for user 'admin'" "$(rand)"
  [ ${#FH_HOTSPOT_PASSWORD} -ge 8 ] && [ ${#FH_HOTSPOT_PASSWORD} -le 63 ] || die "Hotspot password must be 8-63 characters."
  for v in "$FH_SSID" "$FH_HOTSPOT_PASSWORD" "$FH_PORTAL_PASSWORD"; do
    case "$v" in *%*) die "Please avoid '%' (the config file format can't store it).";; esac
  done
fi

say "Installing packages"
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3-flask python3-qrcode python3-pil iw >/dev/null
echo "OK"

say "Writing $CONF"
FH_SSID="$FH_SSID" FH_HOTSPOT_PASSWORD="$FH_HOTSPOT_PASSWORD" FH_PORTAL_PASSWORD="$FH_PORTAL_PASSWORD" \
FH_PORTAL_PORT="$PORT" python3 -I - "$CONF" "$SRC" <<'PY'
import configparser, os, sys
conf, src = sys.argv[1], sys.argv[2]
sys.path.insert(0, src)
import fallback_hotspot as fh

p = configparser.ConfigParser()
p.read(conf)
if not p.has_section("fallback_hotspot"):
    p.add_section("fallback_hotspot")
sec = p["fallback_hotspot"]
for key, value in fh.DEFAULTS.items():   # add missing keys, keep existing values
    if key not in sec:
        sec[key] = str(value)
for key in ("ssid", "hotspot_password", "portal_password", "portal_port"):
    value = os.environ.get("FH_" + key.upper(), "")
    if value:
        sec[key] = value
with open(conf, "w", encoding="utf-8") as handle:
    p.write(handle)
os.chmod(conf, 0o600)
PY
echo "OK"

say "Installing service"
python3 "$SRC/fallback_hotspot.py" --setup
install -m 755 "$SRC/uninstall-on-pi.sh" /opt/fallback-hotspot/uninstall.sh   # /tmp is wiped on reboot
sleep 6

say "Checking"
systemctl is-active --quiet fallback-hotspot || {
  journalctl -u fallback-hotspot -n 30 --no-pager
  die "Service did not start."
}
STATUS=$(python3 "$APP" --status)
UPLINK=$(printf '%s' "$STATUS" | python3 -c 'import json,sys; print(json.load(sys.stdin)["uplink"])')
if [ "$UPLINK" != "True" ]; then
  # Safety net: the hotspot only starts after 90 s, so stopping now keeps wlan0 as it is.
  systemctl disable --now fallback-hotspot >/dev/null 2>&1 || true
  printf '%s\n' "$STATUS"
  die "Your current network was NOT recognised as an uplink. Service stopped and disabled so it can't take over wlan0. Please send me the output above."
fi
echo "Service running, current network recognised as uplink: yes"

get() { python3 -I -c 'import configparser,sys; p=configparser.ConfigParser(); p.read(sys.argv[1]); print(p["fallback_hotspot"][sys.argv[2]])' "$CONF" "$1"; }
P=$(get portal_port); URL="http://$(get listen_ip)"; [ "$P" = 80 ] || URL="$URL:$P"

say "Done"
cat <<EOF
  When no known network is reachable for 90 s, the Pi opens a hotspot:
    Wi-Fi name:      $(get ssid)
    Wi-Fi password:  $(get hotspot_password)
    Portal:          $URL   (user: $(get portal_user), password: $(get portal_password))
  While the hotspot is up and nobody is connected, it retries your saved
  Wi-Fi every 5 minutes and switches back automatically.

  Settings: sudo nano $CONF   then   sudo systemctl restart fallback-hotspot
  Logs:     sudo tail -f /var/lib/fallback-hotspot/events.log
  Remove:   sudo bash /opt/fallback-hotspot/uninstall.sh
EOF
