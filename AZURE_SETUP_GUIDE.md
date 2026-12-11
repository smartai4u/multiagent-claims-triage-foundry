# Step-by-step guide: Claims Triage Assistant on Azure AI Foundry + Azure AI Search

This guide takes you from an empty Azure subscription to a working live demo. Each step says what
to run, what you should see, and how to confirm it worked.

> **Verification status (11 Dec 2026).** Run end to end against a real subscription:
> `provision.ps1` (eastus2; Search landed in eastus after the eastus2 capacity fallback),
> `setup_azure all`, `setup_azure check` (10/10 PASS) and the live demo conversation on the Foundry
> Agent Service: 4 agents created in code, Azure AI Search tool retrieval, `claims-memory` recall in a
> second process, and traces to Application Insights. Offline tests: 29.

---

## How each Microsoft technology maps to the assignment

| Assignment requirement | Microsoft technology | Where in the code | What to show in the demo |
|---|---|---|---|
| Platform | **Azure AI Foundry** resource + **Foundry project** | `infra/provision.ps1` | Foundry portal → your project |
| Agents created in code | **Foundry Agent Service** via **`azure-ai-agents`** SDK (`AgentsClient.create_agent`) | `claims_triage/agents/backends.py` → `FoundryBackend.setup()` | Console log "created Foundry agent ...". With `CLEANUP_AGENTS=false`, the 4 agents appear in the portal's Agents page |
| Function tools with JSON schemas | `FunctionToolDefinition` + `FunctionDefinition` | `claims_triage/tools/*.py` | Each agent's Tools tab in the portal; `tool ...` log lines |
| Project resources | **`azure-ai-projects`** SDK (`AIProjectClient`: connections, deployments, telemetry) | `claims_triage/azure_clients.py`, `setup_azure.py` | `setup_azure check` output |
| Knowledge grounding | **Azure AI Search** index `claims-knowledge` (vector field + **Azure OpenAI vectorizer**) queried by the Agent Service **Azure AI Search tool** (`AzureAISearchTool`, hybrid vector query) | `claims_triage/search_knowledge.py`, `FoundryBackend._knowledge_tool()` | Search explorer on `claims-knowledge`; the Anomaly agent's citations `[UW-..]` |
| Embeddings | **Azure OpenAI** `text-embedding-3-small` deployment on the Foundry resource | `azure_clients.embed()` | Vector field in the index |
| Short-term memory | Agent Service **threads** (one per agent per session) | `ClaimsAssistant.threads` | Follow-up "what should I do about *it*?" |
| Long-term memory | **Azure AI Search** index `claims-memory` | `memory.py` → `AzureSearchMemory` | Search explorer on `claims-memory` after a run; a new session recalls earlier claims |
| Routine / orchestration | Python state machine (code, not an LLM prompt) | `orchestration/routine.py` | `STEP ...` log lines; human checkpoints |
| Observability | **OpenTelemetry** → **Application Insights**, connected to the project → **Foundry Tracing**; `AIAgentsInstrumentor` GenAI spans | `observability.py`, `main.py` | Foundry portal → Tracing; App Insights transaction search |
| Identity | **Microsoft Entra ID** (`DefaultAzureCredential`) + **Azure RBAC** | `azure_clients.py`, provision role assignments | No keys in `.env` except App Insights |
| Editor | **VS Code** | – | Screen-share walkthrough |

Data flow for one triage cycle:

```
You -> Supervisor agent (route_request) -> TriageRoutine (Python)
        INTAKE   -> Intake agent  -> validate_claims
        [checkpoint 1: you]
        COVERAGE -> Anomaly agent -> check_coverage + Azure AI Search tool (claims-knowledge, hybrid vector)
        BRIEFING -> Briefing agent -> get_triage_result, get_claimant_history (claims-memory), recommend_next_action
        [checkpoint 2: you]
        PERSIST  -> claims-memory index
All of it -> OpenTelemetry -> Application Insights -> Foundry Tracing
```

---

## Phase 0: Prerequisites (about 15 min)

1. **Azure subscription** where you can create resources **and assign roles**: *Owner*, or
   *Contributor* + *User Access Administrator*. Without role-assignment rights, ask an admin to run
   Phase 2 or to grant the roles listed in Phase 2B step 7.
2. **Model quota** in your chosen region for `gpt-4.1-mini` (Global Standard) and
   `text-embedding-3-small`. Check in the Foundry portal → *Quota*. Suggested regions: `eastus2`,
   `swedencentral`.
3. **Tools on your PC**
   - Python 3.11+ (`python --version`)
   - Azure CLI 2.67+ (`az version`); you have 2.91
   - VS Code with these extensions: *Python*, *Azure Resources*, *Azure AI Foundry*, *PowerShell*
   - Optional: Git
