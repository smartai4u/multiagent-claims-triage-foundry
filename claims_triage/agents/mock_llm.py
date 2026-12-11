"""Deterministic stand-ins for the four LLM agents (mock mode).

Each handler behaves like the real agent: it reads the task message, calls the same function
tools through the same executor, and writes a reply. The Anomaly agent's file_search is replaced
by the local TF-IDF retriever over the same knowledge files.
"""
from __future__ import annotations

import re
from typing import Any, Callable

from ..context import TriageContext
from ..data_loader import find_claim_ids
from ..orchestration.routing import keyword_route

ToolCaller = Callable[..., dict[str, Any]]
ACTION_LABEL = {"auto_approve": "AUTO-APPROVE", "route_to_investigator": "ROUTE TO INVESTIGATOR",
                "request_documentation": "REQUEST MORE DOCUMENTATION"}

NEXT_STEPS = {
    "auto_approve": "release payment and close after standard checks.",
    "route_to_investigator": "assign to the special investigations queue; review the flags above with the claimant's documents.",
    "request_documentation": "contact the claimant for the missing or corrected information before any coverage decision.",
}


def _field(message: str, name: str) -> str | None:
    m = re.search(rf"^{name}:\s*(.+)$", message, re.M)
    return m.group(1).strip() if m else None


def supervisor(message: str, history: list[dict[str, str]], call: ToolCaller, ctx: TriageContext) -> str:
    user_text = _field(message, "USER") or message
    # Short-term memory: resolve "it" / "that claim" from earlier turns in this thread.
    recent: list[str] = []
    for turn in history:
        for cid in find_claim_ids(turn["content"].split("SESSION:")[0]):
            if cid in recent:
                recent.remove(cid)
            recent.append(cid)
    route = keyword_route(user_text, recent)
    result = call("route_request", **{k: v for k, v in route.items() if v})
    who = {"triage_batch": "the triage routine (intake -> coverage -> briefing)", "explain_claim": "the Adjuster Briefing agent",
           "claimant_history": "the Adjuster Briefing agent", "help": "me"}[route["intent"]]
    ids = f" for {', '.join(result.get('claim_ids') or [])}" if result.get("claim_ids") else ""
    return f"Routing '{route['intent']}'{ids} to {who}."


def intake(message: str, history: list[dict[str, str]], call: ToolCaller, ctx: TriageContext) -> str:
    result = call("validate_claims", batch_id=_field(message, "batch_id") or "")
    if "error" in result:
        return f"Validation could not run: {result['error']}"
    lines = [f"Validated {result['total_rows']} rows: {result['valid_count']} valid, {result['invalid_count']} invalid, "
             f"{len(result['unreadable_rows'])} unreadable."]
    for bad in result["invalid_claims"]:
        lines.append(f"- {bad['key']}: " + "; ".join(i["message"] for i in bad["issues"]))
    for row in result["unreadable_rows"]:
        lines.append(f"- row {row['row']}: {row['message']}")
    return "\n".join(lines)


def anomaly(message: str, history: list[dict[str, str]], call: ToolCaller, ctx: TriageContext) -> str:
    claim_id = _field(message, "claim_id") or ""
    result = call("check_coverage", claim_id=claim_id)
    if "error" in result:
        return f"Coverage check for {claim_id} failed: {result['error']}"
    lines = [f"{claim_id}: " + ("covered" if result["covered"] else "NOT covered" if result["covered"] is False else "coverage undetermined")]
    cited: set[str] = set()
    for flag in result["flags"]:
        chunk = ctx.kb.get(flag["rule_id"])  # file_search stand-in: retrieve the rule by ID
        cited.add(flag["rule_id"])
        rule = f' - "{chunk.title}": {chunk.text.split(". ")[0]}.' if chunk else ""
        lines.append(f"- {flag['detail']} [{flag['rule_id']}]{rule}")
    claim = ctx.claims[ctx.resolve_key(claim_id)]
    query = f"{claim.get('claim_type', '')} {claim.get('description', '')}"
    advisory: list[str] = []
    for chunk, score in ctx.kb.search(query, top_k=2, min_score=ctx.kb.advisory_min_score):  # search on the description
        if chunk.rule_id not in cited and chunk.rule_id.startswith("FI"):
            cited.add(chunk.rule_id)
            advisory.append(chunk.rule_id)
            lines.append(f"- Related pattern (retrieved, score {score}): [{chunk.rule_id}] {chunk.title} - {chunk.text.split('. ')[0]}.")
    if len(lines) == 1:
        lines.append("- No coverage or anomaly concerns found in the underwriting rules.")
    lines.append(f"ADVISORY_RULES: {', '.join(advisory) or 'none'}")
    return "\n".join(lines)


