# Interview demo walkthrough

The demo is split into **angles**: business, architecture, code, live run, Azure portal, memory, knowledge,
failure handling, observability, testing, operations. Each angle has what to say, what to run or click, and
what the interviewer should see. Use them in order for a 30–40 minute session, or pick angles if time is short.

Throughout: **"tools compute, agents reason, code orchestrates, humans decide."**

---

## 0. Preparation (the day before and 15 minutes before)

### The day before
1. Make sure the Azure resources still exist and work:
   ```powershell
   .\.venv\Scripts\Activate.ps1
   ```
   ```powershell
   python -m claims_triage.setup_azure check
   ```
   All 10 checks should say PASS.
2. Do one full rehearsal run (section 4) and time it. A triage of the 4 sample claims takes about 2 minutes live.
3. In the Foundry portal, delete agent sets left over from rehearsals so only one set of 4 agents remains
   (`CLEANUP_AGENTS=false` keeps them after each run).

### 15 minutes before
Open these, each in its own window or tab:

| Window | What |
|---|---|
| VS Code | Folder `C:\Assignment`. Open tabs: `README.md` (preview), `docs/ARCHITECTURE.md` (preview), `claims_triage/agents/specs.py`, `claims_triage/agents/backends.py`, `claims_triage/orchestration/routine.py`, `claims_triage/tools/briefing.py`, `knowledge/underwriting_rules.md` |
| VS Code terminal | `.venv` activated, in `C:\Assignment`, font size increased |
| Browser tab 1 | GitHub repository (README renders the architecture diagram) |
| Browser tab 2 | Foundry portal → project `claimstriage-project` → Agents |
| Browser tab 3 | Foundry portal → Tracing |
| Browser tab 4 | Azure portal → Search service → Indexes → `claims-memory` → Search explorer |
| Browser tab 5 | Application Insights → Logs (KQL from ARCHITECTURE.md section 9 pasted in) |

Checklist:
- [ ] `.env` has `USE_MOCK_LLM=false`, `CLEANUP_AGENTS=false`
- [ ] Notifications off; secrets not visible (never open `.env` on screen)
- [ ] Fallback ready: `--mock` works offline if Azure or the network fails

---

## Angle 1: The business problem (2 min)

**Say:** "A claims handler receives a batch of property and auto claims. Each one has to be checked for
completeness, checked against the policy, screened for fraud indicators, and then summarised with a
recommended next action. The assistant does that triage, but a human stays in control at two checkpoints,
and every decision can be explained by rule ID."

**Show:** `data/claims.json` and `data/policy_coverage.json`. Point out that each sample claim tests something:
- C-2031 and C-2032: same policy, both water damage, 6 months apart (memory)
- C-2033: filed 3 days after policy start, at 100% of the limit (anomaly rules)
- C-2034: missing loss date, $0 amount, expired policy (intake validation)

Mention the extra synthetic files: `claims_extended.json` (duplicates, impossible dates, invalid policy number,
uncovered peril), `claims_malformed.json` and `claims_followup.json`.

---

## Angle 2: Architecture (4 min)

**Show:** the GitHub README, or `docs/ARCHITECTURE.md` section 1 in VS Code preview.

**Say:**
1. "Four agents are created programmatically on the Azure AI Foundry Agent Service: a Supervisor and three
   specialists. Each has only the tools it needs."
2. "The Supervisor only classifies intent with a `route_request` tool. A Python state machine runs the triage.
   The LLM never decides the order of steps."
3. "Business checks are deterministic Python tools with JSON schemas. The agents call them, retrieve the
   matching rules from Azure AI Search, and write the explanation for the adjuster."
4. "Memory comes in two kinds: Agent Service threads within a session, and an Azure AI Search index
   across sessions."
5. "Everything is traced with OpenTelemetry into Application Insights, which the Foundry portal shows as Tracing."

**Show:** section 2 (state diagram) and section 3 (sequence diagram). Point at the two checkpoints.

---

## Angle 3: Code walkthrough (6 min)

Go file by file. Keep each to about a minute.

1. **`claims_triage/agents/specs.py`**: four `AgentSpec`s. "The instructions describe behaviour, not business
   rules. No thresholds or rule texts are in the prompts."
