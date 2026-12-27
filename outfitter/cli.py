"""CLI: python -m outfitter.cli <command>
  scan                      capability index counts
  search "<query>"          ranked skills/connectors/docs/tools
  loadout "<task>"          full agent loadout (JSON)
  quote <kind> <ref_s>      rig quotes with worst case + quote_hash
  approve <quote_hash> <max_usd>   HUMAN ONLY: mint single-use approval token
  run-local "<argv...>"     no-cost local rig run (JSON argv list)
  reap                      release rigs past max runtime
  ledger                    verify hash-chained ledger
Approval minting lives here, not in MCP tools, so a calling agent cannot
approve its own spend through the tool surface. In Muse deployment the
runtime approval card replaces this; the token shape stays the same.
"""
from __future__ import annotations
import argparse, json, os, sys
from .capability import Index, scan, loadout
from .planner import Job
from .broker import Broker
from .adapters.mock import MockAdapter
from .adapters.local import LocalAdapter
from .adapters.storage import LocalStore
from .state import State


def _broker(demo=True) -> Broker:
    adapters = {"local": LocalAdapter()}
    if demo:
        for name in ("modal", "fal", "runpod", "replicate", "hf-jobs", "runpod-pod"):
            adapters[name] = MockAdapter(name, boot_polls=1)
    store = LocalStore(os.environ.get("OUTFITTER_STORE", os.path.expanduser("~/.outfitter/store")))
    return Broker(adapters, store=store,
                  state_path=os.environ.get("OUTFITTER_STATE", "~/.outfitter/state.db"), poll_s=0)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="outfitter")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("scan")
    p = sub.add_parser("search"); p.add_argument("query"); p.add_argument("--kind"); p.add_argument("--top", type=int, default=8)
    p = sub.add_parser("loadout"); p.add_argument("task")
    p = sub.add_parser("quote"); p.add_argument("kind"); p.add_argument("ref_seconds", type=float)
    p.add_argument("--max-runtime", type=int, default=3600); p.add_argument("--vram", type=float)
    p = sub.add_parser("approve"); p.add_argument("quote_hash"); p.add_argument("max_usd", type=float)
    p = sub.add_parser("run-local"); p.add_argument("argv_json"); p.add_argument("--max-runtime", type=int, default=600)
    sub.add_parser("reap"); sub.add_parser("ledger")
    a = ap.parse_args(argv)

    if a.cmd == "scan":
        idx = Index(scan()); print(json.dumps(idx.counts(), indent=2))
    elif a.cmd == "search":
        print(json.dumps(Index(scan()).search(a.query, a.kind, a.top), indent=2))
    elif a.cmd == "loadout":
        print(json.dumps(loadout(a.task), indent=2))
    elif a.cmd == "quote":
        b = _broker()
        job = Job(a.kind, a.ref_seconds, vram_gb=a.vram)
        print(json.dumps(b.quote(job, a.max_runtime), indent=2))
    elif a.cmd == "approve":
        st = State(os.path.expanduser(os.environ.get("OUTFITTER_STATE", "~/.outfitter/state.db")))
        print(json.dumps({"approval_id": st.create_approval(a.quote_hash, a.max_usd),
                          "expires_in_s": 900, "single_use": True}))
    elif a.cmd == "run-local":
        b = _broker(demo=False)
        job = Job("compute", 1, vram_gb=0, lane="local")
        # local lane bypasses external quote: provision directly at $0
        from .adapters.base import RigSpec
        pr = b.provision("local", RigSpec(gpu="cpu", max_runtime_s=a.max_runtime))
        h = b.live[pr["rig_id"]]
        r = b.adapters["local"].exec(h, json.loads(a.argv_json), timeout_s=a.max_runtime)
        rel = b.release(h.rig_id)
        print(json.dumps({"provision": pr, "exec": r.__dict__, "release": rel}, indent=2))
    elif a.cmd == "reap":
        print(json.dumps({"reaped": _broker().reap()}))
    elif a.cmd == "ledger":
        print(json.dumps(_broker().state.verify_ledger()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
