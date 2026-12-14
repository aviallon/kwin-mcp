"""Command-line interface for scripted kwin-mcp scenarios.

Exposed as ``kwin-mcp scenario ...`` and ``kwin-mcp-cli scenario ...``:

    kwin-mcp scenario run examples/scenarios/calculator.toml --artifacts out
    kwin-mcp scenario validate examples/scenarios/calculator.toml
    kwin-mcp scenario actions
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import TYPE_CHECKING, Any

from kwin_mcp.scenario import (
    ScenarioExecutionError,
    ScenarioValidationError,
    format_actions,
    run_scenario,
    validate_scenario,
)

if TYPE_CHECKING:
    from collections.abc import Sequence


def _parse_vars(entries: list[str] | None, parser: argparse.ArgumentParser) -> dict[str, str]:
    variables: dict[str, str] = {}
    for entry in entries or []:
        if "=" not in entry:
            parser.error(f"--var expects KEY=VALUE, got {entry!r}")
        key, value = entry.split("=", 1)
        if not key:
            parser.error(f"--var expects a non-empty name, got {entry!r}")
        variables[key] = value
    return variables


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kwin-mcp scenario",
        description="Run and validate Playwright-style kwin-mcp scenario files.",
    )
    sub = parser.add_subparsers(dest="command")

    run_parser = sub.add_parser("run", help="Run a scenario file")
    run_parser.add_argument("file", help="Path to a .toml or .json scenario")
    run_parser.add_argument(
        "--artifacts",
        metavar="DIR",
        default=None,
        help="Exact artifacts directory for this run (default: scenario artifacts_dir/runs)",
    )
    run_parser.add_argument(
        "--var",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Override a scenario variable (repeatable)",
    )
    run_parser.add_argument(
        "--report",
        choices=("text", "json"),
        default="text",
        help="Format printed to stdout (report.json and report.txt are always written)",
    )
    run_parser.add_argument(
        "--continue-on-failure",
        action="store_true",
        help="Run remaining main steps after a failure instead of fail-fast",
    )

    validate_parser = sub.add_parser("validate", help="Validate a scenario file without running it")
    validate_parser.add_argument("file", help="Path to a .toml or .json scenario")
    validate_parser.add_argument(
        "--var",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Variables to accept when checking placeholders (repeatable)",
    )

    sub.add_parser("actions", help="List available scenario actions")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    if args_list and args_list[0] == "scenario":
        args_list = args_list[1:]
    parser = _build_parser()
    if not args_list:
        parser.print_help()
        return 2
    args: Any = parser.parse_args(args_list)

    if args.command == "actions":
        print(format_actions())
        return 0

    if args.command == "validate":
        variables = _parse_vars(args.var, parser)
        try:
            scenario = validate_scenario(args.file, variables=variables)
        except ScenarioValidationError as exc:
            print(f"Invalid scenario: {exc}", file=sys.stderr)
            return 2
        print(
            f"Scenario {scenario.name!r} is valid: "
            f"{len(scenario.steps)} step(s), {len(scenario.teardown)} teardown step(s)"
        )
        return 0

    if args.command == "run":
        variables = _parse_vars(args.var, parser)
        try:
            report = run_scenario(
                args.file,
                overrides=variables,
                artifacts_dir=args.artifacts,
                fail_fast=not args.continue_on_failure,
            )
        except ScenarioValidationError as exc:
            print(f"Invalid scenario: {exc}", file=sys.stderr)
            return 2
        except ScenarioExecutionError as exc:
            print(f"Scenario error: {exc}", file=sys.stderr)
            return 1
        if args.report == "json":
            print(json.dumps(report.to_dict(), indent=2))
        else:
            print(report.summary_text())
        return report.exit_code

    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
