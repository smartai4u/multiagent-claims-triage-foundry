"""Session state shared by the routine, the tools and the agents.

Tools read and write structured results here (validation, coverage, recommendation), so the
routine makes its decisions from tool output and never has to parse LLM prose.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .observability import AuditTrail


@dataclass
class TriageContext:
    policies: dict[str, dict[str, Any]]
    memory: Any   # LongTermMemory (JSON) or AzureSearchMemory - same interface
    kb: Any       # LocalKnowledgeBase or AzureSearchKnowledgeBase - same interface
    audit: AuditTrail
    batch_id: str | None = None
    batch_path: Path | None = None
    claims: dict[str, dict[str, Any]] = field(default_factory=dict)  # key -> claim row
    load_issues: list[dict[str, Any]] = field(default_factory=list)
    validation: dict[str, dict[str, Any]] = field(default_factory=dict)
    coverage: dict[str, dict[str, Any]] = field(default_factory=dict)
    anomaly_notes: dict[str, dict[str, Any]] = field(default_factory=dict)
    recommendations: dict[str, dict[str, Any]] = field(default_factory=dict)
    briefings: dict[str, str] = field(default_factory=dict)
    final_actions: dict[str, dict[str, Any]] = field(default_factory=dict)
    last_claim_ids: list[str] = field(default_factory=list)  # for "why was *it* flagged?"
    batches_run: int = 0

    def load_batch(self, batch_id: str, path: Path, rows: list[dict[str, Any]], load_issues: list[dict[str, Any]]) -> None:
        """Index rows by claim ID. A repeated ID gets a '#n' suffix so both rows stay visible."""
        self.batch_id, self.batch_path, self.load_issues = batch_id, path, load_issues
        for store in (self.claims, self.validation, self.coverage, self.anomaly_notes, self.recommendations, self.briefings, self.final_actions):
            store.clear()
        seen: dict[str, int] = {}
        for row in rows:
            cid = str(row.get("claim_id") or "").strip().upper()
            base = cid or f"ROW-{row['_row']}"
            seen[base] = seen.get(base, 0) + 1
            key = base if seen[base] == 1 else f"{base}#{seen[base]}"
            self.claims[key] = row

    def resolve_key(self, claim_id: str) -> str | None:
        claim_id = (claim_id or "").strip().upper()
        if claim_id in self.claims:
            return claim_id
        from .data_loader import normalize_claim_id

        norm = normalize_claim_id(claim_id)
        return norm if norm in self.claims else None

    def processing_order(self) -> list[str]:
        """Chronological by loss date, so earlier claims reach long-term memory first."""
        return sorted(self.claims, key=lambda k: (str(self.claims[k].get("loss_date") or "9999"), k))
