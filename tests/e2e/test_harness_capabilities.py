"""End-to-end coverage for game/harness capabilities: windows, session access,
region screenshots, held keys and relative pointer motion."""

from __future__ import annotations

import json
import re
import shutil
import time
from typing import TYPE_CHECKING

import pytest
from PIL import Image

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from kwin_mcp.core import AutomationEngine

_RECT = r"\((-?\d+), (-?\d+), (\d+)x(\d+)\)"
_CURSOR = re.compile(r"Cursor position: \((-?\d+(?:\.\d+)?), (-?\d+(?:\.\d+)?)\)")
POLL_DEADLINE_S = 5.0


def _rect(kind: str, output: str) -> tuple[int, int, int, int]:
    match = re.search(rf"{kind}:\s+{_RECT}", output)
    assert match is not None, output[:1000]
    x, y, width, height = (int(value) for value in match.groups())
    return x, y, width, height


def _frame_rect(output: str) -> tuple[int, int, int, int]:
    return _rect("frame", output)


def _client_rect(output: str) -> tuple[int, int, int, int]:
    return _rect("client", output)


def _screenshot_path(output: str) -> Path:
    prefix = "Screenshot saved: "
    assert output.startswith(prefix), output
    from pathlib import Path

    return Path(output.removeprefix(prefix).rsplit(" (", 1)[0])


def _screenshot_size(output: str) -> tuple[int, int]:
    path = _screenshot_path(output)
    with Image.open(path) as image:
        return image.size


def _cursor_pos(engine: AutomationEngine) -> tuple[float, float]:
    match = _CURSOR.search(engine.cursor_position())
    assert match is not None, engine.cursor_position()
    return float(match.group(1)), float(match.group(2))


def _wait_for_label(engine: AutomationEngine, app_name: str, expected: str) -> None:
    pattern = re.compile(rf'^- \[label\] "{re.escape(expected)}"(?: |$)', re.MULTILINE)
    deadline = time.monotonic() + POLL_DEADLINE_S
    output = ""
    while time.monotonic() < deadline:
        output = engine.find_ui_elements(query="", app_name=app_name)
        if pattern.search(output):
            return
        time.sleep(0.1)
    pytest.fail(f"label {expected!r} never appeared in {app_name}:\n{output[:1000]}")


def _focused_text(engine: AutomationEngine, app_name: str) -> str:
    output = engine.find_ui_elements(query="text", app_name=app_name, states=["focused"])
    lines = [line for line in output.splitlines() if line.startswith("- [text]")]
    if not lines:
        return ""
    match = re.search(r"text=(.*?)(?: \[actions:.*])?$", lines[0])
    if match is None:
        return ""
    import ast

    try:
        return str(ast.literal_eval(match.group(1)))
    except (SyntaxError, ValueError):
        return ""


def _wait_for_focused_text(engine: AutomationEngine, app_name: str, expected: str) -> None:
    deadline = time.monotonic() + POLL_DEADLINE_S
    actual = ""
    while time.monotonic() < deadline:
        actual = _focused_text(engine, app_name)
        if actual == expected:
            return
        time.sleep(0.1)
    pytest.fail(f"focused text was {actual!r}, expected {expected!r}")


def test_window_list_reports_pid_geometry_and_active(
    kcalc_session: AutomationEngine,
) -> None:
    kcalc_session.focus_window(app_name="kcalc")
    deadline = time.monotonic() + POLL_DEADLINE_S
    listing = kcalc_session.window_list(app_name="kcalc")
    while "[active]" not in listing and time.monotonic() < deadline:
        time.sleep(0.1)
        listing = kcalc_session.window_list(app_name="kcalc")
    assert 'org.kde.kcalc "KCalc"' in listing, listing[:1000]
    assert re.search(r"pid=[1-9]\d*", listing), listing[:1000]
    assert "[active]" in listing, listing[:1000]
    assert _frame_rect(listing) == _frame_rect(kcalc_session.window_geometry(app_name="kcalc"))
    assert _client_rect(listing) == _client_rect(kcalc_session.window_geometry(app_name="kcalc"))

    filtered = kcalc_session.window_list(app_name="no-such-app")
    assert filtered == "No windows found matching app_name='no-such-app'.", filtered


def test_window_move_resize_repositions_the_window(kcalc_session: AutomationEngine) -> None:
    result = kcalc_session.window_move_resize(app_name="kcalc", x=40, y=60, width=700, height=560)
    assert result.startswith("Moved/resized:"), result
    frame = _frame_rect(kcalc_session.window_geometry(app_name="kcalc"))
    assert frame == (40, 60, 700, 560), frame

    with pytest.raises(ValueError, match="at least one"):
        kcalc_session.window_move_resize(app_name="kcalc")


def test_wait_for_window_returns_the_match_and_times_out(
    kcalc_session: AutomationEngine,
) -> None:
    found = kcalc_session.wait_for_window(app_name="kcalc", timeout_ms=1000)
    assert "Windows (1):" in found, found[:1000]

    started = time.monotonic()
    timed_out = kcalc_session.wait_for_window(
        app_name="no-such-window", timeout_ms=300, poll_interval_ms=50
    )
    elapsed = time.monotonic() - started
    assert timed_out.startswith("Timed out after 300ms waiting for window"), timed_out
    assert elapsed < 3.0, elapsed


