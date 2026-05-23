#!/usr/bin/env python3
"""
hwmon.py — Universal Linux hwmon power/temperature reader.

Discovers sensor hardware by enumerating /sys/class/hwmon/, identifies
the driver by reading the ``name`` file, and accumulates energy over a
measurement window.

Supported platforms
-------------------
ARM:
  scmi_sensor    — Arm Neoverse N1/N2 (Ampere Altra, Graviton2/3, Cobalt 100)
  a64fx_hwmon    — Fujitsu A64FX (Fugaku / FX1000 / FX700)
  ipmi           — Marvell ThunderX2 (Cray XC, HPE Apollo, Astra)
x86:
  intel_rapl_mmio / intel_rapl — Intel RAPL (energy*_input, not power*_input)
  k10temp / zenpower            — AMD (temp only; power via RAPL on newer kernels)
Fallback:
  Any hwmon device exposing power*_input or energy*_input is picked up
  automatically — no per-platform code needed.

Usage (standalone):
  python hwmon.py                  # list all discovered devices
  python hwmon.py --sample 5       # sample every 1 s for 5 s, print average W
  python hwmon.py --sample 60 --json   # JSON output (for scripting)

Usage (library):
  from hwmon import HwmonScanner, PowerAccumulator
  devices = HwmonScanner.scan()
  with PowerAccumulator(devices) as acc:
      run_benchmark()
  print(acc.total_joules(), acc.average_watts())
"""

from __future__ import annotations

import argparse
import glob
import json
import sys
import time
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# ── constants ──────────────────────────────────────────────────────────────────

HWMON_ROOT = Path("/sys/class/hwmon")

# Known drivers → preferred class.  Matched in order; first hit wins.
# Value is either a subclass name or None (→ GenericHwmonDevice).
_DRIVER_MAP: List[Tuple[str, str]] = [
    ("scmi_sensor",      "ScmiSensorDevice"),
    ("a64fx_hwmon",      "A64fxDevice"),
    ("ipmi",             "IpmiDevice"),
    ("intel_rapl_mmio",  "RaplDevice"),
    ("intel_rapl",       "RaplDevice"),
    ("acpi_power_meter", "AcpiPowerDevice"),
]

# ── file helpers ───────────────────────────────────────────────────────────────

def _read_int(path: Path) -> Optional[int]:
    """Read a single integer from a sysfs file; return None on any error."""
    try:
        return int(path.read_text().strip())
    except (OSError, ValueError):
        return None


def _read_str(path: Path) -> Optional[str]:
    try:
        return path.read_text().strip()
    except OSError:
        return None


def _glob_indexed(directory: Path, pattern: str) -> List[Path]:
    """Return sorted list of files matching e.g. 'power*_input' under directory."""
    return sorted(directory.glob(pattern))


# ── sensor snapshot dataclasses ───────────────────────────────────────────────

@dataclass
class PowerSample:
    """One point-in-time reading from a single hwmon device."""
    timestamp: float
    # {label_or_file: microwatts}  — instantaneous power, or None if unavailable
    power_uw:  Dict[str, int] = field(default_factory=dict)
    # {label_or_file: microjoules} — cumulative energy counter (RAPL-style)
    energy_uj: Dict[str, int] = field(default_factory=dict)
    # {label_or_file: millicelsius}
    temp_mc:   Dict[str, int] = field(default_factory=dict)


@dataclass
class EnergyResult:
    """Accumulated result over a measurement window."""
    duration_sec:   float
    # Per-domain totals in joules
    domains_joules: Dict[str, float]
    # Per-domain mean watts
    domains_watts:  Dict[str, float]

    @property
    def total_joules(self) -> float:
        return sum(self.domains_joules.values())

    @property
    def average_watts(self) -> float:
        if self.duration_sec <= 0:
            return 0.0
        return self.total_joules / self.duration_sec


# ── base device ───────────────────────────────────────────────────────────────

