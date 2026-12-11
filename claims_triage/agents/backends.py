"""Agent backends.

FoundryBackend: real Azure AI Foundry Agent Service (azure-ai-agents SDK). Agents, function tools
  and the file-search vector store are all created in code; tool calls are executed locally through
  ToolExecutor in a manual run loop, which gives us per-call logging, timeouts and error handling.
MockBackend: the same interface with deterministic "LLM" handlers (agents/mock_llm.py). It is used
  when no Foundry project/quota is available; tools, memory, knowledge and routine are identical.
"""
from __future__ import annotations

import json
import time
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from ..config import Settings
from ..observability import get_logger, span
from ..tools import TOOLS, ToolExecutor, tools_for_agent
from .specs import ALL_AGENTS, AgentSpec

log = get_logger("backend")


class AgentTimeoutError(Exception):
    pass


class AgentRunError(Exception):
    pass


@dataclass
class AgentRunResult:
    agent: str
    text: str
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    run_id: str | None = None


class AgentBackend(ABC):
    mode = "abstract"

    def __init__(self, executor: ToolExecutor):
        self.executor = executor

    @abstractmethod
    def setup(self, specs: tuple[AgentSpec, ...] = ALL_AGENTS) -> None: ...

    @abstractmethod
    def new_thread(self, agent_key: str) -> str: ...

    @abstractmethod
    def _run(self, agent_key: str, thread_id: str, message: str) -> AgentRunResult: ...

    rate_limit_waits_s = (20, 40, 60)  # Agent Service runs fail fast on 429s; wait out the token-per-minute window

    def run(self, agent_key: str, thread_id: str, message: str) -> AgentRunResult:
        audit = self.executor.ctx.audit
        started = time.perf_counter()
        with span(f"agent.{agent_key}", mode=self.mode, thread_id=thread_id):
            log.info("agent %-10s <- %s", agent_key, message.splitlines()[0][:110])
            for attempt, wait in enumerate((*self.rate_limit_waits_s, None), start=1):
                try:
                    result = self._run(agent_key, thread_id, message)
                    break
                except AgentRunError as exc:
                    if wait is None or "rate_limit" not in str(exc):
                        raise
                    log.warning("agent %s hit the model's rate limit (attempt %d); waiting %ss", agent_key, attempt, wait)
                    audit.record("rate_limited", agent=agent_key, attempt=attempt, wait_s=wait)
                    time.sleep(wait)
        ms = round((time.perf_counter() - started) * 1000)
        log.info("agent %-10s -> %d tool call(s), %d chars (%sms)", agent_key, len(result.tool_calls), len(result.text), ms)
        audit.record("agent_run", agent=agent_key, thread_id=thread_id, run_id=result.run_id, mode=self.mode,
                     tools_called=[c["name"] for c in result.tool_calls], ms=ms, reply_preview=result.text[:300])
        return result

    @abstractmethod
    def add_context(self, thread_id: str, text: str) -> None:
        """Append an assistant-side note to a thread (keeps the supervisor's conversation complete)."""

    def close(self) -> None:  # pragma: no cover - overridden where needed
        pass


