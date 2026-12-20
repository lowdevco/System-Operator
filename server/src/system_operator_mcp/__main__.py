"""CLI and stdio MCP entrypoint for system-operator-mcp."""

from __future__ import annotations

import argparse
import json
import sys


def main(argv: list[str] | None = None) -> None:
    """Run the stdio MCP server or diagnostic subcommands."""
    parser = argparse.ArgumentParser(
        prog="system-operator-mcp",
        description="Local stdio MCP server for safe, background-first system and desktop automation.",
    )
    parser.add_argument(
        "command",
        nargs="?",
        default="mcp",
        choices=["mcp", "doctor"],
        help="Run the stdio MCP server ('mcp', default) or print diagnostics ('doctor').",
    )
    args = parser.parse_args(argv)

    if sys.platform == "win32" and not hasattr(sys, "coinit_flags"):
        sys.coinit_flags = 0  # Initialize comtypes in the UI Automation multithreaded apartment.

    if args.command == "doctor":
        from .backends import get_default_backend, health_report
        from .safety import SafetyGuard

        safety = SafetyGuard()
        report = health_report(get_default_backend(safety), safety)
        print(json.dumps(report, indent=2))
        raise SystemExit(0 if report.get("ok") else 1)

    from .server import create_server

    mcp, _ = create_server()
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main(sys.argv[1:])
