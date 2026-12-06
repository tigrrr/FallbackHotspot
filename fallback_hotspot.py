#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import configparser
import io
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    from flask import (
        Flask,
        flash,
        redirect,
        render_template,
        request,
        session,
        url_for,
    )
except Exception:
    Flask = None  # type: ignore

try:
    import qrcode
except Exception:
    qrcode = None  # type: ignore

APP_NAME = "fallback-hotspot"
BASE_DIR = Path(__file__).resolve().parent
SYSTEM_CONFIG = Path("/etc/fallback_hotspot.conf")
USER_CONFIG = Path.home() / ".config" / "fallback_hotspot.conf"
DEFAULT_INSTALL_DIR = Path("/opt/fallback-hotspot")
SERVICE_PATH = Path("/etc/systemd/system/fallback-hotspot.service")
DISPATCHER_PATH = Path("/etc/NetworkManager/dispatcher.d/90-fallback-hotspot")
STATE_DIR = Path("/var/lib/fallback-hotspot")
LOG_FILE = STATE_DIR / "events.log"
HOTSPOT_CONNECTION_FALLBACK = "FallbackHotspot"

DEFAULTS: dict[str, Any] = {
    "interface": "wlan0",
    "ssid": "Pi-Fallback",
    "hotspot_password": "Fallback123!",
    "listen_ip": "10.42.0.1",
    "listen_prefix": "24",
    "portal_port": "80",
    "portal_user": "admin",
    "portal_password": "fallback",
    "service_check_interval": "15",
    "hotspot_connection_name": HOTSPOT_CONNECTION_FALLBACK,
    "flask_secret": secrets.token_hex(24),
    "country": "CH",
    "ap_band": "bg",
    # Seconds without any uplink before the hotspot is started (avoids
    # grabbing wlan0 at boot or during a short router outage).
    "fallback_delay": "90",
    # While the hotspot is idle (no clients), retry saved Wi-Fi networks
    # this often (seconds). 0 disables retries.
    "retry_interval": "300",
    # Max seconds to wait for a saved network during one retry.
    "retry_window": "45",
}

CONFIG_KEYS = set(DEFAULTS.keys())

# `nmcli -t` prints the full setting names, not the short aliases shown
# in its human-readable output.
NM_TYPE_ALIASES = {
    "802-11-wireless": "wifi",
    "802-3-ethernet": "ethernet",
}


def split_terse(line: str) -> list[str]:
    """Split one line of `nmcli -t` output, honouring backslash escapes."""
    parts: list[str] = []
    current: list[str] = []
    escaped = False
    for char in line:
        if escaped:
            current.append(char)
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == ":":
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
    parts.append("".join(current))
    return parts


@dataclass
class CommandResult:
    code: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.code == 0


def log_event(message: str) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with LOG_FILE.open("a", encoding="utf-8") as handle:
            handle.write(f"[{timestamp}] {message}\n")
    except Exception:
        pass


def run_cmd(cmd: list[str], timeout: int = 25, check: bool = False) -> CommandResult:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        result = CommandResult(124, "", f"Timeout while running: {' '.join(cmd)}")
        if check:
            raise RuntimeError(result.stderr)
        return result
    except FileNotFoundError:
        result = CommandResult(127, "", f"Command not found: {cmd[0]}")
        if check:
            raise RuntimeError(result.stderr)
        return result

    result = CommandResult(proc.returncode, proc.stdout.strip(), proc.stderr.strip())
    if check and not result.ok:
        raise RuntimeError(result.stderr or result.stdout or f"Command failed: {' '.join(cmd)}")
    return result