2. **`claims_triage/tools/coverage.py`** (`check_coverage`): "An explicit JSON schema, registered only to the
   Anomaly agent. It computes facts and raises flags, each tagged with a rule ID from the knowledge base."
3. **`claims_triage/agents/backends.py`** (`FoundryBackend`):
   - `setup()`: `create_agent` for each spec, with `FunctionToolDefinition` objects plus the `AzureAISearchTool`
     built from the project connection.
   - `_run()`: "A manual run loop. When a run reaches `requires_action`, we execute the tool locally through the
     ToolExecutor, so every call is logged and protected. A deadline cancels runs that hang."
   - `_hosted_tool_calls()`: "Azure AI Search runs inside the service, so we read the run steps to log those queries."
4. **`claims_triage/orchestration/routine.py`**: the `Step` enum and `NEXT_STEP` table. `_call_agent()`: "A step only
   succeeds when the required tool result exists. Otherwise we retry, then fall back to calling the tool directly."
5. **`claims_triage/tools/briefing.py`** (`recommend_next_action`): the decision tree (ARCHITECTURE.md section 4).
   "Memory (UW-06) and knowledge retrieval (FI-05) both feed into the decision, and degraded mode can never auto-approve."
6. **`claims_triage/orchestration/assistant.py`** (`_route`): "Guardrails on the LLM's routing: a file name the user
   didn't type is ignored, and a `help` classification is double-checked by a keyword router."

---

## Angle 4: Live run with human checkpoints (6 min)

```powershell
python -m claims_triage.main --foundry --reset-memory
```

What the interviewer sees at start-up (point these out in the log):
- `backend: foundry | knowledge: azure-ai-search | memory: azure_ai_search`
- `tracing: Azure Monitor / Application Insights + Agents SDK instrumentation`
- Four `created Foundry agent ...` lines with their models (gpt-4.1-nano for Supervisor and Intake, gpt-4.1-mini for the others)

Then type, one at a time:

| You type | What happens | What to say |
|---|---|---|
| `triage this batch of claims` | `ROUTE intent=triage_batch`, then the `STEP` lines | "The Supervisor classified it; from here the routine takes over." |
| *(Checkpoint 1)* `y` | C-2034 listed with MISSING_FIELD and INVALID_AMOUNT | "Human gate 1. Invalid claims still get a coverage check, but no LLM spend." |
| *(watch)* | `tool azure_ai_search ... (hosted) {"query": "water damage basement flooding"}` | "The Anomaly agent is searching the knowledge index with the claim description." |
| *(Checkpoint 2)* `C-2033=request_documentation` | Override recorded | "Human gate 2. The override is stored with `decided_by = human (override)`." |
| *(result)* | Table + 4 briefings | Walk through C-2031's briefing: the history line cites C-2032 |
| `why was C2031 flagged?` | Explanation quoting UW-06 and C-2032 | "Unhyphenated ID normalised; the answer comes from structured results, not memory of the chat." |
| `and what should I do about it?` | "It" resolved to C-2031 | "Short-term memory: the Supervisor's thread." |
| `show history for POL-5521` | Two prior claims | "Long-term memory, read from Azure AI Search." |
| `quit` | Path of the audit file | |

Expected table (actions are deterministic, wording varies):

| Claim | Recommended | Rules |
|---|---|---|
| C-2032 | request_documentation | FI-05 |
| C-2031 | route_to_investigator | UW-06 |
| C-2033 | route_to_investigator | FI-01, UW-01, UW-02 |
| C-2034 | request_documentation | UW-04, UW-08 |

---

## Angle 5: Azure portal (4 min)

1. **Foundry → Agents:** open `claims-anomaly-coverage`. Show its model, its instructions, and its tools:
   two functions plus **Azure AI Search** (`claims-knowledge`).
2. **Foundry → Models + endpoints:** the three deployments, including the 200K TPM capacity on gpt-4.1-mini.
3. **Foundry → Connected resources:** `claims-search` (Azure AI Search) and `claims-appinsights`.
4. **Foundry → Tracing:** open the latest `triage.cycle` trace. Expand it: steps, then agent runs, then tool calls.
   Traces can take 1–3 minutes to appear.
5. **Azure AI Search → claims-knowledge → Search explorer:** search `basement flooding`. FI-05 is the top result.
   Show the `content_vector` field and the vectorizer in the index definition.
