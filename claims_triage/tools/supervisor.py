"""Supervisor Agent skill: route_request.

The supervisor LLM only classifies the request; it does not run the triage. The routine
(orchestration/routine.py) decides what happens next based on this structured output.
"""
from __future__ import annotations

from typing import Any

from ..context import TriageContext
from ..data_loader import normalize_claim_id
from .registry import tool

INTENTS = ("triage_batch", "explain_claim", "claimant_history", "help")


@tool(
    name="route_request",
    description=(
        "Record how the user's request should be handled. Call exactly once per user message. "
        "triage_batch = run the full triage cycle on a claims file; explain_claim = explain why a claim "
        "was flagged or what was recommended; claimant_history = past claims for a policy; help = anything else."
    ),
    parameters={
        "type": "object",
        "properties": {
            "intent": {"type": "string", "enum": list(INTENTS)},
            "claim_ids": {"type": "array", "items": {"type": "string"}, "description": "Claim IDs mentioned or referred to (resolve 'it'/'that claim' from the conversation)."},
            "policy_number": {"type": "string", "description": "Policy number for claimant_history."},
            "batch_file": {"type": "string", "description": "Claims file path ONLY if the user literally typed a file name in this message; otherwise omit (the default batch is used)."},
        },
        "required": ["intent"],
        "additionalProperties": False,
    },
    agents=("supervisor",),
)
def route_request(ctx: TriageContext, intent: str, claim_ids: list[str] | None = None,
                  policy_number: str | None = None, batch_file: str | None = None) -> dict[str, Any]:
    if intent not in INTENTS:
        raise ValueError(f"intent must be one of {INTENTS}")
    ids = [normalize_claim_id(c) or c for c in (claim_ids or [])]
    return {"intent": intent, "claim_ids": ids, "policy_number": policy_number, "batch_file": batch_file}
