"""Local hardware inventory: CPU, RAM, disks, GPUs, audio devices. Stdlib only."""
from __future__ import annotations
import os, platform, shutil, subprocess
from dataclasses import dataclass, field, asdict


@dataclass
class GPU:
    name: str
    vram_gb: float
    vendor: str
    driver: str = ""
    utilization_pct: float | None = None


@dataclass
class Inventory:
    host: str
    os: str
    cpu_cores: int
    ram_gb: float
    ram_free_gb: float
    disks: list[dict] = field(default_factory=list)
    gpus: list[GPU] = field(default_factory=list)
    audio_devices: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        d = asdict(self)
        return d


def _run(cmd: list[str]) -> str:
    if not shutil.which(cmd[0]):
        return ""
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return ""


def _ram() -> tuple[float, float]:
    try:
        info = {}
        with open("/proc/meminfo") as f:
            for line in f:
                k, v = line.split(":", 1)
                info[k] = int(v.strip().split()[0])  # kB
        return info["MemTotal"] / 1048576, info.get("MemAvailable", 0) / 1048576
    except Exception:
        out = _run(["sysctl", "-n", "hw.memsize"])  # macOS
        total = int(out) / 2**30 if out.strip().isdigit() else 0.0
        return total, 0.0


def _gpus() -> list[GPU]:
    gpus: list[GPU] = []
    out = _run(["nvidia-smi", "--query-gpu=name,memory.total,driver_version,utilization.gpu",
                "--format=csv,noheader,nounits"])
    for line in out.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 4:
            gpus.append(GPU(parts[0], float(parts[1]) / 1024, "nvidia", parts[2],
                            float(parts[3]) if parts[3].replace(".", "").isdigit() else None))
    out = _run(["rocm-smi", "--showproductname", "--showmeminfo", "vram", "--csv"])
    if out and not gpus:
        for line in out.strip().splitlines()[1:]:
            gpus.append(GPU(line.split(",")[1] if "," in line else line, 0.0, "amd"))
    if platform.system() == "Darwin" and not gpus:
        if "Apple" in _run(["sysctl", "-n", "machdep.cpu.brand_string"]):
            total, _ = _ram()
            gpus.append(GPU("Apple Silicon (unified memory)", round(total * 0.75, 1), "apple"))
    return gpus


def _audio() -> list[str]:
    try:
        with open("/proc/asound/cards") as f:
            return [l.strip() for l in f if l.strip() and l.strip()[0].isdigit()]
    except Exception:
        return []


def _disks() -> list[dict]:
    seen, disks = set(), []
    for path in ["/", "/workspace", os.path.expanduser("~"), "/mnt", "/Volumes"]:
        if os.path.exists(path):
            try:
                u = shutil.disk_usage(path)
            except Exception:
                continue
            key = (u.total, u.free)
            if key in seen:
                continue
            seen.add(key)
            disks.append({"mount": path, "total_gb": round(u.total / 2**30, 1),
                          "free_gb": round(u.free / 2**30, 1)})
    return disks


def probe() -> Inventory:
    total, free = _ram()
    return Inventory(
        host=platform.node(), os=f"{platform.system()} {platform.release()}",
        cpu_cores=os.cpu_count() or 1, ram_gb=round(total, 1), ram_free_gb=round(free, 1),
        disks=_disks(), gpus=_gpus(), audio_devices=_audio(),
    )
