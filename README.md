# Agent Outfitter

**MCP compute broker for AI agents: match every job to the right hardware —
local or rented cloud GPU — behind explicit spend-approval gates.**

By David Charles Bourassa, Quantum Concepts LLC (Santa Fe, New Mexico).
Original ideas by David Charles Bourassa; AI used as a production tool under
his direction.

## Why

Agents that can rent GPUs can also burn money. Agent Outfitter separates
*planning* from *spending*: it inventories local hardware, prices cloud GPU
options from a catalog, recommends placement, and refuses to provision
anything until a human mints a single-use approval token bound to the exact
quote. No MCP tool in this system can approve its own spend.

## Architecture

Two planes, Python standard library only:

- **Capability plane** (`outfitter/capability.py`) — indexes skills,
  connectors, docs, and declared tool namespaces on the machine and builds a
  per-task agent loadout: primary/supporting skills, connectors, human gates
  (spend / publish / send / delete / signup), and compute need. Discovery is
  read-only and grants no authority.
- **Compute plane** (`outfitter/broker.py`, `planner.py`, `policy.py`,
  `state.py`) — placement across three lanes: rig (RunPod Pods, HF Jobs),
  job (Kaggle, GitHub Actions), and local ($0). Worst-case-cost gating,
  durable holds, single-use human approval tokens bound to the quote hash,
  a quota ledger for no-cost lanes, saga teardown that survives restart,
  and a hash-chained ledger.
- **MCP server** (`outfitter/mcp_server.py`) — 13 annotated tools over stdio.
- **Adapters** (`outfitter/adapters/`) — `local` (working, no-cost),
  `mock` (catalog-priced simulation, spends nothing), and credentialed
  adapters for Kaggle, GitHub Actions, HF Jobs, and RunPod that stay
  disabled until configured through environment/Secure Vault.

## Design decisions

- **Approval tokens are human-minted only** (`cli approve <quote_hash>
  <max_usd>`), single-use, and bound to the quote — an agent cannot widen
  its own budget after approval.
- **Worst-case cost, not estimate, gates the spend.** Every recommendation
  carries `est_cost_usd` and `worst_case_usd`; policy checks the latter.
- **Honest flags over false precision.** Quotes state what the catalog does
  not price (host CPU/RAM/disk) and that live availability was not checked.
- **Stdlib only.** The broker runs anywhere Python 3.11+ runs, with SQLite
  state — no dependency can break the spend gate.

## Quickstart

```bash
python3 -m unittest discover -s tests        # 22 tests
python3 -m outfitter.cli scan                # capability index counts
python3 -m outfitter.cli loadout "render a music video on GPU"
python3 -m outfitter.cli quote video 600 --max-runtime 1800
python3 -m outfitter.cli run-local '["python3","-c","print(1)"]'
python3 -m outfitter.mcp_server              # MCP over stdio
```

## Demo output (real run)

`python3 -m outfitter.cli quote video 600 --max-runtime 1800` →

```json
{
  "need_vram_gb": 40,
  "recommendations": [
    {
      "target": "fal", "gpu": "B200", "lane": "job", "vram_gb": 192,
      "est_seconds": 162.0, "est_cost_usd": 0.3596, "worst_case_usd": 3.995,
      "reasons": ["$7.99/GPU-hr list", "~12s cold start", "job"],
      "flags": ["host CPU/RAM/disk billing unpriced in catalog; total may be higher",
                "live availability not checked"],
      "policy": {"allowed": true, "needs_approval": true}
    }
  ]
}
```

Tests: `Ran 22 tests … OK`.

## Honest stage

Working prototype (v0.3), pre-revenue. Local and mock lanes run end to end;
cloud adapters are implemented against provider APIs but require the
operator's own accounts/tokens and are disabled by default. Catalog prices
are list prices captured at build time, flagged with their age in every
quote.

## Roadmap

Live availability checks, per-provider cost reconciliation after teardown,
and a hosted approval UI. Licensing inquiries: Quantum Concepts LLC.

## Licence

© 2026 David Charles Bourassa and Quantum Concepts LLC. All rights reserved.
Published for portfolio review; no licence to use, copy, or distribute is
granted.