class HwmonDevice:
    """
    Base class for one /sys/class/hwmon/hwmonN directory.

    Subclasses override ``_read_power`` and/or ``_read_energy`` to specialise
    behaviour; the generic implementations here work for most drivers.
    """

    DRIVER: str = ""  # set in subclasses

    def __init__(self, path: Path, driver: str):
        self.path   = path          # e.g. /sys/class/hwmon/hwmon2
        self.driver = driver        # contents of 'name' file
        # Resolve symlink target (hwmonN is a symlink in /sys/class/hwmon/)
        self._dev_path = path.resolve()

    # ── public API ────────────────────────────────────────────────────────────

    def sample(self) -> PowerSample:
        s = PowerSample(timestamp=time.monotonic())
        s.power_uw  = self._read_power()
        s.energy_uj = self._read_energy()
        s.temp_mc   = self._read_temp()
        return s

    def has_power_data(self) -> bool:
        p = self._dev_path
        return bool(list(p.glob("power*_input")) or list(p.glob("energy*_input")))

    def __repr__(self) -> str:
        return f"{self.__class__.__name__}({self.path.name}, driver={self.driver!r})"

    def energy_max_uj(self, label: str) -> int:
        """
        Return the rollover limit for an energy domain identified by *label*.
        Reads the matching energy{N}_max sysfs file; falls back to 2^32 µJ.
        """
        for idx in range(64):
            lbl = _read_str(self._dev_path / f"energy{idx}_label")
            if lbl == label:
                val = _read_int(self._dev_path / f"energy{idx}_max")
                return val if val else 2 ** 32
        # No label file — try energy1_max directly (single-domain RAPL)
        val = _read_int(self._dev_path / "energy1_max")
        return val if val else 2 ** 32

    # ── helpers shared by subclasses ─────────────────────────────────────────

    def _label(self, base: str, index: int) -> str:
        """Return the human label for e.g. power1 / temp2, or fall back to key name."""
        label_path = self._dev_path / f"{base}{index}_label"
        lbl = _read_str(label_path)
        return lbl if lbl else f"{base}{index}"

    def _read_indexed(self, prefix: str, suffix: str) -> Dict[str, int]:
        """Read all files matching {prefix}{N}{suffix} → {label: int_value}."""
        result: Dict[str, int] = {}
        for fpath in _glob_indexed(self._dev_path, f"{prefix}*{suffix}"):
            stem = fpath.stem                        # e.g. "power1_input" → stem before last _
            # extract index from stem: "power1_input" → "1"
            try:
                idx = int("".join(filter(str.isdigit, fpath.name.split("_")[0])))
            except ValueError:
                idx = 0
            val = _read_int(fpath)
            if val is not None:
                label = self._label(prefix, idx)
                result[label] = val
        return result

    # ── default implementations (override in subclasses if needed) ────────────

    def _read_power(self) -> Dict[str, int]:
        """Read power*_input files (µW)."""
        return self._read_indexed("power", "_input")

    def _read_energy(self) -> Dict[str, int]:
        """Read energy*_input files (µJ)."""
        return self._read_indexed("energy", "_input")

    def _read_temp(self) -> Dict[str, int]:
        """Read temp*_input files (m°C)."""
        return self._read_indexed("temp", "_input")


# ── platform-specific subclasses ─────────────────────────────────────────────

class ScmiSensorDevice(HwmonDevice):
    """
    Arm SCMI firmware sensor interface (scmi_sensor driver).
    Present on Neoverse N1/N2 bare metal: Ampere Altra, AWS Graviton2/3,
    Azure Cobalt 100, Neoverse N1 SDP.

    Exposes power*_input (µW) and temp*_input (m°C).
    Sensor count and labels are fully firmware-defined; we discover dynamically.
    """
    DRIVER = "scmi_sensor"


class A64fxDevice(HwmonDevice):
    """
    Fujitsu A64FX hwmon driver (a64fx_hwmon, Linux ≥ 5.14).
    Present on Fugaku, FX1000, FX700.

    Exposes per-CMG (Core Memory Group) power in µW.
    4 CMGs → power1..power4 + temp sensors.
    """
    DRIVER = "a64fx_hwmon"


class IpmiDevice(HwmonDevice):
    """
    IPMI/BMC sensor bridge (ipmi driver).
    Present on Marvell ThunderX2 (Cray XC/Shasta, HPE Apollo, Astra).

    IPMI hwmon exposes power*_input (µW) and temp*_input (m°C).
    Sensor names are BMC-defined; discovery handles variable count.
    """
    DRIVER = "ipmi"


class RaplDevice(HwmonDevice):
    """
    Intel RAPL energy counters (intel_rapl_mmio / intel_rapl drivers).
    Present on Intel x86 processors.

    RAPL exposes energy*_input (µJ cumulative) NOT power*_input.
    We read energy deltas; _read_power() returns empty dict intentionally.
    """
    DRIVER = "intel_rapl_mmio"

    def _read_power(self) -> Dict[str, int]:
        # RAPL has no instantaneous power files; callers use energy deltas.
        return {}

    def _read_energy(self) -> Dict[str, int]:
        return self._read_indexed("energy", "_input")


class AcpiPowerDevice(HwmonDevice):
    """
    ACPI power meter (acpi_power_meter driver).
    Found on some x86 servers (HPE ProLiant, Dell PowerEdge) where the
    BIOS exposes a whole-system power reading via ACPI.
    Exposes power1_input in µW.
    """
    DRIVER = "acpi_power_meter"


