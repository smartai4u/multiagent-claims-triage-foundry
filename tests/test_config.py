from claims_triage.config import DEFAULT_MODEL, load_settings


def test_default_model_for_every_agent(monkeypatch):
    for name in ("MODEL_DEPLOYMENT_NAME", "MODEL_SUPERVISOR", "MODEL_INTAKE", "MODEL_ANOMALY", "MODEL_BRIEFING"):
        monkeypatch.delenv(name, raising=False)
    settings = load_settings(force_mock=True)
    assert {settings.model_for(k) for k in ("supervisor", "intake", "anomaly", "briefing")} == {DEFAULT_MODEL}


def test_per_agent_overrides(monkeypatch):
    monkeypatch.setenv("MODEL_DEPLOYMENT_NAME", "gpt-5.1")
    monkeypatch.setenv("MODEL_SUPERVISOR", "gpt-4.1-nano")
    monkeypatch.setenv("MODEL_INTAKE", "  ")  # blank = no override
    for name in ("MODEL_ANOMALY", "MODEL_BRIEFING"):
        monkeypatch.delenv(name, raising=False)
    settings = load_settings(force_mock=True)
    assert settings.model_for("supervisor") == "gpt-4.1-nano"
    assert settings.model_for("intake") == "gpt-5.1"
    assert settings.model_for("briefing") == "gpt-5.1"
