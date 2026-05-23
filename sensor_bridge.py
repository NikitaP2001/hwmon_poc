#!/usr/bin/env python3
"""
sensor_bridge.py  —  Host-side sensor bridge for HPC ARM hwmon emulation.

Reads live CPU power/temperature from LibreHardwareMonitor REST API
(fallback: static HPC test values), maps them onto a platform-specific
sensor layout, and streams JSON lines to the QEMU guest via a virtio-serial
TCP socket.  Periodically verifies that the guest's /run/hwmon_emu/ files
match what was sent.

Usage:
  python sensor_bridge.py --profile neoverse
  python sensor_bridge.py --profile thunderx2 --verify
  python sensor_bridge.py --profile a64fx --lhm-port 8085 --log-level DEBUG
  python sensor_bridge.py --profile neoverse --guest-setup   # print guest install cmds
"""

import argparse
import base64
import json
import logging
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Dict, Optional, Tuple

# ── constants ──────────────────────────────────────────────────────────────────

VERSION          = "1.0.0"
DEFAULT_PORT     = 9001          # QEMU chardev socket port (QEMU = TCP server)
DEFAULT_LHM_PORT = 8085          # LibreHardwareMonitor REST port
DEFAULT_SSH_PORT = 2222          # guest SSH forward
SSH_USER         = "root"
SSH_HOST         = "127.0.0.1"
SSH_PASS         = ""            # root has no password
HWMON_EMU_ROOT   = "/run/hwmon_emu"
PROFILES_DIR     = Path(__file__).parent / "profiles"

# Static fallback values that look realistic for an HPC arm board under load
_STATIC = {"cpu_package_watts": 120.0, "cpu_temp_celsius": 62.0}

# ── LHM data source ────────────────────────────────────────────────────────────

def _lhm_search(node: dict, sensor_type: str, name_fragment: str) -> Optional[float]:
    """Recursively search LHM JSON tree for a matching sensor value."""
    if node.get("SensorType") == sensor_type and name_fragment.lower() in node.get("Text", "").lower():
        try:
            return float(node["Value"].split()[0])
        except (ValueError, IndexError, KeyError):
            pass
    for child in node.get("Children", []):
        result = _lhm_search(child, sensor_type, name_fragment)
        if result is not None:
            return result
    return None


def read_lhm(lhm_port: int) -> Tuple[Optional[float], Optional[float]]:
    """Return (cpu_package_watts, cpu_temp_celsius) from LHM REST API, or (None, None)."""
    try:
        url = f"http://localhost:{lhm_port}/data.json"
        with urllib.request.urlopen(url, timeout=2) as resp:
            root = json.loads(resp.read())
        return (
            _lhm_search(root, "Power",       "CPU Package"),
            _lhm_search(root, "Temperature", "CPU Package"),
        )
    except Exception:
        return None, None


def get_host_data(lhm_port: int, log: logging.Logger) -> Dict[str, float]:
    pkg_w, pkg_t = read_lhm(lhm_port)
    if pkg_w is None:
        log.debug("LHM not reachable on port %d — using static fallback values", lhm_port)
        return dict(_STATIC)
    data = {
        "cpu_package_watts": pkg_w,
        "cpu_temp_celsius":  pkg_t if pkg_t is not None else _STATIC["cpu_temp_celsius"],
    }
    log.debug("LHM: pkg_watts=%.1f  pkg_temp=%.1f°C", data["cpu_package_watts"], data["cpu_temp_celsius"])
    return data

# ── profile loading & sensor computation ──────────────────────────────────────

