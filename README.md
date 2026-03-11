# Fallback Hotspot v2

Ein Recovery-Hotspot mit Flask-Portal für Raspberry Pi OS / NetworkManager.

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
