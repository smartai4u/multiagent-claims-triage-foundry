"""The Supervisor: entry point for every user message in a multi-turn session.

1. The supervisor agent classifies the message (route_request tool) using its thread, which holds
   the whole conversation (short-term memory: "why was *it* flagged?").
2. Plain Python dispatches on that structured intent: run the TriageRoutine, or ask the Adjuster
   Briefing agent to explain a claim / show history.
3. A short note about what was answered is added back to the supervisor thread.
"""
from __future__ import annotations

from pathlib import Path

from ..agents import mock_llm
from ..agents.backends import AgentBackend, FoundryBackend, MockBackend
from ..agents.specs import ALL_AGENTS
from ..config import ROOT, Settings
from ..context import TriageContext
from ..data_loader import load_policies
from ..memory import make_memory
from ..search_knowledge import make_knowledge_base
from ..observability import AuditTrail, get_logger, span
from ..tools import ToolExecutor
from .approvals import Approver
from .routine import TriageRoutine, TriageReport, report_table
from .routing import keyword_route

log = get_logger("supervisor")


class ClaimsAssistant:
    def __init__(self, settings: Settings, approver: Approver, inject_faults: set[str] | None = None,
                 inject_timeouts: set[str] | None = None, backoff_s: float = 1.0):
        self.settings = settings
        self.audit = AuditTrail(settings.runs_dir)
        self.ctx = TriageContext(
            policies=load_policies(settings.data_dir / "policy_coverage.json"),
            memory=make_memory(settings),
            kb=make_knowledge_base(settings),
            audit=self.audit,
        )
        self.executor = ToolExecutor(self.ctx, inject_faults=inject_faults)
        self.backend: AgentBackend
        if settings.use_mock_llm:
            self.backend = MockBackend(self.executor, inject_timeouts=inject_timeouts, settings=settings)
        else:
            self.backend = FoundryBackend(settings, self.executor)
        log.info("backend: %s | knowledge: %s | memory: %s", self.backend.mode, self.ctx.kb.backend, self.ctx.memory.backend)
        self.backend.setup(ALL_AGENTS)
        # One thread per agent for this session = short-term conversation memory.
        self.threads = {spec.key: self.backend.new_thread(spec.key) for spec in ALL_AGENTS}
        self.routine = TriageRoutine(self.ctx, self.backend, self.executor, approver, self.threads,
                                     max_retries=settings.max_retries, backoff_s=backoff_s)
        self.audit.record("session_start", mode=self.backend.mode, threads=self.threads)

    # ------------------------------------------------------------------ public
    def handle(self, user_text: str) -> str:
        with span("supervisor.turn", user_text=user_text):
            self.audit.record("user_message", text=user_text)
            route = self._route(user_text)
            log.info("ROUTE intent=%s claim_ids=%s policy=%s file=%s", route["intent"], route.get("claim_ids"),
                     route.get("policy_number"), route.get("batch_file"))
            self.audit.record("route", **route)
            intent = route["intent"]
            if intent == "triage_batch":
                answer, note = self._triage(route.get("batch_file"))
            elif intent == "explain_claim" and route.get("claim_ids"):
                answer, note = self._explain(route["claim_ids"], user_text)
            elif intent == "claimant_history" and route.get("policy_number"):
                answer = self._specialist("briefing", f"TASK: claimant_history\npolicy_number: {route['policy_number']}")
                note = f"Showed claim history for {route['policy_number']}."
            else:
                answer, note = mock_llm.help_text(), "Explained what I can do."
            self.backend.add_context(self.threads["supervisor"], note)
            self.audit.record("answer", intent=intent, preview=answer[:300])
            return answer

    def close(self) -> Path:
        path = self.audit.save()
        self.backend.close()
        return path

    # ------------------------------------------------------------------ internals
    def _route(self, user_text: str) -> dict:
        message = (f"USER: {user_text}\nSESSION: batches_triaged={self.ctx.batches_run}; "
                   f"claims_in_session={list(self.ctx.claims)[:30]}")
        self.executor.last_results.pop("route_request", None)
        try:
            self.backend.run("supervisor", self.threads["supervisor"], message)
        except Exception as exc:  # noqa: BLE001
            log.warning("supervisor agent failed (%s); using the keyword router", exc)
        route = self.executor.last_results.get("route_request")
        if route is None:
            route = keyword_route(user_text, self.ctx.last_claim_ids)
            log.warning("supervisor did not call route_request; keyword router chose %s", route["intent"])
            self.audit.record("degraded", label="routing", reason="fallback keyword router")
            return route
        route = dict(route)
        # Guardrails on the LLM's routing (deterministic, logged):
        batch_file = route.get("batch_file")
        if batch_file and Path(batch_file).stem.lower() not in user_text.lower():
            log.warning("supervisor proposed batch_file=%s that the user did not mention; using the default batch", batch_file)
            self.audit.record("route_guard", reason="unrequested batch_file ignored", batch_file=batch_file)
            route["batch_file"] = None
        if route["intent"] == "help":
            refined = keyword_route(user_text, self.ctx.last_claim_ids)
            if refined["intent"] != "help":
                log.warning("supervisor chose help; keyword router refined it to %s %s", refined["intent"], refined.get("claim_ids") or "")
                self.audit.record("route_guard", reason="help refined by keyword router", refined=refined)
                route = refined
        return route

    def _specialist(self, agent: str, message: str) -> str:
        try:
            return self.backend.run(agent, self.threads[agent], message).text
        except Exception as exc:  # noqa: BLE001
            log.error("%s agent failed: %s", agent, exc)
            return f"Sorry, the {agent} agent is unavailable right now ({exc}). Please try again."

    def _explain(self, claim_ids: list[str], question: str) -> tuple[str, str]:
        answers = [self._specialist("briefing", f"TASK: explain_claim\nclaim_id: {cid}\nquestion: {question}") for cid in claim_ids]
        self.ctx.last_claim_ids = list(claim_ids)
        return "\n\n".join(answers), f"Explained {', '.join(claim_ids)} (via the Adjuster Briefing agent)."

    def _triage(self, batch_file: str | None) -> tuple[str, str]:
        path = self._resolve_batch(batch_file)
        if path is None:
            return f"I could not find the claims file '{batch_file}'. Files in data/: " + \
                ", ".join(p.name for p in sorted(self.settings.data_dir.glob("claims*.json"))), "Triage not started: file not found."
        report = self.routine.run(path)
        flagged = [k for k, r in self.ctx.recommendations.items() if r["action"] != "auto_approve"]
        self.ctx.last_claim_ids = flagged
        note = f"Triaged batch {report.batch_id} ({report.status}). Claims: {', '.join(self.ctx.claims)}. Flagged: {', '.join(flagged) or 'none'}."
        return format_report(report, self.ctx), note

    def _resolve_batch(self, batch_file: str | None) -> Path | None:
        if not batch_file:
            return self.settings.data_dir / "claims.json"
        for candidate in (Path(batch_file), ROOT / batch_file, self.settings.data_dir / Path(batch_file).name):
            if candidate.is_file():
                return candidate
        return None


def format_report(report: TriageReport, ctx: TriageContext) -> str:
    out = [f"TRIAGE {report.batch_id}: {report.status.upper()}", "Steps: " + " -> ".join(report.steps)]
    if report.error:
        out.append(f"Stopped: {report.error}")
        return "\n".join(out)
    out += ["", "Intake summary:", report.intake_summary, ""]
    out.append(f"{'claim':<10} {'valid':<8} {'covered':<8} {'recommended':<24} {'final':<24} rules")
    for r in report_table(ctx):
        out.append(f"{r['claim']:<10} {str(r['validation']):<8} {str(r['covered']):<8} {str(r['recommended']):<24} {str(r['final']):<24} {r['rules']}")
    out += ["", "=" * 25 + " ADJUSTER BRIEFINGS " + "=" * 25]
    for key in ctx.processing_order():
        out += ["", ctx.briefings.get(key, f"{key}: no briefing")]
    if report.degraded:
        out += ["", "Degraded steps (recovered by the routine):"] + [f"  - {d}" for d in report.degraded]
    return "\n".join(out)
