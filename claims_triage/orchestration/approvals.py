"""Human-in-the-loop gates. The routine pauses at each checkpoint and asks an Approver."""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

ACTIONS = ("auto_approve", "route_to_investigator", "request_documentation")


class Approver(ABC):
    name = "approver"

    @abstractmethod
    def confirm_validation(self, invalid: list[dict[str, Any]], valid_count: int) -> bool:
        """Checkpoint 1: continue with invalid claims routed to request_documentation?"""

    @abstractmethod
    def review_decisions(self, decisions: list[dict[str, Any]]) -> dict[str, str]:
        """Checkpoint 2: returns {claim_key: overridden_action}. Empty dict = accept all."""


class AutoApprover(Approver):
    """Accepts everything (for --auto-approve demos and tests). Overrides can be scripted."""

    name = "auto"

    def __init__(self, overrides: dict[str, str] | None = None, abort_on_validation: bool = False):
        self.overrides = overrides or {}
        self.abort_on_validation = abort_on_validation

    def confirm_validation(self, invalid: list[dict[str, Any]], valid_count: int) -> bool:
        return not self.abort_on_validation

    def review_decisions(self, decisions: list[dict[str, Any]]) -> dict[str, str]:
        return dict(self.overrides)


class ConsoleApprover(Approver):
    name = "human"

    def confirm_validation(self, invalid: list[dict[str, Any]], valid_count: int) -> bool:
        print(f"\n=== CHECKPOINT 1: intake validation ===\n{valid_count} valid claim(s); {len(invalid)} failed validation:")
        for item in invalid:
            print(f"  {item['key']:<10} " + "; ".join(i["code"] for i in item["issues"]))
        print("Failed claims will be marked 'request_documentation' and still get a coverage check for context.")
        return _ask("Continue the triage cycle? [Y/n] ", default="y") in {"y", "yes"}

    def review_decisions(self, decisions: list[dict[str, Any]]) -> dict[str, str]:
        print("\n=== CHECKPOINT 2: adjuster review of recommendations ===")
        for d in decisions:
            print(f"  {d['key']:<10} {d['action']:<24} rules: {', '.join(d['rule_ids']) or '-'}")
        print("Press Enter to accept all, or type overrides like:  C-2031=auto_approve, C-2034=route_to_investigator")
        while True:
            raw = _ask("> ", default="")
            overrides: dict[str, str] = {}
            if not raw:
                return overrides
            try:
                for part in raw.split(","):
                    key, action = (p.strip() for p in part.split("="))
                    if action not in ACTIONS:
                        raise ValueError(f"unknown action '{action}' (use one of {', '.join(ACTIONS)})")
                    overrides[key.upper()] = action
                return overrides
            except ValueError as exc:
                print(f"  could not read that: {exc}")


def _ask(prompt: str, default: str) -> str:
    try:
        return (input(prompt).strip() or default).lower() if default else input(prompt).strip()
    except EOFError:
        return default