def load_profile(name: str) -> dict:
    path = PROFILES_DIR / f"{name}.json"
    if not path.exists():
        raise FileNotFoundError(f"Profile not found: {path}")
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def compute_sensor_map(profile: dict, host_data: Dict[str, float]) -> Dict[int, Dict[str, str]]:
    """
    Returns {hwmon_index: {filename: string_value}} ready to send to guest.
    Derived sensor formula:  value = int(source * scale + offset)
    """
    result: Dict[int, Dict[str, str]] = {}
    for entry in profile["hwmon_entries"]:
        idx   = entry["index"]
        files: Dict[str, str] = {"name": entry["driver"]}
        for fname, spec in entry["sensors"].items():
            if spec["type"] == "static":
                files[fname] = spec["value"]
            elif spec["type"] == "derived":
                raw = host_data.get(spec["source"], 0.0)
                val = int(raw * spec.get("scale", 1) + spec.get("offset", 0))
                files[fname] = str(val)
        result[idx] = files
    return result

# ── wire protocol ──────────────────────────────────────────────────────────────

def build_message(sensor_map: Dict[int, Dict[str, str]], ts: float) -> bytes:
    payload = {
        "ts":    ts,
        "root":  HWMON_EMU_ROOT,
        "hwmon": [{"index": k, "files": v} for k, v in sensor_map.items()],
    }
    return (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")

# ── guest SSH helpers (passwordless root, no key needed) ────────────────────


def _ssh_args(ssh_port: int) -> list:
    """Base ssh args for passwordless root login."""
    return [
        "ssh", "-p", str(ssh_port),
        "-o", "StrictHostKeyChecking=no",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=8",
        "-o", "LogLevel=ERROR",
    ]


def ssh_run(cmd: str, ssh_port: int, ssh_pass: str = SSH_PASS) -> Optional[str]:
    """Run cmd in the guest as root (passwordless).  Returns None on any failure."""
    try:
        r = subprocess.run(
            _ssh_args(ssh_port) + [f"{SSH_USER}@{SSH_HOST}", cmd],
            capture_output=True, text=True, timeout=15,
        )
        return r.stdout.strip() if r.returncode == 0 else None
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return None


def scp_put(local: Path, remote_path: str, ssh_port: int, ssh_pass: str = SSH_PASS) -> bool:
    """Upload local file to guest via SCP as root."""
    try:
        r = subprocess.run(
            ["scp", "-P", str(ssh_port),
             "-o", "StrictHostKeyChecking=no",
             "-o", "LogLevel=ERROR",
             str(local), f"{SSH_USER}@{SSH_HOST}:{remote_path}"],
            capture_output=True, text=True, timeout=30,
        )
        return r.returncode == 0
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False


def verify_against_guest(
    profile: dict,
    sensor_map: Dict[int, Dict[str, str]],
    ssh_port: int,
    log: logging.Logger,
    ssh_pass: str = SSH_PASS,
) -> bool:
    """
    Dump all hwmon_emu files in a single SSH call and compare to what bridge sent.
    Uses grep -r to read every file at once — O(1) connections regardless of sensor count.
    """
    log.info("── Guest verification (SSH :%d) ──────────────────", ssh_port)

    # Single SSH: emit "path:value" lines for every file under HWMON_EMU_ROOT
    raw = ssh_run(f"grep -r '' {HWMON_EMU_ROOT}/ 2>/dev/null", ssh_port, ssh_pass)
    if raw is None:
        log.error("  [SSH_FAIL] Cannot reach guest at port %d", ssh_port)
        return False

    # Parse output into {relative_path: value}
    guest_values: Dict[str, str] = {}
    for line in raw.splitlines():
        if ":" in line:
            path, _, val = line.partition(":")
            # strip HWMON_EMU_ROOT prefix, normalise to "hwmonN/filename"
            rel = path.replace(HWMON_EMU_ROOT + "/", "").strip()
            guest_values[rel] = val.strip()

    all_ok = True
    for idx, files in sensor_map.items():
        for fname, expected in files.items():
            key    = f"hwmon{idx}/{fname}"
            actual = guest_values.get(key, "MISSING")
            match  = actual == expected
            tag    = "OK      " if match else "MISMATCH"
            if match:
                log.info("  [%s] %-30s  bridge=%-14s  guest=%s", tag, key, expected, actual)
            else:
                log.warning("  [%s] %-30s  bridge=%-14s  guest=%s", tag, key, expected, actual)
                all_ok = False
    return all_ok


# ── automated guest install ────────────────────────────────────────────────────


def _pub_key(log: logging.Logger) -> str:
    """Return the public key string, or empty string if key doesn't exist yet."""
    pub = Path(str(SSH_KEY_FILE) + ".pub")
    if pub.exists():
        return pub.read_text(encoding="utf-8").strip()
    log.warning("Public key not found at %s", pub)
    return ""


def _generate_key(log: logging.Logger) -> bool:
    if SSH_KEY_FILE.exists():
        log.info("SSH key already exists at %s", SSH_KEY_FILE)
        return True
    log.info("Generating SSH key pair at %s", SSH_KEY_FILE)
    r = subprocess.run(
        ["ssh-keygen", "-t", "ed25519", "-N", "", "-f", str(SSH_KEY_FILE)],
        capture_output=True, text=True,
    )
    if r.returncode != 0:
        log.error("ssh-keygen failed: %s", r.stderr.strip())
        return False
    log.info("Key generated OK")
    return True


def install_guest_daemon(ssh_port: int, ssh_pass: str, log: logging.Logger) -> bool:
    """
    Generate an SSH key pair, then write + launch guest_install.ps1 which:
      - copies the daemon into the guest (user types password once)
      - installs it as a systemd service
      - adds the generated public key to authorized_keys
    After the script exits, key-based SSH works for --verify.
    """
    daemon_src = Path(__file__).parent / "guest_sensor_daemon.py"
    if not daemon_src.exists():
        log.error("guest_sensor_daemon.py not found at %s", daemon_src)
        return False

    if not _generate_key(log):
        return False

    pub_key = _pub_key(log)
    daemon_content = daemon_src.read_text(encoding="utf-8")

    # ── embed daemon content as a base64 blob to avoid quoting hell ──────────
    daemon_b64 = base64.b64encode(daemon_content.encode("utf-8")).decode("ascii")

    ps_script = f"""\
# guest_install.ps1 — auto-generated by sensor_bridge.py --install-guest
# Run this script once to install the hwmon sensor daemon in the QEMU guest.
# You will be prompted for the guest password (default: user) up to 3 times.
$ErrorActionPreference = "Continue"
$PORT  = {ssh_port}
$USER  = "{SSH_USER}"
$HOST_ = "{SSH_HOST}"
$KEY   = "{SSH_KEY_FILE}"
$HWMON_ROOT = "{HWMON_EMU_ROOT}"

function SSH($cmd) {{
    & ssh -p $PORT -o StrictHostKeyChecking=no -o LogLevel=ERROR -i $KEY `
        "$USER@$HOST_" $cmd
}}

Write-Host ""
Write-Host "=== Step 1: copy daemon to guest (enter guest password: {ssh_pass}) ===" -ForegroundColor Cyan
$daemonB64 = "{daemon_b64}"
& ssh -p $PORT -o StrictHostKeyChecking=no -o LogLevel=ERROR `
    "$USER@$HOST_" "echo $daemonB64 | base64 -d > /home/user/guest_sensor_daemon.py && echo COPY_OK"

Write-Host ""
Write-Host "=== Step 2: install authorized key (enter guest password: {ssh_pass}) ===" -ForegroundColor Cyan
$pub = "{pub_key}"
& ssh -p $PORT -o StrictHostKeyChecking=no -o LogLevel=ERROR `
    "$USER@$HOST_" "mkdir -p ~/.ssh && chmod 700 ~/.ssh && echo '$pub' >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys && echo KEY_OK"

Write-Host ""
Write-Host "=== Step 3: install daemon + systemd unit (key auth, no more password) ===" -ForegroundColor Cyan
SSH "sudo cp /home/user/guest_sensor_daemon.py /usr/local/bin/guest_sensor_daemon.py && sudo chmod +x /usr/local/bin/guest_sensor_daemon.py && echo INSTALL_OK"

$unit = @'
[Unit]
Description=HPC hwmon sensor emulation daemon
After=network.target

[Service]
ExecStart=/usr/bin/python3 /usr/local/bin/guest_sensor_daemon.py
Restart=always
RestartSec=3
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
'@
$unit | SSH "sudo tee /etc/systemd/system/sensor-daemon.service > /dev/null && echo UNIT_OK"

SSH "sudo systemctl daemon-reload && sudo systemctl enable sensor-daemon && sudo systemctl restart sensor-daemon && echo SERVICE_OK"
SSH "sudo mkdir -p $HWMON_ROOT && sudo chmod 777 $HWMON_ROOT && echo HWMON_DIR_OK"
SSH "sudo systemctl is-active sensor-daemon"

Write-Host ""
Write-Host "=== Done. Guest daemon installed. ===" -ForegroundColor Green
Write-Host "    Verify with: ssh -p $PORT -i $KEY $USER@$HOST_ 'ls $HWMON_ROOT'"
Read-Host "Press Enter to close"
"""

    ps_path = Path(__file__).parent / "guest_install.ps1"
    ps_path.write_text(ps_script, encoding="utf-8")
    log.info("Generated: %s", ps_path)
    log.info("Launching install script in a new window — follow the prompts there.")
    log.info("Password when prompted: %s", ssh_pass)

    subprocess.Popen(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps_path)],
        creationflags=subprocess.CREATE_NEW_CONSOLE,
    )

    # wait until key auth works (guest is installed)
    log.info("Waiting for key auth to succeed (up to 120 s)…")
    deadline = time.time() + 120
    while time.time() < deadline:
        result = ssh_run("echo ready", ssh_port)
        if result == "ready":
            log.info("Key auth confirmed — guest daemon is reachable.")
            return True
        time.sleep(3)

    log.warning("Key auth not confirmed within 120 s. Check the install window.")
    return False

