# Multi-Agent Insurance Claims Triage Assistant (Azure AI Foundry)

A supervisor and three specialist agents help a claims handler triage a batch of property and auto
claims. The agents are built on the **Azure AI Foundry Agent Service** with the `azure-ai-agents` and
`azure-ai-projects` Python SDKs. **Azure AI Search** provides the grounded knowledge (hybrid vector search,
used through the Agent Service's Azure AI Search tool) and the long-term memory. Traces go to
**Application Insights / Foundry Tracing**. Agents, tools, indexes and connections are all created **in code**.
All data is synthetic.

**Full Azure setup and live demo: [AZURE_SETUP_GUIDE.md](AZURE_SETUP_GUIDE.md)**. One script
(`infra/provision.ps1`) provisions everything.

### Documentation

| Document | What's in it |
|---|---|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Architecture and workflow, with 8 Mermaid diagrams: solution, state machine, triage sequence, decision logic, knowledge pipeline, memory, error handling, Azure identity |
| [AZURE_SETUP_GUIDE.md](AZURE_SETUP_GUIDE.md) | Every step from an empty subscription to a live demo, with troubleshooting |
| [docs/DEMO_WALKTHROUGH.md](docs/DEMO_WALKTHROUGH.md) | Demo script by angle: business, architecture, code, live run, Azure portal, memory, knowledge, failures, observability, tests, operations |

```
python -m claims_triage.main --mock --reset-memory --auto-approve --ask "triage this batch of claims" --ask "why was C2031 flagged?" --ask "and what should I do about it?"
```

---

## 1. Architecture

```mermaid
flowchart TB
    U[Claims handler<br/>multi-turn chat] --> SUP

    subgraph Supervisor
      SUP[Supervisor agent<br/>tool: route_request] --> DISP{Dispatch on intent<br/>plain Python}
    end

    DISP -- triage_batch --> R
    DISP -- explain_claim / claimant_history --> BRF

    subgraph R[TriageRoutine: explicit state machine]
      direction LR
      L[LOAD] --> I[INTAKE] --> C1{{CHECKPOINT 1<br/>human: continue?}} --> COV[COVERAGE] --> B[BRIEFING] --> C2{{CHECKPOINT 2<br/>human: accept / override}} --> P[PERSIST] --> D[DONE]
      C1 -- abort --> AB[ABORTED]
    end

    I -.-> INT[Intake & Validation agent<br/>tool: validate_claims]
    COV -.-> ANO[Anomaly & Coverage agent<br/>tools: lookup_policy, check_coverage<br/>+ file_search]
    B -.-> BRF[Adjuster Briefing agent<br/>tools: get_triage_result,<br/>get_claimant_history, recommend_next_action]

    ANO --- KB[(Azure AI Search 'claims-knowledge'<br/>hybrid vector + vectorizer<br/>or Agent Service file_search)]
    BRF --- LTM[(Azure AI Search 'claims-memory'<br/>or memory/memory_store.json)]
    P --> LTM
    SUP --- TH[(Per-session threads<br/>short-term memory)]
```

| Requirement | Where it lives |
|---|---|
| 4 agents created in code | `claims_triage/agents/specs.py` (instructions), `agents/backends.py` → `FoundryBackend.setup()` calls `create_agent` with tool definitions |
| ≥3 function tools with JSON schemas | 7 tools in `claims_triage/tools/` (`validate_claims`, `lookup_policy`, `check_coverage`, `get_triage_result`, `get_claimant_history`, `recommend_next_action`, `route_request`). Each has an explicit JSON schema, registered only to its own agent |
| Short-term memory | One Foundry thread per agent per session. The supervisor thread holds the whole conversation, so "why was **it** flagged?" resolves to the claim discussed earlier |
| Long-term memory | `claims_triage/memory.py`: **Azure AI Search index `claims-memory`** (`AzureSearchMemory`), or a local JSON store with the same interface (atomic writes, corrupt-file recovery). Kept across runs |
| Knowledge grounding | `knowledge/underwriting_rules.md` (UW-01…08) and `fraud_indicators.md` (FI-01…06) are embedded (`text-embedding-3-small`) into the **Azure AI Search index `claims-knowledge`**, which has an Azure OpenAI vectorizer. The Anomaly agent queries it with the **Azure AI Search tool** (hybrid vector). Alternative: Agent Service **file_search** vector store (`KNOWLEDGE_BACKEND=file_search`) |
| Explicit routine with HITL | `claims_triage/orchestration/routine.py`: an enum state machine with a transition table, two human checkpoints, and every transition logged and audited |
| Error handling | Malformed files and rows, tool exceptions, agent timeouts or failures (retries with backoff, then a degraded fallback), corrupt memory file, unknown file or claim |
| Observability | Console logs for every step, route, agent run and tool call. OpenTelemetry spans exported to **Application Insights** (connected to the project, so they show in **Foundry Tracing**), plus `AIAgentsInstrumentor` GenAI spans. `OTEL_CONSOLE=true` prints spans locally. A JSON audit trail per session in `runs/` |

### Design decisions (and why)

1. **Tools compute and agents reason.** Date arithmetic, limits, duplicates and policy periods are plain Python
   in the tools. They are repeatable, unit-testable and auditable. The LLM agents decide what to call, pull
   the relevant rules from the knowledge base, and write explanations for the adjuster. In a regulated domain,
   a claim decision should not depend on how the model phrases something.
2. **The routine owns the control flow; the LLM owns the content inside a step.** The supervisor LLM only
   classifies the request into a structured intent (`route_request`). It never decides the order of triage
   steps. That order is a transition table you can read in one screen.
3. **Structured results flow through `TriageContext`, not prose.** Tools write their results into
   session state, so checkpoints and decisions use structured data and the routine never parses LLM text.
   The routine also checks that each agent produced the required tool result, so an agent that "forgot"
   to call `check_coverage` is caught.
4. **Knowledge changes outcomes, not just wording.** The Anomaly agent searches the knowledge base using the
   claim description. If it finds a fraud pattern that no hard check raised (for example FI-05,
   "basement flooding" filed as water damage), `recommend_next_action` blocks auto-approval. That rule text
   comes from the documents, not from the prompt or the code.
5. **Memory changes outcomes.** `get_claimant_history` combines long-term memory with claims already handled
   in the current batch. Claims are processed in loss-date order, so C-2032 (February) is known before
   C-2031 (August), and C-2031 is routed to an investigator under UW-06 (repeat water damage within 12 months).
6. **Fail safe.** If an agent step fails after retries, the routine calls the tool directly and marks
   the cycle `completed_degraded`. A claim assessed in degraded mode is never auto-approved.
7. **The LLM is only used where judgement helps.** Claims that fail intake still get a deterministic
   coverage check for context, but no anomaly-agent run. Running the model on an unassessable claim costs tokens and adds nothing.

### Expected results for the sample batch (`data/claims.json`)

| Claim | Outcome | Why |
|---|---|---|
| C-2032 | request_documentation | Valid and covered, but the description "basement flooding" retrieves FI-05 (possible excluded external flood), so the water source must be confirmed |
| C-2031 | route_to_investigator | UW-06: the briefing says *"this policyholder had a similar water damage claim (C-2032) about 6 months earlier"* |
| C-2033 | route_to_investigator | UW-01 (filed 3 days after inception), UW-02 (100% of limit), FI-01 (high-value theft) |
| C-2034 | request_documentation | Missing loss date and $0 amount (UW-08). The policy had also expired before the report date (UW-04, provisional) |

`data/claims_extended.json` adds a duplicate ID, a loss date after the report date, an invalid policy number,
an uncovered peril (earthquake) and a late, near-limit fire claim. `data/claims_malformed.json` has
unreadable rows. `data/claims_followup.json` is a later claim for checking memory across runs.

---

## 2. Setup

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
```

**Mock mode** (no Azure needed) is the default when `PROJECT_ENDPOINT` is empty.

**Foundry + Azure AI Search mode:** follow [AZURE_SETUP_GUIDE.md](AZURE_SETUP_GUIDE.md). In short:
`.\infra\provision.ps1`, then `python -m claims_triage.setup_azure all`, then `python -m claims_triage.setup_azure check`,
then `python -m claims_triage.main --foundry`.

**Foundry mode, manual minimum (file_search knowledge, JSON memory):**
1. In the Azure AI Foundry portal, create a project and deploy a model that supports **function tools** in
   the Agent Service. The default is `gpt-4.1-mini`; `gpt-4.1-nano` (cheapest) and `gpt-5.1` also work.
   gpt-5-mini, gpt-5-nano, gpt-5.4-mini and gpt-5.4-nano currently have no function-tool support in the
   Agent Service, so they can't run this design. gpt-4o-mini is deprecated.
2. Set `PROJECT_ENDPOINT` (from the project overview page) and `MODEL_DEPLOYMENT_NAME` in `.env`, and set `USE_MOCK_LLM=false`.
   Optional: give individual agents their own deployment with `MODEL_SUPERVISOR`, `MODEL_INTAKE`,
   `MODEL_ANOMALY` and `MODEL_BRIEFING` (see "Model choice and cost" below).
3. Run `az login`. `DefaultAzureCredential` is used, and your account needs the *Azure AI User* role on the project.
4. Run with `--foundry`. On start-up the app uploads `knowledge/*.md`, builds the vector store and creates the
   4 agents. On exit it deletes them, unless `CLEANUP_AGENTS=false` is set so you can inspect them in the portal.

### Model choice and cost

Each agent can use its own deployment. Any agent without an override uses `MODEL_DEPLOYMENT_NAME`.
Only the Anomaly and Briefing agents need real reasoning. The Supervisor only classifies the request,
and the Intake agent only summarises a tool result, so a cheaper model is enough for both:

```
MODEL_DEPLOYMENT_NAME=gpt-4.1-mini   # Anomaly + Briefing
MODEL_SUPERVISOR=gpt-4.1-nano
MODEL_INTAKE=gpt-4.1-nano
```

Each model has to be deployed in the Foundry project under that deployment name. Other ways the design
saves tokens: the rule checks are plain Python, claims that fail intake skip the Anomaly agent's model run,
and mock mode (no tokens) covers development and rehearsal.

## 3. Running

```powershell
# interactive multi-turn session, with human checkpoints
python -m claims_triage.main

# one triage cycle, accepting all checkpoints
python -m claims_triage.main --batch data/claims.json --auto-approve

# scripted conversation
python -m claims_triage.main --auto-approve --ask "triage this batch" --ask "why was C2031 flagged?" --ask "and what should I do about it?"

# memory across runs: run this after the line above, as a new process
python -m claims_triage.main --auto-approve --ask "triage data/claims_followup.json" --ask "why was C-2033 flagged?"

# error handling: a tool fails once and an agent times out once, and both are retried
python -m claims_triage.main --auto-approve --inject-fault check_coverage --inject-timeout briefing --batch data/claims.json

# malformed input
python -m claims_triage.main --auto-approve --batch data/claims_malformed.json

# tests (29, no Azure needed; Azure Search is faked; .env is ignored)
python -m pytest -q
```

Useful flags: `--mock` / `--foundry`, `--reset-memory`, `--log-level DEBUG`. Set `OTEL_CONSOLE=true` to print spans.

## 4. Project layout

```
claims_triage/
  main.py                  CLI (interactive / --batch / --ask)
  config.py                settings from .env
  observability.py         logging, OpenTelemetry spans, JSON audit trail
  data_loader.py           tolerant JSON loading, claim-ID normalisation (C2031 -> C-2031)
  context.py               TriageContext: session state shared by tools and routine
  memory.py                long-term memory: AzureSearchMemory (claims-memory index) or JSON file
  knowledge.py             local TF-IDF retriever over knowledge/*.md (mock stand-in)
  search_knowledge.py      claims-knowledge index: schema + vectorizer, embedding upload, retriever
  azure_clients.py         Entra ID credential, AIProjectClient, Search clients, embeddings
  setup_azure.py           create indexes, upload knowledge, `check` all Azure dependencies
  tools/                   function tools with JSON schemas + ToolExecutor (logging, errors, fault injection)
  agents/specs.py          the 4 agent definitions (instructions, tool assignment)
  agents/backends.py       FoundryBackend (azure-ai-agents SDK) and MockBackend, same interface
  agents/mock_llm.py       deterministic stand-ins for the 4 LLM agents
  orchestration/routine.py      the triage state machine
  orchestration/approvals.py    human-in-the-loop checkpoints (console / auto)
  orchestration/assistant.py    supervisor: routing + dispatch, multi-turn session
  orchestration/routing.py      keyword router (mock supervisor + fallback)
infra/provision.ps1        provisions Foundry, models, AI Search, App Insights, connections, RBAC; writes .env
infra/teardown.ps1         deletes it all
data/  knowledge/  memory/  runs/  tests/
```

## 5. What is mocked and why

This was built and tested without access to Foundry quota. With `USE_MOCK_LLM=true`, or no endpoint set:

| Component | Mock mode | Foundry mode |
|---|---|---|
| LLM reasoning of the 4 agents | `agents/mock_llm.py`: deterministic handlers that read the same task message, call the **same tools through the same `ToolExecutor`**, and write templated text | Real model runs on the Agent Service |
| Knowledge retrieval | `knowledge.py` TF-IDF retriever over the **same markdown files**, or the real Azure AI Search index if `KNOWLEDGE_BACKEND=azure_ai_search` | Azure AI Search tool on `claims-knowledge` (or `FileSearchTool`) |
| Threads (short-term memory) | In-memory message lists per thread | Foundry threads |

The rest is identical in both modes: tools and their schemas, the routine, checkpoints, long-term memory,
retries and fallbacks, logging and tracing. The Foundry path (`FoundryBackend`) is complete code, not a stub.
It creates the agents, attaches the Azure AI Search tool (or a file_search vector store), runs a manual
`requires_action` loop that executes tool calls locally, enforces a run timeout with cancellation, and
cleans up. The Azure AI Search memory and knowledge code is tested offline with a fake search client.
The Azure path has been **run end to end against a live subscription**: provisioning, index build,
`setup_azure check` 10/10, and the full demo conversation on gpt-4.1-mini / gpt-4.1-nano with Azure AI Search.

## 6. Limitations and next steps

- Mock-mode text is templated. In Foundry mode the wording comes from the model, while actions still come from `recommend_next_action`.
- Rule thresholds (7 days, 98%, $10k, 30 days, 12 months) are constants in the tools that reference the rule IDs. A next step is to generate them from a rules configuration so the documents and code cannot drift apart.
- Long-term memory lookups are filter queries by policy. A next step is a vector field on past claim descriptions, so similar claims on *other* policies could be found too (fraud rings). Add retention rules for policyholder data.
- Checkpoints are console prompts. In production they would be a work queue (for example Logic Apps or a case-management UI).
- Possible extension: connected agents / multi-agent workflows in Foundry for the supervisor, keeping the same routine as the guardrail.
