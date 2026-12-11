import pytest

# Tests must never touch real Azure resources, whatever .env says.
ISOLATED_ENV = {
    "KNOWLEDGE_BACKEND": "file_search", "MEMORY_BACKEND": "json", "USE_MOCK_LLM": "true",
    "APPLICATIONINSIGHTS_CONNECTION_STRING": "", "FOUNDRY_TRACING": "false", "OTEL_CONSOLE": "false",
}


@pytest.fixture(autouse=True)
def isolate_from_env(monkeypatch):
    for name, value in ISOLATED_ENV.items():
        monkeypatch.setenv(name, value)

from claims_triage.config import load_settings
from claims_triage.observability import setup_logging
from claims_triage.orchestration.approvals import AutoApprover
from claims_triage.orchestration.assistant import ClaimsAssistant


@pytest.fixture
def make_assistant(tmp_path):
    setup_logging("WARNING")

    def _make(approver=None, **kwargs):
        settings = load_settings(force_mock=True, memory_path=tmp_path / "memory.json")
        settings.runs_dir = tmp_path / "runs"
        return ClaimsAssistant(settings, approver or AutoApprover(), backoff_s=0, **kwargs)

    return _make
