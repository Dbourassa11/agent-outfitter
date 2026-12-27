"""Kaggle adapter: strongest no-cost GPU lane (research lane D) — roughly
30 GPU-hours/week (2xT4 class) drivable headlessly through the official
Kernels API within terms: push a private kernel, poll status, fetch output.
Job lane, not a rig: no shell into a live session, kernel is the unit.
Requires David's Kaggle account (phone-verified for GPU) + API token via
Secure Vault; disabled until configured. Quota is finite: broker quota
ledger reserves worst-case GPU-hours before push. Verify current quota and
accelerator menu on the account before first run."""
from __future__ import annotations
import base64, json, os, time, urllib.request, urllib.error
from .base import ComputeAdapter, Capabilities, RigSpec, RigHandle, ExecResult, AdapterError

API = "https://www.kaggle.com/api/v1"


class KaggleAdapter(ComputeAdapter):
    name = "kaggle"
    capabilities = Capabilities(lane="job", shell_exec=False, provider_hard_stop=True,
                                idempotent_provision=False, live_quote=True)

    def __init__(self, username: str | None = None, key: str | None = None, opener=None):
        self.username = username or os.environ.get("KAGGLE_USERNAME", "")
        self.key = key or os.environ.get("KAGGLE_KEY", "")
        self._open = opener or urllib.request.urlopen

    def _req(self, method: str, path: str, body: dict | None = None) -> dict:
        if not self.username or not self.key:
            raise AdapterError("kaggle not configured (username + API token via Secure Vault)")
        auth = base64.b64encode(f"{self.username}:{self.key}".encode()).decode()
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(API + path, data=data, method=method, headers={
            "Authorization": f"Basic {auth}", "Content-Type": "application/json",
            "User-Agent": "agent-outfitter/0.3"})
        try:
            with self._open(req, timeout=60) as r:
                raw = r.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            raise AdapterError(f"Kaggle {method} {path} -> {e.code}: "
                               f"{e.read().decode(errors='replace')[:200]}",
                               retryable=e.code >= 500 and method == "GET")

    def quote(self, spec: RigSpec) -> float:
        return 0.0  # quota-bound, not billed; quota ledger enforces the ceiling

    def provision(self, spec: RigSpec) -> RigHandle:
        if not self.username or not self.key:
            raise AdapterError("kaggle not configured (username + API token via Secure Vault)")
        slug = f"outfitter-{spec.request_id or int(time.time())}"
        return RigHandle(self.name, slug, spec, "RUNNING", 0.0, time.time(),
                         {"slug": slug})

    def exec(self, h, argv, timeout_s=600, cwd=None, env=None) -> ExecResult:
        """argv is a python script path + args, or ['-c', code]. The kernel
        body is generated here; outputs land in /kaggle/working."""
        if argv[:1] == ["-c"] and len(argv) == 2:
            code = argv[1]
        else:
            code = f"import subprocess,sys; sys.exit(subprocess.run({argv!r}).returncode)"
        slug = h.meta["slug"]
        body = {"slug": f"{self.username}/{slug}", "newTitle": slug, "text": code,
                "language": "python", "kernelType": "script", "isPrivate": True,
                "enableGpu": True, "enableInternet": False,
                "datasetDataSources": [], "competitionDataSources": [],
                "kernelDataSources": [], "modelDataSources": []}
        r = self._req("POST", "/kernels/push", body)
        if r.get("error"):
            raise AdapterError(f"kaggle push failed: {r['error']}")
        return ExecResult(f"pushed private kernel {self.username}/{slug}; "
                          f"poll rig_status, fetch output when complete", "", 0)

    def status(self, h: RigHandle) -> str:
        r = self._req("GET", f"/kernels/status/{self.username}/{h.meta['slug']}")
        h.status = {"queued": "STARTING", "running": "RUNNING", "complete": "EXITED",
                    "error": "ERROR", "cancelAcknowledged": "TERMINATED"}.get(
                        str(r.get("status", "")).lower(), "ERROR")
        h.meta["failure_message"] = r.get("failureMessage")
        return h.status

    def release(self, h: RigHandle) -> None:
        # Kernels self-terminate at quota/session limits; no delete in the
        # public API surface used here. Private kernel remains as provenance.
        h.status = "TERMINATED"