# ── TCP connect to QEMU chardev socket ────────────────────────────────────────

def connect_to_qemu(port: int, log: logging.Logger) -> socket.socket:
    """
    QEMU opens -chardev socket,server=on,wait=off on `port`.
    We connect as a client.  Retries indefinitely until QEMU is up.
    """
    while True:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.connect(("127.0.0.1", port))
            log.info("Connected to QEMU chardev socket on port %d", port)
            return s
        except (ConnectionRefusedError, OSError):
            log.debug("QEMU not ready on port %d, retrying in 2 s…", port)
            s.close()
            time.sleep(2)

# ── main bridge loop ───────────────────────────────────────────────────────────

def run_bridge(
    profile_name: str,
    qemu_port:    int,
    lhm_port:     int,
    do_verify:    bool,
    ssh_port:     int,
    ssh_pass:     str,
    log:          logging.Logger,
):
    profile = load_profile(profile_name)
    log.info("Profile : %s — %s", profile["name"], profile["description"])
    log.info("QEMU port: %d  |  LHM port: %d  |  verify: %s", qemu_port, lhm_port, do_verify)

    last_verify_ts = 0.0

    while True:
        conn = connect_to_qemu(qemu_port, log)
        try:
            while True:
                host_data  = get_host_data(lhm_port, log)
                sensor_map = compute_sensor_map(profile, host_data)
                ts         = time.time()

                # ── log every sensor value being sent ──────────────────────
                log.info("Sending sensor snapshot  ts=%.3f", ts)
                for idx, files in sensor_map.items():
                    for fname, val in files.items():
                        log.info("  hwmon%d/%-22s = %s", idx, fname, val)

                msg = build_message(sensor_map, ts)
                try:
                    conn.sendall(msg)
                except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                    log.warning("QEMU socket disconnected: %s — reconnecting…", exc)
                    break

                # ── periodic verification ──────────────────────────────────
                if do_verify and (ts - last_verify_ts > 15.0):
                    verify_against_guest(profile, sensor_map, ssh_port, log, ssh_pass)
                    last_verify_ts = ts

                time.sleep(2.0)
        finally:
            conn.close()

