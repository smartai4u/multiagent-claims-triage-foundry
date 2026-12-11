"""Azure AI Search memory/knowledge and the Foundry tool wiring, tested offline with a fake search client."""
from __future__ import annotations

import pytest

from claims_triage import azure_clients
from claims_triage.config import ROOT, load_settings
from claims_triage.orchestration.routine import parse_advisory_rules


class FakeResult:
    def __init__(self, key):
        self.key, self.succeeded, self.error_message = key, True, None


class FakeSearchClient:
    """Implements the subset of azure.search.documents.SearchClient the app uses."""

    def __init__(self, key_field):
        self.key_field, self.docs = key_field, {}

    def merge_or_upload_documents(self, docs):
        for d in docs:
            self.docs[d[self.key_field]] = {**self.docs.get(d[self.key_field], {}), **d}
        return [FakeResult(d[self.key_field]) for d in docs]

    def get_document(self, key, selected_fields=None):
        from azure.core.exceptions import ResourceNotFoundError

        if key not in self.docs:
            raise ResourceNotFoundError("not found")
        return dict(self.docs[key])

    def get_document_count(self):
        return len(self.docs)

    def delete_documents(self, docs):
        for d in docs:
            self.docs.pop(d[self.key_field], None)

    def search(self, search_text=None, filter=None, order_by=None, top=50, select=None, vector_queries=None):
        docs = list(self.docs.values())
        if filter:
            field, _, value = filter.partition(" eq ")
            docs = [d for d in docs if d.get(field) == value.strip("'")]
        if order_by:
            docs.sort(key=lambda d: d.get(order_by[0].split()[0]) or "")
        if vector_queries:  # pretend similarity: FI-05 is the best match for "flooding"
            text = vector_queries[0].text.lower()
            docs.sort(key=lambda d: d["rule_id"] != "FI-05" if "flooding" in text else d["rule_id"])
            return [{**d, "@search.score": 1 / (1 + (1 - (0.8 if i == 0 and "flooding" in text else 0.3)))} for i, d in enumerate(docs[:top])]
        return docs[:top]


@pytest.fixture
def azure_search(monkeypatch, tmp_path):
    clients = {"claims-memory": FakeSearchClient("claim_id"), "claims-knowledge": FakeSearchClient("id")}
    monkeypatch.setattr(azure_clients, "search_client", lambda settings, index: clients[index])
    monkeypatch.setattr(azure_clients, "embed", lambda settings, texts: [[0.1] * 4 for _ in texts])
    return clients


def azure_settings(tmp_path):
    s = load_settings(force_mock=True, memory_path=tmp_path / "m.json")
    s.memory_backend = s.knowledge_backend = "azure_ai_search"
    s.search_endpoint = "https://fake.search.windows.net"
    s.azure_openai_endpoint = "https://fake.openai.azure.com/"
    s.runs_dir = tmp_path / "runs"
    return s


def test_memory_roundtrip_on_azure_search(azure_search, tmp_path):
    from claims_triage.memory import AzureSearchMemory

    mem = AzureSearchMemory(azure_settings(tmp_path))
    mem.upsert({"claim_id": "C-1", "policy_number": "pol-1", "loss_date": "2026-02-01", "claim_amount": "bad", "reasons": ["x"], "rule_ids": ["UW-06"], "extra": 1})
    mem.upsert({"claim_id": "C-0", "policy_number": "POL-1", "loss_date": "2026-01-01", "claim_amount": 5})
    assert [r["claim_id"] for r in mem.history("POL-1")] == ["C-0", "C-1"]
    assert mem.history("POL-1", exclude_claim_id="C-0")[0]["claim_amount"] is None  # non-numeric amount coerced
    assert "extra" not in azure_search["claims-memory"].docs["C-1"]                   # only schema fields stored
    assert mem.find_claim("C-404") is None
    mem.clear()
    assert mem.history("POL-1") == []


def test_knowledge_upload_and_retrieval(azure_search, tmp_path):
    from claims_triage.search_knowledge import AzureSearchKnowledgeBase, upload_knowledge

    settings = azure_settings(tmp_path)
    assert upload_knowledge(settings) == 14
    kb = AzureSearchKnowledgeBase(settings)
    rule = kb.get("uw-06")
    assert rule.rule_id == "UW-06" and "same peril" in rule.text and rule.source == "underwriting_rules.md"
    top, score = kb.search("water_damage Basement flooding", top_k=2)[0]
    assert top.rule_id == "FI-05" and score == pytest.approx(0.8)
    assert kb.search("water_damage Basement flooding", top_k=2, min_score=0.5) == [(top, score)]


def test_full_triage_with_azure_search_backends(azure_search, tmp_path):
    from claims_triage.orchestration.approvals import AutoApprover
    from claims_triage.orchestration.assistant import ClaimsAssistant
    from claims_triage.search_knowledge import upload_knowledge

    settings = azure_settings(tmp_path)
    upload_knowledge(settings)
    assistant = ClaimsAssistant(settings, AutoApprover(), backoff_s=0)
    assert (assistant.ctx.kb.backend, assistant.ctx.memory.backend) == ("azure-ai-search", "azure_ai_search")
    report = assistant.routine.run(ROOT / "data" / "claims.json")
    assert report.status == "completed"
    actions = {k: v["action"] for k, v in assistant.ctx.recommendations.items()}
    assert actions["C-2032"] == "request_documentation" and actions["C-2031"] == "route_to_investigator"
    assert azure_search["claims-memory"].get_document_count() == 4
    answer = ClaimsAssistant(settings, AutoApprover()).handle("why was C2033 flagged?")  # new session, memory from the index
    assert "earlier session" in answer and "[UW-01]" in answer


@pytest.mark.parametrize("text,expected", [
    ("blah [FI-01]\nADVISORY_RULES: FI-05, uw-02", ["FI-05", "UW-02"]),
    ("**ADVISORY_RULES:** none", []),
    ("cites [FI-05] but no advisory line", []),
])
def test_parse_advisory_rules(text, expected):
    assert parse_advisory_rules(text) == expected


def test_foundry_backend_uses_azure_ai_search_tool(tmp_path):
    from claims_triage.agents.backends import FoundryBackend
    from claims_triage.tools import ToolExecutor

    settings = azure_settings(tmp_path)
    settings.use_mock_llm, settings.project_endpoint = False, "https://fake.services.ai.azure.com/api/projects/p"
    settings.search_connection_id = "/subscriptions/s/resourceGroups/g/providers/Microsoft.CognitiveServices/accounts/a/projects/p/connections/claims-search"
    backend = FoundryBackend(settings, ToolExecutor(ctx=None))  # building the tool needs no network
    tool = backend._knowledge_tool()
    assert tool.definitions[0].as_dict()["type"] == "azure_ai_search"
    index = tool.resources.as_dict()["azure_ai_search"]["indexes"][0]
    assert index["index_name"] == "claims-knowledge" and index["query_type"] == "vector_simple_hybrid"
    assert index["index_connection_id"].endswith("/connections/claims-search")
