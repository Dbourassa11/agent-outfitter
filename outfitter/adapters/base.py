"""Uniform contracts + capability matrix. Providers are NOT interchangeable:
a rig lane (whole machine, shell, teardown) differs from a job lane (submit
function/model, poll result). Each adapter declares what it can actually do;
the broker refuses plans the adapter cannot honour instead of discovering it
mid-spend. (Research lanes A/C: Modal Sandbox = rig; RunPod Pod = rig with
~25s exec cap; fal/Replicate/RunPod Serverless = deploy-first job lane;
HF Jobs = batch rig with provider-side timeout.)"""
from __future__ import annotations
from abc import ABC, abstractmethod
from dataclasses import dataclass, field


class AdapterError(RuntimeError):
    def __init__(self, msg: str, retryable: bool = False):
        super().__init__(msg)
        self.retryable = retryable


@dataclass
class Capabilities:
    lane: str = "rig"                  # rig | job
    shell_exec: bool = True
    max_exec_s: int | None = None      # provider exec ceiling (RunPod ~25s)
    provider_hard_stop: bool = False   # stopAt / job timeout enforced provider-side
    idempotent_provision: bool = False
    live_quote: bool = False           # price read from provider, not catalog
    volumes: bool = False


@dataclass
class RigSpec:
    gpu: str
    gpu_count: int = 1
    ram_gb: int = 32
    vcpu: int = 8
    disk_gb: int = 50
    image: str = "runpod/pytorch:1.0.2-cu1281-torch280-ubuntu2404"
    env: dict = field(default_factory=dict)
    volume_id: str | None = None
    max_runtime_s: int = 3600
    idle_stop_s: int = 600
    regions: list[str] = field(default_factory=list)
    name: str = "outfitter-rig"
    request_id: str = ""               # idempotency / reconciliation label


@dataclass
class RigHandle:
    provider: str
    rig_id: str
    spec: RigSpec
    status: str = "PROVISIONING"
    usd_per_hr: float = 0.0
    started_at: float | None = None
    meta: dict = field(default_factory=dict)


@dataclass
class ExecResult:
    stdout: str
    stderr: str
    exit_code: int
    timed_out: bool = False
    duration_ms: int = 0


class ComputeAdapter(ABC):
    name: str
    capabilities = Capabilities()

    @abstractmethod
    def quote(self, spec: RigSpec) -> float: ...

    @abstractmethod
    def provision(self, spec: RigSpec) -> RigHandle: ...

    @abstractmethod
    def status(self, h: RigHandle) -> str: ...

    @abstractmethod
    def exec(self, h: RigHandle, argv: list[str], timeout_s: int = 600,
             cwd: str | None = None, env: dict | None = None) -> ExecResult: ...

    @abstractmethod
    def release(self, h: RigHandle) -> None:
        """Permanently delete the rig. Must be idempotent."""


class StorageAdapter(ABC):
    name: str

    @abstractmethod
    def put(self, local_path: str, key: str | None = None) -> str: ...

    @abstractmethod
    def get(self, key: str, local_path: str) -> str: ...

    @abstractmethod
    def exists(self, key: str) -> bool: ...

    @abstractmethod
    def list(self, prefix: str = "") -> list[str]: ...
