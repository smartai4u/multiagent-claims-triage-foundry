"""Azure setup and diagnostics.

  python -m claims_triage.setup_azure indexes     create/update the knowledge + memory indexes in Azure AI Search
  python -m claims_triage.setup_azure knowledge   embed knowledge/*.md and upload it to the knowledge index
  python -m claims_triage.setup_azure all         both of the above
  python -m claims_triage.setup_azure check       verify every Azure dependency end to end (run before the demo)
"""
from __future__ import annotations

import argparse
import sys
import time
from typing import Any, Callable

from .config import load_settings, Settings
from .observability import get_logger, setup_logging

log = get_logger("setup")
SAMPLE_QUERIES = {
    "C-2031": "water_damage Pipe burst in kitchen",
    "C-2032": "water_damage Basement flooding",
    "C-2033": "theft Jewelry theft, filed 3 days after policy start",
    "C-2039": "fire Kitchen fire, reported late",
}


def create_indexes(settings: Settings) -> None:
    from .azure_clients import search_index_client
    from .memory import build_memory_index
    from .search_knowledge import create_knowledge_index

    if not settings.azure_openai_endpoint:
        raise SystemExit("AZURE_OPENAI_ENDPOINT is required for the knowledge index vectorizer")
    create_knowledge_index(settings)
    search_index_client(settings).create_or_update_index(build_memory_index(settings))
    log.info("index '%s' created/updated", settings.search_memory_index)


def upload(settings: Settings) -> None:
    from .search_knowledge import upload_knowledge

    upload_knowledge(settings)


# ---------------------------------------------------------------------------------- check
class Checker:
    def __init__(self) -> None:
        self.results: list[tuple[str, bool, str]] = []

    def run(self, name: str, fn: Callable[[], str]) -> Any:
        try:
            detail = fn()
            self.results.append((name, True, detail))
            print(f"  [PASS] {name}: {detail}")
            return True
        except Exception as exc:  # noqa: BLE001
            message = str(exc).splitlines()[0][:220]
            self.results.append((name, False, message))
            print(f"  [FAIL] {name}: {message}")
            return False