4. Sign in to the right tenant and subscription:
   ```powershell
   az login
   ```
   ```powershell
   az account set --subscription "<subscription name or id>"
   ```

---

## Phase 1: Local setup and mock run (about 10 min)

1. Open the folder in VS Code:
   ```powershell
   code C:\Assignment
   ```
2. Create and activate the virtual environment, then install the requirements:
   ```powershell
   python -m venv .venv
   ```
   ```powershell
   .\.venv\Scripts\Activate.ps1
   ```
   ```powershell
   pip install -r requirements.txt
   ```
   If activation is blocked, run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once.
   In VS Code, choose *Python: Select Interpreter* → `.venv`.
3. Run the tests. Expect `29 passed`:
   ```powershell
   python -m pytest -q
   ```
4. Run in mock mode to see the full flow without Azure:
   ```powershell
   python -m claims_triage.main --mock --reset-memory --auto-approve --ask "triage this batch of claims" --ask "why was C2031 flagged?"
   ```

---

## Phase 2: Provision Azure (about 15–20 min)

### Option A (recommended): one script

```powershell
.\infra\provision.ps1 -Location eastus2
```

The script is safe to re-run. It creates:

| Resource | Name pattern | Purpose |
|---|---|---|
| Resource group | `rg-claims-triage` | Everything in one place, deleted by `teardown.ps1` |
| Azure AI Foundry resource (AIServices, project management on) | `claimstriage-ai-<hash>` | Hosts the models, the Agent Service and the project |
| Foundry project | `claimstriage-project` | Agents, threads, connections, tracing |
| Deployments | `gpt-4.1-mini`, `gpt-4.1-nano`, `text-embedding-3-small` | Agents + embeddings |
| Azure AI Search (Basic, system-assigned identity, Entra ID + key auth) | `claimstriage-srch-<hash>` | Knowledge + memory indexes |
| Log Analytics + Application Insights | `claimstriage-log-/appi-<hash>` | Tracing |
| Project connection `claims-search` | → Azure AI Search | Used by the Agent Service Azure AI Search tool |
| Project connection `claims-appinsights` | → Application Insights | Foundry Tracing page |
| Role assignments | you + the search service's identity | See step 7 below. Roles are granted by ID: Microsoft renamed *Azure AI User* to **Foundry User** |

It finishes by writing `.env`. An existing `.env` is backed up first.

Options:
- Search region: Azure AI Search may be in a different region from Foundry. If `-Location` has no Search
  capacity (`InsufficientResourcesAvailable`), the script tries eastus, centralus, westus3, westus2 and
  southcentralus in turn. Force a region with `-SearchLocations westus3`.
- `-ChatCapacity 150` (default): thousands of tokens per minute for the chat models. At 50K TPM the demo hit
  `rate_limit_exceeded`. Global Standard is billed per token, so higher capacity costs nothing extra.
- `-SearchSku free`: no cost, but limited to 1 free service per subscription and no semantic ranker.
- `-ChatModel gpt-5.1 -ChatModelVersion 2025-11-13`: use this if gpt-4.1-mini can't be deployed. It must support function tools.
- `-SkipSmallModel`: don't deploy gpt-4.1-nano; all agents then use the chat model.

**Wait 5–10 minutes after the script finishes.** Role assignments take time to take effect.

### Option B: the same thing manually in the portals

Use this if the script fails, or if you want to understand each piece.