def test_window_close_closes_the_window(kcalc_session: AutomationEngine) -> None:
    closed = kcalc_session.window_close(app_name="kcalc")
    assert closed.startswith("Closed:"), closed
    timed_out = kcalc_session.wait_for_window(
        app_name="kcalc", timeout_ms=2000, poll_interval_ms=100
    )
    assert timed_out.startswith("Timed out"), timed_out


def test_session_env_and_exec_run_commands_in_session_context(
    kcalc_session: AutomationEngine,
) -> None:
    payload = json.loads(kcalc_session.session_env())
    env = payload["env"]
    socket = payload["wayland_socket"]
    assert env["WAYLAND_DISPLAY"] == socket
    assert env["DBUS_SESSION_BUS_ADDRESS"] == payload["dbus_address"]
    assert payload["compositing_type"] in ("gl2", "gles", "qpainter", "none")

    printed = kcalc_session.session_exec('printf "%s|%s" "$WAYLAND_DISPLAY" "$KWIN_TEST_VAR"')
    assert "Exit code: 0" in printed, printed
    assert socket in printed, printed

    printed = kcalc_session.session_exec(
        'printf "%s" "$KWIN_TEST_VAR"', env={"KWIN_TEST_VAR": "override-value"}
    )
    assert "override-value" in printed, printed

    started = time.monotonic()
    timed_out = kcalc_session.session_exec("sleep 10", timeout_ms=250)
    elapsed = time.monotonic() - started
    assert "timed out after 250ms" in timed_out, timed_out
    assert elapsed < 3.0, elapsed


def test_screenshot_region_and_window_capture(kcalc_session: AutomationEngine) -> None:
    session = kcalc_session._session
    info = session.info if session is not None else None
    if info is None or info.compositing_type not in ("gl2", "gles"):
        pytest.skip("ScreenShot2 capture requires hardware OpenGL compositing")

    region_output = kcalc_session.screenshot(region=[10, 20, 120, 60])
    assert _screenshot_size(region_output) == (120, 60), region_output

    window_output = kcalc_session.screenshot(window="kcalc")
    _, _, client_width, client_height = _client_rect(
        kcalc_session.window_geometry(app_name="kcalc")
    )
    assert _screenshot_size(window_output) == (client_width, client_height), window_output

    with pytest.raises(RuntimeError, match="exceeds captured image"):
        kcalc_session.screenshot(region=[0, 0, 99999, 10])


def test_relative_pointer_motion_moves_the_cursor(kcalc_session: AutomationEngine) -> None:
    kcalc_session.mouse_move(200, 200)
    start_x, start_y = _cursor_pos(kcalc_session)
    result = kcalc_session.mouse_move_relative(40, 25)
    assert "relative" in result, result
    end_x, end_y = _cursor_pos(kcalc_session)
    assert end_x == pytest.approx(start_x + 40, abs=2), (start_x, end_x)
    assert end_y == pytest.approx(start_y + 25, abs=2), (start_y, end_y)


def _element_center(engine: AutomationEngine, app_name: str, name: str) -> tuple[int, int]:
    elements = engine.find_ui_elements(query=name, app_name=app_name)
    match = re.search(rf'^- \[[^]]+] "{re.escape(name)}" @ {_RECT}', elements, re.MULTILINE)
    assert match is not None, elements[:1000]
    local_x, local_y, width, height = (int(value) for value in match.groups())
    client_x, client_y, _, _ = _client_rect(engine.window_geometry(app_name=app_name))
    return client_x + local_x + width // 2, client_y + local_y + height // 2


def test_keyboard_hold_and_modifier_combo(
    engine: AutomationEngine,
    start_session: Callable[..., str],
    wait_for_app: Callable[[str], str],
    tmp_path: Path,
) -> None:
    output = start_session("kcalc", env={"LC_ALL": "C", "LANG": "C"})
    assert "Session started" in output, output
    wait_for_app("kcalc")
    # Layout-independent keys only: the host keyboard layout may be non-US.
    for button in ("Two", "Add", "Three"):
        x, y = _element_center(engine, "kcalc", button)
        engine.mouse_click(x, y)
    engine.keyboard_key_down("Return", hold_ms=150)
    _wait_for_label(engine, "kcalc", "5")

    kwrite = shutil.which("kwrite")
    if kwrite is None:
        pytest.skip("kwrite not installed; modifier combo checked elsewhere")
    editor = tmp_path / "kwin-mcp-hold.txt"
    editor.write_text("", encoding="utf-8")
    engine.launch_app(command=f"{kwrite} {editor}")
    wait_for_app("kwrite")
    engine.focus_window(app_name="kwrite")

    # Multiple keys held simultaneously across calls (b/n sit on the same
    # evdev keycodes under US and AZERTY, unlike w/q/z/a).
    engine.keyboard_key_down("shift")
    engine.keyboard_key_down("b")
    engine.keyboard_key_up("b")
    engine.keyboard_key_up("shift")
    # Modifier-combo tap still works.
    engine.keyboard_key("shift+n")
    _wait_for_focused_text(engine, "kwrite", "BN")
