"""Broker: plan -> policy (worst-case hold) -> approval token -> provision
(fallback) -> exec -> artifacts -> release -> settle -> hash-chained ledger.

Teardown is a saga (research lane A, Temporal pattern without the platform):
the compensation (release) is registered in durable state before provisioning
completes, is idempotent, and survives restart — a failed release keeps the
rig tracked and escalates instead of orphaning a billed machine. v0.2 popped
the rig from memory before calling release; a delete failure lost it forever.
"""
from __future__ import annotations
import os, time, uuid
from dataclasses import asdict
from .adapters.base import ComputeAdapter, StorageAdapter, RigSpec, RigHandle, AdapterError
from .planner import Job, plan
from .policy import Policy, quote_hash
from .probe import Inventory
from .catalog import catalog_age_days
from .state import State

TERMINAL = {"EXITED", "ERROR", "TERMINATED"}


class Broker:
    def __init__(self, adapters: dict[str, ComputeAdapter], policy: Policy | None = None,
                 store: StorageAdapter | None = None, state: State | None = None,
                 state_path: str = "~/.outfitter/state.db",
                 poll_s: float = 5.0, boot_timeout_s: float = 900, sleep=time.sleep,
                 artifact_roots: list[str] | None = None):
        self.adapters = adapters
        self.policy = policy or Policy()
        self.store = store
        self.state = state or State(os.path.expanduser(state_path))
        self.poll_s, self.boot_timeout_s, self._sleep = poll_s, boot_timeout_s, sleep
        self.artifact_roots = [os.path.realpath(os.path.expanduser(r))
                               for r in (artifact_roots or ["~/workspace", "/tmp"])]
        self.live: dict[str, RigHandle] = {}
        self._recover()

    def _recover(self) -> None:
        """Re-adopt rigs a previous process left live (restart ≠ orphan)."""
        for r in self.state.live_rigs():
            if r["provider"] not in self.adapters:
                continue
            spec = RigSpec(**{k: v for k, v in _loads(r["spec_json"]).items()
                              if k in RigSpec.__dataclass_fields__})
            self.live[r["rig_id"]] = RigHandle(r["provider"], r["rig_id"], spec, r["status"],
                                               r["usd_per_hr"], r["started_at"],
                                               {"hold_id": r["hold_id"], "recovered": True})

    # ---------- planning ----------
    def quote(self, job: Job, max_runtime_s: int = 3600, image: str | None = None) -> dict:
        job.external_only = True
        r = plan(job, Inventory("external", "", 0, 0, 0), top=10)
        recs = [c for c in r["recommendations"] if c["target"] in self.adapters]
        for c in recs:
            c["worst_case_usd"] = round(c["usd_per_hr"] * max_runtime_s / 3600, 4)
            spec = self._spec(job, c["gpu"], max_runtime_s, image)
            c["quote_hash"] = quote_hash(c["target"], asdict(spec), c["worst_case_usd"])
            gate = self.policy.check(c["target"], c["worst_case_usd"],
                                     self.state.spent_or_held_today(), catalog_age_days())
            c["policy"] = gate
        r["recommendations"] = recs
        r["unwired_providers_skipped"] = sorted(
            {c["target"] for c in plan(job, Inventory("x", "", 0, 0, 0), 50)["recommendations"]}
            - set(self.adapters))
        return r

    @staticmethod
    def _spec(job: Job, gpu: str, max_runtime_s: int, image: str | None = None) -> RigSpec:
        return RigSpec(gpu=gpu, gpu_count=job.gpu_count, ram_gb=int(job.ram_gb),
                       vcpu=job.vcpu, disk_gb=int(job.disk_gb),
                       max_runtime_s=max_runtime_s,
                       **({"image": image} if image else {}))

    # ---------- primitives ----------
    def provision(self, provider: str, spec: RigSpec, approval_id: str | None = None) -> dict:
        if provider not in self.adapters:
            return {"status": "denied", "reason": f"provider {provider} not wired"}
        ad = self.adapters[provider]
        rate = ad.quote(spec)
        worst = rate * spec.max_runtime_s / 3600
        gate = self.policy.check(provider, worst, self.state.spent_or_held_today(),
                                 catalog_age_days())
        if not gate["allowed"]:
            return {"status": "denied", **gate, "worst_case_usd": round(worst, 4)}
        qh = quote_hash(provider, asdict(spec), worst)
        if gate["needs_approval"]:
            if not approval_id:
                return {"status": "awaiting_approval", "worst_case_usd": round(worst, 4),
                        "usd_per_hr": rate, "quote_hash": qh,
                        "note": "Human approves this quote_hash; agent cannot self-approve."}
            verdict = self.state.consume_approval(approval_id, qh, worst)
            if not verdict["ok"]:
                return {"status": "denied", "reason": verdict["reason"],
                        "worst_case_usd": round(worst, 4), "quote_hash": qh}
        spec.request_id = spec.request_id or uuid.uuid4().hex[:16]
        hold_id = self.state.place_hold(provider, worst)
        try:
            h = ad.provision(spec)
        except AdapterError:
            self.state.void_hold(hold_id)
            raise
        h.meta["hold_id"] = hold_id
        self.live[h.rig_id] = h
        self.state.save_rig(h.rig_id, provider, asdict(spec), h.status, h.usd_per_hr,
                            h.started_at, worst, hold_id)
        self.state.log("provision", {"provider": provider, "rig_id": h.rig_id,
                                     "gpu": spec.gpu, "usd_per_hr": h.usd_per_hr,
                                     "worst_case_usd": round(worst, 4),
                                     "request_id": spec.request_id})
        return {"status": h.status, "rig_id": h.rig_id, "provider": provider,
                "usd_per_hr": h.usd_per_hr, "worst_case_usd": round(worst, 4)}

    def wait_ready(self, h: RigHandle) -> str:
        ad, t0 = self.adapters[h.provider], time.time()
        while True:
            st = ad.status(h)
            self.state.update_rig_status(h.rig_id, st)
            if st == "RUNNING":
                return st
            if st in TERMINAL:
                raise AdapterError(f"rig {h.rig_id} entered {st} during boot", retryable=True)
            if time.time() - t0 > self.boot_timeout_s:
                raise AdapterError(f"rig {h.rig_id} not RUNNING after {self.boot_timeout_s}s",
                                   retryable=True)
            self._sleep(self.poll_s)

    def release(self, rig_id: str) -> dict:
        h = self.live.get(rig_id)
        if not h:
            return {"status": "unknown_rig"}
        try:
            self.adapters[h.provider].release(h)
        except AdapterError as e:
            # Keep it tracked, keep the hold, escalate: never orphan silently.
            self.state.log("release_failed", {"rig_id": rig_id, "provider": h.provider,
                                              "error": str(e)})
            return {"status": "release_failed", "rig_id": rig_id, "error": str(e),
                    "note": "Rig still tracked and billing; retry release or delete in provider console."}
        cost = self._cost(h)
        self.live.pop(rig_id, None)
        self.state.update_rig_status(rig_id, "TERMINATED")
        if h.meta.get("hold_id"):
            self.state.settle_hold(h.meta["hold_id"], cost)
        self.state.log("release", {"provider": h.provider, "rig_id": rig_id,
                                   "gpu": h.spec.gpu, "actual_usd": cost})
        return {"status": "TERMINATED", "rig_id": rig_id, "actual_usd": cost}

    def reap(self, now: float | None = None) -> list[str]:
        now = now or time.time()
        dead = [rid for rid, h in list(self.live.items())
                if h.started_at and now - h.started_at > h.spec.max_runtime_s]
        return [rid for rid in dead if self.release(rid)["status"] == "TERMINATED"]

    # ---------- one-shot ----------
    def run(self, job: Job, steps: list[list[str]], image: str | None = None,
            artifacts: list[str] | None = None, approval_id: str | None = None,
            max_runtime_s: int = 3600) -> dict:
        q = self.quote(job, max_runtime_s, image)
        if not q["recommendations"]:
            return {"status": "no_placement", "rejected": q["rejected"]}
        errors = []
        for cand in q["recommendations"]:
            spec = self._spec(job, cand["gpu"], max_runtime_s, image)
            try:
                pr = self.provision(cand["target"], spec, approval_id)
            except AdapterError as e:
                errors.append(f"{cand['target']} {cand['gpu']}: {e}")
                if e.retryable:
                    continue
                return {"status": "failed", "errors": errors}
            if pr["status"] in ("denied", "awaiting_approval"):
                return {**pr, "candidate": cand}
            h = self.live[pr["rig_id"]]
            outputs, ok, retry = [], True, False
            try:
                self.wait_ready(h)
                cap = self.adapters[h.provider].capabilities.max_exec_s
                for argv in steps:
                    r = self.adapters[h.provider].exec(
                        h, argv, timeout_s=min(max_runtime_s, cap) if cap else max_runtime_s)
                    outputs.append({"argv": argv, **asdict(r)})
                    if r.exit_code != 0:
                        ok = False
                        break
                if ok and artifacts and self.store:
                    outputs.append({"artifacts": [self.store.put(p) for p in artifacts
                                                  if self._artifact_allowed(p)]})
            except AdapterError as e:
                errors.append(f"{cand['target']} {cand['gpu']}: {e}")
                if e.retryable:
                    retry = True
                else:
                    self.release(h.rig_id)
                    return {"status": "failed", "errors": errors}
            rel = self.release(h.rig_id)
            if retry:
                continue
            return {"status": "succeeded" if ok else "step_failed", "provider": cand["target"],
                    "gpu": cand["gpu"], "actual_usd": rel.get("actual_usd"),
                    "release": rel["status"], "steps": outputs, "errors": errors}
        return {"status": "failed", "errors": errors}

    def _artifact_allowed(self, path: str) -> bool:
        p = os.path.realpath(path)
        return os.path.isfile(p) and any(p.startswith(r + os.sep) for r in self.artifact_roots)

    @staticmethod
    def _cost(h: RigHandle) -> float:
        secs = time.time() - (h.started_at or time.time())
        return round(secs * h.usd_per_hr / 3600, 6)


def _loads(s: str) -> dict:
    import json
    try:
        return json.loads(s)
    except Exception:
        return {}
