"""CLI entry point.

  python -m claims_triage.main                          interactive multi-turn session
  python -m claims_triage.main --batch data/claims.json --auto-approve
  python -m claims_triage.main --ask "triage this batch" --ask "why was C2031 flagged?" --auto-approve
"""
from __future__ import annotations

import argparse
import sys

from .config import load_settings
from .observability import flush_tracing, get_logger, setup_logging, setup_tracing
from .orchestration.approvals import AutoApprover, ConsoleApprover
from .orchestration.assistant import ClaimsAssistant

BANNER = """Claims Triage Assistant  (mode: {mode})
Try: "triage this batch" | "triage data/claims_extended.json" | "why was C2031 flagged?" |
     "and what about it?" | "show history for POL-5521" | "quit"
"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Multi-agent insurance claims triage on Azure AI Foundry")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--mock", action="store_true", help="mock the LLM calls (no Azure needed)")
    mode.add_argument("--foundry", action="store_true", help="use Azure AI Foundry Agent Service (needs PROJECT_ENDPOINT)")
    parser.add_argument("--batch", help="run one triage cycle on this claims file and exit")
    parser.add_argument("--ask", action="append", default=[], help="send these messages in order, then exit (repeatable)")
    parser.add_argument("--auto-approve", action="store_true", help="accept all checkpoints without prompting")
    parser.add_argument("--inject-fault", action="append", default=[], metavar="TOOL", help="make this tool fail once (error-handling demo)")
    parser.add_argument("--inject-timeout", action="append", default=[], metavar="AGENT", help="mock mode: make this agent time out once")
    parser.add_argument("--reset-memory", action="store_true", help="clear long-term memory before starting")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)

    setup_logging(args.log_level)
    log = get_logger("main")
    settings = load_settings(force_mock=True if args.mock else False if args.foundry else None)
    if args.foundry and settings.use_mock_llm:
        log.error("--foundry needs PROJECT_ENDPOINT in .env")
        return 2
    appinsights = settings.appinsights_connection_string
    if not appinsights and not settings.use_mock_llm and settings.foundry_tracing:
        try:  # the Application Insights resource connected to the Foundry project (portal: Tracing)
            from .azure_clients import project_client

            appinsights = project_client(settings).telemetry.get_application_insights_connection_string()
        except Exception as exc:  # noqa: BLE001
            log.warning("no Application Insights connected to the Foundry project (%s); tracing to logs only", exc)
    log.info("tracing: %s", setup_tracing(appinsights, settings.otel_console, instrument_agents=not settings.use_mock_llm))

    approver = AutoApprover() if args.auto_approve else ConsoleApprover()
    assistant = ClaimsAssistant(settings, approver, inject_faults=set(args.inject_fault), inject_timeouts=set(args.inject_timeout))
    if args.reset_memory:
        assistant.ctx.memory.clear()
        log.info("long-term memory cleared")

    try:
        messages = list(args.ask)
        if args.batch:
            messages.insert(0, f"triage {args.batch}")
        if messages:
            for text in messages:
                print(f"\nYOU> {text}\n")
                print(assistant.handle(text))
            return 0
        print(BANNER.format(mode=assistant.backend.mode))
        while True:
            try:
                text = input("\nYOU> ").strip()
            except (EOFError, KeyboardInterrupt):
                break
            if text.lower() in {"quit", "exit", "q"}:
                break
            if text:
                print("\n" + assistant.handle(text))
        return 0
    finally:
        path = assistant.close()
        flush_tracing()
        print(f"\nAudit trail: {path}")


if __name__ == "__main__":
    sys.exit(main())
