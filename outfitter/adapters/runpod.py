"""RunPod REST API v2 adapter (api.runpod.io/v2), stdlib only.

Verified (research lane C): REST v2 is GA; POST/GET/DELETE /v2/pods and
stopAt/restarts are real. Corrections vs v0.2:
- mounts is an OBJECT (mounts.network[]), v0.2 sent a list -> 422;
- exec caps at ~25s: long steps must background in-pod and poll, so exec()
  refuses timeouts above the cap instead of silently truncating a render;
- POST create/exec are NOT retried (non-idempotent: a 5xx retry can create a
  second billed pod or run a command twice). Only GET/DELETE retry;
- stopAt is a stop, not a terminate: storage can still bill, so broker
  release (DELETE) remains mandatory.
Unverified in public docs: exact exec body/response field names — confirm
against the live OpenAPI before first paid run (David's tap)."""
from __future__ import annotations
import json, os, time, urllib.request, urllib.error
from datetime import datetime, timezone, timedelta
from .base import ComputeAdapter, Capabilities, RigSpec, RigHandle, ExecResult, AdapterError

BASE = "https://api.runpod.io/v2"
EXEC_CAP_S = 25


class RunPodAdapter(ComputeAdapter):
    name = "runpod-pod"
    capabilities = Capabilities(lane="rig", shell_exec=True, max_exec_s=EXEC_CAP_S,
                                provider_hard_stop=True, idempotent_provision=False,
                                live_quote=False, volumes=True)

    def __init__(self, api_key: str | None = None, base: str = BASE, opener=None):
        self.key = api_key or os.environ.get("RUNPOD_API_KEY", "")
        self.base = base
        self._open = opener or urllib.request.urlopen

    def _req(self, method: str, path: str, body: dict | None = None) -> dict:
        if not self.key:
            raise AdapterError("RUNPOD_API_KEY not set")
        idempotent = method in ("GET", "DELETE")
        tries = 4 if idempotent else 1
        data = json.dumps(body).encode() if body is not None else None
        for attempt in range(tries):
            req = urllib.request.Request(self.base + path, data=data, method=method, headers={
                "Authorization": f"Bearer {self.key}", "Content-Type": "application/json",
                "User-Agent": "agent-outfitter/0.3"})
            try:
                with self._open(req, timeout=60) as r:
                    raw = r.read()
                    return json.loads(raw) if raw else {}
            except urllib.error.HTTPError as e:
                if idempotent and (e.code == 429 or e.code >= 500) and attempt < tries - 1:
                    wait = float(e.headers.get("Retry-After") or 2 ** attempt)
                    time.sleep(min(wait, 30))
                    continue
                detail = e.read().decode(errors="replace")[:300]
                retryable = e.code in (408, 429) or e.code >= 500
                raise AdapterError(f"RunPod {method} {path} -> {e.code}: {detail}",
                                   retryable=retryable and method != "POST")
            except urllib.error.URLError as e:
                if idempotent and attempt < tries - 1:
                    time.sleep(2 ** attempt)
                    continue
                # POST outcome unknown: a pod may exist. Surface, never blind-retry.
                raise AdapterError(f"RunPod unreachable on {method} {path}: {e} "
                                   f"(outcome unknown; reconcile before retrying)",
                                   retryable=False)
        raise AdapterError(f"RunPod {method} {path}: retries exhausted", retryable=True)

    def quote(self, spec: RigSpec) -> float:
        from ..catalog import OFFERS
        for o in OFFERS:
            if o.provider == self.name and o.gpu == spec.gpu:
                return o.total_usd_per_hr * spec.gpu_count
        raise AdapterError(f"no catalog entry for {spec.gpu}; refresh catalog before quoting")

    def build_create_body(self, spec: RigSpec) -> dict:
        stop_at = (datetime.now(timezone.utc) + timedelta(seconds=spec.max_runtime_s)) \
            .isoformat(timespec="seconds")
        body = {
            "name": spec.name, "image": spec.image, "disk": spec.disk_gb, "env": spec.env,
            "gpu": {"id": spec.gpu, "count": spec.gpu_count,
                    "minRamPerGpu": max(1, spec.ram_gb // spec.gpu_count),
                    "minVcpuCountPerGpu": max(1, spec.vcpu // spec.gpu_count)},
            "stopAt": stop_at,
            "restarts": {"policy": "ON_FAILURE", "max": 2},
        }
        if spec.regions:
            body["dataCenterIds"] = spec.regions
        if spec.volume_id:
            body["mounts"] = {"network": [{"volumeId": spec.volume_id, "path": "/workspace"}]}
        return body

    def provision(self, spec: RigSpec) -> RigHandle:
        pod = self._req("POST", "/pods", self.build_create_body(spec))
        if "id" not in pod:
            raise AdapterError(f"createPod returned no id: {str(pod)[:200]}")
        cost = pod.get("cost")
        rate = float(cost.get("perHour", 0)) if isinstance(cost, dict) else float(cost or 0)
        return RigHandle(self.name, pod["id"], spec, pod.get("status", "PROVISIONING"),
                         rate or self.quote(spec), time.time(), {"raw_status": pod.get("status")})

    def status(self, h: RigHandle) -> str:
        h.status = self._req("GET", f"/pods/{h.rig_id}").get("status", "ERROR")
        return h.status

    def exec(self, h, argv, timeout_s=EXEC_CAP_S, cwd=None, env=None) -> ExecResult:
        if timeout_s > EXEC_CAP_S:
            raise AdapterError(
                f"RunPod exec caps at ~{EXEC_CAP_S}s; background the step in-pod "
                f"(nohup ... > /workspace/step.log 2>&1 &) and poll the log instead")
        body = {"command": argv, "timeoutSeconds": timeout_s}
        if cwd:
            body["cwd"] = cwd
        if env:
            body["env"] = env
        r = self._req("POST", f"/pods/{h.rig_id}/exec", body)
        return ExecResult(r.get("stdout", ""), r.get("stderr", ""), int(r.get("exitCode", -1)),
                          bool(r.get("timedOut")), int(r.get("durationMs", 0)))

    def release(self, h: RigHandle) -> None:
        try:
            self._req("DELETE", f"/pods/{h.rig_id}")
        except AdapterError as e:
            if "404" not in str(e):
                raise
        h.status = "TERMINATED"
