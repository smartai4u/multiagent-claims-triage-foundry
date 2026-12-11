"""Shared Azure clients. Authentication is Microsoft Entra ID (DefaultAzureCredential: az login locally,
managed identity when hosted). Azure AI Search can optionally use an API key instead."""
from __future__ import annotations

from functools import lru_cache
from typing import Any

from .config import Settings


@lru_cache(maxsize=1)
def credential() -> Any:
    from azure.identity import DefaultAzureCredential

    return DefaultAzureCredential(exclude_interactive_browser_credential=True)


def project_client(settings: Settings) -> Any:
    """azure-ai-projects client: project connections, telemetry (App Insights), deployments."""
    from azure.ai.projects import AIProjectClient

    if not settings.project_endpoint:
        raise RuntimeError("PROJECT_ENDPOINT is not set")
    return AIProjectClient(endpoint=settings.project_endpoint, credential=credential())


def _search_credential(settings: Settings) -> Any:
    if settings.search_api_key:
        from azure.core.credentials import AzureKeyCredential

        return AzureKeyCredential(settings.search_api_key)
    return credential()


def search_index_client(settings: Settings) -> Any:
    from azure.search.documents.indexes import SearchIndexClient

    if not settings.search_endpoint:
        raise RuntimeError("AZURE_SEARCH_ENDPOINT is not set")
    return SearchIndexClient(endpoint=settings.search_endpoint, credential=_search_credential(settings))


def search_client(settings: Settings, index_name: str) -> Any:
    from azure.search.documents import SearchClient

    if not settings.search_endpoint:
        raise RuntimeError("AZURE_SEARCH_ENDPOINT is not set")
    return SearchClient(endpoint=settings.search_endpoint, index_name=index_name, credential=_search_credential(settings))


def embed(settings: Settings, texts: list[str]) -> list[list[float]]:
    """Embeddings from the Foundry resource's Azure OpenAI endpoint (used to build the knowledge index)."""
    from azure.identity import get_bearer_token_provider
    from openai import AzureOpenAI

    if not settings.azure_openai_endpoint:
        raise RuntimeError("AZURE_OPENAI_ENDPOINT is not set")
    client = AzureOpenAI(
        azure_endpoint=settings.azure_openai_endpoint,
        azure_ad_token_provider=get_bearer_token_provider(credential(), "https://cognitiveservices.azure.com/.default"),
        api_version="2024-10-21",
    )
    response = client.embeddings.create(model=settings.embedding_deployment, input=texts, dimensions=settings.embedding_dimensions)
    return [item.embedding for item in response.data]