6. **Azure AI Search → claims-memory → Search explorer:** search `*`. Show C-2033 with `final_action` and
   `decided_by: human (override)`.

---

## Angle 6: Memory across runs (2 min)

Start a **new process**, so no in-memory state survives:

```powershell
python -m claims_triage.main --foundry --auto-approve --ask "triage data/claims_followup.json" --ask "why was C-2033 flagged?"
```

- C-2041 (water damage, November) is routed to an investigator. Its history line names **C-2032 (9 months
  earlier) and C-2031 (3 months earlier)**, both read from the `claims-memory` index.
- C-2033 is explained even though it isn't in this batch. The answer comes from long-term memory.

---

## Angle 7: Knowledge grounding (2 min)

**Show:** `knowledge/fraud_indicators.md`, section FI-05.

**Say:** "This text is never in a prompt. It's indexed in Azure AI Search. C-2032 passes every hard check,
but the Anomaly agent's search on 'basement flooding' retrieves FI-05, and lists it on its
`ADVISORY_RULES` line. That moves the claim from auto-approve to request documentation. Change the
markdown, re-run `setup_azure knowledge`, and the behaviour changes without a code change."

Optional live edit (only if time allows): add a rule, then run
```powershell
python -m claims_triage.setup_azure knowledge
```
Show the new document in Search explorer.

---

## Angle 8: Failure handling (3 min)

```powershell
python -m claims_triage.main --foundry --auto-approve --inject-fault check_coverage --batch data/claims.json
```
Look for the `ERROR injected fault` line, then `agent anomaly failed ... (attempt 1/3)`, then the retry succeeding. Status is still `COMPLETED`.

```powershell
python -m claims_triage.main --foundry --auto-approve --batch data/claims_malformed.json
```
Look for: `C-3001` has an invalid date and a text amount, `ROW-3` has no claim ID, and row 2 is not an object. The valid `C-3002` is still triaged.

**Say:** "If an agent fails permanently, the routine calls the tool itself, marks the cycle `completed_degraded`,
and never auto-approves a degraded claim. That's covered by a unit test."

Mention the real incidents from building it: a model rate limit at 50K TPM (now waits and retries), and
gpt-4.1-nano emitting `{ intent: "x" }` with unquoted keys (repaired and logged).

---

## Angle 9: Observability (2 min)

1. The console log you already saw: `STEP`, `ROUTE`, `agent ... ms`, `tool ... args -> ok`.
2. `runs/<session>.json`: open it and search for `"checkpoint"` to show the override.
3. Application Insights → Logs: run the KQL from ARCHITECTURE.md section 9 to show counts and average
   duration per agent and tool.

---

## Angle 10: Tests and mock mode (1 min)

```powershell
python -m pytest -q
```
29 tests in about 3 seconds. They cover validation codes, coverage flags, recommendations, state machine
order, abort and override checkpoints, memory across sessions, routing and pronoun resolution, retries,
degraded mode, malformed input, the Azure AI Search memory and knowledge logic (with a fake search client),
the Foundry tool wiring, and argument repair.

"The tests never touch Azure, whatever `.env` says. Mock mode replaces only the LLM calls, as the
assignment allows."

---

## Angle 11: Operations and cost (1 min)

- `infra/provision.ps1`: one idempotent script for resources, deployments, connections, RBAC and `.env`.
  It falls back to another region when Search has no capacity.
- `infra/teardown.ps1`: deletes the resource group and purges the Foundry resource.
- Cost: models bill per token (a demo run is well under 100K tokens). AI Search Basic is the main idle cost.

---

## Timing plans

| Format | Angles |
|---|---|
| 15 min | 1, 2, 4 (no override), 6, 8 (first command) |
| 30 min | 1, 2, 3 (files 3–5), 4, 5, 6, 8 |
| 45 min | All angles |

## If something goes wrong live

| Problem | Recovery |
|---|---|
| Network or Azure down | Re-run with `--mock`. "Only the LLM calls are swapped; tools, routine and memory are the same code." |
| Rate limited | Visible as `waiting 20s`; it recovers by itself. Keep talking through the code. |
| Trace not visible yet | "Ingestion takes 1–3 minutes." Show the KQL view or the audit JSON instead. |
| LLM wording odd | Point at the deterministic table. Actions come from `recommend_next_action`; wording comes from the model. |
