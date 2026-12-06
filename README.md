# Fallback Hotspot

Ein Recovery-Hotspot mit Flask-Portal für Raspberry Pi OS / NetworkManager.

## Changes in this fork

Fork of [rtulke/FallbackHotspot](https://github.com/rtulke/FallbackHotspot). In the
original, the service never recognised an existing Wi-Fi or Ethernet connection, so
installing it switched wlan0 into hotspot mode within minutes and kept it there. This
fork fixes that and makes the fallback behave like a fallback:

| Problem in the original | Fix |
|---|---|
| `nmcli -t` prints `802-11-wireless` / `802-3-ethernet`, but the script compared against `wifi` / `ethernet`, so no uplink was ever detected | Connection types are normalised; terse output is parsed with escapes (SSIDs with `:` work) |
| The NetworkManager dispatcher hook started the hotspot on any event, including early boot before the saved Wi-Fi connected | The hook only stops the hotspot; the service starts it after **90 s** with no uplink (`fallback_delay`) |
| Once in hotspot mode the Pi never rejoined the saved Wi-Fi (e.g. after a router reboot) | While the hotspot is idle (no clients), saved networks are retried every **5 min** (`retry_interval`, `retry_window`) |
| The portal binds to 10.42.0.1, which only exists while the hotspot is up, so the service crash-looped every 5 s | The portal waits for the address |
| `systemctl stop` hung for 90 s | SIGTERM is handled |
| Flask was never installed on Raspberry Pi OS (dependencies only installed if `nmcli` was missing) | Dependencies are installed when any is missing (`python3-flask`, `python3-qrcode`, `python3-pil`, `iw`) |
| A log line was written every 15 s forever | Only state changes are logged |

New installer `install-on-pi.sh`: checks NetworkManager, wlan0 and port 80
(falls back to 8080), asks for hotspot/portal passwords (random by default), installs,
and **stops and disables the service** if your current connection isn't recognised, so
an SSH session over Wi-Fi isn't cut off. `uninstall-on-pi.sh` removes everything.

```bash
git clone https://github.com/tigrrr/FallbackHotspot.git /tmp/fallback-hotspot
bash /tmp/fallback-hotspot/install-on-pi.sh
# remove later: sudo bash /opt/fallback-hotspot/uninstall.sh
```

Installed and running on Raspberry Pi OS (Trixie) on a HiFiBerry; the fallback and
reconnect logic was tested against a simulated NetworkManager. Details: [PATCHES.md](PATCHES.md).

## Features

- automatischer Fallback-Hotspot, wenn kein bekannter Uplink vorhanden ist
- Flask-Webportal im Dracula-Stil
- QR-Code für den Hotspot
- NetworkManager-Dispatcher-Hook für schnelle Reaktion auf Netzwerkänderungen
- systemd-Service für den Dauerbetrieb
- WLAN-Scan und Verbindung über `nmcli`
- Hotspot-Konfiguration per Web oder Konfigurationsdatei
- feste AP-IP standardmäßig `10.42.0.1/24`

## Priorität der Konfiguration

So wie angefordert:

1. `/etc/fallback_hotspot.conf`
2. `~/.config/fallback_hotspot.conf`
3. CLI-Parameter

Das bedeutet: System-Konfiguration überschreibt Benutzer-Konfiguration, und beide überschreiben CLI-Werte.

## Installation

Archiv auf den Raspberry Pi kopieren und entpacken, dann:

```bash
sudo python3 fallback_hotspot.py --setup
```

Standard-Zielpfad:

- Skript + Webassets: `/opt/fallback-hotspot`
- Service: `/etc/systemd/system/fallback-hotspot.service`
- Dispatcher-Hook: `/etc/NetworkManager/dispatcher.d/90-fallback-hotspot`
- System-Konfiguration: `/etc/fallback_hotspot.conf`

## Manuelle Befehle

```bash
sudo python3 fallback_hotspot.py --start-hotspot
sudo python3 fallback_hotspot.py --stop-hotspot
sudo python3 fallback_hotspot.py --reconcile-once
sudo python3 fallback_hotspot.py --status
```

## Wichtige Parameter

```bash
sudo python3 fallback_hotspot.py --start-hotspot \
  --ssid Pi-Setup \
  --hotspot-password 'MeinHotspot123!' \
  --listen-ip 10.42.0.1
```

## Beispiel-Konfiguration

```ini
[fallback_hotspot]
interface = wlan0
ssid = Pi-Fallback
hotspot_password = Fallback123!
listen_ip = 10.42.0.1
listen_prefix = 24
portal_port = 80
portal_user = admin
portal_password = fallback
service_check_interval = 15
hotspot_connection_name = FallbackHotspot
country = CH
ap_band = bg
```

## Webportal

- Standard-URL: `http://10.42.0.1`
- Standard-Login: `admin`
- Standard-Passwort: `fallback`

## Hinweise

- Das Portal läuft absichtlich auf Port 80.
- Für den Hotspot nutzt das Skript `ipv4.method shared` in NetworkManager.
- Der QR-Code enthält die Hotspot-SSID und das Hotspot-Passwort.
- Eine echte systemweite Captive-Portal-Umleitung für alle Clients ist nicht vollständig implementiert; das Portal bietet aber Captive-Helper-Routen und ist direkt über die feste Hotspot-IP erreichbar.
- Für produktiven Einsatz solltest du das Portal-Passwort und das Hotspot-Passwort ändern.

## Debugging

```bash
systemctl status fallback-hotspot.service
journalctl -u fallback-hotspot.service -n 100 --no-pager
sudo cat /var/lib/fallback-hotspot/events.log
```
