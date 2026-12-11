"""Adjuster Briefing Agent skills: get_triage_result, get_claimant_history, recommend_next_action."""
from __future__ import annotations

from datetime import date
from typing import Any

from ..context import TriageContext
from ..memory import months_between
from .coverage import COVERAGE_FAILURES
from .registry import tool

AUTO_APPROVE_MAX = 10_000   # UW-07
REPEAT_WINDOW_DAYS = 365    # UW-06
ACTIONS = ("auto_approve", "route_to_investigator", "request_documentation")


@tool(
    name="get_triage_result",
    description=(
        "Return everything known about a claim: intake validation issues, coverage/anomaly flags, the "
        "anomaly agent's grounded notes, the recommended and final action. Falls back to long-term "
        "memory for claims triaged in an earlier session."
    ),
    parameters={
        "type": "object",
        "properties": {"claim_id": {"type": "string", "description": "Claim ID, e.g. 'C-2031' (C2031 is accepted)."}},
        "required": ["claim_id"],
        "additionalProperties": False,
    },
    agents=("briefing",),
)
def get_triage_result(ctx: TriageContext, claim_id: str) -> dict[str, Any]:
    key = ctx.resolve_key(claim_id)
    if key is not None:
        return {
            "source": "current_session",
            "claim_id": key,
            "claim": {k: v for k, v in ctx.claims[key].items() if not k.startswith("_")},
            "validation": ctx.validation.get(key),
            "coverage": ctx.coverage.get(key),
            "anomaly_notes": ctx.anomaly_notes.get(key),
            "recommendation": ctx.recommendations.get(key),
            "final_action": ctx.final_actions.get(key),
            "briefing": ctx.briefings.get(key),
            "rule_texts": _rule_texts(ctx, (ctx.recommendations.get(key) or {}).get("rule_ids", [])),
        }
    from ..data_loader import normalize_claim_id

    record = ctx.memory.find_claim(normalize_claim_id(claim_id) or claim_id)
    if record:
        return {"source": "long_term_memory", "claim_id": record["claim_id"], "record": record,
                "rule_texts": _rule_texts(ctx, record.get("rule_ids", []))}
    return {"source": None, "claim_id": claim_id, "found": False}


def _rule_texts(ctx: TriageContext, rule_ids: list[str]) -> dict[str, str]:
    """Full rule text from the knowledge documents, so explanations quote the source."""
    out = {}
    for rule_id in rule_ids:
        chunk = ctx.kb.get(rule_id)
        if chunk:
            out[rule_id] = f"{chunk.title}: {chunk.text} (source: {chunk.source})"
    return out


@tool(
    name="get_claimant_history",
    description=(
        "Look up earlier claims on the same policy from long-term memory (persists across sessions). "
        "Use it to reference prior similar claims in the adjuster briefing."
    ),
    parameters={
        "type": "object",
        "properties": {
            "policy_number": {"type": "string", "description": "Policy number, e.g. 'POL-5521'."},
            "exclude_claim_id": {"type": "string", "description": "Claim to leave out (usually the one being briefed)."},
        },
        "required": ["policy_number"],
        "additionalProperties": False,
    },
    agents=("briefing",),
)
def get_claimant_history(ctx: TriageContext, policy_number: str, exclude_claim_id: str | None = None) -> dict[str, Any]:
    records = combined_history(ctx, policy_number, exclude_claim_id)
    return {"policy_number": policy_number, "count": len(records), "prior_claims": records}


def outcome_record(ctx: TriageContext, key: str) -> dict[str, Any]:
    """The compact record of a triaged claim that goes into long-term memory."""
    claim = ctx.claims[key]
    rec = ctx.recommendations.get(key, {})
    final = ctx.final_actions.get(key, {})
    return {
        "claim_id": key,
        "policy_number": str(claim.get("policy_number") or "").upper(),
        "claim_type": claim.get("claim_type"),
        "loss_date": claim.get("loss_date") or None,
        "claim_amount": claim.get("claim_amount"),
        "description": claim.get("description"),
        "recommended_action": rec.get("action"),
        "final_action": final.get("action", rec.get("action")),
        "decided_by": final.get("decided_by"),
        "reasons": rec.get("reasons", []),
        "rule_ids": rec.get("rule_ids", []),
        "batch_id": ctx.batch_id,
    }


def combined_history(ctx: TriageContext, policy_number: str, exclude_claim_id: str | None) -> list[dict[str, Any]]:
    """Long-term memory plus claims already triaged earlier in the current batch."""
    policy_number = (policy_number or "").upper()
    records = {r["claim_id"]: {**r, "source": "long_term_memory"} for r in ctx.memory.history(policy_number, exclude_claim_id)}
    for key in ctx.recommendations:
        if key != exclude_claim_id and str(ctx.claims[key].get("policy_number") or "").upper() == policy_number:
            records[key] = {**outcome_record(ctx, key), "source": "current_batch"}
    return sorted(records.values(), key=lambda r: r.get("loss_date") or "")


