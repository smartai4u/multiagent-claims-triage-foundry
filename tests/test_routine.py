"""Routine, supervisor, memory and error-handling tests in mock mode."""
from claims_triage.agents.backends import AgentTimeoutError
from claims_triage.config import ROOT
from claims_triage.orchestration.approvals import AutoApprover


def test_full_cycle_follows_the_state_machine(make_assistant):
    assistant = make_assistant()
    report = assistant.routine.run(ROOT / "data" / "claims.json")
    assert report.status == "completed"
    assert report.steps == ["LOAD", "INTAKE", "CHECKPOINT_VALIDATION", "COVERAGE", "BRIEFING",
                            "CHECKPOINT_DECISIONS", "PERSIST", "DONE"]
    assert "6 months earlier" in assistant.ctx.briefings["C-2031"]


def test_human_can_abort_at_validation_checkpoint(make_assistant):
    assistant = make_assistant(AutoApprover(abort_on_validation=True))
    report = assistant.routine.run(ROOT / "data" / "claims.json")
    assert report.status == "aborted" and report.steps[-1] == "ABORTED"
    assert assistant.ctx.memory.history("POL-5521") == []  # nothing persisted


def test_human_override_is_recorded_and_persisted(make_assistant):
    assistant = make_assistant(AutoApprover(overrides={"C-2031": "auto_approve"}))
    assistant.routine.run(ROOT / "data" / "claims.json")
    assert assistant.ctx.final_actions["C-2031"] == {"action": "auto_approve", "decided_by": "auto (override)"}
    assert assistant.ctx.memory.find_claim("C-2031")["final_action"] == "auto_approve"


def test_long_term_memory_survives_a_new_session(make_assistant):
    make_assistant().handle("triage this batch")
    second = make_assistant()  # new process-equivalent: new context, threads and backend, same memory file
    answer = second.handle("why was C2033 flagged?")
    assert "earlier session" in answer and "UW-01" in answer
    second.handle("triage data/claims_followup.json")
    refs = {r["claim_id"] for r in second.ctx.recommendations["C-2041"]["history_refs"]}
    assert refs == {"C-2031", "C-2032"}


def test_supervisor_routes_and_uses_thread_memory(make_assistant):
    assistant = make_assistant()
    assistant.handle("triage this batch of claims")
    assert assistant.executor.last_results["route_request"]["intent"] == "triage_batch"
    assistant.handle("why was C2031 flagged?")
    assert assistant.executor.last_results["route_request"]["claim_ids"] == ["C-2031"]
    answer = assistant.handle("and what should I do about it?")  # 'it' resolved from the thread
    assert assistant.executor.last_results["route_request"]["claim_ids"] == ["C-2031"]
    assert "investigator" in answer.lower()
    assistant.handle("show history for POL-5521")
    assert assistant.executor.last_results["route_request"]["intent"] == "claimant_history"


def test_transient_tool_fault_and_timeout_are_retried(make_assistant):
    assistant = make_assistant(inject_faults={"check_coverage"}, inject_timeouts={"briefing"})
    report = assistant.routine.run(ROOT / "data" / "claims.json")
    assert report.status == "completed"
    errors = assistant.audit.of_kind("agent_error")
    assert {e["agent"] for e in errors} == {"anomaly", "briefing"}


def test_permanent_agent_failure_degrades_safely(make_assistant):
    assistant = make_assistant()
    original = assistant.backend._run

    def failing(agent, thread, message):
        if agent in {"anomaly", "briefing"}:
            raise AgentTimeoutError("service down")
        return original(agent, thread, message)

    assistant.backend._run = failing
    report = assistant.routine.run(ROOT / "data" / "claims.json")
    assert report.status == "completed_degraded"
    actions = {k: v["action"] for k, v in assistant.ctx.recommendations.items()}
    assert "auto_approve" not in actions.values()  # degraded claims are never auto-approved


def test_bad_input_file_aborts_cleanly(make_assistant, tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{oops", encoding="utf-8")
    answer = make_assistant().handle(f"triage {bad.as_posix()}")
    assert "ABORTED" in answer and "not valid JSON" in answer