class FoundryBackend(AgentBackend):
    mode = "foundry"

    def __init__(self, settings: Settings, executor: ToolExecutor):
        super().__init__(executor)
        from azure.ai.agents import AgentsClient
        from azure.identity import DefaultAzureCredential

        self.settings = settings
        self.client = AgentsClient(endpoint=settings.project_endpoint, credential=DefaultAzureCredential())
        self.agent_ids: dict[str, str] = {}
        self._file_ids: list[str] = []
        self._vector_store_id: str | None = None
        self.knowledge_tool_name = "file_search"

    def setup(self, specs: tuple[AgentSpec, ...] = ALL_AGENTS) -> None:
        from azure.ai.agents.models import FunctionDefinition, FunctionToolDefinition

        knowledge_tool = self._knowledge_tool() if any(s.file_search for s in specs) else None

        for spec in specs:
            tools: list[Any] = [
                FunctionToolDefinition(function=FunctionDefinition(name=t.name, description=t.description, parameters=t.parameters))
                for t in tools_for_agent(spec.key)
            ]
            tool_resources = None
            if spec.file_search and knowledge_tool is not None:
                tools += knowledge_tool.definitions
                tool_resources = knowledge_tool.resources
            model = self.settings.model_for(spec.key)
            agent = self.client.create_agent(
                model=model,
                name=spec.name,
                instructions=spec.instructions,
                tools=tools,
                tool_resources=tool_resources,
                temperature=0.1,
                metadata={"app": "claims-triage", "role": spec.key, "model": model},
            )
            self.agent_ids[spec.key] = agent.id
            log.info("created Foundry agent %-26s model=%s id=%s tools=%s", spec.name, model, agent.id,
                     [t.name for t in tools_for_agent(spec.key)] + ([self.knowledge_tool_name] if spec.file_search else []))

    def _knowledge_tool(self) -> Any:
        """Grounding tool for the Anomaly agent.

        azure_ai_search: AzureAISearchTool over the 'claims-knowledge' index, through the project's
                         Azure AI Search connection (vector / hybrid query, vectorised by the index).
        file_search:     upload knowledge/*.md to an Agent Service vector store.
        """
        from azure.ai.agents.models import (AzureAISearchQueryType, AzureAISearchTool, FilePurpose,
                                            FileSearchTool)

        s = self.settings
        if s.knowledge_backend == "azure_ai_search":
            connection_id = s.search_connection_id
            if not connection_id:
                from ..azure_clients import project_client

                connection_id = project_client(s).connections.get(s.search_connection_name).id
            self.knowledge_tool_name = f"azure_ai_search({s.search_knowledge_index}, {s.search_query_type})"
            log.info("knowledge: Azure AI Search tool, connection=%s index=%s query_type=%s",
                     s.search_connection_name, s.search_knowledge_index, s.search_query_type)
            return AzureAISearchTool(index_connection_id=connection_id, index_name=s.search_knowledge_index,
                                     query_type=AzureAISearchQueryType(s.search_query_type), top_k=4)

        for path in sorted(s.knowledge_dir.glob("*.md")):
            uploaded = self.client.files.upload_and_poll(file_path=str(path), purpose=FilePurpose.AGENTS)
            self._file_ids.append(uploaded.id)
            log.info("uploaded knowledge file %s -> %s", path.name, uploaded.id)
        store = self.client.vector_stores.create_and_poll(file_ids=self._file_ids, name="claims-underwriting-kb")
        self._vector_store_id = store.id
        self.knowledge_tool_name = "file_search"
        log.info("knowledge: file_search vector store %s (%d files)", store.id, len(self._file_ids))
        return FileSearchTool(vector_store_ids=[store.id])

    def new_thread(self, agent_key: str) -> str:
        return self.client.threads.create(metadata={"agent": agent_key}).id

    def add_context(self, thread_id: str, text: str) -> None:
        from azure.ai.agents.models import MessageRole

        self.client.messages.create(thread_id=thread_id, role=MessageRole.AGENT, content=text)

    def _run(self, agent_key: str, thread_id: str, message: str) -> AgentRunResult:
        from azure.ai.agents.models import (ListSortOrder, MessageRole, RequiredFunctionToolCall,
                                            SubmitToolOutputsAction, ToolOutput)

        self.client.messages.create(thread_id=thread_id, role=MessageRole.USER, content=message)
        run = self.client.runs.create(thread_id=thread_id, agent_id=self.agent_ids[agent_key])
        deadline = time.monotonic() + self.settings.run_timeout_s
        calls: list[dict[str, Any]] = []
        while run.status in ("queued", "in_progress", "requires_action", "cancelling"):
            if time.monotonic() > deadline:
                try:
                    self.client.runs.cancel(thread_id=thread_id, run_id=run.id)
                finally:
                    raise AgentTimeoutError(f"{agent_key} run {run.id} exceeded {self.settings.run_timeout_s}s")
            if run.status == "requires_action" and isinstance(run.required_action, SubmitToolOutputsAction):
                outputs = []
                for call in run.required_action.submit_tool_outputs.tool_calls:
                    if isinstance(call, RequiredFunctionToolCall):
                        result = self.executor.execute(call.function.name, call.function.arguments, agent=agent_key)
                        calls.append({"name": call.function.name, "arguments": call.function.arguments, "ok": "error" not in result})
                        outputs.append(ToolOutput(tool_call_id=call.id, output=json.dumps(result, default=str)))
                run = self.client.runs.submit_tool_outputs(thread_id=thread_id, run_id=run.id, tool_outputs=outputs)
                continue
            time.sleep(0.8)
            run = self.client.runs.get(thread_id=thread_id, run_id=run.id)

        if run.status != "completed":
            raise AgentRunError(f"{agent_key} run {run.id} ended with status {run.status}: {run.last_error}")
        calls += self._hosted_tool_calls(thread_id, run.id, agent_key)
        text = ""
        for msg in self.client.messages.list(thread_id=thread_id, order=ListSortOrder.DESCENDING):
            if msg.role == MessageRole.AGENT and msg.run_id == run.id and msg.text_messages:
                text = "\n".join(t.text.value for t in msg.text_messages)
                break
        return AgentRunResult(agent=agent_key, text=text, tool_calls=calls, run_id=run.id)

    def _hosted_tool_calls(self, thread_id: str, run_id: str, agent_key: str) -> list[dict[str, Any]]:
        """Server-side tool calls (Azure AI Search / file search) never reach requires_action; read them from run steps."""
        hosted: list[dict[str, Any]] = []
        try:
            for step in self.client.run_steps.list(thread_id=thread_id, run_id=run_id):
                for call in getattr(step.step_details, "tool_calls", None) or []:
                    data = call.as_dict()
                    kind = data.get("type")
                    if kind in ("azure_ai_search", "file_search"):
                        detail = data.get(kind) or {}
                        query = str(detail.get("input", ""))[:120] if isinstance(detail, dict) else ""
                        log.info("tool %-22s agent=%-10s (hosted) %s", kind, agent_key, query)
                        self.executor.ctx.audit.record("tool_call", tool=kind, agent=agent_key, arguments=query, ok=True, hosted=True)
                        hosted.append({"name": kind, "arguments": query, "ok": True})
        except Exception as exc:  # noqa: BLE001 - observability only
            log.debug("could not read run steps: %s", exc)
        return hosted

    def close(self) -> None:
        if not self.settings.cleanup_agents:
            log.info("leaving Foundry agents in place (CLEANUP_AGENTS=false): %s", self.agent_ids)
            return
        for key, agent_id in self.agent_ids.items():
            try:
                self.client.delete_agent(agent_id)
            except Exception as exc:  # noqa: BLE001
                log.warning("could not delete agent %s: %s", key, exc)
        if self._vector_store_id:
            try:
                self.client.vector_stores.delete(self._vector_store_id)
            except Exception as exc:  # noqa: BLE001
                log.warning("could not delete vector store: %s", exc)
        for file_id in self._file_ids:
            try:
                self.client.files.delete(file_id)
            except Exception as exc:  # noqa: BLE001
                log.warning("could not delete file %s: %s", file_id, exc)
        self.client.close()
        log.info("Foundry agents, vector store and files cleaned up")


