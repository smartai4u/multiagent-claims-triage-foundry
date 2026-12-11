"""Runtime settings, read from environment variables / .env."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

try:  # python-dotenv is optional
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
except ImportError:  # pragma: no cover
    pass


def _bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


AGENT_KEYS = ("supervisor", "intake", "anomaly", "briefing")
DEFAULT_MODEL = "gpt-4.1-mini"  # supports function tools + file search in the Agent Service


def _str(name: str) -> str | None:
    return (os.getenv(name) or "").strip() or None


def _choice(name: str, default: str, allowed: tuple[str, ...]) -> str:
    value = (_str(name) or default).lower()
    if value not in allowed:
        raise ValueError(f"{name}={value!r} is not one of {allowed}")
    return value


@dataclass
class Settings:
    project_endpoint: str | None
    model_deployment: str                 # default deployment for every agent
    agent_models: dict[str, str]          # per-agent overrides, e.g. {"supervisor": "gpt-4.1-nano"}
    use_mock_llm: bool
    run_timeout_s: float
    max_retries: int
    cleanup_agents: bool
    data_dir: Path
    knowledge_dir: Path
    memory_path: Path
    runs_dir: Path
    appinsights_connection_string: str | None
    otel_console: bool
    # --- Azure AI Search (knowledge + long-term memory) ---------------------------------
    knowledge_backend: str = "file_search"      # file_search | azure_ai_search
    memory_backend: str = "json"                # json | azure_ai_search
    search_endpoint: str | None = None          # https://<name>.search.windows.net
    search_api_key: str | None = None           # optional; Entra ID (DefaultAzureCredential) if empty
    search_knowledge_index: str = "claims-knowledge"
    search_memory_index: str = "claims-memory"
    search_connection_name: str = "claims-search"   # Foundry project connection to the search service
    search_connection_id: str | None = None          # optional full ARM id, skips the lookup
    search_query_type: str = "vector_simple_hybrid"  # simple | semantic | vector | vector_simple_hybrid | vector_semantic_hybrid
    kb_min_similarity: float = 0.45              # mock mode only: cosine threshold for "related pattern" hits
    # --- Embeddings (index build + the index's vectorizer) --------------------------------
    azure_openai_endpoint: str | None = None     # https://<foundry-resource>.openai.azure.com/
    embedding_deployment: str = "text-embedding-3-small"
    embedding_model: str = "text-embedding-3-small"   # model name (the vectorizer needs it)
    embedding_dimensions: int = 1536
    # --- Foundry tracing ------------------------------------------------------------------
    foundry_tracing: bool = True                 # use the project's Application Insights connection

    def model_for(self, agent_key: str) -> str:
        """Deployment name for one agent: MODEL_<AGENT> if set, else MODEL_DEPLOYMENT_NAME."""
        return self.agent_models.get(agent_key) or self.model_deployment


def load_settings(force_mock: bool | None = None, memory_path: Path | None = None) -> Settings:
    endpoint = (os.getenv("PROJECT_ENDPOINT") or "").strip() or None
    use_mock = _bool("USE_MOCK_LLM", default=True)
    if force_mock is not None:
        use_mock = force_mock
    if endpoint is None:
        use_mock = True  # cannot reach Foundry without an endpoint
    return Settings(
        project_endpoint=endpoint,
        model_deployment=(os.getenv("MODEL_DEPLOYMENT_NAME") or "").strip() or DEFAULT_MODEL,
        agent_models={k: v for k in AGENT_KEYS if (v := (os.getenv(f"MODEL_{k.upper()}") or "").strip())},
        use_mock_llm=use_mock,
        run_timeout_s=float(os.getenv("AGENT_RUN_TIMEOUT_S", "90")),
        max_retries=int(os.getenv("AGENT_MAX_RETRIES", "2")),
        cleanup_agents=_bool("CLEANUP_AGENTS", default=True),
        data_dir=ROOT / "data",
        knowledge_dir=ROOT / "knowledge",
        memory_path=memory_path or ROOT / "memory" / "memory_store.json",
        runs_dir=ROOT / "runs",
        appinsights_connection_string=(os.getenv("APPLICATIONINSIGHTS_CONNECTION_STRING") or "").strip() or None,
        otel_console=_bool("OTEL_CONSOLE", default=False),
        knowledge_backend=_choice("KNOWLEDGE_BACKEND", "file_search", ("file_search", "azure_ai_search")),
        memory_backend=_choice("MEMORY_BACKEND", "json", ("json", "azure_ai_search")),
        search_endpoint=_str("AZURE_SEARCH_ENDPOINT"),
        search_api_key=_str("AZURE_SEARCH_API_KEY"),
        search_knowledge_index=_str("AZURE_SEARCH_KNOWLEDGE_INDEX") or "claims-knowledge",
        search_memory_index=_str("AZURE_SEARCH_MEMORY_INDEX") or "claims-memory",
        search_connection_name=_str("AZURE_SEARCH_CONNECTION_NAME") or "claims-search",
        search_connection_id=_str("AZURE_SEARCH_CONNECTION_ID"),
        search_query_type=_choice("AZURE_SEARCH_QUERY_TYPE", "vector_simple_hybrid",
                                  ("simple", "semantic", "vector", "vector_simple_hybrid", "vector_semantic_hybrid")),
        kb_min_similarity=float(_str("KB_MIN_SIMILARITY") or 0.45),
        azure_openai_endpoint=_str("AZURE_OPENAI_ENDPOINT"),
        embedding_deployment=_str("EMBEDDING_DEPLOYMENT_NAME") or "text-embedding-3-small",
        embedding_model=_str("EMBEDDING_MODEL") or "text-embedding-3-small",
        embedding_dimensions=int(_str("EMBEDDING_DIMENSIONS") or 1536),
        foundry_tracing=_bool("FOUNDRY_TRACING", default=True),
    )
