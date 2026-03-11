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
}

CONFIG_KEYS = set(DEFAULTS.keys())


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
    result = run_cmd(["nmcli", "-t", "-f", "NAME,DEVICE,TYPE", "connection", "show", "--active"])
    conns: list[dict[str, str]] = []
    if not result.ok:
        return conns
    for line in result.stdout.splitlines():
        parts = line.split(":")
        if len(parts) < 3:
            continue
        name, device, conn_type = parts[0], parts[1], parts[2]
        mode = ""
        if conn_type == "wifi":
            mode_res = run_cmd(["nmcli", "-g", "802-11-wireless.mode", "connection", "show", name])
            mode = mode_res.stdout.strip() if mode_res.ok else ""
        conns.append({"name": name, "device": device, "type": conn_type, "mode": mode})
    return conns


def active_uplink_exists(interface: str, hotspot_connection_name: str) -> bool:
    for conn in get_active_connections():
        if conn["type"] in {"ethernet", "gsm", "bridge", "bond", "vlan"}:
            return True
        if conn["type"] == "wifi" and conn["device"] == interface and conn["mode"] != "ap":
            return True
        if conn["name"] == hotspot_connection_name and conn["mode"] == "ap":
            continue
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
        parts = line.split(":")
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
    if not has_nmcli():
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
    uplink = active_uplink_exists(config["interface"], config["hotspot_connection_name"])
    hotspot_active = hotspot_is_active(config["interface"], config["hotspot_connection_name"])

    if uplink and hotspot_active:
        stop_hotspot(config)
        return "Known uplink detected, hotspot stopped"
    if not uplink and not hotspot_active:
        start_hotspot(config)
        return "No uplink detected, hotspot started"
    if uplink:
        return "Known uplink detected, hotspot remains stopped"
    return "No uplink detected, hotspot remains active"


class MonitorDaemon:
    def __init__(self, config: dict[str, str]):
        self.config = config
        self._stop = threading.Event()

    def stop(self, *_args: Any) -> None:
        self._stop.set()

    def run(self) -> None:
        interval = max(5, int(self.config["service_check_interval"]))
        log_event("Monitor daemon started")
        while not self._stop.is_set():
            try:
                message = reconcile(self.config)
                log_event(message)
            except Exception as exc:
                log_event(f"Reconcile error: {exc}")
            self._stop.wait(interval)
        log_event("Monitor daemon stopped")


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
            signal.signal(signal.SIGTERM, daemon.stop)
            signal.signal(signal.SIGINT, daemon.stop)
            thread = threading.Thread(target=daemon.run, daemon=True)
            thread.start()
            app.run(host=config["listen_ip"], port=int(config["portal_port"]), debug=False, use_reloader=False)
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
