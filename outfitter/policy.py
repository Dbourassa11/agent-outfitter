"""Spend guardrails. Every provision is gated on WORST-CASE cost
(rate x max runtime), reserved as a hold before the provider call.

Fixes vs v0.2:
- allow-list includes the real adapter name "runpod-pod" (v0.2 denied it always);
- approval is a single-use token bound to the quote hash, never a boolean the
  calling agent can set on itself;
- daily cap counts holds + settled actuals from durable state, so parallel
  provisions and restarts cannot reset or race past it.
"""
from __future__ import annotations
import hashlib, json
from dataclasses import dataclass


@dataclass
class Policy:
    per_job_cap_usd: float = 5.0
    daily_cap_usd: float = 25.0
    approval_over_usd: float = 1.0
    allowed_providers: tuple = ("modal", "runpod", "runpod-pod", "replicate", "fal", "hf-jobs")
    catalog_max_age_days: int = 7   # stale prices cannot authorize spend

    def check(self, provider: str, worst_case_usd: float, spent_or_held_today: float,
              catalog_age_days: float | None = None) -> dict:
        if provider != "local" and provider not in self.allowed_providers:
            return {"allowed": False, "reason": f"provider {provider} not allowed"}
        if catalog_age_days is not None and catalog_age_days > self.catalog_max_age_days:
            return {"allowed": False,
                    "reason": f"catalog prices {catalog_age_days:.0f}d old; refresh before spending"}
        if worst_case_usd > self.per_job_cap_usd:
            return {"allowed": False,
                    "reason": f"worst case ${worst_case_usd:.2f} over per-job cap ${self.per_job_cap_usd:.2f}"}
        if spent_or_held_today + worst_case_usd > self.daily_cap_usd:
            return {"allowed": False, "reason": "daily cap would be exceeded (holds included)"}
        return {"allowed": True, "needs_approval": worst_case_usd > self.approval_over_usd}


def quote_hash(provider: str, spec: dict, worst_case_usd: float) -> str:
    """Bind an approval to exactly what was quoted: provider, rig spec, ceiling."""
    body = json.dumps({"provider": provider, "spec": spec,
                       "worst_case_usd": round(worst_case_usd, 4)}, sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()[:24]