class MockBackend(AgentBackend):
    """Stands in for the Foundry service. Threads keep full message history (short-term memory)."""

    mode = "mock"

    def __init__(self, executor: ToolExecutor, inject_timeouts: set[str] | None = None, settings: Settings | None = None):
        super().__init__(executor)
        self.settings = settings
        self.threads: dict[str, list[dict[str, str]]] = {}
        self._timeouts = set(inject_timeouts or ())  # agent keys whose next run times out once

    def setup(self, specs: tuple[AgentSpec, ...] = ALL_AGENTS) -> None:
        for spec in specs:
            names = [t.name for t in tools_for_agent(spec.key)] + ([f"knowledge_search({self.executor.ctx.kb.backend})"] if spec.file_search else [])
            model = self.settings.model_for(spec.key) if self.settings else "-"
            log.info("mock agent %-26s model=%s (not called) tools=%s", spec.name, model, names)
        assert all(t.agents for t in TOOLS.values())

    def new_thread(self, agent_key: str) -> str:
        thread_id = f"thread_mock_{agent_key}_{uuid.uuid4().hex[:8]}"
        self.threads[thread_id] = []
        return thread_id

    def add_context(self, thread_id: str, text: str) -> None:
        self.threads.setdefault(thread_id, []).append({"role": "assistant", "content": text})

    def _run(self, agent_key: str, thread_id: str, message: str) -> AgentRunResult:
        from . import mock_llm

        if agent_key in self._timeouts:
            self._timeouts.discard(agent_key)
            raise AgentTimeoutError(f"{agent_key} run timed out (injected fault)")
        history = self.threads.setdefault(thread_id, [])
        calls: list[dict[str, Any]] = []

        def call_tool(name: str, **args: Any) -> dict[str, Any]:
            result = self.executor.execute(name, args, agent=agent_key)
            calls.append({"name": name, "arguments": args, "ok": "error" not in result})
            return result

        text = mock_llm.HANDLERS[agent_key](message, history, call_tool, self.executor.ctx)
        history.append({"role": "user", "content": message})
        history.append({"role": "assistant", "content": text})
        return AgentRunResult(agent=agent_key, text=text, tool_calls=calls, run_id=f"run_mock_{uuid.uuid4().hex[:8]}")
