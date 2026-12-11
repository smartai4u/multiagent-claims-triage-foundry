"""Deterministic keyword router.

Used by the mock supervisor, and by the real supervisor path as a fallback when the LLM
does not call route_request (so a bad LLM turn degrades instead of failing).
"""
from __future__ import annotations

import re
from typing import Any

from ..data_loader import find_claim_ids, find_policy_number

_TRIAGE = re.compile(r"\b(triage|process|run|batch|assess)\b|\.json\b", re.I)
_EXPLAIN = re.compile(r"\b(why|explain|flag\w*|reason|happened|status|recommend\w*|decision|what about|what should|do about|next|more)\b", re.I)
_HISTORY = re.compile(r"\b(history|previous|past|prior|earlier claims?)\b", re.I)
_PRONOUN = re.compile(r"\b(it|that( one| claim)?|this( one| claim)?|those|them)\b", re.I)
_FILE = re.compile(r"[\w./\\-]+\.json\b", re.I)


def keyword_route(text: str, recent_claim_ids: list[str]) -> dict[str, Any]:
    claim_ids = find_claim_ids(text)
    policy = find_policy_number(text)
    file_match = _FILE.search(text)
    if _HISTORY.search(text) and policy:
        return {"intent": "claimant_history", "claim_ids": claim_ids, "policy_number": policy}
    if claim_ids or (_EXPLAIN.search(text) and _PRONOUN.search(text) and recent_claim_ids):
        if not claim_ids:
            claim_ids = recent_claim_ids[-1:]  # "why was it flagged?" -> last claim discussed
        return {"intent": "explain_claim", "claim_ids": claim_ids}
    if _TRIAGE.search(text):
        return {"intent": "triage_batch", "batch_file": file_match.group(0) if file_match else None}
    return {"intent": "help"}
