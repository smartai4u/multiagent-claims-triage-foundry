"""Knowledge grounding on Azure AI Search.

Index `claims-knowledge`: one document per rule / fraud pattern from knowledge/*.md, with a
`content_vector` field and an Azure OpenAI *vectorizer*, so both this app and the Foundry Agent
Service's Azure AI Search tool can run vector / hybrid queries with plain text.
"""
from __future__ import annotations

from typing import Any

from . import azure_clients
from .config import Settings
from .knowledge import Chunk, parse_knowledge_files
from .observability import get_logger

log = get_logger("search.knowledge")
VECTOR_FIELD = "content_vector"
PROFILE, ALGORITHM, VECTORIZER, SEMANTIC_CONFIG = "kb-vector-profile", "kb-hnsw", "kb-aoai-vectorizer", "kb-semantic"


def build_knowledge_index(settings: Settings) -> Any:
    from azure.search.documents.indexes.models import (AzureOpenAIVectorizer, AzureOpenAIVectorizerParameters,
                                                       HnswAlgorithmConfiguration, SearchableField, SearchField,
                                                       SearchFieldDataType, SearchIndex, SemanticConfiguration,
                                                       SemanticField, SemanticPrioritizedFields, SemanticSearch,
                                                       SimpleField, VectorSearch, VectorSearchProfile)

    fields = [
        SimpleField(name="id", type=SearchFieldDataType.String, key=True, filterable=True),
        SimpleField(name="rule_id", type=SearchFieldDataType.String, filterable=True),
        SearchableField(name="title", type=SearchFieldDataType.String),
        SearchableField(name="content", type=SearchFieldDataType.String),
        SimpleField(name="category", type=SearchFieldDataType.String, filterable=True, facetable=True),
        SimpleField(name="source", type=SearchFieldDataType.String, filterable=True),
        SimpleField(name="url", type=SearchFieldDataType.String),
        SearchField(name=VECTOR_FIELD, type=SearchFieldDataType.Collection(SearchFieldDataType.Single), searchable=True,
                    vector_search_dimensions=settings.embedding_dimensions, vector_search_profile_name=PROFILE),
    ]
    vector_search = VectorSearch(
        algorithms=[HnswAlgorithmConfiguration(name=ALGORITHM)],
        profiles=[VectorSearchProfile(name=PROFILE, algorithm_configuration_name=ALGORITHM, vectorizer_name=VECTORIZER)],
        # No api_key: the search service calls Azure OpenAI with its system-assigned managed identity
        # (needs 'Cognitive Services OpenAI User' on the Foundry resource; provision.ps1 grants it).
        vectorizers=[AzureOpenAIVectorizer(vectorizer_name=VECTORIZER, parameters=AzureOpenAIVectorizerParameters(
            resource_url=settings.azure_openai_endpoint.rstrip("/"), deployment_name=settings.embedding_deployment,
            model_name=settings.embedding_model))],
    )
    semantic = None
    if "semantic" in settings.search_query_type:  # semantic ranker needs Basic tier or higher
        semantic = SemanticSearch(configurations=[SemanticConfiguration(name=SEMANTIC_CONFIG, prioritized_fields=SemanticPrioritizedFields(
            title_field=SemanticField(field_name="title"), content_fields=[SemanticField(field_name="content")]))],
            default_configuration_name=SEMANTIC_CONFIG)
    return SearchIndex(name=settings.search_knowledge_index, fields=fields, vector_search=vector_search, semantic_search=semantic)


def create_knowledge_index(settings: Settings) -> None:
    index = build_knowledge_index(settings)
    azure_clients.search_index_client(settings).create_or_update_index(index)
    log.info("index '%s' created/updated", index.name)


def upload_knowledge(settings: Settings) -> int:
    chunks = parse_knowledge_files(settings.knowledge_dir)
    texts = [f"{c.rule_id} {c.title}: {c.text}" for c in chunks]
    vectors = azure_clients.embed(settings, texts)
    docs = [{
        "id": c.rule_id, "rule_id": c.rule_id, "title": f"{c.rule_id} {c.title}", "content": text,
        "category": "underwriting_rule" if c.rule_id.startswith("UW") else "fraud_indicator",
        "source": c.source, "url": f"knowledge/{c.source}#{c.rule_id.lower()}", VECTOR_FIELD: vector,
    } for c, text, vector in zip(chunks, texts, vectors)]
    results = azure_clients.search_client(settings, settings.search_knowledge_index).merge_or_upload_documents(docs)
    failed = [r.key for r in results if not r.succeeded]
    if failed:
        raise RuntimeError(f"failed to upload knowledge documents: {failed}")
    log.info("uploaded %d knowledge documents (%d-dim embeddings) to '%s'", len(docs), len(vectors[0]), settings.search_knowledge_index)
    return len(docs)


class AzureSearchKnowledgeBase:
    """Same interface as LocalKnowledgeBase (get / search), backed by the Azure AI Search index."""

    backend = "azure-ai-search"

    def __init__(self, settings: Settings):
        self.client = azure_clients.search_client(settings, settings.search_knowledge_index)
        self.advisory_min_score = settings.kb_min_similarity
        self._cache: dict[str, Chunk | None] = {}

    @staticmethod
    def _chunk(doc: dict[str, Any]) -> Chunk:
        title = doc["title"].partition(" ")[2] or doc["title"]
        text = doc["content"].split(": ", 1)[-1]
        return Chunk(doc["rule_id"], title, text, doc["source"])

    def get(self, rule_id: str) -> Chunk | None:
        key = rule_id.upper()
        if key not in self._cache:
            from azure.core.exceptions import ResourceNotFoundError

            try:
                self._cache[key] = self._chunk(self.client.get_document(key=key, selected_fields=["rule_id", "title", "content", "source"]))
            except ResourceNotFoundError:
                self._cache[key] = None
        return self._cache[key]

    def search(self, query: str, top_k: int = 3, min_score: float = 0.0) -> list[tuple[Chunk, float]]:
        """Pure vector query, vectorised server-side by the index's vectorizer.

        For the cosine metric Azure AI Search returns score = 1 / (1 + (1 - cosine)), so the cosine
        similarity is 2 - 1/score; that is what is compared with `min_score`.
        """
        from azure.search.documents.models import VectorizableTextQuery

        results = self.client.search(search_text=None, top=top_k, select=["rule_id", "title", "content", "source"],
                                     vector_queries=[VectorizableTextQuery(text=query, k_nearest_neighbors=top_k, fields=VECTOR_FIELD)])
        hits = []
        for doc in results:
            cosine = round(2 - 1 / doc["@search.score"], 3)
            if cosine >= min_score:
                hits.append((self._chunk(doc), cosine))
        return hits


def make_knowledge_base(settings: Settings) -> Any:
    from .knowledge import LocalKnowledgeBase

    if settings.knowledge_backend == "azure_ai_search":
        return AzureSearchKnowledgeBase(settings)
    return LocalKnowledgeBase(settings.knowledge_dir)
