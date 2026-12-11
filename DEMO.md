# 10-minute interview walkthrough

> For the live Azure version (Foundry + Azure AI Search, with what to show in the portals), use
> **Phase 6 of [AZURE_SETUP_GUIDE.md](AZURE_SETUP_GUIDE.md)**. The script below is the mock-mode fallback.

1. **Architecture (2 min):** show the README diagram, then `agents/specs.py` (4 agents, instructions without rules) and
   `FoundryBackend.setup()` (create_agent, FunctionToolDefinition, vector store + FileSearchTool).
2. **The routine (2 min):** open `orchestration/routine.py`, point at the `Step` enum and the `NEXT_STEP` table, then `_call_agent` (retry until the required tool result exists).
3. **Live run (3 min):**
   ```powershell
   python -m claims_triage.main --reset-memory
   ```
   - `triage this batch of claims`, then answer checkpoint 1 with `y`, then override at checkpoint 2 (e.g. `C-2033=request_documentation`) or press Enter
   - `why was C2031 flagged?`: unhyphenated ID; UW-06 is quoted from the knowledge base
   - `and what should I do about it?`: "it" is resolved from the supervisor thread (short-term memory)
   - `quit`, then show the JSON audit trail in `runs/`
4. **Memory across runs (1 min):**
   ```powershell
   python -m claims_triage.main --auto-approve --ask "triage data/claims_followup.json" --ask "why was C-2033 flagged?"
   ```
   C-2041 recalls C-2031 and C-2032, and C-2033 is answered from long-term memory.
5. **Failure handling (1 min):**
   ```powershell
   python -m claims_triage.main --auto-approve --inject-fault check_coverage --inject-timeout briefing --batch data/claims.json
   python -m claims_triage.main --auto-approve --batch data/claims_malformed.json
   ```
6. **Tests (30 s):** `python -m pytest -q`

Likely questions:
- *Why not let the supervisor LLM orchestrate?* Auditability, repeatability and safe failure. The LLM classifies; code sequences.
- *Where is the grounding?* File search over `knowledge/*.md`. FI-05 changes C-2032's outcome without any hard-coded check.
- *What is mocked?* Only LLM reasoning and the hosted file_search (README section 5). Tools, routine and memory are identical in both modes.
