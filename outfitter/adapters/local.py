"""Local rig adapter: the no-cost lane that works today. Runs argv steps on
this machine in a per-rig workspace, quote $0, hard timeout per step, no
shell. CPU/RAM only (probe reports no GPU on the reference VM) — the planner
must not route VRAM jobs here; lane="local" keeps it out of external quotes
unless explicitly requested."""
from __future__ import annotations
import os, shutil, subprocess, tempfile, time, uuid
from .base import ComputeAdapter, Capabilities, RigSpec, RigHandle, ExecResult, AdapterError


class LocalAdapter(ComputeAdapter):
    name = "local"
    capabilities = Capabilities(lane="local", shell_exec=True, provider_hard_stop=True,
                                idempotent_provision=True, live_quote=True)

    def __init__(self, root: str | None = None):
        self.root = root or os.path.join(tempfile.gettempdir(), "outfitter-local")
        os.makedirs(self.root, exist_ok=True)
        self.rigs: dict[str, str] = {}

    def quote(self, spec: RigSpec) -> float:
        return 0.0

    def provision(self, spec: RigSpec) -> RigHandle:
        rid = "local-" + uuid.uuid4().hex[:10]
        workdir = os.path.join(self.root, rid)
        os.makedirs(workdir)
        self.rigs[rid] = workdir
        return RigHandle(self.name, rid, spec, "RUNNING", 0.0, time.time(),
                         {"workdir": workdir})

    def status(self, h: RigHandle) -> str:
        h.status = "RUNNING" if h.rig_id in self.rigs else "TERMINATED"
        return h.status

    def exec(self, h, argv, timeout_s=600, cwd=None, env=None) -> ExecResult:
        workdir = self.rigs.get(h.rig_id)
        if not workdir:
            raise AdapterError(f"unknown local rig {h.rig_id}")
        if not argv or not all(isinstance(a, str) for a in argv):
            raise AdapterError("argv must be a non-empty list of strings (no shell)")
        t0 = time.time()
        try:
            p = subprocess.run(argv, cwd=cwd or workdir, capture_output=True, text=True,
                               timeout=min(timeout_s, h.spec.max_runtime_s),
                               env={**os.environ, **(env or {})})
            return ExecResult(p.stdout[-20000:], p.stderr[-20000:], p.returncode,
                              False, int((time.time() - t0) * 1000))
        except subprocess.TimeoutExpired as e:
            return ExecResult((e.stdout or b"").decode(errors="replace")[-20000:],
                              "timed out", -1, True, int((time.time() - t0) * 1000))
        except FileNotFoundError as e:
            return ExecResult("", str(e), 127, False, int((time.time() - t0) * 1000))

    def release(self, h: RigHandle) -> None:
        workdir = self.rigs.pop(h.rig_id, None)
        if workdir and os.path.isdir(workdir):
            shutil.rmtree(workdir, ignore_errors=True)
        h.status = "TERMINATED"
