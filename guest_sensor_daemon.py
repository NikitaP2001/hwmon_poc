#!/usr/bin/env python3
"""
guest_sensor_daemon.py  —  Runs INSIDE the QEMU guest.

Reads JSON-line sensor updates from the virtio-serial port connected to the
host bridge, then writes each sensor file into /run/hwmon_emu/ in the same
structure as /sys/class/hwmon/ (so hwmon.py POC can use either path).

Install via:  python sensor_bridge.py --profile neoverse --guest-setup

Virtio-serial port appears as:
  /dev/virtio-ports/org.sensor.0   (preferred — stable symlink)
  /dev/vport0p0                    (fallback)
"""

import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Optional

# ── configuration ─────────────────────────────────────────────────────────────

VPORT_CANDIDATES = [
    "/dev/virtio-ports/org.sensor.0",
    "/dev/vport0p0",
    "/dev/vport1p0",
]
LOG_FILE = "/var/log/sensor_daemon.log"

# ── helpers ───────────────────────────────────────────────────────────────────

def find_vport() -> Optional[str]:
    # Ensure the virtio_console kernel module is loaded
    os.system("modprobe virtio_console 2>/dev/null")
    for p in VPORT_CANDIDATES:
        if os.path.exists(p):
            return p
    return None


def apply_message(msg: dict, log: logging.Logger):
    """Write every sensor file from the received message to the hwmon_emu tree."""
    root = Path(msg["root"])
    root.mkdir(parents=True, exist_ok=True)
    for entry in msg["hwmon"]:
        hwmon_dir = root / f"hwmon{entry['index']}"
        hwmon_dir.mkdir(exist_ok=True)
        for fname, value in entry["files"].items():
            fpath = hwmon_dir / fname
            fpath.write_text(str(value) + "\n", encoding="utf-8")
    log.info("hwmon_emu updated  ts=%.3f  entries=%d", msg.get("ts", 0), len(msg["hwmon"]))

# ── main read loop ─────────────────────────────────────────────────────────────

def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-8s %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(LOG_FILE, mode="a", encoding="utf-8"),
        ],
    )
    log = logging.getLogger("sensor_daemon")
    log.info("guest_sensor_daemon starting — looking for virtio-serial port…")

    # ── find vport (wait indefinitely until present) ──────────────────────────
    vport = None
    while vport is None:
        vport = find_vport()
        if vport is None:
            log.warning("No virtio-serial port found, retrying in 3 s…")
            time.sleep(3)
    log.info("Using virtio port: %s", vport)

    buf = b""

    # ── outer reconnect loop ──────────────────────────────────────────────────
    while True:
        try:
            with open(vport, "rb", buffering=0) as fh:
                log.info("Port opened — waiting for host bridge data…")
                while True:
                    chunk = fh.read(4096)
                    if not chunk:
                        log.warning("EOF on %s — will reopen in 1 s…", vport)
                        time.sleep(1)
                        break
                    buf += chunk
                    # process every complete newline-delimited JSON message
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            msg = json.loads(line.decode("utf-8"))
                            apply_message(msg, log)
                        except (json.JSONDecodeError, KeyError, OSError) as exc:
                            log.error("Bad message: %s  raw=%r", exc, line[:120])
        except OSError as exc:
            log.error("vport error: %s — retry in 3 s…", exc)
            buf = b""
            time.sleep(3)


if __name__ == "__main__":
    main()