# ── guest setup helper ─────────────────────────────────────────────────────────

GUEST_SETUP_MSG = """\
─────────────────────────────────────────────────────────────────────
Run these commands ONCE inside the QEMU guest (after first boot):
─────────────────────────────────────────────────────────────────────
# 1. Copy the daemon into the guest (from host):
scp -P 2222 {script_dir}/guest_sensor_daemon.py user@localhost:/home/user/

# 2. Inside the guest — install daemon and systemd unit:
sudo cp /home/user/guest_sensor_daemon.py /usr/local/bin/guest_sensor_daemon.py
sudo chmod +x /usr/local/bin/guest_sensor_daemon.py

sudo tee /etc/systemd/system/sensor-daemon.service > /dev/null <<'EOF'
[Unit]
Description=HPC hwmon sensor emulation daemon
After=network.target

[Service]
ExecStart=/usr/bin/python3 /usr/local/bin/guest_sensor_daemon.py
Restart=always
RestartSec=3
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now sensor-daemon

# 3. Verify daemon is running:
sudo systemctl status sensor-daemon
journalctl -u sensor-daemon -f

# 4. Check hwmon_emu files (after bridge is running on host):
ls -la /run/hwmon_emu/hwmon0/
cat /run/hwmon_emu/hwmon0/power1_input
─────────────────────────────────────────────────────────────────────
"""