1. **Resource group**: in the Azure portal, create resource group `rg-claims-triage` in `eastus2`.
2. **Foundry resource and project**: go to [ai.azure.com](https://ai.azure.com) → *Create project* → new
   Foundry resource in that resource group and region. Note the **project endpoint** from the project
   overview (`https://<resource>.services.ai.azure.com/api/projects/<project>`).
3. **Models**: *Models + endpoints* → *Deploy model*:
   - `gpt-4.1-mini` (Global Standard, about 50K TPM)
   - optional `gpt-4.1-nano`
   - `text-embedding-3-small` (Standard)

   Keep the deployment names the same as the model names.
4. **Azure AI Search**: Azure portal → *Create* → *Azure AI Search* → Basic tier, same resource group and region.
   Then:
   - *Settings → Keys*: API access control = **Both** (role-based and API keys).
   - *Settings → Identity*: System assigned = **On**.
5. **Application Insights**: Azure portal → *Create* → *Application Insights* (workspace-based), same resource group.
6. **Connect them to the project** in the Foundry portal:
   - *Management center* → *Connected resources* → *New connection* → **Azure AI Search** →
     select your service → authentication **API key** → name it **`claims-search`**.
   - *Tracing* (Observability) → *Connect* → select your Application Insights resource.
7. **Role assignments**: Azure portal → *Access control (IAM)* → *Add role assignment*:

   | Who | Role | On |
   |---|---|---|
   | You | Foundry User (formerly *Azure AI User*) | Foundry resource |
   | You | Cognitive Services OpenAI User | Foundry resource |
   | You | Search Index Data Contributor | Search service |
   | You | Search Service Contributor | Search service |
   | Search service managed identity | Cognitive Services OpenAI User | Foundry resource (the index vectorizer calls embeddings with it) |
8. **`.env`**: copy `.env.example` to `.env` and fill in:
   - `PROJECT_ENDPOINT`
   - `USE_MOCK_LLM=false`
   - `KNOWLEDGE_BACKEND=azure_ai_search`
   - `MEMORY_BACKEND=azure_ai_search`
   - `AZURE_SEARCH_ENDPOINT=https://<search>.search.windows.net`
   - `AZURE_OPENAI_ENDPOINT=https://<foundry-resource>.openai.azure.com/`
   - `APPLICATIONINSIGHTS_CONNECTION_STRING` (Application Insights → Overview)

---

## Phase 3: Build the indexes and load the knowledge (about 2 min)

```powershell
python -m claims_triage.setup_azure all
```

This does three things:
1. Creates the **`claims-knowledge`** index: fields `id`, `rule_id`, `title`, `content`, `category`,
   `source`, `url`, and `content_vector` (1536 dimensions, HNSW). It also adds an **Azure OpenAI vectorizer**,
   so both the Agent Service and this app can send plain-text queries that the index embeds itself.
2. Creates the **`claims-memory`** index: one document per triaged claim, filterable by `policy_number`.
3. Embeds the 14 rules and patterns from `knowledge/*.md` with `text-embedding-3-small` and uploads them.

**Confirm it worked:** Azure portal → your search service → *Indexes*. `claims-knowledge` should have
14 documents. Open *Search explorer* and search `basement flooding`; FI-05 should come back.

To change the rules, edit `knowledge/*.md` and run `python -m claims_triage.setup_azure knowledge` again.

---

## Phase 4: Check every Azure piece (about 1 min)

```powershell
python -m claims_triage.setup_azure check
```

Expected result: every line `[PASS]`.

| Check | Fails because… | Fix |
|---|---|---|
| Entra ID sign-in | Not logged in, or wrong tenant | `az login --tenant <tenant-id>` |
| Model deployments | Name in `.env` ≠ deployment name | Fix `MODEL_*` / `EMBEDDING_DEPLOYMENT_NAME` |
| Foundry Agent Service | 401/403 | Wait for RBAC; check the *Foundry User* role (formerly *Azure AI User*) |
| Project connection to Azure AI Search | Connection missing or named differently | Phase 2B step 6, or set `AZURE_SEARCH_CONNECTION_NAME` |
| Application Insights | Not connected to the project | Portal → Tracing → Connect, or set the connection string in `.env` |
| Embeddings deployment | 401/404 | *Cognitive Services OpenAI User* role; check `AZURE_OPENAI_ENDPOINT` |
| Index `claims-knowledge` empty | Phase 3 not run | `python -m claims_triage.setup_azure all` |
| Knowledge retrieval | 403 from the vectorizer | Search identity needs *Cognitive Services OpenAI User* on the Foundry resource; wait 5–10 min |
| Memory round trip | 403 | *Search Index Data Contributor* role |

The retrieval check also prints the similarity of the top rules for sample claims. For example,
`C-2032: FI-05=0.6x` is a good sign.

---

## Phase 5: First live run (about 5 min)

```powershell
python -m claims_triage.main --foundry --reset-memory
```

At startup you should see:
```
backend: foundry | knowledge: azure-ai-search | memory: azure_ai_search
tracing: Azure Monitor / Application Insights + Agents SDK instrumentation ...
knowledge: Azure AI Search tool, connection=claims-search index=claims-knowledge query_type=vector_simple_hybrid
created Foundry agent claims-supervisor          model=gpt-4.1-nano ...
created Foundry agent claims-intake-validation   model=gpt-4.1-nano ...
created Foundry agent claims-anomaly-coverage    model=gpt-4.1-mini ... tools=['lookup_policy', 'check_coverage', 'azure_ai_search(...)']
created Foundry agent claims-adjuster-briefing   model=gpt-4.1-mini ...
```

Then type `triage this batch of claims` and answer the two checkpoints.

Expected outcomes: C-2032 → request documentation (FI-05), C-2031 → investigator (UW-06, cites
C-2032), C-2033 → investigator (UW-01, UW-02, FI-01), C-2034 → request documentation. The
**actions** are decided by `recommend_next_action`, so they match mock mode. The **wording** comes from the model.
One live difference: whether C-2032 gets FI-05 depends on the Anomaly agent listing it in its
`ADVISORY_RULES:` line.

To inspect the agents in the portal afterwards, set `CLEANUP_AGENTS=false` before the run.

---

## Phase 6: The live demo (10 min, screen share from VS Code)

Prepare beforehand: have the Foundry portal (project → Agents, Tracing) and the Azure portal (Search →
`claims-memory` → Search explorer) open in browser tabs. Set `CLEANUP_AGENTS=false`.

1. **Architecture (2 min):** show the README diagram, then `agents/specs.py` and `FoundryBackend.setup()`.
   Point out the four `create_agent` calls with function tool schemas and the `AzureAISearchTool`.
2. **The routine (1 min):** in `orchestration/routine.py`, show the `Step` enum and the `NEXT_STEP` table.
   This is the "explicit, inspectable" control flow.
3. **Live triage (3 min):**
   ```powershell
   python -m claims_triage.main --foundry --reset-memory
   ```
   - `triage this batch of claims`, then `y` at checkpoint 1. At checkpoint 2, override one claim, e.g. `C-2033=request_documentation`.
   - `why was C2031 flagged?`: the unhyphenated ID is normalised, and the answer quotes UW-06 and C-2032.
   - `and what should I do about it?`: "it" is resolved from the supervisor's thread (short-term memory).
   - `quit`
4. **Show it in Azure (2 min):**
   - Foundry → **Agents**: the 4 agents, their instructions, tools and models.
   - Foundry → **Tracing**: the `triage.cycle` trace with the routine steps, agent runs and tool calls nested inside.
     Traces can take 1–3 minutes to appear.
   - Search → `claims-memory` → **Search explorer**: the 4 persisted outcomes, including your override.
5. **Memory across runs (1 min):** start a new process:
   ```powershell
   python -m claims_triage.main --foundry --auto-approve --ask "triage data/claims_followup.json" --ask "why was C-2033 flagged?"
   ```
   C-2041 recalls C-2031 and C-2032 from the `claims-memory` index. C-2033 is answered from memory.
6. **Failure handling (1 min):**
   ```powershell
   python -m claims_triage.main --foundry --auto-approve --inject-fault check_coverage --batch data/claims.json
   ```
   ```powershell
   python -m claims_triage.main --foundry --auto-approve --batch data/claims_malformed.json
   ```

Fallback: if Azure misbehaves during the interview, run the same script with `--mock` and explain
that only the LLM calls are swapped (README section 5).

---

## Phase 7: Cost control and clean-up

- Idle costs: AI Search Basic (about USD 75/month, prorated hourly) and Log Analytics ingestion.
  Models are pay-per-token. A full demo uses well under 100K tokens.
- Use `-SearchSku free` if you only need it for the interview.
- Delete everything when you're done (asks for confirmation):
  ```powershell
  .\infra\teardown.ps1
  ```

---

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `The model is in deprecating state and cannot be used for new deployments` | gpt-4.1-mini blocked for new deployments in your region | `provision.ps1 -ChatModel gpt-5.1 -ChatModelVersion 2025-11-13` and set `MODEL_DEPLOYMENT_NAME` |
| Agent never calls tools / run fails with an unsupported-tool error | Model lacks function-tool support in the Agent Service (gpt-5-mini/nano, gpt-5.4-mini/nano) | Use gpt-4.1-mini / gpt-4.1-nano / gpt-5.1 |
| `PermissionDenied` / 401 / 403 right after provisioning | RBAC not applied yet | Wait 10 min; `az logout` then `az login` |
| `rate_limit_exceeded` during runs | Low TPM capacity | The app waits and retries (20s, 40s, 60s). For a lasting fix, raise capacity: `az cognitiveservices account deployment create ... --sku-capacity 200` (same model and version) |
| `InsufficientResourcesAvailable` creating Search | Region out of Search capacity | The script falls back to other regions; or `-SearchLocations <region>` |
| `Role 'Azure AI User' doesn't exist` | Role renamed to *Foundry User* | Current script uses role IDs; in the portal pick *Foundry User* |
| `repaired non-JSON tool arguments` warning | gpt-4.1-nano emitted `{ intent: "x" }` (unquoted keys) | Repaired automatically; use gpt-4.1-mini for the Supervisor to avoid it |
| Azure AI Search tool returns nothing | Connection points to another service, or index empty | `setup_azure check`; Search explorer |
| Vectorizer 403 | Search identity lacks the role on the Foundry resource | Grant *Cognitive Services OpenAI User* to the search service identity |
| `semantic` query type errors | Semantic ranker not enabled or Free tier | Keep `vector_simple_hybrid`, or enable semantic ranker (Basic+) |
| No traces in the portal | App Insights not connected to the project, or not flushed yet | Portal → Tracing → Connect; wait 1–3 min |
| Wrong tenant / subscription used | DefaultAzureCredential picked another login | `az login --tenant ...`; `az account set ...` |

Mock mode stays available at any time: `--mock`, or `USE_MOCK_LLM=true`.
