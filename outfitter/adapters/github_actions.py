"""GitHub Actions adapter: no-cost CPU lane on free minutes (public repos
unlimited standard runners; private repos a monthly minute allowance —
verify current terms, research lane D). Job lane, not a rig: one workflow
dispatch = one command baked into workflow inputs; there is no shell into a
live runner. Requires a repo with an outfitter workflow + a token with
actions:write, supplied via vault/env by the human. Disabled until configured;
never creates repos or workflows itself (that is a publish action)."""
from __future__ import annotations
import json, os, time, urllib.request, urllib.error
from .base import ComputeAdapter, Capabilities, RigSpec, RigHandle, ExecResult, AdapterError

API = "https://api.github.com"


class GitHubActionsAdapter(ComputeAdapter):
    name = "github-actions"
    capabilities = Capabilities(lane="job", shell_exec=False, provider_hard_stop=True,
                                idempotent_provision=False, live_quote=True)

    def __init__(self, repo: str | None = None, token: str | None = None,
                 workflow: str = "outfitter.yml", ref: str = "main", opener=None):
        self.repo = repo or os.environ.get("OUTFITTER_GH_REPO", "")
        self.token = token or os.environ.get("OUTFITTER_GH_TOKEN", "")
        self.workflow, self.ref = workflow, ref
        self._open = opener or urllib.request.urlopen
        self._commands: dict[str, list[str]] = {}

    def _req(self, method: str, path: str, body: dict | None = None) -> dict:
        if not self.repo or not self.token:
            raise AdapterError("github-actions not configured (OUTFITTER_GH_REPO / token via vault)")
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(API + path, data=data, method=method, headers={
            "Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
            "Content-Type": "application/json", "User-Agent": "agent-outfitter/0.3"})
        try:
            with self._open(req, timeout=30) as r:
                raw = r.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            raise AdapterError(f"GitHub {method} {path} -> {e.code}: "
                               f"{e.read().decode(errors='replace')[:200]}",
                               retryable=e.code >= 500 and method == "GET")

    def quote(self, spec: RigSpec) -> float:
        return 0.0  # within free-minute allowance; quota exhaustion = plan failure, not a bill

    def provision(self, spec: RigSpec) -> RigHandle:
        # Dispatch happens in exec(), where the command is known. Provision
        # only validates configuration so policy/hold flow stays uniform.
        if not self.repo or not self.token:
            raise AdapterError("github-actions not configured (OUTFITTER_GH_REPO / token via vault)")
        rid = f"gha-{int(time.time())}"
        return RigHandle(self.name, rid, spec, "RUNNING", 0.0, time.time())

    def status(self, h: RigHandle) -> str:
        run_id = h.meta.get("run_id")
        if not run_id:
            return h.status
        r = self._req("GET", f"/repos/{self.repo}/actions/runs/{run_id}")
        h.status = {"queued": "STARTING", "in_progress": "RUNNING",
                    "completed": "EXITED"}.get(r.get("status"), "ERROR")
        h.meta["conclusion"] = r.get("conclusion")
        return h.status

    def exec(self, h, argv, timeout_s=600, cwd=None, env=None) -> ExecResult:
        self._req("POST", f"/repos/{self.repo}/actions/workflows/{self.workflow}/dispatches",
                  {"ref": self.ref, "inputs": {"command": json.dumps(argv),
                                               "request_id": h.spec.request_id}})
        # workflow_dispatch returns 204 with no run id: reconcile by listing.
        runs = self._req("GET", f"/repos/{self.repo}/actions/runs?event=workflow_dispatch&per_page=5")
        items = runs.get("workflow_runs", [])
        if items:
            h.meta["run_id"] = items[0]["id"]
        return ExecResult(f"dispatched to {self.repo} workflow {self.workflow}; "
                          f"poll rig_status, artifacts via workflow upload-artifact", "", 0)

    def release(self, h: RigHandle) -> None:
        run_id = h.meta.get("run_id")
        if run_id and h.status == "RUNNING":
            try:
                self._req("POST", f"/repos/{self.repo}/actions/runs/{run_id}/cancel")
            except AdapterError:
                pass  # already finished: release stays idempotent
        h.status = "TERMINATED"
