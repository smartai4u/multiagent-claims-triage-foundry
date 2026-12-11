# Architecture and workflow

This document explains how the Claims Triage Assistant is built. Each diagram is followed by what it
shows and where it lives in the code. GitHub renders the diagrams directly.

## 1. Solution at a glance

```mermaid
flowchart TB
    U["Claims handler<br/>(multi-turn chat, CLI)"] --> SUP

    subgraph APP["Python app (claims_triage)"]
        SUP["Supervisor agent<br/>tool: route_request"] --> DISP{"Dispatch on intent<br/>(plain Python)"}
        DISP -->|triage_batch| R["TriageRoutine<br/>state machine + 2 human checkpoints"]
        DISP -->|explain_claim / claimant_history| BRF
        R --> INT["Intake & Validation agent<br/>tool: validate_claims"]
        R --> ANO["Anomaly & Coverage agent<br/>tools: lookup_policy, check_coverage<br/>+ Azure AI Search tool"]
        R --> BRF["Adjuster Briefing agent<br/>tools: get_triage_result,<br/>get_claimant_history, recommend_next_action"]
        TOOLS[["ToolExecutor<br/>logs, traces, audits every call"]]
        INT -.-> TOOLS
        ANO -.-> TOOLS
        BRF -.-> TOOLS
        SUP -.-> TOOLS
    end

    subgraph AZ["Azure"]
        FAS["Azure AI Foundry<br/>Agent Service<br/>(agents, threads, runs)"]
        MOD["Model deployments<br/>gpt-4.1-mini, gpt-4.1-nano,<br/>text-embedding-3-small"]
        KB[("AI Search index<br/>claims-knowledge<br/>vector + vectorizer")]
        MEM[("AI Search index<br/>claims-memory")]
        AI["Application Insights<br/>= Foundry Tracing"]
    end

    APP <-->|azure-ai-agents SDK| FAS
    FAS --> MOD
    ANO -.->|hosted search tool| KB
    TOOLS -->|history / save| MEM
    APP -->|OpenTelemetry| AI
```

**How to read it.** The user only talks to the Supervisor. The Supervisor *classifies* each message;
Python decides what happens next. A triage request starts the **TriageRoutine**, a fixed sequence of
steps that calls the three specialists in order. Every tool call goes through one `ToolExecutor`, so
every call is logged, traced and audited in the same way.

| Component | File |
|---|---|
| Agent definitions (instructions, tool assignment) | `claims_triage/agents/specs.py` |
| Foundry agent creation, run loop, Azure AI Search tool | `claims_triage/agents/backends.py` (`FoundryBackend`) |
| Function tools + JSON schemas | `claims_triage/tools/*.py` |
| Routine (state machine) | `claims_triage/orchestration/routine.py` |
| Supervisor dispatch, multi-turn session | `claims_triage/orchestration/assistant.py` |
| Knowledge index (schema, vectorizer, retriever) | `claims_triage/search_knowledge.py` |
| Long-term memory | `claims_triage/memory.py` |
| Tracing, logs, audit trail | `claims_triage/observability.py` |
| Azure provisioning | `infra/provision.ps1` |

## 2. The triage routine (explicit, inspectable control flow)

```mermaid
stateDiagram-v2
    [*] --> LOAD
    LOAD --> INTAKE: file parsed (bad rows kept as issues)
    LOAD --> ABORTED: file missing / not JSON
    INTAKE --> CHECKPOINT_VALIDATION: every claim validated
    CHECKPOINT_VALIDATION --> COVERAGE: reviewer continues
    CHECKPOINT_VALIDATION --> ABORTED: reviewer aborts
    COVERAGE --> BRIEFING: every claim has a coverage result
    BRIEFING --> CHECKPOINT_DECISIONS: every claim has a recommendation
    CHECKPOINT_DECISIONS --> PERSIST: reviewer accepts or overrides
    PERSIST --> DONE: outcomes saved to claims-memory
    DONE --> [*]
    ABORTED --> [*]
```

