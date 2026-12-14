"""End-to-end coverage for the Playwright-style scripted scenario suite."""

from __future__ import annotations

import json
import shutil
import time
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from mcp_harness import running_mcp_server

from kwin_mcp.scenario import run_scenario
from kwin_mcp.scenario_cli import main as scenario_cli_main
from kwin_mcp.session import gpu_render_nodes

if TYPE_CHECKING:
    from kwin_mcp.core import AutomationEngine

REPO_ROOT = Path(__file__).resolve().parents[2]
EXAMPLES_DIR = REPO_ROOT / "examples" / "scenarios"
PROCESS_EXIT_TIMEOUT_SECONDS = 5.0


def _kwin_pids() -> set[int]:
    pids: set[int] = set()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if (entry / "comm").read_text().strip() == "kwin_wayland":
                pids.add(int(entry.name))
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue
    return pids


def _wait_for_process_exit(pid: int) -> None:
    process_path = Path("/proc") / str(pid)
    deadline = time.monotonic() + PROCESS_EXIT_TIMEOUT_SECONDS
    while process_path.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not process_path.exists(), f"process {pid} was not reaped"


def _assert_no_new_kwin(before: set[int]) -> None:
    deadline = time.monotonic() + PROCESS_EXIT_TIMEOUT_SECONDS
    after = _kwin_pids()
    while after - before and time.monotonic() < deadline:
        time.sleep(0.05)
        after = _kwin_pids()
    assert after <= before, f"leaked kwin_wayland processes: {sorted(after - before)}"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_mcp_scenario_validate_and_run(tmp_path: Path) -> None:
    artifacts = tmp_path / "mcp-artifacts"
    before = _kwin_pids()
    async with running_mcp_server() as client:
        tools = await client.session.list_tools()
        names = {tool.name for tool in tools.tools}
        assert {"scenario_run", "scenario_validate"} <= names

        valid = await client.call_text(
            "scenario_validate",
            {"scenario": {"steps": [{"action": "sleep", "ms": 1}]}},
        )
        assert "is valid" in valid

        invalid = await client.call_result(
            "scenario_validate",
            {"scenario": {"steps": [{"action": "no_such_action"}]}},
        )
        assert invalid.isError is True

        summary = await client.call_text(
            "scenario_run",
            {
                "scenario": {
                    "name": "mcp-smoke",
                    "steps": [
                        {"action": "exec", "command": "printf mcp-ok", "save_as": "out"},
                        {"action": "expect_value", "var": "out", "equals": "mcp-ok"},
                        {"action": "expect_exit_code", "equals": 0},
                    ],
                },
                "artifacts_dir": str(artifacts),
            },
        )
    assert "Status: PASSED" in summary, summary
    payload = json.loads((artifacts / "report.json").read_text(encoding="utf-8"))
    assert payload["status"] == "passed"
    assert payload["saved"]["out"] == "mcp-ok"
    assert (artifacts / "report.txt").is_file()
    _assert_no_new_kwin(before)


def test_scenario_flow_runs_in_virtual_session(engine: AutomationEngine, tmp_path: Path) -> None:
    scenario = {
        "name": "calc-flow",
        "description": "click 7 + 3 = 10 and run a session command",
        "session": {
            "width": 1280,
            "height": 800,
            "app": "kcalc",
            "env": {"LC_ALL": "C", "LANG": "C"},
        },
        "steps": [
            {
                "action": "wait_for_window",
                "name": "window",
                "app": "kcalc",
                "title": "KCalc",
                "timeout": 20000,
                "save_as": "window",
            },
            {
                "action": "click",
                "name": "click_seven",
                "element": {"app": "kcalc", "role": "^button$", "name": "^Seven$"},
                "timeout": 20000,
            },
            {
                "action": "click",
                "name": "click_add",
                "element": {"app": "kcalc", "role": "^button$", "name": "^Add$"},
            },
            {
                "action": "click",
                "name": "click_three",
                "element": {"app": "kcalc", "role": "^button$", "name": "^Three$"},
            },
            {
                "action": "click",
                "name": "click_equals",
                "element": {"app": "kcalc", "role": "^button$", "name": "^Equals$"},
            },
            {
                "action": "expect_element",
                "name": "display",
                "app": "kcalc",
                "role": "^text$",
                "text": "^10$",
                "timeout": 10000,
            },
            {"action": "expect_window", "app": "kcalc", "title": "^KCalc$"},
            {"action": "exec", "command": "printf scenario-ok", "save_as": "out"},
            {"action": "expect_value", "var": "out", "equals": "scenario-ok"},
            {"action": "expect_exit_code", "equals": 0},
        ],
    }
    before = _kwin_pids()
    artifacts = tmp_path / "artifacts"
    report = run_scenario(
        scenario,
        engine=engine,
        artifacts_dir=artifacts,
        trace=False,
    )
    assert report.ok, report.summary_text()
    assert report.status == "passed"
    assert report.error is None
    assert len(report.steps) == 10
    assert all(step.status == "passed" for step in report.steps)
    assert report.saved["window"] == "KCalc"
    assert report.saved["out"] == "scenario-ok"
    payload = json.loads((artifacts / "report.json").read_text(encoding="utf-8"))
    assert payload["status"] == "passed"
    assert payload["saved"]["out"] == "scenario-ok"
    assert (artifacts / "report.txt").is_file()
    assert not engine.has_active_session
    app_pid = int(report.saved["window.pid"])
    _wait_for_process_exit(app_pid)
    _assert_no_new_kwin(before)


