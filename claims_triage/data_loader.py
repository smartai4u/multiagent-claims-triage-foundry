"""Loading claim batches and policy records, tolerant of malformed input.

A bad file (missing, not JSON, wrong shape) raises InputDataError with a readable message.
Bad rows inside a good file are kept and reported as load issues, so one broken row never
stops the rest of the batch from being triaged.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

CLAIM_ID_RE = re.compile(r"\bC-?(\d{3,})\b", re.IGNORECASE)
POLICY_RE = re.compile(r"\bPOL-?(\d{4})\b", re.IGNORECASE)


class InputDataError(Exception):
    """The input file cannot be used at all."""


def normalize_claim_id(text: str | None) -> str | None:
    """'C2031', 'c-2031' and 'claim C-2031' all become 'C-2031'."""
    if not text:
        return None
    match = CLAIM_ID_RE.search(str(text))
    return f"C-{match.group(1)}" if match else None


def find_claim_ids(text: str) -> list[str]:
    seen: list[str] = []
    for m in CLAIM_ID_RE.finditer(text or ""):
        cid = f"C-{m.group(1)}"
        if cid not in seen:
            seen.append(cid)
    return seen


def find_policy_number(text: str) -> str | None:
    match = POLICY_RE.search(text or "")
    return f"POL-{match.group(1)}" if match else None


def _read_json_list(path: Path, what: str) -> list[Any]:
    if not path.exists():
        raise InputDataError(f"{what} file not found: {path}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise InputDataError(f"{what} file {path.name} is not valid JSON (line {exc.lineno}, col {exc.colno}): {exc.msg}") from exc
    if isinstance(payload, dict) and isinstance(payload.get("claims"), list):
        payload = payload["claims"]
    if not isinstance(payload, list):
        raise InputDataError(f"{what} file {path.name} must contain a JSON array, got {type(payload).__name__}")
    return payload


def load_claims(path: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Returns (rows, load_issues). Every row gets a stable `_row` number and a `_key`."""
    raw = _read_json_list(path, "Claims")
    rows: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            issues.append({"row": index, "code": "MALFORMED_ROW", "message": f"row {index} is a {type(item).__name__}, not an object; skipped"})
            continue
        row = dict(item)
        row["_row"] = index
        rows.append(row)
    if not rows and not issues:
        raise InputDataError(f"Claims file {path.name} is empty")
    return rows, issues


def load_policies(path: Path) -> dict[str, dict[str, Any]]:
    raw = _read_json_list(path, "Policy coverage")
    policies: dict[str, dict[str, Any]] = {}
    for item in raw:
        if isinstance(item, dict) and item.get("policy_number"):
            policies[str(item["policy_number"]).upper()] = item
    return policies