The states are a Python `Enum` and the arrows are a `NEXT_STEP` table, so the whole flow is visible on
one screen. Every transition is logged (`STEP ...`), recorded in the audit trail and emitted as an
OpenTelemetry span (`triage.step.*`). The LLM never decides which step comes next.

**Checkpoint 1 (after intake):** the reviewer sees which claims failed validation and why, and chooses
to continue or abort. Failed claims continue with `request_documentation` and still get a deterministic
coverage check for context.

**Checkpoint 2 (before anything is saved):** the reviewer sees every recommendation with its rule IDs
and can override any of them. The final action and who decided it (`human (accepted)` or `human (override)`)
are stored in memory.

## 3. One triage cycle, end to end

```mermaid
sequenceDiagram
    autonumber
    actor H as Claims handler
    participant S as Supervisor agent
    participant R as TriageRoutine
    participant I as Intake agent
    participant A as Anomaly agent
    participant K as AI Search claims-knowledge
    participant B as Briefing agent
    participant M as AI Search claims-memory

    H->>S: "triage this batch of claims"
    S->>S: route_request(intent=triage_batch)
    S-->>R: structured intent
    R->>R: LOAD claims.json
    R->>I: TASK validate_batch
    I->>I: validate_claims(batch_id)
    I-->>R: summary (+ structured results in context)
    R->>H: CHECKPOINT 1 - invalid claims, continue?
    H-->>R: continue
    loop each valid claim, in loss-date order
        R->>A: TASK assess_claim (type + description)
        A->>A: check_coverage(claim_id)
        A->>K: search by flag rule IDs + by description
        K-->>A: rule texts (vector query, embedded by the index)
        A-->>R: assessment + "ADVISORY_RULES: ..."
    end
    loop each claim, in loss-date order
        R->>B: TASK brief_claim
        B->>B: get_triage_result
        B->>M: get_claimant_history(policy)
        B->>B: recommend_next_action
        B-->>R: adjuster briefing
    end
    R->>H: CHECKPOINT 2 - accept or override
    H-->>R: accept / override
    R->>M: save outcomes
    R-->>H: table + briefings
```

Claims are processed in **loss-date order**. In the sample batch that means C-2032 (February) is
assessed before C-2031 (August), so when C-2031 is briefed, the earlier water damage claim is already
in its history. That is what triggers rule UW-06.

## 4. How a recommendation is decided

```mermaid
flowchart TD
    START(["recommend_next_action(claim)"]) --> V{"Passed intake<br/>validation?"}
    V -->|no| RD1["request_documentation<br/>(UW-08 / FI-03 / FI-04)"]
    V -->|yes| F{"Any coverage or anomaly flag?<br/>(UW-01..05, FI-01, FI-02)<br/>or repeat same peril within 12 months (UW-06)"}
    F -->|yes| INV["route_to_investigator"]
    F -->|no| ADV{"Did the Anomaly agent retrieve an<br/>advisory pattern from the knowledge base?<br/>(ADVISORY_RULES line)"}
    ADV -->|yes| RD2["request_documentation<br/>(e.g. FI-05 water source)"]
    ADV -->|no| AMT{"Amount at most 10,000?<br/>(UW-07)"}
    AMT -->|yes| AA["auto_approve"]
    AMT -->|no| INV2["route_to_investigator"]
    INV --> DEG{"Any agent step for this<br/>claim ran degraded?"}
    AA --> DEG
    DEG -->|"yes, and action is auto_approve"| SAFE["downgrade to route_to_investigator"]
```

The decision is code (`claims_triage/tools/briefing.py`), so it can be repeated, unit-tested and
audited. The LLM explains the decision but cannot change it. Two inputs come from places other than
hard-coded checks:
- **Long-term memory:** prior claims on the policy, which produce UW-06.
- **Knowledge retrieval:** the advisory pattern, e.g. FI-05, retrieved by the Anomaly agent from Azure AI Search.

