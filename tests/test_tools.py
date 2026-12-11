"""Unit tests for the skills (no LLM involved)."""
from pathlib import Path

import pytest

from claims_triage.config import ROOT
from claims_triage.data_loader import InputDataError, load_claims, normalize_claim_id


def triage(assistant, file="claims.json"):
    assistant.routine.run(ROOT / "data" / file)
    return assistant.ctx


@pytest.mark.parametrize("raw", ["C2031", "c-2031", "claim C-2031?", "why was c2031 flagged"])
def test_claim_id_normalisation(raw):
    assert normalize_claim_id(raw) == "C-2031"


def test_validation_flags_each_problem_type(make_assistant):
    ctx = triage(make_assistant(), "claims_extended.json")
    codes = {k: {i["code"] for i in v["issues"]} for k, v in ctx.validation.items()}
    assert codes["C-2034"] == {"MISSING_FIELD", "INVALID_AMOUNT"}
    assert codes["C-2035"] == codes["C-2035#2"] == {"DUPLICATE_CLAIM_ID"}
    assert codes["C-2036"] == {"LOSS_AFTER_REPORT"}
    assert codes["C-2037"] == {"INVALID_POLICY_NUMBER"}
    assert ctx.validation["C-2031"]["status"] == "valid"


def test_coverage_flags_for_c2033(make_assistant):
    ctx = triage(make_assistant())
    flags = {f["code"]: f["rule_id"] for f in ctx.coverage["C-2033"]["flags"]}
    assert flags == {"NEAR_POLICY_LIMIT": "UW-02", "EARLY_POLICY_CLAIM": "UW-01", "HIGH_VALUE_THEFT": "FI-01"}
    assert ctx.coverage["C-2033"]["facts"]["days_since_inception"] == 3


def test_coverage_uncovered_peril_and_expired_policy(make_assistant):
    ctx = triage(make_assistant(), "claims_extended.json")
    assert ctx.coverage["C-2038"]["covered"] is False
    assert {f["code"] for f in ctx.coverage["C-2038"]["flags"]} == {"PERIL_NOT_COVERED"}
    assert {f["code"] for f in ctx.coverage["C-2034"]["flags"]} == {"OUTSIDE_POLICY_PERIOD"}


def test_recommendations_for_sample_batch(make_assistant):
    ctx = triage(make_assistant())
    actions = {k: v["action"] for k, v in ctx.recommendations.items()}
    assert actions == {
        "C-2032": "request_documentation",   # FI-05 retrieved from the knowledge base (basement flooding)
        "C-2031": "route_to_investigator",   # UW-06 repeat water damage, found via claimant history
        "C-2033": "route_to_investigator",   # UW-01, UW-02, FI-01
        "C-2034": "request_documentation",   # missing loss date and amount
    }
    assert ctx.recommendations["C-2031"]["history_refs"][0]["claim_id"] == "C-2032"


def test_tool_errors_are_returned_not_raised(make_assistant):
    assistant = make_assistant()
    result = assistant.executor.execute("check_coverage", {"claim_id": "C-9999"}, agent="test")
    assert "error" in result
    assert "error" in assistant.executor.execute("no_such_tool", {}, agent="test")
    assert "error" in assistant.executor.execute("check_coverage", "{not json", agent="test")


def test_malformed_files(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text('[{"claim_id": "C-1",', encoding="utf-8")
    with pytest.raises(InputDataError):
        load_claims(bad)
    with pytest.raises(InputDataError):
        load_claims(tmp_path / "missing.json")
    rows, issues = load_claims(ROOT / "data" / "claims_malformed.json")
    assert len(rows) == 3 and issues[0]["code"] == "MALFORMED_ROW"


def test_knowledge_retrieval_finds_flood_pattern(make_assistant):
    kb = make_assistant().ctx.kb
    top, _ = kb.search("water_damage Basement flooding")[0]
    assert top.rule_id == "FI-05"
    assert all(c.rule_id != "FI-05" for c, _ in kb.search("water_damage Pipe burst in kitchen", min_score=0.2))


def test_unquoted_json_keys_from_small_models_are_repaired(make_assistant):
    executor = make_assistant().executor
    assert executor.execute("route_request", '{\n  intent: "explain_claim", claim_ids: ["C2031"]\n}', agent="t") == \
        {"intent": "explain_claim", "claim_ids": ["C-2031"], "policy_number": None, "batch_file": None}
    assert "error" in executor.execute("route_request", "{intent: triage}", agent="t")  # unquoted value: not repaired