class GenericHwmonDevice(HwmonDevice):
    """
    Fallback for any hwmon device that exposes power*_input or energy*_input
    but whose driver is not explicitly listed above.
    """
    DRIVER = ""


# ── scanner ───────────────────────────────────────────────────────────────────

_CLASS_BY_DRIVER: Dict[str, type] = {
    drv: globals()[cls] for drv, cls in _DRIVER_MAP
}


class HwmonScanner:
    """Enumerates /sys/class/hwmon/ and returns device objects."""

    @staticmethod
    def scan(hwmon_root: Path = HWMON_ROOT) -> List[HwmonDevice]:
        """
        Return one HwmonDevice per discovered hwmon directory.
        Only devices that actually expose power or energy data are included.
        """
        devices: List[HwmonDevice] = []
        if not hwmon_root.exists():
            return devices

        for entry in sorted(hwmon_root.iterdir()):
            # The name file may be one level down if entry is a symlink to a device dir
            name_candidates = [
                entry / "name",
                entry.resolve() / "name",
            ]
            driver = None
            for nc in name_candidates:
                driver = _read_str(nc)
                if driver:
                    break
            if not driver:
                continue

            cls = _CLASS_BY_DRIVER.get(driver, GenericHwmonDevice)
            dev = cls(entry, driver)
            if dev.has_power_data():
                devices.append(dev)

        return devices

    @staticmethod
    def describe(hwmon_root: Path = HWMON_ROOT) -> None:
        """Print a human-readable summary of all discovered power devices."""
        devices = HwmonScanner.scan(hwmon_root)
        if not devices:
            print("No hwmon power/energy devices found under", hwmon_root)
            return
        for dev in devices:
            print(f"\n{dev}")
            s = dev.sample()
            if s.power_uw:
                for label, uw in s.power_uw.items():
                    print(f"  power  {label:30s} = {uw / 1e6:8.3f} W")
            if s.energy_uj:
                for label, uj in s.energy_uj.items():
                    print(f"  energy {label:30s} = {uj / 1e6:12.3f} J (cumulative counter)")
            if s.temp_mc:
                for label, mc in s.temp_mc.items():
                    print(f"  temp   {label:30s} = {mc / 1000:6.1f} °C")


# ── accumulator ───────────────────────────────────────────────────────────────