### Results for the sample batch

| Claim | Outcome | Driven by |
|---|---|---|
| C-2032 | request_documentation | **Knowledge**: "basement flooding" retrieves FI-05 (possible excluded flood) |
| C-2031 | route_to_investigator | **Memory**: UW-06, similar water damage claim C-2032 6 months earlier |
| C-2033 | route_to_investigator | **Tools**: UW-01 (3 days after inception), UW-02 (100% of limit), FI-01 (high-value theft) |
| C-2034 | request_documentation | **Intake**: missing loss date, $0 amount; policy also expired (UW-04) |

## 5. Knowledge grounding pipeline

```mermaid
flowchart LR
    MD["knowledge/*.md<br/>UW-01..08, FI-01..06"] --> PARSE["setup_azure all:<br/>1 chunk per rule"]
    PARSE --> EMB["text-embedding-3-small<br/>(1536 dims)"]
    EMB --> IDX[("claims-knowledge index<br/>title, content, rule_id,<br/>content_vector (HNSW)<br/>+ Azure OpenAI vectorizer")]
    AGENT["Anomaly agent"] -->|"Azure AI Search tool<br/>vector_simple_hybrid, top 4"| IDX
    IDX -->|"plain-text query embedded<br/>by the index's vectorizer<br/>(search managed identity)"| AGENT
    AGENT --> NOTE["assessment citing [UW-xx]<br/>+ ADVISORY_RULES line"]
    NOTE --> REC["recommend_next_action"]
```

- The rules are **not** in any prompt or in the agent instructions. They live in markdown, are
  indexed in Azure AI Search, and are retrieved at run time.
- The index has an **Azure OpenAI vectorizer**, so the Agent Service's search tool sends plain text and
  Search embeds the query itself, authenticating with the search service's managed identity.
- The Anomaly agent ends with a machine-readable `ADVISORY_RULES:` line. Only rule IDs listed there,
  and confirmed to exist in the index, can influence the decision. A rule the model merely mentions does not.

## 6. Memory: short-term and long-term

```mermaid
flowchart TB
    subgraph ST["Short-term memory: one Agent Service thread per agent per session"]
        T1["Supervisor thread<br/>whole conversation + notes on what was answered"]
        T2["Briefing thread<br/>earlier explanations"]
    end
    subgraph LT["Long-term memory: Azure AI Search claims-memory index"]
        D1["one document per claim<br/>policy_number, claim_type, loss_date, amount,<br/>recommended_action, final_action, decided_by,<br/>reasons, rule_ids, batch_id"]
    end
    Q1["'and what should I do about it?'"] --> T1
    T1 -->|"'it' = C-2031"| EXPL["explain_claim C-2031"]
    PERSIST["PERSIST step"] --> D1
    D1 -->|"filter policy_number eq 'POL-5521'"| HIST["get_claimant_history"]
    HIST --> UW6["UW-06 repeat-peril check<br/>(memory + earlier claims in this batch)"]
    D1 -->|"new process, same index"| RECALL["'why was C-2033 flagged?'<br/>answered from memory"]
```

| | Short-term | Long-term |
|---|---|---|
| Where | Foundry Agent Service threads | Azure AI Search index `claims-memory` (JSON file in local mode) |
| Lifetime | One session | Across sessions and processes |
| Used for | Pronouns and follow-ups ("it", "that claim") | Repeat-claim detection (UW-06), recall of earlier decisions |
| Written by | Every message and run | The PERSIST step, after the human checkpoint |

## 7. Error handling