def check(settings: Settings) -> int:
    from .azure_clients import credential, embed, project_client, search_client, search_index_client

    c = Checker()
    print("\nConfiguration")
    print(f"  project endpoint : {settings.project_endpoint}")
    print(f"  LLM mode         : {'MOCK' if settings.use_mock_llm else 'Azure AI Foundry Agent Service'}")
    print(f"  models           : " + ", ".join(f"{k}={settings.model_for(k)}" for k in ("supervisor", "intake", "anomaly", "briefing")))
    print(f"  knowledge        : {settings.knowledge_backend} (index {settings.search_knowledge_index}, query {settings.search_query_type})")
    print(f"  memory           : {settings.memory_backend} (index {settings.search_memory_index})")
    print(f"  search endpoint  : {settings.search_endpoint}  auth={'api key' if settings.search_api_key else 'Entra ID'}")
    print("\nChecks")

    c.run("Entra ID sign-in (DefaultAzureCredential)", lambda: (credential().get_token("https://cognitiveservices.azure.com/.default"), "token acquired")[1])

    if settings.project_endpoint:
        project = project_client(settings)

        def deployments() -> str:
            names = {d.name: d for d in project.deployments.list()}
            needed = {settings.model_for(k) for k in ("supervisor", "intake", "anomaly", "briefing")} | {settings.embedding_deployment}
            missing = sorted(needed - set(names))
            if missing:
                raise RuntimeError(f"missing deployments {missing}; found {sorted(names)}")
            return ", ".join(f"{n} ({names[n].model_name} {names[n].model_version})" for n in sorted(needed))

        c.run("Model deployments in the Foundry project", deployments)

        def agents_api() -> str:
            from azure.ai.agents import AgentsClient

            with AgentsClient(endpoint=settings.project_endpoint, credential=credential()) as client:
                count = sum(1 for _ in client.list_agents(limit=20))
            return f"Agent Service reachable ({count} existing agent(s) listed)"

        c.run("Foundry Agent Service (azure-ai-agents)", agents_api)

        if settings.knowledge_backend == "azure_ai_search":
            def connection() -> str:
                conn = project.connections.get(settings.search_connection_name)
                return f"'{conn.name}' type={conn.type} target={conn.target}"

            c.run("Project connection to Azure AI Search", connection)

        def tracing() -> str:
            conn = settings.appinsights_connection_string or project.telemetry.get_application_insights_connection_string()
            return "Application Insights connection string available" if conn else "none"

        c.run("Application Insights for Foundry tracing", tracing)

    if settings.azure_openai_endpoint:
        c.run("Embeddings deployment", lambda: f"{settings.embedding_deployment} -> {len(embed(settings, ['probe'])[0])} dimensions")

    if settings.search_endpoint:
        index_client = search_index_client(settings)
        for index_name in (settings.search_knowledge_index, settings.search_memory_index):
            def index_ok(name: str = index_name) -> str:
                index = index_client.get_index(name)
                count = search_client(settings, name).get_document_count()
                vectorizers = [v.vectorizer_name for v in (index.vector_search.vectorizers or [])] if index.vector_search else []
                if name == settings.search_knowledge_index and count == 0:
                    raise RuntimeError("index is empty - run: python -m claims_triage.setup_azure knowledge")
                return f"{count} document(s)" + (f", vectorizer {vectorizers}" if vectorizers else "")

            c.run(f"Azure AI Search index '{index_name}'", index_ok)

        if settings.knowledge_backend == "azure_ai_search":
            def retrieval() -> str:
                from .search_knowledge import AzureSearchKnowledgeBase

                kb = AzureSearchKnowledgeBase(settings)
                if kb.get("UW-06") is None:
                    raise RuntimeError("rule UW-06 not found by key")
                lines = []
                for claim, query in SAMPLE_QUERIES.items():
                    hits = kb.search(query, top_k=2)
                    lines.append(f"{claim}: " + ", ".join(f"{h.rule_id}={score}" for h, score in hits))
                print("         similarity of the top-2 rules per sample claim (KB_MIN_SIMILARITY="
                      f"{settings.kb_min_similarity}, used in mock mode only):")
                for line in lines:
                    print(f"           {line}")
                return "vector query via the index vectorizer works"

            c.run("Knowledge retrieval (server-side vectorizer)", retrieval)

        if settings.memory_backend == "azure_ai_search":
            def memory_roundtrip() -> str:
                from .memory import AzureSearchMemory

                mem = AzureSearchMemory(settings)
                probe = {"claim_id": "PROBE-0001", "policy_number": "POL-0000", "claim_type": "probe", "loss_date": "2000-01-01",
                         "claim_amount": 1, "final_action": "auto_approve", "reasons": ["health check"], "rule_ids": []}
                mem.upsert(probe)
                found = mem.find_claim("PROBE-0001")
                mem.client.delete_documents([{"claim_id": "PROBE-0001"}])
                if not found:
                    raise RuntimeError("written record could not be read back")
                return "write / read / delete OK"

            c.run("Long-term memory round trip", memory_roundtrip)

    failed = [name for name, ok, _ in c.results if not ok]
    print(f"\n{len(c.results) - len(failed)}/{len(c.results)} checks passed" + (f"; failing: {', '.join(failed)}" if failed else ""))
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Azure setup for the claims triage assistant")
    parser.add_argument("command", choices=("indexes", "knowledge", "all", "check"))
    args = parser.parse_args(argv)
    setup_logging("INFO")
    settings = load_settings()
    started = time.perf_counter()
    if args.command in ("indexes", "all"):
        create_indexes(settings)
    if args.command in ("knowledge", "all"):
        upload(settings)
    if args.command == "check":
        return check(settings)
    log.info("done in %.1fs", time.perf_counter() - started)
    return 0


if __name__ == "__main__":
    sys.exit(main())