def test_example_focus_typing_scenario_runs(engine: AutomationEngine, tmp_path: Path) -> None:
    if shutil.which("kwrite") is None:
        pytest.skip("kwrite is not installed")
    scenario_path = EXAMPLES_DIR / "focus-typing.toml"
    artifacts = tmp_path / "focus"
    report = run_scenario(
        scenario_path,
        engine=engine,
        artifacts_dir=artifacts,
        trace=False,
    )
    assert report.ok, report.summary_text()
    payload = json.loads((artifacts / "report.json").read_text(encoding="utf-8"))
    assert payload["scenario"]["name"] == "focus-typing"
    assert "hello kwin scenario" in payload["saved"]["windows"]
    assert not engine.has_active_session


@pytest.mark.skipif(
    not gpu_render_nodes(),
    reason="screenshot step requires hardware GL compositing (GPU render node)",
)
def test_example_calculator_scenario_runs_with_screenshot(
    engine: AutomationEngine, tmp_path: Path
) -> None:
    scenario_path = EXAMPLES_DIR / "calculator.toml"
    artifacts = tmp_path / "calculator"
    report = run_scenario(
        scenario_path,
        engine=engine,
        artifacts_dir=artifacts,
        trace=False,
    )
    assert report.ok, report.summary_text()
    screenshot = artifacts / "08_display.png"
    assert screenshot.is_file(), sorted(path.name for path in artifacts.iterdir())
    assert screenshot.stat().st_size > 1_000
    payload = json.loads((artifacts / "report.json").read_text(encoding="utf-8"))
    assert payload["status"] == "passed"
    assert payload["steps"][-1]["action"] == "screenshot"
    assert not engine.has_active_session


def test_scenario_cli_run_validate_and_actions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    scenario_path = tmp_path / "cli.toml"
    scenario_path.write_text(
        'name = "cli-smoke"\n'
        "[session]\n"
        "width = 1280\n"
        "height = 800\n"
        "[[steps]]\n"
        'action = "exec"\n'
        'command = "printf cli-ok"\n'
        'save_as = "out"\n'
        "[[steps]]\n"
        'action = "expect_value"\n'
        'var = "out"\n'
        'equals = "cli-ok"\n',
        encoding="utf-8",
    )
    artifacts = tmp_path / "cli-artifacts"
    before = _kwin_pids()

    assert scenario_cli_main(["scenario", "validate", str(scenario_path)]) == 0
    assert "is valid" in capsys.readouterr().out

    assert scenario_cli_main(["scenario", "actions"]) == 0
    actions = capsys.readouterr().out
    assert "wait_for_window" in actions
    assert "expect_element" in actions

    assert (
        scenario_cli_main(
            [
                "scenario",
                "run",
                str(scenario_path),
                "--artifacts",
                str(artifacts),
                "--report",
                "json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "passed"
    assert payload["saved"]["out"] == "cli-ok"
    assert (artifacts / "report.json").is_file()
    _assert_no_new_kwin(before)

    invalid_path = tmp_path / "invalid.toml"
    invalid_path.write_text('[[steps]]\naction = "nope"\n', encoding="utf-8")
    assert scenario_cli_main(["scenario", "validate", str(invalid_path)]) == 2
    captured = capsys.readouterr()
    assert "unknown action 'nope'" in captured.err
    assert scenario_cli_main(["scenario", "run", str(invalid_path)]) == 2
    capsys.readouterr()


def test_scenario_cli_run_continue_on_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    scenario_path = tmp_path / "continue.toml"
    scenario_path.write_text(
        'name = "continue-flow"\n'
        "[session]\n"
        "width = 1280\n"
        "height = 800\n"
        "[[steps]]\n"
        'name = "fails"\n'
        'action = "expect_text"\n'
        'text = "never-appears"\n'
        "timeout = 120\n"
        "[[steps]]\n"
        'action = "exec"\n'
        'command = "printf after"\n'
        'save_as = "after"\n',
        encoding="utf-8",
    )
    artifacts = tmp_path / "continue-artifacts"
    assert (
        scenario_cli_main(
            [
                "scenario",
                "run",
                str(scenario_path),
                "--artifacts",
                str(artifacts),
                "--continue-on-failure",
            ]
        )
        == 1
    )
    output = capsys.readouterr().out
    assert "Status: FAILED" in output
    payload = json.loads((artifacts / "report.json").read_text(encoding="utf-8"))
    assert [step["status"] for step in payload["steps"]] == ["failed", "passed"]
    assert payload["saved"]["after"] == "after"
