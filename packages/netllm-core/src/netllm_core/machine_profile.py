"""Machine profile — what hardware a node is (state-aware routing item 1b).

Gathered at start and on ``netllm bench``; ``on_ac_power`` is refreshed with
every heartbeat because a laptop on battery is a slower machine. No network,
nothing slow: one or two short local commands per platform, each optional.
Every gatherer takes injectable ``run``/``read`` callables so the parsing is
tested on canned output without the hardware.
"""

from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

__all__ = [
    "MachineProfile",
    "gather_machine_profile",
    "normalize_machine_profile",
    "on_ac_power",
]

Runner = Callable[[list[str]], str | None]
Reader = Callable[[str], str | None]


@dataclass
class MachineProfile:
    os: str = ""
    arch: str = ""
    cpu_model: str = ""
    cpu_cores: int = 0
    ram_gb: float = 0.0
    # Apple silicon: GPU and CPU share RAM, so "VRAM" is RAM.
    unified_memory: bool = False
    gpus: list[dict[str, Any]] = field(default_factory=list)
    # None = cannot tell (desktop with no battery reports True where possible).
    on_ac_power: bool | None = None
    captured_epoch_s: float = 0.0

    def to_wire(self) -> dict[str, Any]:
        out = asdict(self)
        out["ram_gb"] = round(self.ram_gb, 1)
        if self.on_ac_power is None:
            del out["on_ac_power"]
        return out


def _run(cmd: list[str]) -> str | None:
    if not shutil.which(cmd[0]):
        return None
    try:
        out = subprocess.run(
            cmd, capture_output=True, text=True, timeout=3, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout if out.returncode == 0 else None


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return None


def _parse_nvidia_smi(text: str | None) -> list[dict[str, Any]]:
    gpus: list[dict[str, Any]] = []
    for line in (text or "").splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 2 or not parts[0]:
            continue
        try:
            vram_gb = round(float(parts[1]) / 1024.0, 1)
        except ValueError:
            vram_gb = 0.0
        gpus.append({"name": parts[0], "vram_gb": vram_gb})
    return gpus


def on_ac_power(
    system: str | None = None, run: Runner = _run, read: Reader = _read
) -> bool | None:
    system = system or platform.system()
    if system == "Darwin":
        out = run(["pmset", "-g", "batt"])
        if not out:
            return None
        if "AC Power" in out:
            return True
        if "Battery Power" in out:
            return False
        return None
    if system == "Linux":
        base = "/sys/class/power_supply"
        try:
            names = os.listdir(base)
        except OSError:
            return None
        saw_battery = False
        for name in names:
            kind = (read(f"{base}/{name}/type") or "").strip()
            if kind == "Mains":
                online = (read(f"{base}/{name}/online") or "").strip()
                if online in ("0", "1"):
                    return online == "1"
            elif kind == "Battery":
                saw_battery = True
        return None if saw_battery else True
    if system == "Windows":
        try:
            import ctypes

            class _SPS(ctypes.Structure):
                _fields_ = [
                    ("ACLineStatus", ctypes.c_byte),
                    ("BatteryFlag", ctypes.c_byte),
                    ("BatteryLifePercent", ctypes.c_byte),
                    ("SystemStatusFlag", ctypes.c_byte),
                    ("BatteryLifeTime", ctypes.c_ulong),
                    ("BatteryFullLifeTime", ctypes.c_ulong),
                ]

            sps = _SPS()
            if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(sps)):  # type: ignore[attr-defined]
                return {1: True, 0: False}.get(int(sps.ACLineStatus))
        except Exception:
            return None
    return None


def gather_machine_profile(
    *,
    system: str | None = None,
    machine: str | None = None,
    run: Runner = _run,
    read: Reader = _read,
) -> MachineProfile:
    system = system or platform.system()
    prof = MachineProfile(
        os=system,
        arch=machine or platform.machine(),
        cpu_cores=os.cpu_count() or 0,
        captured_epoch_s=time.time(),
    )
    if system == "Darwin":
        brand = (run(["sysctl", "-n", "machdep.cpu.brand_string"]) or "").strip()
        prof.cpu_model = brand
        mem = (run(["sysctl", "-n", "hw.memsize"]) or "").strip()
        if mem.isdigit():
            prof.ram_gb = int(mem) / 1024**3
        ncpu = (run(["sysctl", "-n", "hw.ncpu"]) or "").strip()
        if ncpu.isdigit():
            prof.cpu_cores = int(ncpu)
        if brand.startswith("Apple") or prof.arch == "arm64":
            prof.unified_memory = True
            prof.gpus = [
                {"name": brand or "Apple GPU", "vram_gb": round(prof.ram_gb, 1)}
            ]
    elif system == "Linux":
        cpuinfo = read("/proc/cpuinfo") or ""
        m = re.search(r"^model name\s*:\s*(.+)$", cpuinfo, re.M)
        prof.cpu_model = m.group(1).strip() if m else ""
        meminfo = read("/proc/meminfo") or ""
        m = re.search(r"^MemTotal:\s*(\d+)\s*kB", meminfo, re.M)
        if m:
            prof.ram_gb = int(m.group(1)) / 1024**2
    elif system == "Windows":
        prof.cpu_model = platform.processor()
        try:
            import ctypes

            class _MS(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            ms = _MS()
            ms.dwLength = ctypes.sizeof(_MS)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):  # type: ignore[attr-defined]
                prof.ram_gb = ms.ullTotalPhys / 1024**3
        except Exception:
            pass
    if system in ("Linux", "Windows"):
        prof.gpus = _parse_nvidia_smi(
            run(
                [
                    "nvidia-smi",
                    "--query-gpu=name,memory.total",
                    "--format=csv,noheader,nounits",
                ]
            )
        )
    prof.on_ac_power = on_ac_power(system, run=run, read=read)
    return prof


def normalize_machine_profile(raw: Any) -> dict[str, Any] | None:
    """Heartbeat ``machine_profile`` → a small, safe dict (or None if absent)."""
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {}
    for key in ("os", "arch", "cpu_model"):
        v = raw.get(key)
        if isinstance(v, str):
            out[key] = v[:96]
    for key in ("cpu_cores",):
        v = raw.get(key)
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            out[key] = v
    for key in ("ram_gb", "captured_epoch_s"):
        v = raw.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
            out[key] = float(v)
    for key in ("unified_memory", "on_ac_power"):
        v = raw.get(key)
        if isinstance(v, bool):
            out[key] = v
    gpus = raw.get("gpus")
    if isinstance(gpus, list):
        clean = []
        for g in gpus[:8]:
            if isinstance(g, dict) and isinstance(g.get("name"), str):
                vram = g.get("vram_gb")
                clean.append(
                    {
                        "name": g["name"][:96],
                        "vram_gb": float(vram)
                        if isinstance(vram, (int, float)) and not isinstance(vram, bool)
                        else 0.0,
                    }
                )
        out["gpus"] = clean
    return out