def briefing(message: str, history: list[dict[str, str]], call: ToolCaller, ctx: TriageContext) -> str:
    task = _field(message, "TASK")
    if task == "claimant_history":
        policy = _field(message, "policy_number") or ""
        hist = call("get_claimant_history", policy_number=policy)
        if not hist.get("count"):
            return f"No earlier claims on record for {policy}."
        rows = [f"- {r['claim_id']} {r['claim_type']} loss {r.get('loss_date') or 'n/a'} ${r.get('claim_amount') or 0:,} -> {r.get('final_action')}"
                for r in hist["prior_claims"]]
        return f"{policy} has {hist['count']} claim(s) on record:\n" + "\n".join(rows)

    claim_id = _field(message, "claim_id") or ""
    info = call("get_triage_result", claim_id=claim_id)
    if task == "explain_claim":
        return _explain(info, claim_id)

    claim = info.get("claim", {})
    hist = call("get_claimant_history", policy_number=claim.get("policy_number") or "", exclude_claim_id=info.get("claim_id"))
    rec = call("recommend_next_action", claim_id=claim_id)
    if "error" in rec:
        return f"Could not brief {claim_id}: {rec['error']}"
    amount = claim.get("claim_amount")
    amount_txt = f"${amount:,.0f}" if isinstance(amount, (int, float)) and amount else "no valid amount"
    out = [f"CLAIM {info['claim_id']} | {claim.get('claim_type') or 'unknown type'} | {amount_txt} | policy {claim.get('policy_number') or 'n/a'}",
           f"Summary: {claim.get('description') or 'No description'}; loss {claim.get('loss_date') or 'not given'}, "
           f"reported {claim.get('report_date') or 'not given'}."]
    out.append("Findings:" if rec["reasons"] else "Findings: none.")
    out += [f"  - {r}" for r in rec["reasons"]]
    if rec["history_refs"]:
        for prior in rec["history_refs"]:
            out.append(f"History: this policyholder had a similar {prior['claim_type'].replace('_', ' ')} claim ({prior['claim_id']}, "
                       f"loss {prior['loss_date']}) about {prior['months_before']:.0f} months earlier; outcome: {prior.get('final_action')}.")
    elif hist.get("count"):
        out.append("History: earlier claims on this policy: " + ", ".join(f"{r['claim_id']} ({r['claim_type']}, {r.get('final_action')})" for r in hist["prior_claims"]) + "; none similar within 12 months.")
    else:
        out.append("History: no earlier claims on record for this policy.")
    out.append(f"Recommended action: {ACTION_LABEL[rec['action']]}  (rules: {', '.join(rec['rule_ids']) or '-'})")
    out.append("Next steps: " + NEXT_STEPS[rec["action"]])
    return "\n".join(out)


def _explain(info: dict[str, Any], claim_id: str) -> str:
    if info.get("source") is None:
        return f"I have no record of {claim_id} in this session or in long-term memory. Triage a batch that contains it first."
    if info["source"] == "long_term_memory":
        r = info["record"]
        return (f"{r['claim_id']} was triaged in an earlier session (batch {r.get('batch_id')}). Final action: "
                f"{ACTION_LABEL.get(r.get('final_action'), r.get('final_action'))}. Reasons: " + "; ".join(r.get("reasons") or ["none recorded"])
                + ". (from long-term memory)\n" + _rules_block(info))
    rec, final = info.get("recommendation"), info.get("final_action")
    if not rec:
        return f"{info['claim_id']} is in the current batch but has not been fully triaged yet."
    lines = [f"{info['claim_id']} -> {ACTION_LABEL[rec['action']]}" + (f" (final decision: {ACTION_LABEL[final['action']]} by {final['decided_by']})" if final else ""),
             "Why:"]
    lines += [f"  - {r}" for r in rec["reasons"]]
    lines.append("Recommended next step: " + NEXT_STEPS[(final or rec)["action"]])
    lines.append(_rules_block(info))
    return "\n".join(lines)


def _rules_block(info: dict[str, Any]) -> str:
    texts = info.get("rule_texts") or {}
    if not texts:
        return "Rules applied: none."
    return "Rules applied (quoted from the knowledge base):\n" + "\n".join(f"  [{rid}] {text}" for rid, text in texts.items())


def help_text() -> str:
    return ("I can: (1) triage a batch of claims - 'triage this batch' or 'triage data/claims_extended.json'; "
            "(2) explain a decision - 'why was C2031 flagged?', then follow-ups like 'and what should I do about it?'; "
            "(3) show a policy's claim history - 'show history for POL-5521'.")


HANDLERS: dict[str, Callable[[str, list[dict[str, str]], ToolCaller, TriageContext], str]] = {
    "supervisor": supervisor,
    "intake": intake,
    "anomaly": anomaly,
    "briefing": briefing,
}
