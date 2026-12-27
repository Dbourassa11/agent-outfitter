"""Placement planner: hard constraints first (VRAM, RAM, vCPU, disk, deadline,
budget, lane, privacy), then a Pareto frontier on (time, cost) with a weighted
score inside it. Every rejection carries its reason; every estimate carries
its uncertainty flags (unpriced host billing, unknown availability, stale
catalog). Estimates are labelled estimates — benchmarks replace rel_speed.
"""
from __future__ import annotations
from dataclasses import dataclass, field, asdict
from .catalog import OFFERS, Offer, local_speed, catalog_age_days
from .probe import Inventory

VRAM_DEFAULTS = {"image": 12, "video": 40, "audio": 8, "llm": 24, "render3d": 16, "compute": 8}
EGRESS_USD_PER_GB = 0.04
UPLOAD_MBPS = 50


@dataclass
class Job:
    kind: str
    ref_seconds: float               # wall time on one L40S (benchmark or estimate)
    vram_gb: float | None = None
    ram_gb: float = 8
    data_gb: float = 0.0
    deadline_s: float | None = None
    budget_usd: float | None = None
    local_only: bool = False
    external_only: bool = False
    providers: list[str] | None = None
    weight_cost: float = 0.5
    vcpu: int = 4
    disk_gb: float = 20
    lane: str | None = None          # "rig" | "job" | None = either
    gpu_count: int = 1


@dataclass
class Placement:
    target: str
    gpu: str
    lane: str
    vram_gb: float
    est_seconds: float
    est_cost_usd: float
    score: float = 0.0
    pareto: bool = False
    reasons: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)
    source: str = ""
    usd_per_hr: float = 0.0


def _offer_placement(job: Job, o: Offer, transfer_s: float) -> Placement:
    run = job.ref_seconds / (o.rel_speed * job.gpu_count)
    secs = run + o.cold_start_s + transfer_s
    cost = (run + o.cold_start_s) * o.total_usd_per_hr * job.gpu_count / 3600 \
        + job.data_gb * EGRESS_USD_PER_GB
    flags = []
    if not o.host_billing_known:
        flags.append("host CPU/RAM/disk billing unpriced in catalog; total may be higher")
    if o.availability == "unknown":
        flags.append("live availability not checked")
    return Placement(o.provider, o.gpu, o.lane, o.vram_gb * job.gpu_count,
                     round(secs, 1), round(cost, 4),
                     reasons=[f"${o.usd_per_hr}/GPU-hr list", f"~{o.cold_start_s}s cold start", o.lane],
                     flags=flags, source=o.source, usd_per_hr=o.total_usd_per_hr * job.gpu_count)


def plan(job: Job, inv: Inventory, top: int = 5, offers: list[Offer] | None = None) -> dict:
    need_vram = job.vram_gb or VRAM_DEFAULTS.get(job.kind, 8)
    transfer_s = job.data_gb * 8000 / UPLOAD_MBPS if job.data_gb else 0.0
    cands: list[Placement] = []
    rejected: list[str] = []

    if not job.external_only:
        for g in inv.gpus:
            if g.vram_gb and g.vram_gb < need_vram:
                rejected.append(f"local {g.name}: {g.vram_gb:.0f} GB VRAM < {need_vram:.0f} GB needed")
                continue
            if inv.ram_free_gb and inv.ram_free_gb < job.ram_gb:
                rejected.append(f"local {g.name}: {inv.ram_free_gb:.0f} GB free RAM < {job.ram_gb:.0f} GB")
                continue
            secs = job.ref_seconds / local_speed(g.name)
            cands.append(Placement("local", g.name, "local", g.vram_gb, round(secs, 1), 0.0,
                                   reasons=["no data transfer", "no per-second cost"]))

    if not job.local_only:
        for o in (offers if offers is not None else OFFERS):
            if job.providers and o.provider not in job.providers:
                continue
            if job.lane and o.lane != job.lane:
                continue
            if o.vram_gb * job.gpu_count < need_vram:
                continue
            if job.ram_gb > o.max_ram_gb or job.vcpu > o.max_vcpu or job.disk_gb > o.max_disk_gb:
                rejected.append(f"{o.provider} {o.gpu}: host limit {o.max_ram_gb} GB RAM / "
                                f"{o.max_vcpu} vCPU / {o.max_disk_gb} GB disk")
                continue
            cands.append(_offer_placement(job, o, transfer_s))
    elif not cands:
        rejected.append("local_only set and no local GPU fits")

    ok = []
    for c in cands:
        if job.deadline_s and c.est_seconds > job.deadline_s:
            rejected.append(f"{c.target} {c.gpu}: {c.est_seconds:.0f}s misses {job.deadline_s:.0f}s deadline")
        elif job.budget_usd is not None and c.est_cost_usd > job.budget_usd:
            rejected.append(f"{c.target} {c.gpu}: ${c.est_cost_usd:.2f} over ${job.budget_usd:.2f} budget")
        else:
            ok.append(c)

    if ok:
        for c in ok:  # Pareto: nothing else is both faster and cheaper
            c.pareto = not any(d is not c and d.est_seconds <= c.est_seconds
                               and d.est_cost_usd <= c.est_cost_usd
                               and (d.est_seconds < c.est_seconds or d.est_cost_usd < c.est_cost_usd)
                               for d in ok)
        tmax = max(c.est_seconds for c in ok) or 1
        cmax = max(c.est_cost_usd for c in ok) or 1
        w = min(max(job.weight_cost, 0), 1)
        for c in ok:
            c.score = round(1 - ((1 - w) * c.est_seconds / tmax + w * c.est_cost_usd / cmax), 4)
        ok.sort(key=lambda c: (-c.score, c.est_seconds))

    age = catalog_age_days()
    return {
        "need_vram_gb": need_vram,
        "catalog_age_days": age,
        "recommendations": [asdict(c) for c in ok[:top]],
        "rejected": rejected[:20],
        "note": ("Times/speeds are estimates from an L40S reference; prices are list prices "
                 f"checked {age:.0f}d ago. Benchmark + live availability check before spend."),
    }
