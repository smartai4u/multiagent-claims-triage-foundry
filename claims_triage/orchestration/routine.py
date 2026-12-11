"""The triage routine: an explicit, inspectable state machine.

    LOAD -> INTAKE -> CHECKPOINT_VALIDATION -> COVERAGE -> BRIEFING -> CHECKPOINT_DECISIONS -> PERSIST -> DONE
                              |  (human aborts)
                              v
                           ABORTED

The LLM agents do the work inside a step (calling tools, retrieving rules, writing text). The order
of steps, the checkpoints, the retries and the fallbacks are plain Python, logged at every transition.
Each step's output is checked against the structured tool results in TriageContext; if an agent fails,
times out, or skips a required tool, the routine retries and then calls the tool directly (degraded mode).
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable

from ..agents.backends import AgentBackend
from ..context import TriageContext
from ..data_loader import InputDataError, load_claims
from ..observability import get_logger, span
from ..tools import ToolExecutor
from ..tools.briefing import outcome_record
from .approvals import Approver

log = get_logger("routine")


class Step(str, Enum):
    LOAD = "LOAD"
    INTAKE = "INTAKE"
    CHECKPOINT_VALIDATION = "CHECKPOINT_VALIDATION"
    COVERAGE = "COVERAGE"
    BRIEFING = "BRIEFING"
    CHECKPOINT_DECISIONS = "CHECKPOINT_DECISIONS"
    PERSIST = "PERSIST"
    DONE = "DONE"
    ABORTED = "ABORTED"


NEXT_STEP = {
    Step.LOAD: Step.INTAKE,
    Step.INTAKE: Step.CHECKPOINT_VALIDATION,
    Step.CHECKPOINT_VALIDATION: Step.COVERAGE,
    Step.COVERAGE: Step.BRIEFING,
    Step.BRIEFING: Step.CHECKPOINT_DECISIONS,
    Step.CHECKPOINT_DECISIONS: Step.PERSIST,
    Step.PERSIST: Step.DONE,
}


@dataclass
class TriageReport:
    batch_id: str | None
    status: str = "running"
    steps: list[str] = field(default_factory=list)
    degraded: list[str] = field(default_factory=list)
    intake_summary: str = ""
    error: str | None = None


class TriageRoutine:
    def __init__(self, ctx: TriageContext, backend: AgentBackend, executor: ToolExecutor, approver: Approver,
                 threads: dict[str, str], max_retries: int = 2, backoff_s: float = 1.0):
        self.ctx, self.backend, self.executor, self.approver = ctx, backend, executor, approver
        self.threads = threads
        self.max_retries, self.backoff_s = max_retries, backoff_s
        self._handlers: dict[Step, Callable[[], Step]] = {
            Step.LOAD: self._load, Step.INTAKE: self._intake, Step.CHECKPOINT_VALIDATION: self._checkpoint_validation,
            Step.COVERAGE: self._coverage, Step.BRIEFING: self._briefing,
            Step.CHECKPOINT_DECISIONS: self._checkpoint_decisions, Step.PERSIST: self._persist,
        }

    # ------------------------------------------------------------------ driver
    def run(self, batch_path: Path) -> TriageReport:
        self._path = batch_path
        self.ctx.batches_run += 1
        self.report = TriageReport(batch_id=f"B-{batch_path.stem}-{self.ctx.batches_run}")
        self.degraded_keys: set[str] = set()
        step = Step.LOAD
        with span("triage.cycle", batch=str(batch_path), batch_id=self.report.batch_id):
            while step not in (Step.DONE, Step.ABORTED):
                log.info("STEP %-22s batch=%s", step.value, self.report.batch_id)
                self.ctx.audit.record("routine_step", step=step.value, batch_id=self.report.batch_id)
                self.report.steps.append(step.value)
                with span(f"triage.step.{step.value.lower()}"):
                    next_step = self._handlers[step]()
                log.info("     %-22s -> %s", step.value, next_step.value)
                step = next_step
        self.report.steps.append(step.value)
        self.report.status = "completed" if step is Step.DONE else "aborted"
        if self.report.degraded and step is Step.DONE:
            self.report.status = "completed_degraded"
        self.ctx.audit.record("routine_end", batch_id=self.report.batch_id, status=self.report.status, degraded=self.report.degraded)
        return self.report

    # ------------------------------------------------------------------ helpers
    def _call_agent(self, agent: str, message: str, label: str, done: Callable[[], bool] = lambda: True) -> str | None:
        """Run an agent with retries and exponential backoff.

        A step only counts as successful when the agent replied AND `done()` confirms the required
        tool result exists (e.g. check_coverage was actually called and succeeded). Returns None if
        it never succeeded, and the caller falls back to calling the tool directly.
        """
        for attempt in range(1, self.max_retries + 2):
            try:
                text = self.backend.run(agent, self.threads[agent], message).text
                if done():
                    return text
                error = "agent replied without producing the required tool result"
            except Exception as exc:  # noqa: BLE001 - timeouts, run failures, HTTP errors
                error = str(exc)
            log.warning("agent %s failed on %s (attempt %d/%d): %s", agent, label, attempt, self.max_retries + 1, error)
            self.ctx.audit.record("agent_error", agent=agent, label=label, attempt=attempt, error=error)
            if attempt <= self.max_retries:
                time.sleep(self.backoff_s * 2 ** (attempt - 1))
        return None

    def _degrade(self, label: str, reason: str, key: str | None = None) -> None:
        log.warning("DEGRADED %s: %s - running the tool directly", label, reason)
        self.report.degraded.append(f"{label}: {reason}")
        if key:
            self.degraded_keys.add(key)
        self.ctx.audit.record("degraded", label=label, reason=reason)

    # ------------------------------------------------------------------ steps
    def _load(self) -> Step:
        try:
            rows, issues = load_claims(self._path)
        except InputDataError as exc:
            log.error("cannot load batch: %s", exc)
            self.report.error = str(exc)
            return Step.ABORTED
        self.ctx.load_batch(self.report.batch_id, self._path, rows, issues)
        log.info("loaded %d claim row(s), %d unreadable row(s) from %s", len(rows), len(issues), self._path.name)
        return Step.INTAKE

    def _intake(self) -> Step:
        text = self._call_agent("intake", f"TASK: validate_batch\nbatch_id: {self.ctx.batch_id}\n"
                                          "Validate the batch and summarise the issues.", "intake",
                                done=lambda: all(k in self.ctx.validation for k in self.ctx.claims))
        if text is None:
            self._degrade("intake", "agent did not complete validation")
            result = self.executor.execute("validate_claims", {"batch_id": self.ctx.batch_id}, agent="routine")
            if "error" in result:
                self.report.error = result["error"]
                return Step.ABORTED
        self.report.intake_summary = text or "(intake agent unavailable - validated directly by the routine)"
        return Step.CHECKPOINT_VALIDATION

    def _checkpoint_validation(self) -> Step:
        invalid = [v for v in self.ctx.validation.values() if v["status"] == "invalid"]
        valid_count = len(self.ctx.validation) - len(invalid)
        if not invalid and not self.ctx.load_issues:
            self.ctx.audit.record("checkpoint", name="validation", outcome="skipped (all valid)")
            return Step.COVERAGE
        approved = self.approver.confirm_validation(invalid, valid_count)
        self.ctx.audit.record("checkpoint", name="validation", approver=self.approver.name, outcome="continue" if approved else "abort",
                              invalid=[i["key"] for i in invalid])
        if not approved:
            self.report.error = "aborted by the reviewer at the validation checkpoint"
            return Step.ABORTED
        return Step.COVERAGE

    def _coverage(self) -> Step:
        for key in self.ctx.processing_order():
            if self.ctx.validation[key]["status"] == "invalid":
                # No LLM call for claims that cannot be assessed - the tool result is enough context.
                self.executor.execute("check_coverage", {"claim_id": key}, agent="routine")
                continue
            claim = self.ctx.claims[key]
            text = self._call_agent("anomaly", f"TASK: assess_claim\nclaim_id: {key}\n"
                                               f"claim_type: {claim.get('claim_type')}\ndescription: {claim.get('description')}\n"
                                               "1) Call check_coverage. 2) Search the knowledge base for every flag's rule_id. "
                                               "3) ALWAYS also run one knowledge search with the claim type and description above, to find "
                                               "fraud patterns no check raised. Cite the rules you retrieve and end with the ADVISORY_RULES line.",
                                    f"coverage {key}",
                                    done=lambda: key in self.ctx.coverage)
            if text is None:
                self._degrade(f"coverage {key}", "anomaly agent did not complete the coverage check", key)
                self.executor.execute("check_coverage", {"claim_id": key}, agent="routine")


            self.ctx.anomaly_notes[key] = {"text": text or "", "cited_rules": sorted(set(re.findall(r"\b(?:UW|FI)-\d{2}\b", text or ""))),
                                           "advisory_rules": parse_advisory_rules(text or "")}
        return Step.BRIEFING

    def _briefing(self) -> Step:
        for key in self.ctx.processing_order():  # chronological: earlier claims inform later ones
            text = self._call_agent("briefing", f"TASK: brief_claim\nclaim_id: {key}\n"
                                                "Write the adjuster briefing for this claim.", f"briefing {key}",
                                    done=lambda: key in self.ctx.recommendations)
            if text is None:
                self._degrade(f"briefing {key}", "briefing agent did not produce a recommendation", key)
                result = self.executor.execute("recommend_next_action", {"claim_id": key}, agent="routine")
                if "error" in result:
                    self.ctx.recommendations[key] = {"claim_id": key, "action": "request_documentation",
                                                     "reasons": [f"automatic assessment failed: {result['error']}"], "rule_ids": [], "history_refs": []}
                rec = self.ctx.recommendations[key]
                text = text or f"CLAIM {key}\n(briefing agent unavailable)\nRecommended action: {rec['action']}\nReasons: " + "; ".join(rec["reasons"])
            rec = self.ctx.recommendations[key]
            if key in self.degraded_keys and rec["action"] == "auto_approve":
                # Safety rule: a claim whose assessment ran in degraded mode is never auto-approved.
                rec["action"] = "route_to_investigator"
                rec["reasons"].append("assessment ran in degraded mode (an agent step failed) - manual review required")
                text += "\n[routine] Downgraded from auto_approve: an agent step for this claim failed, so a human must review it."
            self.ctx.briefings[key] = text
        return Step.CHECKPOINT_DECISIONS

    def _checkpoint_decisions(self) -> Step:
        decisions = [{"key": k, **self.ctx.recommendations[k]} for k in self.ctx.processing_order()]
        overrides = self.approver.review_decisions(decisions)
        for d in decisions:
            override = overrides.get(d["key"])
            self.ctx.final_actions[d["key"]] = {"action": override or d["action"],
                                                "decided_by": f"{self.approver.name} (override)" if override else f"{self.approver.name} (accepted)"}
        self.ctx.audit.record("checkpoint", name="decisions", approver=self.approver.name, overrides=overrides,
                              final={k: v["action"] for k, v in self.ctx.final_actions.items()})
        return Step.PERSIST

    def _persist(self) -> Step:
        saved = 0
        for key in self.ctx.processing_order():
            if key.startswith("ROW-") or "#" in key:  # rows without an ID / duplicate rows are not remembered
                continue
            self.ctx.memory.upsert(outcome_record(self.ctx, key))
            saved += 1
        log.info("persisted %d outcome(s) to long-term memory", saved)
        return Step.DONE


def parse_advisory_rules(text: str) -> list[str]:
    """The Anomaly agent ends with 'ADVISORY_RULES: FI-05, ...' (or 'none'); anything else is ignored."""
    match = re.search(r"^\W*ADVISORY_RULES:\s*(.+)$", text, re.M | re.I)
    if not match:
        return []
    return sorted(set(re.findall(r"\b(?:UW|FI)-\d{2}\b", match.group(1).upper())))


def report_table(ctx: TriageContext) -> list[dict[str, Any]]:
    rows = []
    for key in ctx.processing_order():
        rec = ctx.recommendations.get(key, {})
        final = ctx.final_actions.get(key, {})
        rows.append({"claim": key, "validation": ctx.validation.get(key, {}).get("status"),
                     "covered": (ctx.coverage.get(key) or {}).get("covered"), "recommended": rec.get("action"),
                     "final": final.get("action"), "rules": ", ".join(rec.get("rule_ids", []))})
    return rows
