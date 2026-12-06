# Patched FallbackHotspot

Based on https://github.com/rtulke/FallbackHotspot (commit fb5fecc). Only
`fallback_hotspot.py` is changed; templates and static files are unchanged.
`install-on-pi.sh` and `uninstall-on-pi.sh` are new.

## Install (from PowerShell on Windows)

```powershell
scp -r "$HOME\Downloads\fallback-hotspot" pi@hifiberry:/tmp/
ssh -t pi@hifiberry "bash /tmp/fallback-hotspot/install-on-pi.sh"
```

## What was fixed

1. **Uplink never detected.** `nmcli -t` prints connection types as
   `802-11-wireless` / `802-3-ethernet`, but the script compared against
   `wifi` / `ethernet`. It therefore never saw an existing connection, put
   wlan0 into hotspot mode on the first NetworkManager event and never left it.
   Types are now normalised, and the terse output is parsed with escapes so
   SSIDs or names containing `:` work.
2. **Hotspot could grab wlan0 at boot.** The NetworkManager dispatcher hook
   started the hotspot on any event, including early boot before the saved
   Wi-Fi connected. Now the hook only *stops* the hotspot. The service starts
   it after `fallback_delay` (90 s) with no uplink.
3. **Never returned to the saved Wi-Fi.** While wlan0 is a hotspot,
   NetworkManager can't reconnect, so after a router outage the Pi stayed a
   hotspot forever. Now, every `retry_interval` (300 s), if no one is
   connected to the hotspot, it drops it briefly, rejoins a visible saved
   network, or brings the hotspot back.
4. **Service crash loop.** The portal binds to 10.42.0.1, which only exists
   while the hotspot is up, so the service died and restarted every 5 s. It
   now waits for the address.
5. **`systemctl stop` hung for 90 s.** SIGTERM is now handled.
6. **Flask was never installed** on Raspberry Pi OS (dependencies were only
   installed when `nmcli` was missing).
7. **Log written every 15 s** forever. It's now written only when the state changes.

New config keys in `/etc/fallback_hotspot.conf`: `fallback_delay`,
`retry_interval` (0 disables retries), `retry_window`.
