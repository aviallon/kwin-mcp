"""Unit tests for the scenario runner using a fake AutomationEngine."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, cast

from PIL import Image

from kwin_mcp.core import ExecResult
from kwin_mcp.scenario import run_scenario

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


def _window(
    *,
    app: str = "org.kde.app",
    caption: str = "App",
    pid: int = 1234,
    active: bool = True,
    client: dict[str, int] | None = None,
    frame: dict[str, int] | None = None,
) -> dict[str, object]:
    return {
        "app": app,
        "caption": caption,
        "pid": pid,
        "active": active,
        "client": client or {"x": 100, "y": 50, "width": 640, "height": 480},
        "frame": frame or {"x": 100, "y": 14, "width": 640, "height": 516},
    }


def _element(
    *,
    app_name: str = "kcalc",
    role: str = "button",
    name: str = "Two",
    description: str = "",
    text: str = "",
    states: list[str] | None = None,
    x: int = 10,
    y: int = 20,
    width: int = 30,
    height: int = 10,
) -> dict[str, object]:
    return {
        "app_name": app_name,
        "role": role,
        "name": name,
        "description": description,
        "text": text,
        "states": states or ["enabled", "visible", "showing"],
        "x": x,
        "y": y,
        "width": width,
        "height": height,
        "actions": ["Press"],
        "value": None,
        "value_max": None,
        "children_count": 0,
        "depth": 1,
    }


class FakeEngine:
    """Duck-typed AutomationEngine for scenario runner unit tests."""

    def __init__(self, *, screen_size: tuple[int, int] = (64, 64)) -> None:
        self.active = False
        self.compositing = "gl2"
        self.screen_size = screen_size
        self.windows: list[dict[str, object]] = []
        self.elements: list[dict[str, object]] = []
        self.hide_element_attempts = 0
        self.hide_window_attempts = 0
        self.element_polls = 0
        self.exec_results: dict[str, ExecResult] = {}
        self.interrupt_commands: set[str] = set()
        self.capture_colors: list[tuple[int, int, int]] = []
        self.frame_color = (0, 0, 0)
        self.exec_commands: list[str] = []
        self.exec_timeouts: list[int] = []
        self.session_start_calls: list[dict[str, object]] = []
        self.session_stop_calls = 0
        self.click_calls: list[tuple[int, int, bool]] = []
        self.move_calls: list[tuple[int, int]] = []
        self.drag_calls: list[dict[str, object]] = []
        self.keyboard_keys: list[str] = []
        self.keyboard_typed: list[str] = []
        self.keyboard_key_down_calls: list[tuple[str, int]] = []
        self.focus_calls: list[tuple[str, str]] = []
        self.resize_calls: list[dict[str, object]] = []
        self.close_calls: list[tuple[str, str]] = []
        self.capture_calls: list[Path] = []

    # ── Session ──────────────────────────────────────────────────────────

    @property
    def has_active_session(self) -> bool:
        return self.active

    @property
    def compositing_type(self) -> str:
        return self.compositing

    def session_start(self, **kwargs: object) -> str:
        self.session_start_calls.append(kwargs)
        self.active = True
        return "Session started. Wayland socket: fake-wayland\nScreen: 64x64"

    def session_stop(self) -> str:
        self.session_stop_calls += 1
        if not self.active:
            return "No session running."
        self.active = False
        return "Session stopped."

    # ── Queries ──────────────────────────────────────────────────────────

    def query_windows(self, app_name: str = "", title: str = "") -> list[dict[str, object]]:
        if self.hide_window_attempts > 0:
            self.hide_window_attempts -= 1
            return []
        result = []
        for window in self.windows:
            app = str(window["app"]).lower()
            caption = str(window["caption"]).lower()
            if app_name and app_name.lower() not in app and app_name.lower() not in caption:
                continue
            if title and title.lower() not in caption:
                continue
            result.append(window)
        return result

    def query_elements(
        self, query: str = "", app_name: str = "", states: list[str] | None = None
    ) -> list[dict[str, object]]:
        self.element_polls += 1
        if self.hide_element_attempts > 0:
            self.hide_element_attempts -= 1
            return []
        result = []
        for element in self.elements:
            if app_name and app_name.lower() not in str(element["app_name"]).lower():
                continue
            states_value = cast("list[str]", element["states"])
            if states and not set(states) <= set(states_value):
                continue
            result.append(element)
        return result

    # ── Windows ──────────────────────────────────────────────────────────

    def focus_window(self, app_name: str, title: str = "") -> str:
        self.focus_calls.append((app_name, title))
        app_lower = app_name.lower()
        title_lower = title.lower()
        for window in self.windows:
            app = str(window["app"]).lower()
            caption = str(window["caption"]).lower()
            if (not app_lower or app_lower in app or app_lower in caption) and (
                not title_lower or title_lower in caption
            ):
                for other in self.windows:
                    other["active"] = False
                window["active"] = True
                return f"Focused: {window['app']} {window['caption']}"
        return f"No window matches '{app_name}'."

    def window_move_resize(
        self,
        app_name: str,
        x: int | None = None,
        y: int | None = None,
        width: int | None = None,
        height: int | None = None,
        title: str = "",
    ) -> str:
        self.resize_calls.append(
            {"app_name": app_name, "x": x, "y": y, "width": width, "height": height, "title": title}
        )
        for window in self.windows:
            if app_name.lower() in str(window["app"]).lower() and (
                not title or title.lower() in str(window["caption"]).lower()
            ):
                return f"Moved/resized: {window['app']} {window['caption']}"
        return f"No window matches '{app_name}'."

    def window_close(self, app_name: str, title: str = "") -> str:
        self.close_calls.append((app_name, title))
        for index, window in enumerate(self.windows):
            if app_name.lower() in str(window["app"]).lower() and (
                not title or title.lower() in str(window["caption"]).lower()
            ):
                self.windows.pop(index)
                return f"Closed: {window['app']} {window['caption']}"
        return f"No window matches '{app_name}'."

    def window_list(self, app_name: str = "", title: str = "") -> str:
        windows = self.query_windows(app_name=app_name, title=title)
        if not windows:
            return "No windows found."
        return "Windows (1):\n" + "\n".join(
            f'- {window["app"]} "{window["caption"]}"' for window in windows
        )

    def window_geometry(self, app_name: str = "") -> str:
        windows = self.query_windows(app_name=app_name)
        if not windows:
            return "No windows found."
        return f"Windows ({len(windows)}):"

    # ── Screenshots ──────────────────────────────────────────────────────

    def capture_screenshot(
        self,
        include_cursor: bool = False,
        region: list[int] | None = None,
        window: str = "",
        destination: Path | None = None,
    ) -> Path:
        _ = include_cursor, window
        if destination is None:
            msg = "fake engine requires a destination"
            raise RuntimeError(msg)
        destination.parent.mkdir(parents=True, exist_ok=True)
        color = self.capture_colors.pop(0) if self.capture_colors else self.frame_color
        size = (int(region[2]), int(region[3])) if region is not None else self.screen_size
        Image.new("RGB", size, color).save(destination, "PNG")
        self.capture_calls.append(destination)
        return destination

    # ── Commands ─────────────────────────────────────────────────────────

    def run_in_session(
        self,
        command: str,
        env: dict[str, str] | None = None,
        timeout_ms: int = 30000,
    ) -> ExecResult:
        _ = env
        self.exec_commands.append(command)
        self.exec_timeouts.append(timeout_ms)
        if command in self.interrupt_commands:
            raise KeyboardInterrupt
        if command in self.exec_results:
            result = self.exec_results[command]
            return ExecResult(
                exit_code=result.exit_code,
                stdout=result.stdout,
                stderr=result.stderr,
                timed_out=result.timed_out,
            )
        return ExecResult(exit_code=0, stdout=f"{command}\n", stderr="", timed_out=False)

    def launch_app(self, command: str, env: dict[str, str] | None = None) -> str:
        _ = env
        return f"App launched: {command} (PID=4321)\nApp log: /fake/log"

    # ── Input ────────────────────────────────────────────────────────────

    def mouse_click(
        self,
        x: int,
        y: int,
        button: str = "left",
        double: bool = False,
        triple: bool = False,
        modifiers: list[str] | None = None,
        hold_ms: int = 0,
    ) -> str:
        _ = button, triple, modifiers, hold_ms
        self.click_calls.append((x, y, double))
        return f"Clicked left at ({x}, {y})"

    def mouse_move(self, x: int, y: int) -> str:
        self.move_calls.append((x, y))
        return f"Mouse moved to ({x}, {y})"

    def mouse_button_down(self, x: int, y: int, button: str = "left") -> str:
        return f"Button {button} pressed at ({x}, {y})"

    def mouse_button_up(self, x: int, y: int, button: str = "left") -> str:
        return f"Button {button} released at ({x}, {y})"

    def mouse_drag(
        self,
        from_x: int,
        from_y: int,
        to_x: int,
        to_y: int,
        button: str = "left",
        modifiers: list[str] | None = None,
        waypoints: list[list[int]] | None = None,
    ) -> str:
        self.drag_calls.append(
            {
                "from": (from_x, from_y),
                "to": (to_x, to_y),
                "button": button,
                "modifiers": modifiers,
                "waypoints": waypoints,
            }
        )
        return f"Dragged from ({from_x}, {from_y}) to ({to_x}, {to_y})"

    def mouse_move_relative(self, dx: int, dy: int, steps: int = 1) -> str:
        return f"Mouse moved relative by ({dx}, {dy})"

    def mouse_scroll(
        self,
        x: int,
        y: int,
        delta: int,
        horizontal: bool = False,
        discrete: bool = False,
        steps: int = 1,
    ) -> str:
        return f"Scrolled by {delta} at ({x}, {y})"

    def keyboard_type(self, text: str) -> str:
        self.keyboard_typed.append(text)
        return f"Typed: {text!r}"

    def keyboard_type_unicode(self, text: str) -> str:
        self.keyboard_typed.append(text)
        return f"Typed unicode: {text!r}"

    def keyboard_key(self, key: str, hold_ms: int = 0) -> str:
        _ = hold_ms
        self.keyboard_keys.append(key)
        return f"Pressed: {key}"

    def keyboard_key_down(self, key: str, hold_ms: int = 0) -> str:
        self.keyboard_key_down_calls.append((key, hold_ms))
        return f"Key down: {key}"

    def keyboard_key_up(self, key: str) -> str:
        return f"Key up: {key}"

    def cursor_position(self) -> str:
        return "Cursor position: (10, 20)"

    def clipboard_set(self, text: str) -> str:
        return f"Clipboard set: {text!r}"

    def clipboard_get(self) -> str:
        return "clipped"

    def touch_tap(self, x: int, y: int, hold_ms: int = 0) -> str:
        return f"Touch tap at ({x}, {y})"

    def touch_swipe(
        self,
        from_x: int,
        from_y: int,
        to_x: int,
        to_y: int,
        duration_ms: int = 300,
    ) -> str:
        return f"Touch swipe from ({from_x}, {from_y}) to ({to_x}, {to_y})"


def _run(
    tmp_path: Path,
    scenario: dict[str, Any],
    engine: FakeEngine | None = None,
    *,
    trace: bool = False,
    fail_fast: bool = True,
    overrides: dict[str, object] | None = None,
) -> tuple[Any, FakeEngine, Path]:
    fake = engine or FakeEngine()
    artifacts = tmp_path / "artifacts"
    report = run_scenario(
        scenario,
        engine=cast("Any", fake),
        artifacts_dir=artifacts,
        fail_fast=fail_fast,
        trace=trace,
        overrides=overrides,
    )
    return report, fake, artifacts


def test_runner_passes_records_outputs_and_writes_reports(tmp_path: Path) -> None:
    engine = FakeEngine()
    engine.exec_results["say"] = ExecResult(0, "hello world\n", "", False)
    scenario = {
        "name": "happy",
        "description": "happy path",
        "vars": {"answer": "5"},
        "session": {"width": 800, "height": 600},
        "steps": [
            {"action": "exec", "command": "say", "save_as": "out"},
            {"action": "expect_exit_code", "equals": 0, "step": "out"},
            {"action": "expect_value", "var": "out", "equals": "hello world"},
            {"action": "expect_value", "var": "out.exit_code", "equals": "0"},
            {"action": "sleep", "ms": 1},
            {"action": "cursor_position", "save_as": "pos"},
            {"action": "expect_value", "var": "pos", "matches": "^[0-9]+,[0-9]+$"},
        ],
    }
    report, engine, artifacts = _run(tmp_path, scenario, engine)

    assert report.ok, report.summary_text()
    assert report.status == "passed"
    assert report.exit_code == 0
    assert [step.status for step in report.steps] == ["passed"] * 7
    assert all(step.duration_ms >= 0 for step in report.steps)
    assert report.saved["out"] == "hello world"
    assert report.saved["out.exit_code"] == "0"
    assert report.saved["pos"] == "10,20"
    assert report.variables == {"answer": "5"}
    assert engine.session_start_calls[0]["screen_width"] == 800
    assert engine.session_start_calls[0]["screen_height"] == 600
    assert engine.session_stop_calls == 1
    assert not engine.active

    payload = json.loads((artifacts / "report.json").read_text(encoding="utf-8"))
    assert payload["status"] == "passed"
    assert payload["scenario"]["name"] == "happy"
    assert len(payload["steps"]) == 7
    assert payload["steps"][0]["action"] == "exec"
    assert payload["saved"]["out"] == "hello world"
    text = (artifacts / "report.txt").read_text(encoding="utf-8")
    assert "Status: PASSED" in text
    assert "Report:" in text


def test_runner_overrides_vars_and_resolves_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KWM_SCENARIO_TEST_ENV", "from-env")
    scenario = {
        "vars": {"expected": "1", "env_value": "${env:KWM_SCENARIO_TEST_ENV}"},
        "steps": [
            {"action": "expect_value", "value": "${expected}", "equals": "2"},
            {"action": "expect_value", "var": "env_value", "equals": "from-env"},
        ],
    }
    report, _, _ = _run(tmp_path, scenario, overrides={"expected": "2"})
    assert report.ok, report.summary_text()
    assert report.variables["expected"] == "2"


def test_missing_env_placeholder_fails_with_report(tmp_path: Path) -> None:
    scenario = {
        "vars": {"value": "${env:KWM_SCENARIO_MISSING_ENV_42}"},
        "steps": [{"action": "sleep", "ms": 1}],
    }
    report, engine, artifacts = _run(tmp_path, scenario)
    assert report.status == "failed"
    assert report.error is not None
    assert "KWM_SCENARIO_MISSING_ENV_42" in str(report.error["message"])
    assert engine.session_stop_calls == 0
    assert (artifacts / "report.json").is_file()


def test_auto_wait_retries_element_and_clicks_global_center(tmp_path: Path) -> None:
    engine = FakeEngine()
    engine.windows = [_window(app="org.kde.kcalc", caption="KCalc", active=True)]
    engine.elements = [_element(app_name="kcalc", role="button", name="Two")]
    engine.hide_element_attempts = 2
    scenario = {
        "steps": [
            {
                "action": "click",
                "element": {"app": "kcalc", "role": "^button$", "name": "^Two$"},
                "save_as": "pos",
                "timeout": 2000,
            }
        ]
    }
    report, engine, _ = _run(tmp_path, scenario, engine)
    assert report.ok, report.summary_text()
    assert engine.element_polls >= 3
    assert engine.click_calls == [(125, 75, False)]
    assert report.saved["pos"] == "125,75"
    assert report.saved["pos.name"] == "Two"


def test_timeout_failure_reports_diagnostics_and_failure_screenshot(tmp_path: Path) -> None:
    engine = FakeEngine()
    scenario = {
        "steps": [
            {
                "action": "click",
                "name": "click_missing",
                "element": {"app": "kcalc", "role": "button", "name": "^Missing$"},
                "timeout": 150,
            },
            {"action": "sleep", "ms": 1},
        ]
    }
    report, engine, artifacts = _run(tmp_path, scenario, engine)
    assert report.status == "failed"
    assert report.exit_code == 1
    assert [step.status for step in report.steps] == ["failed", "skipped"]
    error = report.steps[0].error or ""
    assert "step 1 (click) failed" in error
    assert "timed out" in error
    assert "Missing" in error
    assert "limit 150ms" in error
    assert "last observation" in error
    assert report.error is not None
    assert report.error["step"] == 1
    assert report.error["action"] == "click"
    failure = report.steps[0].failure_screenshot
    assert failure is not None
    assert failure.endswith("failure_01_click_missing.png")
    assert (artifacts / "failure_01_click_missing.png").is_file()
    assert engine.session_stop_calls == 1
    assert not engine.active
    payload = json.loads((artifacts / "report.json").read_text(encoding="utf-8"))
    assert payload["error"]["step"] == 1
    assert payload["steps"][0]["status"] == "failed"
    assert payload["steps"][1]["status"] == "skipped"


def test_fail_fast_skips_later_steps_but_continue_on_failure_runs_them(tmp_path: Path) -> None:
    scenario = {
        "steps": [
            {"action": "expect_text", "text": "never", "timeout": 120, "name": "boom"},
            {"action": "exec", "command": "after", "save_as": "after"},
        ]
    }
    report_fast, engine_fast, _ = _run(tmp_path / "fast", scenario, fail_fast=True)
    assert report_fast.status == "failed"
    assert [step.status for step in report_fast.steps] == ["failed", "skipped"]
    assert "after" not in report_fast.saved
    assert engine_fast.exec_commands == []

    report_slow, engine_slow, _ = _run(tmp_path / "slow", scenario, fail_fast=False)
    assert report_slow.status == "failed"
    assert [step.status for step in report_slow.steps] == ["failed", "passed"]
    assert report_slow.saved["after"] == "after"
    assert engine_slow.exec_commands == ["after"]
    assert engine_slow.session_stop_calls == 1


def test_always_and_teardown_steps_run_after_failure(tmp_path: Path) -> None:
    engine = FakeEngine()
    scenario = {
        "steps": [
            {"action": "expect_element", "role": "dialog", "timeout": 120, "name": "boom"},
            {"action": "exec", "command": "always", "always": True, "save_as": "cleanup"},
        ],
        "teardown": [{"action": "exec", "command": "teardown-cmd", "save_as": "td"}],
    }
    report, engine, _ = _run(tmp_path, scenario, engine)
    assert report.status == "failed"
    assert [step.action for step in report.steps] == [
        "expect_element",
        "exec",
        "exec",
    ]
    assert [step.status for step in report.steps] == ["failed", "passed", "passed"]
    assert engine.exec_commands == ["always", "teardown-cmd"]
    assert report.saved["cleanup"] == "always"
    assert report.saved["td"] == "teardown-cmd"
    assert engine.session_stop_calls == 1
    assert not engine.active


def test_sigint_marks_interrupted_runs_teardown_and_stops_session(tmp_path: Path) -> None:
    engine = FakeEngine()
    engine.interrupt_commands.add("interrupt")
    scenario = {
        "steps": [
            {"action": "exec", "command": "interrupt"},
            {"action": "exec", "command": "after", "always": True},
        ],
        "teardown": [{"action": "exec", "command": "cleanup"}],
    }
    report, engine, artifacts = _run(tmp_path, scenario, engine)
    assert report.status == "interrupted"
    assert report.exit_code == 130
    assert "cleanup" in engine.exec_commands
    assert "after" in engine.exec_commands
    assert engine.session_stop_calls == 1
    assert not engine.active
    assert (artifacts / "report.json").is_file()


def test_key_and_type_auto_wait_for_active_window_and_honour_delay(tmp_path: Path) -> None:
    engine = FakeEngine()
    engine.windows = [_window(app="org.kde.kwrite", caption="KWrite", active=False)]
    scenario = {
        "steps": [
            {"action": "key", "key": "ctrl+n", "app": "kwrite", "timeout": 1000},
            {"action": "type", "text": "abc", "delay_ms": 1, "app": "kwrite"},
        ]
    }
    report, engine, _ = _run(tmp_path, scenario, engine)
    assert report.ok, report.summary_text()
    assert engine.focus_calls
    assert engine.keyboard_keys == ["ctrl+n"]
    assert engine.keyboard_typed == ["a", "b", "c"]
    assert engine.windows[0]["active"] is True


def test_expect_element_metadata_name_is_not_a_selector_pattern(tmp_path: Path) -> None:
    engine = FakeEngine()
    engine.elements = [
        _element(app_name="kcalc", role="text", name="", text="5", x=0, y=0, width=50, height=20)
    ]
    scenario = {
        "steps": [
            {
                "action": "expect_element",
                "name": "expect_display",
                "app": "kcalc",
                "role": "^text$",
                "text": "^5$",
                "timeout": 1000,
                "save_as": "display",
            }
        ]
    }
    report, _, _ = _run(tmp_path, scenario, engine)
    assert report.ok, report.summary_text()
    assert report.saved["display.text"] == "5"


def test_expect_element_absent_and_expect_text_retry(tmp_path: Path) -> None:
    engine = FakeEngine()
    engine.elements = [_element(app_name="kcalc", role="label", name="Ready", states=["visible"])]
    engine.hide_element_attempts = 2
    scenario = {
        "steps": [
            {"action": "expect_element", "role": "dialog", "present": False, "timeout": 200},
            {"action": "expect_text", "app": "kcalc", "text": "^Rea", "timeout": 1000},
        ]
    }
    report, engine, _ = _run(tmp_path, scenario, engine)
    assert report.ok, report.summary_text()
    assert engine.element_polls >= 3


def test_window_actions_focus_resize_close_and_absent_expectation(tmp_path: Path) -> None:
    engine = FakeEngine()
    engine.windows = [_window(app="org.kde.kwrite", caption="Doc — KWrite", active=False)]
    scenario = {
        "steps": [
            {"action": "window_focus", "app": "kwrite", "timeout": 1000, "save_as": "focused"},
            {"action": "expect_window", "app": "kwrite", "title": "^Doc", "timeout": 500},
            {"action": "window_resize", "app": "kwrite", "x": 10, "width": 300, "height": 200},
            {"action": "window_close", "app": "kwrite"},
            {"action": "expect_window", "app": "kwrite", "present": False, "timeout": 500},
        ]
    }
    report, engine, _ = _run(tmp_path, scenario, engine)
    assert report.ok, report.summary_text()
    assert report.saved["focused"] == "Doc — KWrite"
    assert engine.focus_calls == [("org.kde.kwrite", "Doc — KWrite")]
    assert engine.resize_calls[0]["x"] == 10
    assert engine.resize_calls[0]["width"] == 300
    assert engine.close_calls == [("org.kde.kwrite", "Doc — KWrite")]
    assert engine.windows == []


def test_screenshot_trace_and_explicit_artifact_naming(tmp_path: Path) -> None:
    engine = FakeEngine()
    scenario = {
        "steps": [
            {"action": "sleep", "ms": 1, "name": "first"},
            {"action": "screenshot", "name": "calc display", "save_as": "shot"},
            {"action": "sleep", "ms": 1},
        ]
    }
    report, engine, artifacts = _run(tmp_path, scenario, engine, trace=True)
    assert report.ok, report.summary_text()
    assert report.trace is True
    assert report.trace_skipped_reason is None
    assert (artifacts / "01_first.png").is_file()
    assert (artifacts / "02_calc_display.png").is_file()
    assert (artifacts / "03_sleep.png").is_file()
    assert report.saved["shot"].endswith("02_calc_display.png")
    assert any(item.endswith("01_first.png") for item in report.steps[0].artifacts)
    assert report.steps[1].artifacts == []  # explicit screenshot does not duplicate trace


def test_trace_is_skipped_on_software_compositing(tmp_path: Path) -> None:
    engine = FakeEngine()
    engine.compositing = "qpainter"
    scenario = {"steps": [{"action": "sleep", "ms": 1, "name": "first"}]}
    report, engine, artifacts = _run(tmp_path, scenario, engine, trace=True)
    assert report.ok
    assert report.trace is False
    assert report.trace_skipped_reason is not None
    assert "software compositing" in report.trace_skipped_reason
    assert not (artifacts / "01_first.png").exists()
    assert engine.capture_calls == []


def test_expect_screenshot_changed_and_expect_pixel(tmp_path: Path) -> None:
    engine = FakeEngine()
    engine.frame_color = (255, 255, 255)
    engine.capture_colors = [(0, 0, 0)]
    scenario = {
        "steps": [
            {"action": "screenshot", "name": "baseline", "save_as": "baseline"},
            {
                "action": "expect_screenshot_changed",
                "reference": "${baseline}",
                "region": [0, 0, 8, 8],
                "min_changed_pixels": 1,
                "tolerance": 0,
                "timeout": 1000,
                "save_as": "changed",
            },
            {
                "action": "expect_pixel",
                "x": 1,
                "y": 1,
                "color": "#ffffff",
                "tolerance": 0,
                "timeout": 1000,
            },
        ]
    }
    report, _, _ = _run(tmp_path, scenario, engine)
    assert report.ok, report.summary_text()
    assert int(report.saved["changed"]) == 64


def test_expect_pixel_failure_names_the_observed_colour(tmp_path: Path) -> None:
    engine = FakeEngine()
    engine.frame_color = (0, 0, 0)
    scenario = {
        "steps": [
            {
                "action": "expect_pixel",
                "x": 1,
                "y": 1,
                "color": "#ffffff",
                "tolerance": 0,
                "timeout": 120,
                "name": "white_pixel",
            }
        ]
    }
    report, _, artifacts = _run(tmp_path, scenario, engine)
    assert report.status == "failed"
    assert "pixel (1, 1) is #000000" in (report.steps[0].error or "")
    assert (artifacts / "failure_01_white_pixel.png").is_file()


def test_expect_value_negated_matchers_and_saved_extras(tmp_path: Path) -> None:
    engine = FakeEngine()
    engine.exec_results["err"] = ExecResult(3, "out\n", "bad\n", False)
    scenario = {
        "steps": [
            {"action": "exec", "command": "err", "save_as": "res"},
            {"action": "expect_exit_code", "equals": 3, "step": "res"},
            {"action": "expect_value", "var": "res", "not_contains": "zzz"},
            {"action": "expect_value", "var": "res", "not_matches": "^z+"},
            {"action": "expect_value", "var": "res.stderr", "contains": "bad"},
            {"action": "expect_value", "var": "res", "not_equals": "other"},
        ]
    }
    report, _, _ = _run(tmp_path, scenario, engine)
    assert report.ok, report.summary_text()
    assert report.saved["res"] == "out"
    assert report.saved["res.exit_code"] == "3"
    assert report.saved["res.stderr"] == "bad"


def test_scenario_artifacts_dir_interpolates_vars_and_uses_run_id(tmp_path: Path) -> None:
    engine = FakeEngine()
    base = tmp_path / "scenario-base"
    scenario = {
        "name": "artifact-dir",
        "vars": {"base": str(base)},
        "artifacts_dir": "${base}",
        "steps": [{"action": "sleep", "ms": 1}],
    }
    report = run_scenario(
        scenario,
        engine=cast("Any", engine),
        trace=False,
    )
    assert report.ok, report.summary_text()
    assert report.artifacts_dir.parent == base
    assert report.artifacts_dir.name.startswith("artifact_dir-")
    assert (report.artifacts_dir / "report.json").is_file()


def test_sleep_after_session_stop_does_not_attempt_trace(tmp_path: Path) -> None:
    engine = FakeEngine()
    scenario = {
        "steps": [
            {"action": "session_start", "name": "start"},
            {"action": "session_stop", "name": "stop"},
            {"action": "sleep", "ms": 1, "name": "after"},
        ]
    }
    report, engine, artifacts = _run(tmp_path, scenario, engine, trace=True)
    assert report.ok, report.summary_text()
    assert (artifacts / "01_start.png").is_file()
    assert not (artifacts / "03_after.png").exists()


def test_drag_and_scroll_resolve_element_centres(tmp_path: Path) -> None:
    engine = FakeEngine()
    engine.windows = [
        _window(
            app="org.kde.app",
            caption="App",
            client={"x": 100, "y": 50, "width": 640, "height": 480},
        )
    ]
    engine.elements = [
        _element(app_name="app", role="slider", name="Source", x=0, y=0, width=20, height=20),
        _element(app_name="app", role="slider", name="Target", x=40, y=10, width=20, height=20),
    ]
    scenario = {
        "steps": [
            {
                "action": "drag",
                "from_element": {"app": "app", "role": "slider", "name": "^Source$"},
                "to_element": {"app": "app", "role": "slider", "name": "^Target$"},
                "timeout": 500,
            },
            {
                "action": "scroll",
                "element": {"app": "app", "role": "slider", "name": "^Target$"},
                "delta": -3,
                "discrete": True,
            },
        ]
    }
    report, engine, _ = _run(tmp_path, scenario, engine)
    assert report.ok, report.summary_text()
    assert engine.drag_calls[0]["from"] == (110, 60)
    assert engine.drag_calls[0]["to"] == (150, 70)
    assert engine.move_calls == []