def _prior_same_peril(ctx: TriageContext, claim: dict[str, Any], key: str) -> list[dict[str, Any]]:
    try:
        loss = date.fromisoformat(str(claim.get("loss_date")))
    except ValueError:
        return []
    matches = []
    for record in combined_history(ctx, str(claim.get("policy_number") or ""), exclude_claim_id=key):
        try:
            prior_loss = date.fromisoformat(record.get("loss_date") or "")
        except ValueError:
            continue
        if record.get("claim_type") == claim.get("claim_type") and 0 < (loss - prior_loss).days <= REPEAT_WINDOW_DAYS:
            matches.append({**record, "months_before": months_between(record["loss_date"], str(loss))})
    return matches


@tool(
    name="recommend_next_action",
    description=(
        "Compute the recommended next action for a claim (auto_approve, route_to_investigator or "
        "request_documentation) from its validation result, coverage/anomaly flags and the "
        "policyholder's history in long-term memory. Returns the action, reasons and rule IDs."
    ),
    parameters={
        "type": "object",
        "properties": {"claim_id": {"type": "string", "description": "Claim ID, e.g. 'C-2031'."}},
        "required": ["claim_id"],
        "additionalProperties": False,
    },
    agents=("briefing",),
)
def recommend_next_action(ctx: TriageContext, claim_id: str) -> dict[str, Any]:
    key = ctx.resolve_key(claim_id)
    if key is None:
        raise ValueError(f"claim '{claim_id}' is not in the current batch")
    claim = ctx.claims[key]
    validation = ctx.validation.get(key)
    coverage = ctx.coverage.get(key) or {"flags": []}
    if validation is None:
        raise RuntimeError(f"claim {key} has not been validated yet; run intake first")

    reasons: list[str] = []
    rule_ids: list[str] = []
    history_refs = _prior_same_peril(ctx, claim, key)

    if validation["status"] == "invalid":
        action = "request_documentation"
        for issue in validation["issues"]:
            reasons.append(issue["message"])
            rule_ids.append(issue["rule_id"])
        for f in coverage.get("flags", []):  # still worth telling the adjuster (e.g. expired policy)
            reasons.append(f"also: {f['detail']}")
            rule_ids.append(f["rule_id"])
    else:
        flags = list(coverage.get("flags", []))
        for prior in history_refs:
            flags.append({"code": "REPEAT_PERIL_CLAIM", "rule_id": "UW-06",
                          "detail": f"similar {prior['claim_type']} claim {prior['claim_id']} on this policy "
                                    f"{prior['months_before']} months earlier (loss {prior['loss_date']}, outcome {prior.get('final_action')})"})
        amount = claim.get("claim_amount") or 0
        flagged_rules = {f["rule_id"] for f in flags}
        advisories = [r for r in (ctx.anomaly_notes.get(key) or {}).get("advisory_rules", []) if r not in flagged_rules and ctx.kb.get(r)]
        if flags:
            action = "route_to_investigator"
            if any(f["code"] in COVERAGE_FAILURES for f in flags):
                reasons.append("probable coverage denial - needs investigator/adjuster decision")
        elif advisories:
            # Knowledge grounding changes the outcome: a pattern the Anomaly agent retrieved from the
            # knowledge base (not a hard-coded check) blocks auto-approval until it is cleared.
            action = "request_documentation"
            for rule_id in advisories:
                chunk = ctx.kb.get(rule_id)
                flags.append({"code": "KB_ADVISORY", "rule_id": rule_id, "detail": f"retrieved pattern {rule_id} '{chunk.title}' must be cleared before payment"})
        elif amount > AUTO_APPROVE_MAX:
            action = "route_to_investigator"
            flags.append({"code": "ABOVE_AUTO_APPROVE_LIMIT", "rule_id": "UW-07", "detail": f"clean claim but ${amount:,.0f} exceeds the ${AUTO_APPROVE_MAX:,} auto-approval limit"})
        else:
            action = "auto_approve"
            reasons.append(f"valid, covered, no anomaly flags, amount ${amount:,.0f} within the auto-approval limit")
            rule_ids.append("UW-07")
        for f in flags:
            reasons.append(f["detail"])
            rule_ids.append(f["rule_id"])

    result = {
        "claim_id": key,
        "action": action,
        "reasons": reasons,
        "rule_ids": sorted(set(rule_ids)),
        "history_refs": history_refs,
    }
    ctx.recommendations[key] = result
    return result