```mermaid
flowchart TD
    CALL["Agent step for a claim"] --> RUN["backend.run(agent, thread, message)"]
    RUN -->|"429 rate_limit_exceeded"| WAIT["wait 20s / 40s / 60s<br/>and retry the run"] --> RUN
    RUN -->|"timeout: run cancelled"| RETRY
    RUN -->|"run failed / HTTP error"| RETRY
    RUN -->|completed| CHECK{"Required tool result<br/>present in context?"}
    CHECK -->|no| RETRY{"Retries left?<br/>(exponential backoff)"}
    CHECK -->|yes| OK["step done"]
    RETRY -->|yes| RUN
    RETRY -->|no| DEG["DEGRADED: routine calls the tool directly<br/>cycle = completed_degraded<br/>claim can never be auto-approved"]

    TOOL["Tool raises an exception"] --> ERR["error JSON returned to the agent<br/>(cycle continues; agent can retry)"]
    BADARG["Malformed tool arguments<br/>{ intent: 'x' } from a small model"] --> REPAIR["repaired + logged,<br/>else error returned"]
    FILE["Bad input file"] --> ABORT["LOAD -> ABORTED with a clear message"]
    ROWS["Bad rows inside a good file"] --> ISSUES["flagged as issues; rest of batch continues"]
```

Failure modes handled and demonstrable:

| Failure | What happens | How to demo |
|---|---|---|
| Malformed file | Cycle aborts with a readable message | `triage runs/broken.json` |
| Malformed rows (bad dates, text amount, no ID, not an object) | Row-level issues; other claims continue | `--batch data/claims_malformed.json` |
| Tool failure | Error returned to the agent, step retried | `--inject-fault check_coverage` |
| Agent timeout | Run cancelled, retried with backoff | `--inject-timeout briefing` (mock) |
| Model rate limit | Waits and retries the run | Seen live at 50K TPM |
| Agent skips a required tool | Detected, retried, then the routine calls the tool itself | Unit test |
| Permanent agent failure | Degraded mode, never auto-approves | Unit test |
| Corrupt local memory file | Backed up, starts empty | Unit/manual |
| Unknown claim or file | Friendly answer | `why was C-9999 flagged?` |

## 8. Azure resources and identity

```mermaid
flowchart LR
    DEV["Developer (az login)<br/>DefaultAzureCredential"]
    subgraph RG["Resource group rg-claims-triage"]
        F["Foundry resource (AIServices)<br/>+ project"]
        S["Azure AI Search (Basic)<br/>system-assigned identity"]
        AP["Application Insights<br/>+ Log Analytics"]
    end
    DEV -->|"Foundry User,<br/>Cognitive Services OpenAI User"| F
    DEV -->|"Search Index Data Contributor,<br/>Search Service Contributor"| S
    S -->|"Cognitive Services OpenAI User<br/>(vectorizer -> embeddings)"| F
    F -->|"project connection claims-search"| S
    F -->|"project connection claims-appinsights"| AP
```

- The app authenticates with **Microsoft Entra ID**; there are no keys in `.env` except the Application
  Insights connection string.
- The Agent Service reaches Search through a **project connection**. The search service reaches the
  embedding model with its **managed identity**.
- `infra/provision.ps1` creates all of this and grants roles by **role definition ID**, which survives
  Microsoft renaming roles (*Azure AI User* became *Foundry User*).

## 9. Observability

- **Console logs:** every routine step, routing decision, agent run (with duration), tool call
  (arguments, result summary, ms) and hosted Azure AI Search query.
- **Audit trail:** `runs/<session>.json` holds every event in order, including checkpoint decisions and overrides.
- **OpenTelemetry → Application Insights → Foundry Tracing:**
  - App spans `triage.cycle`, `triage.step.*`, `agent.*`, `tool.*`, `supervisor.turn`.
  - Agents SDK spans from `AIAgentsInstrumentor` (GenAI semantic conventions).
  - Azure SDK HTTP spans for the Agent Service and Search.

KQL to show in Application Insights:

```
dependencies
| where timestamp > ago(1h)
| where name startswith "triage" or name startswith "agent." or name startswith "tool."
| summarize calls = count(), avg_ms = avg(duration) by name
| order by name asc
```
