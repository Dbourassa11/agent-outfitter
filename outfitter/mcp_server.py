"""MCP server over stdio (JSON-RPC 2.0, newline-delimited).

v0.3: capability tools (search/loadout) beside rig tools; every tool carries
annotations so hosts can tell read-only discovery from spend/destructive
actions; approval is a token id, never a self-set boolean; protocol version
negotiated against supported list. Research lane C: MCP 2026-07-28 is current
(stateless, no handshake) — stdio legacy handshake kept for today's clients,
Streamable HTTP + Tasks is the v1.0 transport step (see BUILD-PLAN.md).
Run: python -m outfitter.mcp_server"""
from __future__ import annotations
import json, os, sys
from .probe import probe
from .planner import Job, plan
from .policy import Policy
from .catalog import OFFERS, CHECKED, catalog_age_days
from .broker import Broker
from .adapters.base import RigSpec
from .adapters.mock import MockAdapter
from .adapters.runpod import RunPodAdapter
from .adapters.local import LocalAdapter
from .adapters.github_actions import GitHubActionsAdapter
from .adapters.hf_jobs import HFJobsAdapter
from .adapters.kaggle import KaggleAdapter
from .adapters.storage import LocalStore
from .capability import Index, scan, loadout

SUPPORTED_PROTOCOLS = ["2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]
POLICY = Policy()
_INDEX: Index | None = None


def build_broker() -> Broker:
    adapters = {"local": LocalAdapter()}  # no-cost lane, always wired
    if os.environ.get("RUNPOD_API_KEY"):
        adapters["runpod-pod"] = RunPodAdapter()
    if os.environ.get("HF_TOKEN"):
        adapters["hf-jobs"] = HFJobsAdapter()
    if os.environ.get("KAGGLE_USERNAME"):
        adapters["kaggle"] = KaggleAdapter()
    if os.environ.get("OUTFITTER_GH_REPO"):
        adapters["github-actions"] = GitHubActionsAdapter()
    if os.environ.get("OUTFITTER_DEMO", "1") == "1":
        for name in ("modal", "fal", "runpod", "replicate", "hf-jobs", "runpod-pod"):
            adapters.setdefault(name, MockAdapter(name, boot_polls=1))
    store = LocalStore(os.environ.get("OUTFITTER_STORE", os.path.expanduser("~/.outfitter/store")))
    return Broker(adapters, POLICY, store,
                  state_path=os.environ.get("OUTFITTER_STATE", "~/.outfitter/state.db"),
                  poll_s=float(os.environ.get("OUTFITTER_POLL_S", "5")))


BROKER = build_broker()


def index() -> Index:
    global _INDEX
    if _INDEX is None:
        _INDEX = Index(scan())
    return _INDEX


_JOB = {"type": "object", "required": ["kind", "ref_seconds"], "properties": {
    "kind": {"type": "string", "enum": ["image", "video", "audio", "llm", "render3d", "compute"]},
    "ref_seconds": {"type": "number"}, "vram_gb": {"type": "number"}, "ram_gb": {"type": "number"},
    "vcpu": {"type": "integer"}, "disk_gb": {"type": "number"}, "data_gb": {"type": "number"},
    "deadline_s": {"type": "number"}, "budget_usd": {"type": "number"}, "weight_cost": {"type": "number"},
    "gpu_count": {"type": "integer"}, "lane": {"type": "string", "enum": ["rig", "job"]},
    "providers": {"type": "array", "items": {"type": "string"}}}}


def _tool(name, desc, schema, read_only=False, destructive=False):
    return {"name": name, "description": desc, "inputSchema": schema,
            "annotations": {"readOnlyHint": read_only, "destructiveHint": destructive,
                            "openWorldHint": not read_only}}


TOOLS = [
    _tool("capability_search",
          "Search every skill, connector, doc and tool namespace available to the agent by task description. Read-only discovery.",
          {"type": "object", "required": ["query"], "properties": {
              "query": {"type": "string"},
              "kind": {"type": "string", "enum": ["skill", "connector", "doc", "tool-namespace"]},
              "top": {"type": "integer"}}}, read_only=True),
    _tool("loadout_plan",
          "Build an agent loadout for a task: primary/supporting skills, connectors, tool namespaces, human gates, compute need, brief skeleton. Grants no authority.",
          {"type": "object", "required": ["task"], "properties": {"task": {"type": "string"}}},
          read_only=True),
    _tool("outfitter_inventory", "This machine's CPU, RAM, disks, GPUs, audio devices.",
          {"type": "object", "properties": {}}, read_only=True),
    _tool("outfitter_catalog", "Remote GPU offers (rig + job lanes) with list price, source, catalog age.",
          {"type": "object", "properties": {"min_vram_gb": {"type": "number"},
                                             "lane": {"type": "string", "enum": ["rig", "job"]}}},
          read_only=True),
    _tool("outfitter_recommend", "Rank placements for a job by time/cost with Pareto flags and rejection reasons.",
          {"type": "object", "required": ["kind", "ref_seconds"], "properties": _JOB["properties"]},
          read_only=True),
    _tool("rig_quote", "Quote external rigs on wired providers with worst-case cost, policy verdict and quote_hash for human approval.",
          {"type": "object", "required": ["job"], "properties": {
              "job": _JOB, "max_runtime_s": {"type": "integer"}}}, read_only=True),
    _tool("rig_run", "One shot: provision best rig, run argv steps, store artifacts, ALWAYS release. Spends money above approval threshold only with a human-issued approval_id.",
          {"type": "object", "required": ["job", "steps"], "properties": {
              "job": _JOB, "steps": {"type": "array", "items": {"type": "array", "items": {"type": "string"}}},
              "image": {"type": "string"}, "artifacts": {"type": "array", "items": {"type": "string"}},
              "max_runtime_s": {"type": "integer"}, "approval_id": {"type": "string"}}},
          destructive=True),
    _tool("rig_provision", "Provision a long-lived rig. Caller must rig_release; reaper stops at max_runtime_s. Approval token required over threshold.",
          {"type": "object", "required": ["provider", "gpu"], "properties": {
              "provider": {"type": "string"}, "gpu": {"type": "string"}, "gpu_count": {"type": "integer"},
              "ram_gb": {"type": "integer"}, "vcpu": {"type": "integer"}, "disk_gb": {"type": "integer"},
              "image": {"type": "string"}, "volume_id": {"type": "string"},
              "max_runtime_s": {"type": "integer"}, "approval_id": {"type": "string"}}},
          destructive=True),
    _tool("rig_status", "Status of a live rig.",
          {"type": "object", "required": ["rig_id"], "properties": {"rig_id": {"type": "string"}}},
          read_only=True),
    _tool("rig_exec", "Run an argv command on a live rig (provider exec caps apply).",
          {"type": "object", "required": ["rig_id", "argv"], "properties": {
              "rig_id": {"type": "string"}, "argv": {"type": "array", "items": {"type": "string"}},
              "timeout_s": {"type": "integer"}}}, destructive=True),
    _tool("rig_release", "Permanently delete a rig and settle its actual cost.",
          {"type": "object", "required": ["rig_id"], "properties": {"rig_id": {"type": "string"}}},
          destructive=True),
    _tool("storage_list", "List stored artifacts (content-addressed).",
          {"type": "object", "properties": {"prefix": {"type": "string"}}}, read_only=True),
    _tool("ledger_verify", "Verify the hash-chained spend/provision ledger.",
          {"type": "object", "properties": {}}, read_only=True),
]


def _job(d: dict) -> Job:
    return Job(**{k: v for k, v in d.items() if k in Job.__dataclass_fields__})


def call_tool(name: str, args: dict) -> dict:
    if name == "capability_search":
        return {"index_size": index().counts(),
                "results": index().search(args["query"], args.get("kind"), int(args.get("top", 8)))}
    if name == "loadout_plan":
        return loadout(args["task"], index())
    if name == "outfitter_inventory":
        return probe().to_dict()
    if name == "outfitter_catalog":
        mv, lane = args.get("min_vram_gb", 0), args.get("lane")
        return {"checked": CHECKED, "age_days": catalog_age_days(),
                "offers": [{**o.__dict__, "lane": o.lane} for o in OFFERS
                           if o.vram_gb >= mv and (not lane or o.lane == lane)]}
    if name == "outfitter_recommend":
        return plan(_job(args), probe())
    if name == "rig_quote":
        return BROKER.quote(_job(args["job"]), int(args.get("max_runtime_s", 3600)))
    if name == "rig_run":
        return BROKER.run(_job(args["job"]), args["steps"], args.get("image"), args.get("artifacts"),
                          args.get("approval_id"), int(args.get("max_runtime_s", 3600)))
    if name == "rig_provision":
        keys = {k: args[k] for k in ("gpu", "gpu_count", "ram_gb", "vcpu", "disk_gb", "image",
                                     "volume_id", "max_runtime_s") if k in args}
        BROKER.reap()
        return BROKER.provision(args["provider"], RigSpec(**keys), args.get("approval_id"))
    if name == "rig_status":
        h = BROKER.live.get(args["rig_id"])
        return {"status": BROKER.adapters[h.provider].status(h) if h else "unknown_rig"}
    if name == "rig_exec":
        h = BROKER.live[args["rig_id"]]
        return BROKER.adapters[h.provider].exec(
            h, args["argv"], int(args.get("timeout_s", 600))).__dict__
    if name == "rig_release":
        return BROKER.release(args["rig_id"])
    if name == "storage_list":
        return {"keys": BROKER.store.list(args.get("prefix", ""))}
    if name == "ledger_verify":
        return BROKER.state.verify_ledger()
    raise KeyError(name)


def handle(msg: dict) -> dict | None:
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if mid is None:
        return None
    try:
        if method == "initialize":
            want = params.get("protocolVersion")
            res = {"protocolVersion": want if want in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[1],
                   "capabilities": {"tools": {}},
                   "serverInfo": {"name": "agent-outfitter", "version": "0.3.0"}}
        elif method == "tools/list":
            res = {"tools": TOOLS}
        elif method == "tools/call":
            out = call_tool(params["name"], params.get("arguments") or {})
            res = {"content": [{"type": "text", "text": json.dumps(out, indent=2)}],
                   "structuredContent": out, "isError": False}
        elif method == "ping":
            res = {}
        else:
            return {"jsonrpc": "2.0", "id": mid,
                    "error": {"code": -32601, "message": f"unknown method {method}"}}
        return {"jsonrpc": "2.0", "id": mid, "result": res}
    except KeyError as e:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"bad params: {e}"}}
    except Exception as e:
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "content": [{"type": "text", "text": str(e)}], "isError": True}}


def main() -> None:
    for line in sys.stdin:
        if not line.strip():
            continue
        resp = handle(json.loads(line))
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
