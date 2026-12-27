"""Hugging Face Jobs adapter: strongest rig lane (research lane B) — Docker
image + command + hardware flavor, provider-side timeout = built-in teardown
and spend ceiling, labels for orphan sweeps, volumes for checkpoints.
No-cost only insofar as account credits cover it; otherwise per-minute
billing. Eligibility (Pro vs positive credit balance) is conflicting in
official docs — verify on David's account before first run; that run is spend
and needs his tap. Uses huggingface_hub when installed (injectable for
contract tests); stdlib-REST fallback is a v1.0 decision, not fabricated here.
"""
from __future__ import annotations
import os, time
from .base import ComputeAdapter, Capabilities, RigSpec, RigHandle, ExecResult, AdapterError

# Catalog gpu label -> HF flavor (single-GPU flavors from the official table).
FLAVORS = {"T4": "t4-small", "L4": "l4x1", "A10G": "a10g-large", "L40S": "l40sx1",
           "A100-80GB": "a100-large", "RTX PRO 6000": "rtx-pro-6000", "H200": "h200"}


def flavor_for(gpu: str) -> str:
    for label, flavor in sorted(FLAVORS.items(), key=lambda kv: -len(kv[0])):
        if gpu.startswith(label):
            return flavor
    raise AdapterError(f"no HF Jobs flavor mapped for {gpu}")


class HFJobsAdapter(ComputeAdapter):
    name = "hf-jobs"
    capabilities = Capabilities(lane="rig", shell_exec=False, provider_hard_stop=True,
                                idempotent_provision=False, live_quote=False, volumes=True)

    def __init__(self, token: str | None = None, hub=None, namespace: str | None = None):
        self.token = token or os.environ.get("HF_TOKEN", "")
        self.namespace = namespace
        self._hub = hub  # injected module/object with run_job/cancel_job/inspect_job

    def _api(self):
        if self._hub is not None:
            return self._hub
        try:
            import huggingface_hub as hub
        except ImportError as e:
            raise AdapterError("huggingface_hub not installed; pip install huggingface_hub "
                               "or use the mock adapter") from e
        if not self.token:
            raise AdapterError("HF_TOKEN not set (supply via Secure Vault, never in code)")
        self._hub = hub
        return hub

    def quote(self, spec: RigSpec) -> float:
        from ..catalog import OFFERS
        for o in OFFERS:
            if o.provider == self.name and o.gpu == spec.gpu:
                return o.total_usd_per_hr * spec.gpu_count
        raise AdapterError(f"no catalog entry for {spec.gpu}")

    def provision(self, spec: RigSpec) -> RigHandle:
        """A Job is image+command, so provision records intent; exec submits.
        Timeout is set from max_runtime_s at submit: timeout IS the spend cap."""
        if not self.token and self._hub is None:
            raise AdapterError("HF_TOKEN not set (supply via Secure Vault, never in code)")
        rid = f"hf-pending-{spec.request_id or int(time.time())}"
        return RigHandle(self.name, rid, spec, "RUNNING", self.quote(spec), time.time())

    def status(self, h: RigHandle) -> str:
        job_id = h.meta.get("job_id")
        if not job_id:
            return h.status
        info = self._api().inspect_job(job_id=job_id, token=self.token or None)
        stage = getattr(getattr(info, "status", None), "stage", "") or ""
        h.status = {"RUNNING": "RUNNING", "STARTING": "STARTING", "COMPLETED": "EXITED",
                    "CANCELED": "TERMINATED", "ERROR": "ERROR", "DELETED": "TERMINATED"}.get(
                        str(stage).upper(), "ERROR")
        return h.status

    def exec(self, h, argv, timeout_s=600, cwd=None, env=None) -> ExecResult:
        hub = self._api()
        job = hub.run_job(
            image=h.spec.image, command=argv, flavor=flavor_for(h.spec.gpu),
            timeout=h.spec.max_runtime_s,  # provider-side hard stop
            labels={"outfitter": h.spec.request_id or h.rig_id},
            env=env or None, namespace=self.namespace, token=self.token or None)
        h.meta["job_id"] = getattr(job, "id", None)
        h.meta["url"] = getattr(job, "url", None)
        return ExecResult(f"submitted HF job {h.meta['job_id']} ({h.meta['url']}); "
                          f"poll rig_status / fetch logs", "", 0)

    def release(self, h: RigHandle) -> None:
        job_id = h.meta.get("job_id")
        if job_id:
            try:
                self._api().cancel_job(job_id=job_id, token=self.token or None)
            except Exception:
                pass  # terminal already; release idempotent, timeout backstops billing
        h.status = "TERMINATED"