class PowerAccumulator:
    """
    Integrates power over a measurement window to produce joules.

    Two integration strategies are used automatically:
      • energy*_input present (RAPL)  → counter delta between start and stop.
      • only power*_input present     → trapezoidal integration of samples.

    Usage as context manager::

        devices = HwmonScanner.scan()
        with PowerAccumulator(devices, interval=1.0) as acc:
            run_benchmark()
        result = acc.result()
        print(result.total_joules, result.average_watts)

    Usage with explicit start/stop::

        acc = PowerAccumulator(devices)
        acc.start()
        run_benchmark()
        acc.stop()
        result = acc.result()
    """

    def __init__(self, devices: List[HwmonDevice], interval: float = 1.0):
        self._devices   = devices
        self._interval  = interval
        self._stop_evt  = threading.Event()
        self._thread:    Optional[threading.Thread] = None
        self._samples:   List[Tuple[float, Dict[str, Dict[str, int]]]] = []
        # Maps repr(dev) → device object (used for rollover lookup)
        self._dev_by_repr: Dict[str, HwmonDevice] = {repr(d): d for d in devices}
        # Energy counters at start/stop (for RAPL delta strategy)
        self._energy_start: Dict[str, Dict[str, int]] = {}
        self._energy_end:   Dict[str, Dict[str, int]] = {}
        self._t_start = 0.0
        self._t_stop  = 0.0

    # ── context manager ───────────────────────────────────────────────────────

    def __enter__(self) -> "PowerAccumulator":
        self.start()
        return self

    def __exit__(self, *_) -> None:
        self.stop()

    # ── control ───────────────────────────────────────────────────────────────

    def start(self) -> None:
        self._samples.clear()
        self._t_start = time.monotonic()
        # Snapshot energy counters at start
        for dev in self._devices:
            s = dev.sample()
            if s.energy_uj:
                self._energy_start[repr(dev)] = dict(s.energy_uj)
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        if self._thread:
            self._thread.join(timeout=self._interval * 3)
        self._t_stop = time.monotonic()
        # Snapshot energy counters at stop
        for dev in self._devices:
            s = dev.sample()
            if s.energy_uj:
                self._energy_end[repr(dev)] = dict(s.energy_uj)

    # ── sampling thread ───────────────────────────────────────────────────────

    def _loop(self) -> None:
        while not self._stop_evt.is_set():
            ts = time.monotonic()
            snap: Dict[str, Dict[str, int]] = {}
            for dev in self._devices:
                s = dev.sample()
                if s.power_uw:
                    snap[repr(dev)] = {"_ts": int(ts * 1e6), **s.power_uw}
            if snap:
                self._samples.append((ts, snap))
            self._stop_evt.wait(self._interval)

    # ── results ───────────────────────────────────────────────────────────────

    def result(self) -> EnergyResult:
        duration = max(self._t_stop - self._t_start, 1e-9)
        domains: Dict[str, float] = {}

        # ── strategy 1: energy counter delta (RAPL) ───────────────────────────
        for dev_key, end_vals in self._energy_end.items():
            start_vals = self._energy_start.get(dev_key, {})
            dev = self._dev_by_repr.get(dev_key)
            for label, end_uj in end_vals.items():
                start_uj = start_vals.get(label, end_uj)
                delta_uj = end_uj - start_uj
                if delta_uj < 0:
                    # Counter rolled over — add the max range
                    max_uj = dev.energy_max_uj(label) if dev else 2 ** 32
                    delta_uj += max_uj
                key = f"{dev_key}/{label}"
                domains[key] = delta_uj / 1e6  # µJ → J

        # ── strategy 2: trapezoidal integration of power*_input ───────────────
        if self._samples:
            # Collect all domain names across all samples
            all_keys: Dict[str, List[Tuple[float, float]]] = {}
            for ts, snap in self._samples:
                for dev_key, readings in snap.items():
                    for label, uw in readings.items():
                        if label == "_ts":
                            continue
                        full_key = f"{dev_key}/{label}"
                        if full_key not in all_keys:
                            all_keys[full_key] = []
                        all_keys[full_key].append((ts, uw / 1e6))

            for full_key, time_series in all_keys.items():
                if full_key in domains:
                    continue  # already computed via energy counter
                # Extend time series to cover the full [t_start, t_stop] window
                # using zero-order hold at each edge (constant extrapolation).
                extended = (
                    [(self._t_start, time_series[0][1])]
                    + time_series
                    + [(self._t_stop, time_series[-1][1])]
                )
                energy = 0.0
                for i in range(1, len(extended)):
                    dt = extended[i][0] - extended[i - 1][0]
                    p_avg = (extended[i][1] + extended[i - 1][1]) * 0.5
                    energy += p_avg * dt
                domains[full_key] = energy

        watts = {
            k: v / duration for k, v in domains.items()
        }
        return EnergyResult(
            duration_sec=duration,
            domains_joules=domains,
            domains_watts=watts,
        )


# ── CLI ───────────────────────────────────────────────────────────────────────

def _cli_list(args: argparse.Namespace) -> None:
    HwmonScanner.describe()


def _cli_sample(args: argparse.Namespace) -> None:
    devices = HwmonScanner.scan()
    if not devices:
        print("No power/energy hwmon devices found.", file=sys.stderr)
        sys.exit(1)

    print(f"Found {len(devices)} device(s). Sampling for {args.sample} s "
          f"at {args.interval} s interval…", file=sys.stderr)

    with PowerAccumulator(devices, interval=args.interval) as acc:
        time.sleep(args.sample)

    result = acc.result()

    if args.json:
        out = {
            "duration_sec":   result.duration_sec,
            "total_joules":   result.total_joules,
            "average_watts":  result.average_watts,
            "domains_joules": result.domains_joules,
            "domains_watts":  result.domains_watts,
        }
        print(json.dumps(out, indent=2))
    else:
        print(f"\nDuration : {result.duration_sec:.2f} s")
        print(f"Total    : {result.total_joules:.1f} J")
        print(f"Average  : {result.average_watts:.1f} W")
        print("\nPer-domain:")
        for k, w in sorted(result.domains_watts.items()):
            j = result.domains_joules[k]
            print(f"  {k:60s}  {w:8.2f} W  {j:10.2f} J")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Universal Linux hwmon power reader"
    )
    sub = parser.add_subparsers(dest="cmd")

    sub.add_parser("list", help="List all discovered hwmon power devices")

    sp = sub.add_parser("sample", help="Accumulate power over N seconds")
    sp.add_argument("sample", type=float, metavar="SECONDS",
                    help="Measurement duration in seconds")
    sp.add_argument("--interval", type=float, default=1.0,
                    help="Sampling interval in seconds (default: 1.0)")
    sp.add_argument("--json", action="store_true",
                    help="Output results as JSON")

    args = parser.parse_args()

    if args.cmd == "list" or args.cmd is None:
        _cli_list(args)
    elif args.cmd == "sample":
        _cli_sample(args)


if __name__ == "__main__":
    main()
