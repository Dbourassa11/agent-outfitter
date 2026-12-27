"""Provider catalog as data (catalog.json), not code: prices refresh without a
release, every offer carries its source + checked-at stamp, and stale prices
are visible to the policy gate instead of silently trusted.

Two lanes, never conflated (research lane A verdict):
- rig lane: a whole machine you drive (RunPod Pods, Shadeform-style brokers,
  HF Jobs) — quote/provision/exec/release;
- job lane: submit a function/model call, poll a result (Modal, Replicate,
  fal, HF Inference Providers) — no shell, no teardown, per-call billing.
"""
from __future__ import annotations
import json, os
from dataclasses import dataclass
from datetime import date

_PATH = os.path.join(os.path.dirname(__file__), "catalog.json")


@dataclass(frozen=True)
class Offer:
    provider: str
    gpu: str
    vram_gb: int
    usd_per_hr: float
    billing: str = "per_second"
    cold_start_s: int = 30
    rel_speed: float = 1.0
    source: str = ""
    max_ram_gb: int = 128
    max_vcpu: int = 16
    kind: str = "serverless"       # rig | job  (v0.2 kinds mapped on load)
    max_disk_gb: int = 200
    host_usd_per_hr: float = 0.0   # CPU/RAM/disk extra; 0 + known=False = unpriced
    host_billing_known: bool = False
    availability: str = "unknown"

    @property
    def lane(self) -> str:
        return "rig" if self.kind in ("rig", "pod", "sandbox") else "job"

    @property
    def total_usd_per_hr(self) -> float:
        return self.usd_per_hr + self.host_usd_per_hr


def load(path: str = _PATH) -> tuple[list[Offer], str, dict]:
    with open(path) as f:
        raw = json.load(f)
    offers = [Offer(**{k: v for k, v in o.items() if k in Offer.__dataclass_fields__})
              for o in raw["offers"]]
    return offers, raw.get("checked_at", ""), raw.get("local_speed", {})


OFFERS, CHECKED, LOCAL_SPEED = load()


def catalog_age_days(today: date | None = None) -> float:
    try:
        checked = date.fromisoformat(CHECKED)
    except ValueError:
        return 9999.0
    return float(((today or date.today()) - checked).days)


def local_speed(gpu_name: str) -> float:
    n = gpu_name.lower()
    for key, s in LOCAL_SPEED.items():
        if key in n:
            return s
    return 0.15
