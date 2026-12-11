"""Tool registry and executor.

Each tool is a Python function plus an explicit JSON schema. The same schema is registered
with the Foundry agent (FunctionToolDefinition) and used by the mock backend, and every
call, Foundry or mock, runs through ToolExecutor.execute so it is logged, traced, audited
and protected against exceptions.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any, Callable

from ..context import TriageContext
from ..observability import get_logger, span

log = get_logger("tools")


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    func: Callable[..., dict[str, Any]]
    agents: tuple[str, ...]

    def openai_schema(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description, "parameters": self.parameters}


TOOLS: dict[str, ToolSpec] = {}


def tool(name: str, description: str, parameters: dict[str, Any], agents: tuple[str, ...]):
    def register(func: Callable[..., dict[str, Any]]):
        TOOLS[name] = ToolSpec(name, description, parameters, func, agents)
        return func

    return register


def tools_for_agent(agent_name: str) -> list[ToolSpec]:
    return [t for t in TOOLS.values() if agent_name in t.agents]


class ToolError(Exception):
    """A tool could not do its job; the message is returned to the agent."""


class ToolExecutor:
    def __init__(self, ctx: TriageContext, inject_faults: set[str] | None = None):
        self.ctx = ctx
        self._faults = set(inject_faults or ())  # tool names that fail once (demo of error handling)
        self.last_results: dict[str, dict[str, Any]] = {}  # latest successful result per tool

    def execute(self, name: str, arguments: str | dict[str, Any] | None, agent: str = "?") -> dict[str, Any]:
        started = time.perf_counter()
        try:
            args = _parse_arguments(arguments)
        except json.JSONDecodeError as exc:
            return self._fail(name, {}, agent, f"arguments are not valid JSON: {exc}", started)
        spec = TOOLS.get(name)
        if spec is None:
            return self._fail(name, args, agent, f"unknown tool '{name}'", started)
        with span(f"tool.{name}", agent=agent, arguments=args):
            try:
                if name in self._faults:
                    self._faults.discard(name)
                    raise ToolError(f"injected fault: {name} backend unavailable (simulated)")
                result = spec.func(self.ctx, **args)
            except TypeError as exc:
                return self._fail(name, args, agent, f"bad arguments: {exc}", started)
            except Exception as exc:  # noqa: BLE001 - the agent gets the error, the cycle survives
                return self._fail(name, args, agent, str(exc), started)
        ms = round((time.perf_counter() - started) * 1000, 1)
        log.info("tool %-22s agent=%-10s args=%s -> ok (%sms)", name, agent, json.dumps(args), ms)
        self.ctx.audit.record("tool_call", tool=name, agent=agent, arguments=args, ok=True, ms=ms, result_summary=_summary(result))
        self.last_results[name] = result
        return result

    def _fail(self, name: str, args: dict[str, Any], agent: str, message: str, started: float) -> dict[str, Any]:
        ms = round((time.perf_counter() - started) * 1000, 1)
        log.warning("tool %-22s agent=%-10s args=%s -> ERROR %s", name, agent, json.dumps(args), message)
        self.ctx.audit.record("tool_call", tool=name, agent=agent, arguments=args, ok=False, ms=ms, error=message)
        return {"error": message, "tool": name}


_UNQUOTED_KEY = re.compile(r'([{,]\s*)([A-Za-z_]\w*)\s*:')


def _parse_arguments(arguments: str | dict[str, Any] | None) -> dict[str, Any]:
    """Parse tool-call arguments. Small models (e.g. gpt-4.1-nano) sometimes emit JavaScript-style
    objects with unquoted keys ({ intent: "x" }); that one known malformation is repaired and logged."""
    if not isinstance(arguments, str):
        return dict(arguments or {})
    try:
        return json.loads(arguments)
    except json.JSONDecodeError:
        repaired = _UNQUOTED_KEY.sub(r'\1"\2":', arguments)
        args = json.loads(repaired)  # still invalid -> JSONDecodeError -> reported to the agent
        log.warning("repaired non-JSON tool arguments %r", arguments[:120])
        return args


def _summary(result: dict[str, Any]) -> Any:
    keys = ("status", "action", "covered", "flags", "valid_count", "invalid_count", "intent", "count")
    return {k: result[k] for k in keys if k in result} or list(result)[:6]