def parse_ini_config(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    parser = configparser.ConfigParser()
    parser.read(path, encoding="utf-8")
    data: dict[str, str] = {}
    section = parser["fallback_hotspot"] if parser.has_section("fallback_hotspot") else parser.defaults()
    for key in CONFIG_KEYS:
        if key in section:
            data[key] = section.get(key, "")
    return data


def load_config(cli_args: argparse.Namespace) -> dict[str, str]:
    config: dict[str, str] = {k: str(v) for k, v in DEFAULTS.items()}

    cli_values = {
        "interface": cli_args.interface,
        "ssid": cli_args.ssid,
        "hotspot_password": cli_args.hotspot_password,
        "listen_ip": cli_args.listen_ip,
        "listen_prefix": cli_args.listen_prefix,
        "portal_port": cli_args.portal_port,
        "portal_user": cli_args.portal_user,
        "portal_password": cli_args.portal_password,
        "service_check_interval": cli_args.check_interval,
        "hotspot_connection_name": cli_args.hotspot_connection_name,
        "country": cli_args.country,
        "ap_band": cli_args.ap_band,
    }

    # Lowest priority: CLI
    for key, value in cli_values.items():
        if value not in (None, ""):
            config[key] = str(value)

    # Medium priority: user config
    user_cfg = parse_ini_config(USER_CONFIG)
    config.update(user_cfg)

    # Highest priority: system config
    system_cfg = parse_ini_config(SYSTEM_CONFIG)
    config.update(system_cfg)

    return config


def save_config(path: Path, values: dict[str, str]) -> None:
    parser = configparser.ConfigParser()
    parser["fallback_hotspot"] = values
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        parser.write(handle)


def ensure_root() -> None:
    if os.geteuid() != 0:
        raise SystemExit("This command must run as root.")


def has_nmcli() -> bool:
    return shutil.which("nmcli") is not None


def get_active_connections() -> list[dict[str, str]]:
    result = run_cmd(["nmcli", "-t", "-f", "NAME,UUID,DEVICE,TYPE,STATE", "connection", "show", "--active"])
    conns: list[dict[str, str]] = []
    if not result.ok:
        return conns
    for line in result.stdout.splitlines():
        parts = split_terse(line)
        if len(parts) < 5:
            continue
        name, uuid, device, raw_type, state = parts[:5]
        conn_type = NM_TYPE_ALIASES.get(raw_type, raw_type)
        mode = ""
        if conn_type == "wifi":
            mode_res = run_cmd(["nmcli", "-g", "802-11-wireless.mode", "connection", "show", "uuid", uuid])
            mode = mode_res.stdout.strip() if mode_res.ok else ""
        conns.append({
            "name": name,
            "uuid": uuid,
            "device": device,
            "type": conn_type,
            "mode": mode,
            "state": state,
        })
    return conns


def active_uplink_exists(interface: str, hotspot_connection_name: str, include_activating: bool = True) -> bool:
    states = {"activated", "activating"} if include_activating else {"activated"}
    for conn in get_active_connections():
        if conn["state"] not in states:
            continue
        if conn["name"] == hotspot_connection_name or conn["mode"] == "ap":
            continue
        if conn["type"] in {"ethernet", "gsm", "bridge", "bond", "vlan"}:
            return True
        if conn["type"] == "wifi" and conn["device"] == interface:
            return True
    return False


def hotspot_is_active(interface: str, hotspot_connection_name: str) -> bool:
    for conn in get_active_connections():
        if conn["device"] == interface and conn["name"] == hotspot_connection_name and conn["mode"] == "ap":
            return True
    return False


def nmcli_wifi_scan(interface: str) -> list[dict[str, str]]:
    run_cmd(["nmcli", "device", "wifi", "rescan", "ifname", interface], timeout=20)
    result = run_cmd([
        "nmcli", "-t", "-f", "IN-USE,SSID,SIGNAL,SECURITY,BARS", "device", "wifi", "list", "ifname", interface
    ], timeout=20)
    networks: list[dict[str, str]] = []
    seen: set[str] = set()
    if not result.ok:
        raise RuntimeError(result.stderr or "WLAN scan failed")
    for line in result.stdout.splitlines():
        parts = split_terse(line)
        if len(parts) < 5:
            continue
        in_use, ssid, signal, security, bars = parts[0], parts[1], parts[2], parts[3], parts[4]
        ssid = ssid.strip()
        if not ssid or ssid in seen:
            continue
        seen.add(ssid)
        networks.append({
            "in_use": "yes" if in_use == "*" else "no",
            "ssid": ssid,
            "signal": signal,
            "security": security or "open",
            "bars": bars,
        })
    networks.sort(key=lambda item: int(item["signal"] or 0), reverse=True)
    return networks


def ensure_hotspot_connection(config: dict[str, str]) -> None:
    conn_name = config["hotspot_connection_name"]
    ssid = config["ssid"]
    password = config["hotspot_password"]
    interface = config["interface"]
    ip_cidr = f"{config['listen_ip']}/{config['listen_prefix']}"

    exists = run_cmd(["nmcli", "connection", "show", conn_name])
    if not exists.ok:
        run_cmd([
            "nmcli", "connection", "add",
            "type", "wifi",
            "ifname", interface,
            "con-name", conn_name,
            "autoconnect", "no",
            "ssid", ssid,
        ], check=True)

    run_cmd([
        "nmcli", "connection", "modify", conn_name,
        "connection.interface-name", interface,
        "802-11-wireless.mode", "ap",
        "802-11-wireless.band", config["ap_band"],
        "802-11-wireless.ssid", ssid,
        "802-11-wireless-security.key-mgmt", "wpa-psk",
        "802-11-wireless-security.psk", password,
        "ipv4.method", "shared",
        "ipv4.addresses", ip_cidr,
        "ipv6.method", "ignore",
        "connection.autoconnect", "no",
    ], check=True)


def start_hotspot(config: dict[str, str]) -> None:
    ensure_root()
    ensure_hotspot_connection(config)
    result = run_cmd(["nmcli", "connection", "up", config["hotspot_connection_name"]], timeout=35)
    if not result.ok and "is already active" not in (result.stderr + result.stdout):
        raise RuntimeError(result.stderr or result.stdout or "Could not start hotspot")
    log_event(f"Hotspot started: {config['ssid']} @ {config['listen_ip']}")


def stop_hotspot(config: dict[str, str]) -> None:
    ensure_root()
    result = run_cmd(["nmcli", "connection", "down", config["hotspot_connection_name"]], timeout=20)
    if not result.ok and "is not active" not in (result.stderr + result.stdout):
        raise RuntimeError(result.stderr or result.stdout or "Could not stop hotspot")
    log_event("Hotspot stopped")


def hotspot_client_count(interface: str) -> int:
    iw = shutil.which("iw") or "/usr/sbin/iw"
    result = run_cmd([iw, "dev", interface, "station", "dump"], timeout=10)
    if not result.ok:
        return 0
    return sum(1 for line in result.stdout.splitlines() if line.startswith("Station "))


def saved_client_wifi_connections(hotspot_connection_name: str) -> list[dict[str, str]]:
    """Saved Wi-Fi client profiles (not AP mode) that are allowed to autoconnect."""
    result = run_cmd(["nmcli", "-t", "-f", "NAME,UUID,TYPE,AUTOCONNECT", "connection", "show"])
    profiles: list[dict[str, str]] = []
    if not result.ok:
        return profiles
    for line in result.stdout.splitlines():
        parts = split_terse(line)
        if len(parts) < 4:
            continue
        name, uuid, raw_type, autoconnect = parts[:4]
        if NM_TYPE_ALIASES.get(raw_type, raw_type) != "wifi" or name == hotspot_connection_name:
            continue
        if autoconnect != "yes":
            continue
        ssid_res = run_cmd(["nmcli", "-g", "802-11-wireless.ssid", "connection", "show", "uuid", uuid])
        mode_res = run_cmd(["nmcli", "-g", "802-11-wireless.mode", "connection", "show", "uuid", uuid])
        if not ssid_res.ok:
            continue
        ssid = split_terse(ssid_res.stdout.strip())[0] if ssid_res.stdout.strip() else ""
        mode = mode_res.stdout.strip() if mode_res.ok else ""
        if not ssid or mode == "ap":
            continue
        profiles.append({"name": name, "uuid": uuid, "ssid": ssid})
    return profiles


def visible_ssids(interface: str) -> set[str]:
    for _attempt in range(3):
        result = run_cmd([
            "nmcli", "-t", "-f", "SSID", "device", "wifi", "list", "ifname", interface, "--rescan", "yes"
        ], timeout=30)
        if result.ok:
            ssids = {split_terse(line)[0] for line in result.stdout.splitlines()}
            ssids.discard("")
            if ssids:
                return ssids
        time.sleep(3)
    return set()


def wait_for_uplink(config: dict[str, str], seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while True:
        if active_uplink_exists(config["interface"], config["hotspot_connection_name"], include_activating=False):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(2)


def try_known_networks(config: dict[str, str], window: int) -> str:
    """Briefly drop the hotspot and try to join a saved Wi-Fi network.

    Returns "no_known" (nothing tried, hotspot untouched), "connected",
    or "failed" (hotspot is down; caller restarts it).
    """
    interface = config["interface"]
    known = saved_client_wifi_connections(config["hotspot_connection_name"])
    if not known:
        return "no_known"
    stop_hotspot(config)
    # NetworkManager may autoconnect on its own once wlan0 is free.
    if wait_for_uplink(config, 10):
        return "connected"
    ssids = visible_ssids(interface)
    for profile in known:
        if profile["ssid"] not in ssids:
            continue
        log_event(f"Trying saved Wi-Fi network: {profile['ssid']}")
        result = run_cmd(
            ["nmcli", "--wait", str(window), "connection", "up", "uuid", profile["uuid"], "ifname", interface],
            timeout=window + 15,
        )
        if result.ok and wait_for_uplink(config, 5):
            return "connected"
    return "failed"


def connect_to_wifi(config: dict[str, str], ssid: str, password: str) -> None:
    ensure_root()
    interface = config["interface"]
    cmd = ["nmcli", "device", "wifi", "connect", ssid, "ifname", interface]
    if password:
        cmd.extend(["password", password])
    result = run_cmd(cmd, timeout=45)
    if not result.ok:
        raise RuntimeError(result.stderr or result.stdout or f"Could not connect to {ssid}")
    log_event(f"Connected to Wi-Fi network: {ssid}")


def hotspot_qr_base64(config: dict[str, str]) -> str | None:
    if qrcode is None:
        return None
    payload = f"WIFI:T:WPA;S:{escape_wifi_qr(config['ssid'])};P:{escape_wifi_qr(config['hotspot_password'])};;"
    image = qrcode.make(payload)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def escape_wifi_qr(value: str) -> str:
    escaped = value
    for char in ['\\', ';', ',', ':', '"']:
        escaped = escaped.replace(char, f"\\{char}")
    return escaped


def install_dependencies() -> None:
    ensure_root()
    apt = shutil.which("apt-get")
    if not apt:
        log_event("apt-get not found; skipping dependency installation")
        return
    run_cmd([apt, "update"], timeout=180)
    run_cmd([
        apt, "install", "-y",
        "network-manager",
        "python3-flask",
        "python3-qrcode",
        "python3-pil",
        "iw",
    ], timeout=300)


def install_assets(target_dir: Path) -> None:
    ensure_root()
    target_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(BASE_DIR / "fallback_hotspot.py", target_dir / "fallback_hotspot.py")

    for folder in ("templates", "static"):
        source = BASE_DIR / folder
        dest = target_dir / folder
        if dest.exists():
            shutil.rmtree(dest)
        shutil.copytree(source, dest)

    readme = BASE_DIR / "README.md"
    if readme.exists():
        shutil.copy2(readme, target_dir / "README.md")


def write_systemd_service(target_dir: Path) -> None:
    service = f"""[Unit]
Description=Fallback Hotspot Manager and Portal
After=network-online.target NetworkManager.service
Wants=network-online.target NetworkManager.service

[Service]
Type=simple
WorkingDirectory={target_dir}
ExecStart=/usr/bin/python3 {target_dir / 'fallback_hotspot.py'} --run-daemon
Restart=always
RestartSec=5
User=root

[Install]
WantedBy=multi-user.target
"""
    SERVICE_PATH.write_text(service, encoding="utf-8")


def write_dispatcher_hook(target_dir: Path) -> None:
    hook = f"""#!/bin/sh
# Trigger an immediate reconcile whenever NetworkManager state changes.
/usr/bin/python3 {target_dir / 'fallback_hotspot.py'} --reconcile-once >/dev/null 2>&1 || true
exit 0
"""
    DISPATCHER_PATH.write_text(hook, encoding="utf-8")
    DISPATCHER_PATH.chmod(0o755)


def create_default_system_config() -> None:
    if SYSTEM_CONFIG.exists():
        return
    save_config(SYSTEM_CONFIG, {k: str(v) for k, v in DEFAULTS.items()})


def setup_system(target_dir: Path) -> None:
    ensure_root()
    # The original only installed dependencies when nmcli was missing, so on
    # Raspberry Pi OS (which ships nmcli) Flask was never installed.
    if not has_nmcli() or Flask is None or qrcode is None or shutil.which("iw") is None:
        install_dependencies()
    install_assets(target_dir)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    create_default_system_config()
    write_systemd_service(target_dir)
    write_dispatcher_hook(target_dir)
    run_cmd(["systemctl", "daemon-reload"])
    run_cmd(["systemctl", "enable", "fallback-hotspot.service"])
    run_cmd(["systemctl", "restart", "fallback-hotspot.service"])
    log_event("Setup completed")


def current_status(config: dict[str, str]) -> dict[str, Any]:
    return {
        "uplink": active_uplink_exists(config["interface"], config["hotspot_connection_name"]),
        "hotspot_active": hotspot_is_active(config["interface"], config["hotspot_connection_name"]),
        "active_connections": get_active_connections(),
        "config_source_priority": [str(SYSTEM_CONFIG), str(USER_CONFIG), "CLI"],
    }


def reconcile(config: dict[str, str], manual: bool = False) -> str:
    """One-shot pass (used by the NetworkManager dispatcher hook).

    Only ever *stops* the hotspot when an uplink appears. Starting it is
    left to the daemon, which waits `fallback_delay` seconds first; starting
    it from here fired on early boot events and grabbed wlan0 before the
    saved Wi-Fi had a chance to connect.
    """
    uplink = active_uplink_exists(config["interface"], config["hotspot_connection_name"])
    hotspot_active = hotspot_is_active(config["interface"], config["hotspot_connection_name"])

    if uplink and hotspot_active:
        stop_hotspot(config)
        return "Known uplink detected, hotspot stopped"
    if uplink:
        return "Known uplink detected, hotspot not needed"
    if hotspot_active:
        return "No uplink detected, hotspot remains active"
    return "No uplink detected, the service starts the hotspot after the fallback delay"


class MonitorDaemon:
    def __init__(self, config: dict[str, str]):
        self.config = config
        self._stop = threading.Event()

    def stop(self, *_args: Any) -> None:
        self._stop.set()

    def is_stopped(self) -> bool:
        return self._stop.is_set()

    def run(self) -> None:
        cfg = self.config
        interface = cfg["interface"]
        conn_name = cfg["hotspot_connection_name"]
        interval = max(5, int(cfg["service_check_interval"]))
        delay = max(0, int(cfg.get("fallback_delay", DEFAULTS["fallback_delay"])))
        retry_interval = max(0, int(cfg.get("retry_interval", DEFAULTS["retry_interval"])))
        window = max(15, int(cfg.get("retry_window", DEFAULTS["retry_window"])))

        no_uplink_since: float | None = None
        last_attempt = time.monotonic()
        last_message = ""
        log_event(f"Monitor daemon started (fallback delay {delay}s, retry interval {retry_interval}s)")

        while not self._stop.is_set():
            try:
                now = time.monotonic()
                uplink = active_uplink_exists(interface, conn_name)
                hotspot = hotspot_is_active(interface, conn_name)

                if uplink:
                    no_uplink_since = None
                    if hotspot:
                        stop_hotspot(cfg)
                        message = "Known uplink detected, hotspot stopped"
                    else:
                        message = "Known uplink present"
                elif hotspot:
                    if retry_interval and now - last_attempt >= retry_interval:
                        clients = hotspot_client_count(interface)
                        if clients:
                            message = "Hotspot in use by a client, postponing Wi-Fi retry"
                        else:
                            outcome = try_known_networks(cfg, window)
                            last_attempt = time.monotonic()
                            if outcome == "connected":
                                no_uplink_since = None
                                message = "Reconnected to a saved Wi-Fi network"
                            elif outcome == "failed":
                                start_hotspot(cfg)
                                message = "No saved Wi-Fi network reachable, hotspot restarted"
                            else:
                                message = "No saved Wi-Fi networks to retry, hotspot remains active"
                    else:
                        message = "No uplink, hotspot active"
                else:
                    if no_uplink_since is None:
                        no_uplink_since = now
                    if now - no_uplink_since >= delay:
                        start_hotspot(cfg)
                        last_attempt = time.monotonic()
                        message = f"No uplink for {int(now - no_uplink_since)}s, hotspot started"
                    else:
                        message = f"No uplink, waiting up to {delay}s before starting the hotspot"

                # Only log changes, so the SD card isn't written every 15 s.
                if message != last_message:
                    log_event(message)
                    last_message = message
            except Exception as exc:
                log_event(f"Reconcile error: {exc}")
                last_message = ""
            self._stop.wait(interval)
        log_event("Monitor daemon stopped")


def wait_until_bindable(ip: str, port: int, stop_event: threading.Event) -> bool:
    """The portal listens on the hotspot IP, which only exists while the
    hotspot is up. The original called app.run() immediately, which failed
    and made systemd restart the service every 5 s."""
    logged = False
    while not stop_event.is_set():
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                probe.bind((ip, port))
            return True
        except OSError as exc:
            if not logged:
                log_event(f"Portal waiting for {ip}:{port} ({exc.strerror})")
                logged = True
            stop_event.wait(3)
    return False


def tail_log(limit: int = 50) -> list[str]:
    if not LOG_FILE.exists():
        return []
    lines = LOG_FILE.read_text(encoding="utf-8", errors="ignore").splitlines()
    return lines[-limit:]


def build_flask_app(config: dict[str, str]) -> Flask:
    if Flask is None:
        raise RuntimeError("Flask is not installed. Install python3-flask.")

    app = Flask(__name__, template_folder=str(BASE_DIR / "templates"), static_folder=str(BASE_DIR / "static"))
    app.secret_key = config["flask_secret"]

    def logged_in() -> bool:
        return bool(session.get("logged_in"))

    @app.context_processor
    def inject_state() -> dict[str, Any]:
        return {
            "hotspot_config": config,
            "qr_base64": hotspot_qr_base64(config),
        }

    @app.route("/login", methods=["GET", "POST"])
    def login() -> Any:
        if request.method == "POST":
            username = request.form.get("username", "")
            password = request.form.get("password", "")
            if username == config["portal_user"] and password == config["portal_password"]:
                session["logged_in"] = True
                flash("Login erfolgreich.", "success")
                return redirect(url_for("index"))
            flash("Ungültige Zugangsdaten.", "error")
        return render_template("login.html")

    @app.route("/logout")
    def logout() -> Any:
        session.clear()
        flash("Abgemeldet.", "success")
        return redirect(url_for("login"))

    @app.route("/")
    @app.route("/index")
    def index() -> Any:
        if not logged_in():
            return redirect(url_for("login"))
        try:
            networks = nmcli_wifi_scan(config["interface"])
        except Exception as exc:
            flash(str(exc), "error")
            networks = []
        status = current_status(config)
        return render_template("index.html", networks=networks, status=status, log_lines=tail_log())

    @app.route("/scan")
    def scan() -> Any:
        if not logged_in():
            return redirect(url_for("login"))
        return redirect(url_for("index"))

    @app.route("/connect", methods=["POST"])
    def connect() -> Any:
        if not logged_in():
            return redirect(url_for("login"))
        ssid = request.form.get("ssid", "").strip()
        password = request.form.get("password", "")
        if not ssid:
            flash("SSID fehlt.", "error")
            return redirect(url_for("index"))
        try:
            connect_to_wifi(config, ssid, password)
            stop_hotspot(config)
            flash(f"Verbindung mit {ssid} gespeichert und gestartet.", "success")
        except Exception as exc:
            flash(str(exc), "error")
        return redirect(url_for("index"))

    @app.route("/hotspot", methods=["POST"])
    def hotspot() -> Any:
        if not logged_in():
            return redirect(url_for("login"))
        config["ssid"] = request.form.get("ssid", config["ssid"]).strip() or config["ssid"]
        config["hotspot_password"] = request.form.get("hotspot_password", config["hotspot_password"])
        config["listen_ip"] = request.form.get("listen_ip", config["listen_ip"]).strip() or config["listen_ip"]
        config["portal_password"] = request.form.get("portal_password", config["portal_password"])
        destination = SYSTEM_CONFIG if os.geteuid() == 0 else USER_CONFIG
        persisted = {k: config[k] for k in DEFAULTS.keys() if k in config}
        try:
            save_config(destination, persisted)
            ensure_hotspot_connection(config)
            if hotspot_is_active(config["interface"], config["hotspot_connection_name"]):
                stop_hotspot(config)
                start_hotspot(config)
            flash(f"Hotspot-Konfiguration gespeichert in {destination}", "success")
        except Exception as exc:
            flash(str(exc), "error")
        return redirect(url_for("index"))

    @app.route("/generate_204")
    @app.route("/hotspot-detect.html")
    @app.route("/ncsi.txt")
    @app.route("/connecttest.txt")
    def captive_helper() -> Any:
        return redirect(url_for("index"), code=302)

    return app


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Fallback Hotspot Manager for Raspberry Pi OS")
    parser.add_argument("--setup", action="store_true", help="Install dependencies, assets, service and dispatcher hook")
    parser.add_argument("--run-daemon", action="store_true", help="Run background monitor and portal")
    parser.add_argument("--reconcile-once", action="store_true", help="Perform one reconcile pass")
    parser.add_argument("--start-hotspot", action="store_true", help="Start hotspot manually")
    parser.add_argument("--stop-hotspot", action="store_true", help="Stop hotspot manually")
    parser.add_argument("--status", action="store_true", help="Print current status as JSON")
    parser.add_argument("--ssid")
    parser.add_argument("--hotspot-password")
    parser.add_argument("--listen-ip")
    parser.add_argument("--listen-prefix")
    parser.add_argument("--portal-port")
    parser.add_argument("--portal-user")
    parser.add_argument("--portal-password")
    parser.add_argument("--interface")
    parser.add_argument("--check-interval")
    parser.add_argument("--hotspot-connection-name")
    parser.add_argument("--install-dir", default=str(DEFAULT_INSTALL_DIR))
    parser.add_argument("--country")
    parser.add_argument("--ap-band")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    config = load_config(args)

    if args.setup:
        setup_system(Path(args.install_dir))
        print("Setup completed.")
        return 0

    if not has_nmcli():
        print("nmcli / NetworkManager not found.", file=sys.stderr)
        return 2

    try:
        if args.start_hotspot:
            start_hotspot(config)
            print("Hotspot started.")
            return 0
        if args.stop_hotspot:
            stop_hotspot(config)
            print("Hotspot stopped.")
            return 0
        if args.reconcile_once:
            print(reconcile(config, manual=True))
            return 0
        if args.status:
            print(json.dumps(current_status(config), indent=2))
            return 0
        if args.run_daemon:
            app = build_flask_app(config)
            daemon = MonitorDaemon(config)

            def terminate(*_args: Any) -> None:
                # Setting a flag alone never stopped app.run(), so
                # `systemctl stop` hung until systemd's SIGKILL.
                daemon.stop()
                raise SystemExit(0)

            signal.signal(signal.SIGTERM, terminate)
            signal.signal(signal.SIGINT, terminate)
            thread = threading.Thread(target=daemon.run, daemon=True)
            thread.start()
            listen_ip = config["listen_ip"]
            port = int(config["portal_port"])
            while not daemon.is_stopped():
                if not wait_until_bindable(listen_ip, port, daemon._stop):
                    break
                try:
                    log_event(f"Portal listening on http://{listen_ip}:{port}")
                    app.run(host=listen_ip, port=port, debug=False, use_reloader=False)
                except (OSError, SystemExit) as exc:
                    if daemon.is_stopped():
                        break
                    # werkzeug calls sys.exit(1) when bind fails (race with
                    # the hotspot going down); wait and try again.
                    log_event(f"Portal stopped ({exc!r}), retrying")
                    time.sleep(5)
            daemon.stop()
            return 0
    except Exception as exc:
        log_event(f"Fatal error: {exc}")
        print(str(exc), file=sys.stderr)
        return 1

    print("Nothing to do. Use --help.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
