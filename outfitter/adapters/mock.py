"""Deterministic simulated provider. Spends nothing. Rate comes from the
catalog for the requested GPU (v0.2 charged a flat $2/hr for everything, so
plan and provision disagreed); falls back to a declared default."""
import time, uuid
from .base import ComputeAdapter, Capabilities, RigSpec, RigHandle, ExecResult, AdapterError


class MockAdapter(ComputeAdapter):
    capabilities = Capabilities(lane="rig", shell_exec=True, provider_hard_stop=True,
                                idempotent_provision=True)

    def __init__(self, name="mock", usd_per_hr=None, boot_polls=2,
                 fail_provision=False, fail_exec=False, fail_release=False):
        self.name, self.rate, self.boot_polls = name, usd_per_hr, boot_polls
        self.fail_provision, self.fail_exec, self.fail_release = fail_provision, fail_exec, fail_release
        self.rigs: dict[str, dict] = {}
        self.released: list[str] = []

    def quote(self, spec: RigSpec) -> float:
        if self.rate is not None:
            return self.rate * spec.gpu_count
        from ..catalog import OFFERS
        for o in OFFERS:
            if o.provider == self.name and o.gpu == spec.gpu:
                return o.total_usd_per_hr * spec.gpu_count
        return 2.0 * spec.gpu_count

    def provision(self, spec):
        if self.fail_provision:
            raise AdapterError("no capacity", retryable=True)
        rid = uuid.uuid4().hex[:10]
        self.rigs[rid] = {"polls": 0}
        return RigHandle(self.name, rid, spec, "PROVISIONING", self.quote(spec), time.time())

    def status(self, h):
        r = self.rigs.get(h.rig_id)
        if r is None:
            h.status = "TERMINATED"
        else:
            r["polls"] += 1
            h.status = "RUNNING" if r["polls"] >= self.boot_polls else "STARTING"
        return h.status

    def exec(self, h, argv, timeout_s=600, cwd=None, env=None):
        if self.fail_exec:
            return ExecResult("", "CUDA out of memory", 1)
        return ExecResult(f"ran: {' '.join(argv)}", "", 0, False, 5)

    def release(self, h):
        if self.fail_release:
            raise AdapterError("provider delete failed", retryable=True)
        self.rigs.pop(h.rig_id, None)
        self.released.append(h.rig_id)
        h.status = "TERMINATED"