# ── entry point ───────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser(
        description="sensor_bridge.py — HPC ARM hwmon emulation host bridge"
    )
    ap.add_argument("--profile",    choices=["neoverse", "thunderx2", "a64fx"],
                    help="Platform sensor profile (required unless --install-guest)")
    ap.add_argument("--port",       type=int, default=DEFAULT_PORT,
                    help=f"QEMU chardev socket port (default {DEFAULT_PORT})")
    ap.add_argument("--lhm-port",   type=int, default=DEFAULT_LHM_PORT,
                    help=f"LibreHardwareMonitor REST port (default {DEFAULT_LHM_PORT})")
    ap.add_argument("--ssh-port",   type=int, default=DEFAULT_SSH_PORT,
                    help=f"Guest SSH forward port (default {DEFAULT_SSH_PORT})")
    ap.add_argument("--verify",     action="store_true",
                    help="Periodically SSH into guest to verify hwmon_emu files match")
    ap.add_argument("--log-level",  default="INFO",
                    choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    ap.add_argument("--ssh-pass",   default=SSH_PASS,
                    help=f"Guest SSH password for sshpass (default '{SSH_PASS}')")
    ap.add_argument("--guest-setup", action="store_true",
                    help="Print guest installation instructions and exit")
    ap.add_argument("--install-guest", action="store_true",
                    help="Automatically install guest_sensor_daemon.py into the guest via SCP+SSH")
    args = ap.parse_args()

    if args.guest_setup:
        print(GUEST_SETUP_MSG.format(script_dir=Path(__file__).parent))
        return

    # ── logging: stdout + per-profile file (or generic for install) ───────────
    log_name = args.profile if args.profile else "install"
    log_file = Path(__file__).parent / f"bridge_{log_name}.log"
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)-8s %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(log_file, mode="a", encoding="utf-8"),
        ],
    )
    log = logging.getLogger("sensor_bridge")
    log.info("═" * 60)
    log.info("sensor_bridge.py v%s", VERSION)
    log.info("═" * 60)

    if args.install_guest:
        install_guest_daemon(args.ssh_port, args.ssh_pass, log)
        return

    if not args.profile:
        ap.error("--profile is required unless --install-guest is used")

    log.info("Profile: %s  |  Log: %s", args.profile, log_file)

    try:
        run_bridge(args.profile, args.port, args.lhm_port, args.verify, args.ssh_port, args.ssh_pass, log)
    except KeyboardInterrupt:
        log.info("Interrupted — shutting down.")


if __name__ == "__main__":
    main()
