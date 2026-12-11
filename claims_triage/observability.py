"""Logging, OpenTelemetry spans and a per-cycle audit trail.

Every agent run, tool call, routine step and human decision goes through here, so a full
triage cycle can be replayed from the console log or from runs/<trace_id>.json.
"""
from __future__ import annotations

import json
import logging
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

LOGGER_NAME = "claims_triage"

try:
    from opentelemetry import trace as _otel_trace
except ImportError:  # pragma: no cover - tracing is optional
    _otel_trace = None


def setup_logging(level: str = "INFO") -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s | %(message)s", "%H:%M:%S"))
    root = logging.getLogger(LOGGER_NAME)
    root.handlers[:] = [handler]
    root.setLevel(level)
    root.propagate = False
    # The Azure SDK is very chatty at INFO.
    logging.getLogger("azure").setLevel(logging.WARNING)


def setup_tracing(appinsights_connection_string: str | None, console: bool, instrument_agents: bool = False) -> str:
    """Configure OpenTelemetry. Returns a short description of what was enabled.

    With an Application Insights connection string, spans go to Azure Monitor. When the App Insights
    resource is connected to the Foundry project, the same traces appear in the portal under Tracing.
    `instrument_agents` adds the azure-ai-agents instrumentation (GenAI spans for every agent run,
    message and tool call, following the OpenTelemetry GenAI semantic conventions).
    """
    import os

    if _otel_trace is None:
        return "disabled (opentelemetry not installed)"
    if appinsights_connection_string:
        try:
            from azure.monitor.opentelemetry import configure_azure_monitor
        except ImportError:
            logging.getLogger(LOGGER_NAME).warning("install azure-monitor-opentelemetry to send traces to Application Insights")
        else:
            os.environ.setdefault("OTEL_SERVICE_NAME", "claims-triage-assistant")
            configure_azure_monitor(connection_string=appinsights_connection_string)
            from azure.core.settings import settings as azure_settings

            azure_settings.tracing_implementation = "opentelemetry"  # trace Azure SDK HTTP calls too
            detail = "Azure Monitor / Application Insights"
            if instrument_agents:
                try:
                    from azure.ai.agents.telemetry import AIAgentsInstrumentor

                    record = os.getenv("AZURE_TRACING_GEN_AI_CONTENT_RECORDING_ENABLED", "true").lower() == "true"
                    AIAgentsInstrumentor().instrument(enable_content_recording=record)
                    detail += f" + Agents SDK instrumentation (content recording={'on' if record else 'off'})"
                except Exception as exc:  # noqa: BLE001
                    logging.getLogger(LOGGER_NAME).warning("agents instrumentation unavailable: %s", exc)
            return detail
    if console:
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import ConsoleSpanExporter, SimpleSpanProcessor

        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter()))
        _otel_trace.set_tracer_provider(provider)
        return "OpenTelemetry console exporter"
    return "log-only (set OTEL_CONSOLE=true or connect Application Insights for spans)"


def flush_tracing() -> None:
    """Export buffered spans before the process exits."""
    if _otel_trace is None:
        return
    provider = _otel_trace.get_tracer_provider()
    if hasattr(provider, "force_flush"):
        provider.force_flush()


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(f"{LOGGER_NAME}.{name}")


@contextmanager
def span(name: str, **attributes: Any) -> Iterator[None]:
    """An OpenTelemetry span when tracing is available, a no-op otherwise."""
    if _otel_trace is None:
        yield
        return
    with _otel_trace.get_tracer(LOGGER_NAME).start_as_current_span(name) as s:
        for key, value in attributes.items():
            if value is not None:
                s.set_attribute(key, value if isinstance(value, (str, int, float, bool)) else json.dumps(value, default=str))
        yield


class AuditTrail:
    """Ordered record of everything that happened in one session, saved as JSON."""

    def __init__(self, runs_dir: Path, session_id: str | None = None):
        self.session_id = session_id or datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        self.runs_dir = runs_dir
        self.events: list[dict[str, Any]] = []
        self._log = get_logger("audit")

    def record(self, kind: str, **data: Any) -> None:
        event = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "kind": kind, **data}
        self.events.append(event)

    def of_kind(self, kind: str) -> list[dict[str, Any]]:
        return [e for e in self.events if e["kind"] == kind]

    def save(self) -> Path:
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        path = self.runs_dir / f"{self.session_id}.json"
        path.write_text(json.dumps({"session_id": self.session_id, "events": self.events}, indent=2, default=str), encoding="utf-8")
        self._log.info("audit trail saved to %s", path)
        return path
