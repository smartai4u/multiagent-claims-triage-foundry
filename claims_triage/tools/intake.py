"""Intake & Validation Agent skill: validate_claims."""
from __future__ import annotations

import re
from datetime import date
from typing import Any

from ..context import TriageContext
from .registry import tool

REQUIRED_FIELDS = ("claim_id", "policy_number", "claim_type", "loss_date", "report_date", "claim_amount", "description")
POLICY_FORMAT = re.compile(r"^POL-\d{4}$")


def _parse_date(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def validate_row(row: dict[str, Any], key: str, ctx: TriageContext, duplicate_ids: set[str]) -> dict[str, Any]:
    issues: list[dict[str, str]] = []

    def add(code: str, message: str, rule: str = "UW-08") -> None:
        issues.append({"code": code, "message": message, "rule_id": rule})

    for field_name in REQUIRED_FIELDS:
        value = row.get(field_name)
        if value is None or (isinstance(value, str) and not value.strip()):
            add("MISSING_FIELD", f"required field '{field_name}' is missing or empty")

    amount = row.get("claim_amount")
    if amount not in (None, ""):
        if isinstance(amount, bool) or not isinstance(amount, (int, float)):
            add("INVALID_AMOUNT", f"claim_amount '{amount}' is not a number")
        elif amount <= 0:
            add("INVALID_AMOUNT", f"claim_amount must be greater than 0 (got {amount})")

    loss, report = None, None
    for field_name in ("loss_date", "report_date"):
        raw = row.get(field_name)
        if raw not in (None, ""):
            parsed = _parse_date(raw)
            if parsed is None:
                add("INVALID_DATE", f"{field_name} '{raw}' is not a valid YYYY-MM-DD date")
            elif field_name == "loss_date":
                loss = parsed
            else:
                report = parsed
    if loss and report and loss > report:
        add("LOSS_AFTER_REPORT", f"loss_date {loss} is after report_date {report}", "FI-04")

    policy = str(row.get("policy_number") or "").strip().upper()
    if policy:
        if not POLICY_FORMAT.match(policy):
            add("INVALID_POLICY_NUMBER", f"policy_number '{policy}' does not match the POL-#### format")
        elif policy not in ctx.policies:
            add("UNKNOWN_POLICY", f"policy_number '{policy}' is not in the policy register")

    claim_id = str(row.get("claim_id") or "").strip().upper()
    if claim_id and claim_id in duplicate_ids:
        add("DUPLICATE_CLAIM_ID", f"claim_id {claim_id} appears more than once in the batch", "FI-03")

    return {
        "key": key,
        "claim_id": claim_id or None,
        "row": row.get("_row"),
        "status": "valid" if not issues else "invalid",
        "issues": issues,
    }


@tool(
    name="validate_claims",
    description=(
        "Validate every claim in the loaded batch. Flags missing required fields, invalid or "
        "inconsistent dates (loss date after report date), non-numeric or zero amounts, invalid or "
        "unknown policy numbers and duplicate claim IDs. Returns per-claim status and issues."
    ),
    parameters={
        "type": "object",
        "properties": {"batch_id": {"type": "string", "description": "ID of the loaded claim batch, e.g. 'B-claims-1'."}},
        "required": ["batch_id"],
        "additionalProperties": False,
    },
    agents=("intake",),
)
def validate_claims(ctx: TriageContext, batch_id: str) -> dict[str, Any]:
    if batch_id != ctx.batch_id:
        raise ValueError(f"batch '{batch_id}' is not loaded (current batch: {ctx.batch_id})")
    ids = [str(r.get("claim_id") or "").strip().upper() for r in ctx.claims.values()]
    duplicates = {i for i in ids if i and ids.count(i) > 1}
    results = [validate_row(row, key, ctx, duplicates) for key, row in ctx.claims.items()]
    for result in results:
        ctx.validation[result["key"]] = result
    invalid = [r for r in results if r["status"] == "invalid"]
    return {
        "batch_id": batch_id,
        "total_rows": len(results) + len(ctx.load_issues),
        "valid_count": len(results) - len(invalid),
        "invalid_count": len(invalid),
        "valid_claims": [r["key"] for r in results if r["status"] == "valid"],
        "invalid_claims": [{"key": r["key"], "issues": r["issues"]} for r in invalid],
        "unreadable_rows": ctx.load_issues,
    }
