"""Anomaly & Coverage Agent skills: lookup_policy and check_coverage.

The checks compute facts and raise flags. Each flag carries the ID of the rule in
knowledge/*.md that it relates to; the agent retrieves that rule text through file search
to explain and justify the flag.
"""
from __future__ import annotations

from datetime import date
from typing import Any

from ..context import TriageContext
from .registry import tool

EARLY_CLAIM_DAYS = 7          # UW-01
NEAR_LIMIT_RATIO = 0.98       # UW-02
HIGH_VALUE_THEFT = 10_000     # FI-01
LATE_REPORT_DAYS = 30         # FI-02
COVERAGE_FAILURES = {"PERIL_NOT_COVERED", "OUTSIDE_POLICY_PERIOD", "EXCEEDS_LIMIT"}


def _d(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


@tool(
    name="lookup_policy",
    description="Return the coverage record (coverage type, limit, active period, covered perils) for a policy number.",
    parameters={
        "type": "object",
        "properties": {"policy_number": {"type": "string", "description": "Policy number, e.g. 'POL-5521'."}},
        "required": ["policy_number"],
        "additionalProperties": False,
    },
    agents=("anomaly",),
)
def lookup_policy(ctx: TriageContext, policy_number: str) -> dict[str, Any]:
    policy = ctx.policies.get((policy_number or "").strip().upper())
    if policy is None:
        return {"found": False, "policy_number": policy_number}
    return {"found": True, **policy}


@tool(
    name="check_coverage",
    description=(
        "Cross-check one claim against its policy: is the claim type a covered peril, is the amount "
        "within the policy limit, does the loss date fall in the active policy period, and which "
        "anomaly indicators apply (early-policy claim, near-limit amount, high-value theft, late "
        "reporting). Each flag includes the rule_id to look up in the underwriting knowledge base."
    ),
    parameters={
        "type": "object",
        "properties": {"claim_id": {"type": "string", "description": "Claim ID, e.g. 'C-2031'."}},
        "required": ["claim_id"],
        "additionalProperties": False,
    },
    agents=("anomaly",),
)
def check_coverage(ctx: TriageContext, claim_id: str) -> dict[str, Any]:
    key = ctx.resolve_key(claim_id)
    if key is None:
        raise ValueError(f"claim '{claim_id}' is not in the current batch")
    claim = ctx.claims[key]
    policy_number = str(claim.get("policy_number") or "").strip().upper()
    policy = ctx.policies.get(policy_number)
    flags: list[dict[str, str]] = []

    def flag(code: str, rule_id: str, detail: str) -> None:
        flags.append({"code": code, "rule_id": rule_id, "detail": detail})

    if policy is None:
        result = {"claim_id": key, "policy_found": False, "covered": None, "assessable": False,
                  "flags": [{"code": "POLICY_NOT_FOUND", "rule_id": "UW-08", "detail": f"no coverage record for '{policy_number}'"}]}
        ctx.coverage[key] = result
        return result

    loss, report = _d(claim.get("loss_date")), _d(claim.get("report_date"))
    start, end = _d(policy["active_from"]), _d(policy["active_to"])
    amount = claim.get("claim_amount")
    amount = amount if isinstance(amount, (int, float)) and not isinstance(amount, bool) else None
    limit = policy["policy_limit"]
    claim_type = str(claim.get("claim_type") or "")

    peril_covered = claim_type in policy.get("covered_perils", [])
    if not peril_covered:
        flag("PERIL_NOT_COVERED", "UW-03", f"'{claim_type}' is not a covered peril under {policy_number} ({policy['coverage_type']})")

    check_date, date_basis = (loss, "loss_date") if loss else (report, "report_date (loss_date missing - provisional)")
    in_period = None
    if check_date:
        in_period = start <= check_date <= end
        if not in_period:
            flag("OUTSIDE_POLICY_PERIOD", "UW-04", f"{date_basis} {check_date} is outside the policy period {start} to {end}")

    pct_of_limit = round(amount / limit * 100, 1) if amount else None
    if amount is not None:
        if amount > limit:
            flag("EXCEEDS_LIMIT", "UW-05", f"amount ${amount:,.0f} exceeds the ${limit:,.0f} limit")
        elif amount >= NEAR_LIMIT_RATIO * limit:
            flag("NEAR_POLICY_LIMIT", "UW-02", f"amount ${amount:,.0f} is {pct_of_limit}% of the ${limit:,.0f} limit")

    days_since_inception = (report - start).days if report else None
    if days_since_inception is not None and 0 <= days_since_inception <= EARLY_CLAIM_DAYS:
        flag("EARLY_POLICY_CLAIM", "UW-01", f"filed {days_since_inception} days after policy inception ({start})")

    if claim_type == "theft" and amount and amount >= HIGH_VALUE_THEFT:
        flag("HIGH_VALUE_THEFT", "FI-01", f"theft claim of ${amount:,.0f}")

    reporting_lag = (report - loss).days if loss and report else None
    if reporting_lag is not None and reporting_lag > LATE_REPORT_DAYS:
        flag("LATE_REPORTING", "FI-02", f"reported {reporting_lag} days after the loss")

    covered = peril_covered and in_period is not False and not any(f["code"] == "EXCEEDS_LIMIT" for f in flags)
    result = {
        "claim_id": key,
        "policy_found": True,
        "policy_number": policy_number,
        "coverage_type": policy["coverage_type"],
        "covered": covered,
        "assessable": loss is not None and amount is not None,
        "facts": {
            "peril_covered": peril_covered,
            "in_policy_period": in_period,
            "date_basis": date_basis if check_date else None,
            "claim_amount": amount,
            "policy_limit": limit,
            "pct_of_limit": pct_of_limit,
            "days_since_inception": days_since_inception,
            "reporting_lag_days": reporting_lag,
        },
        "flags": flags,
    }
    ctx.coverage[key] = result
    return result
