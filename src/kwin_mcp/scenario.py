"""Playwright-style declarative GUI scenarios for kwin-mcp.

A scenario is a TOML (or JSON) document describing an isolated virtual KWin
session and an ordered sequence of actions and auto-waiting assertions. The
runner records a JSON/text report plus screenshots in an artifacts directory
and always tears the session down.

Example (TOML)::

    name = "calculator"
    [session]
    app = "kcalc"
    [steps]
    ...
"""

from __future__ import annotations

import copy
import json
import os
import re
import time
import tomllib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, cast

from kwin_mcp.core import AutomationEngine, ExecResult

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

__all__ = [
    "ACTION_SPECS",
    "Scenario",
    "ScenarioReport",
    "ScenarioValidationError",
    "Step",
    "StepResult",
    "load_scenario",
    "run_scenario",
    "validate_scenario",
]

# ── Constants ────────────────────────────────────────────────────────────

_POLL_INTERVAL_S = 0.12
_MAX_STEP_TIMEOUT_MS = 600_000
_DEFAULT_LOCATOR_TIMEOUT_MS = 5_000
_DEFAULT_EXEC_TIMEOUT_MS = 30_000
_DETAIL_LIMIT = 4_000
_SUPPORTED_FORMATS = (".toml", ".json")
_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
_PLACEHOLDER_RE = re.compile(r"\$\{([^{}]*)\}")
_PLACEHOLDER_ONLY_RE = re.compile(r"^\s*\$\{([^{}]+)\}\s*$")
_HAS_PLACEHOLDER_RE = re.compile(r"\$\{[^{}]*\}")

COMMON_STEP_KEYS = frozenset({"action", "name", "description", "timeout", "save_as"})
MAIN_STEP_KEYS = COMMON_STEP_KEYS | {"always"}

SELECTOR_KEYS = frozenset(
    {
        "app",
        "role",
        "name",
        "description",
        "states",
        "index",
        "text",
        "visible",
        "enabled",
        "window_app",
    }
)
# Flat selector fields usable on wait_for/expect_element steps. `name` and
# `description` are reserved for step metadata there, so element name/description
# patterns go inside the nested `element = { ... }` selector.
FLAT_SELECTOR_KEYS = SELECTOR_KEYS - {"name", "description"}

TOP_LEVEL_KEYS = frozenset(
    {"name", "description", "vars", "session", "steps", "teardown", "artifacts_dir", "trace"}
)

SESSION_KEYS = frozenset(
    {
        "app",
        "width",
        "height",
        "isolate_home",
        "enable_clipboard",
        "layout",
        "env",
        "kwin_binary",
        "keep_screenshots",
        "keep_home",
    }
)


# ── Exceptions ───────────────────────────────────────────────────────────


class ScenarioValidationError(ValueError):
    """A scenario document is malformed; the message names the offending key/step."""


class ScenarioExecutionError(RuntimeError):
    """The scenario could not be started or its runner failed outside a step."""


class StepFailure(Exception):  # noqa: N818 - internal failure sentinel
    """A single scenario step failed (assertion, timeout or engine error)."""


# ── Parameter specs ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class ParamSpec:
    """Declarative description of one action parameter."""

    kind: str
    required: bool = False
    default: object = None
    regex: bool = False
    allow_selector_empty: bool = False


@dataclass(frozen=True)
class ActionSpec:
    """Action metadata used for validation, CLI listing and error messages."""

    description: str
    params: dict[str, ParamSpec]


def _p(
    kind: str,
    *,
    required: bool = False,
    default: object = None,
    regex: bool = False,
    allow_selector_empty: bool = False,
) -> ParamSpec:
    return ParamSpec(
        kind=kind,
        required=required,
        default=default,
        regex=regex,
        allow_selector_empty=allow_selector_empty,
    )


def _selector_params() -> dict[str, ParamSpec]:
    return {
        "app": _p("str"),
        "role": _p("str", regex=True),
        "name": _p("str", regex=True),
        "description": _p("str", regex=True),
        "states": _p("str_list"),
        "index": _p("int", default=0),
        "text": _p("str", regex=True),
        "visible": _p("bool"),
        "enabled": _p("bool"),
        "window_app": _p("str"),
    }


def _build_action_specs() -> dict[str, ActionSpec]:
    flat_selector_params = {
        key: spec for key, spec in _selector_params().items() if key not in {"name", "description"}
    }
    move_click_params = {
        "x": _p("int"),
        "y": _p("int"),
        "element": _p("selector"),
        "button": _p("str", default="left"),
        "modifiers": _p("str_list"),
        "hold_ms": _p("int", default=0),
    }
    drag_params = {
        "from_x": _p("int"),
        "from_y": _p("int"),
        "to_x": _p("int"),
        "to_y": _p("int"),
        "from_element": _p("selector"),
        "to_element": _p("selector"),
        "button": _p("str", default="left"),
        "modifiers": _p("str_list"),
        "waypoints": _p("waypoints"),
    }
    swipe_params = {
        "from_x": _p("int"),
        "from_y": _p("int"),
        "to_x": _p("int"),
        "to_y": _p("int"),
        "from_element": _p("selector"),
        "to_element": _p("selector"),
        "duration_ms": _p("int", default=300),
    }
    return {
        "session_start": ActionSpec(
            "Start a virtual session explicitly (cannot be combined with [session]).",
            {
                "app": _p("str", default=""),
                "width": _p("int", default=1280),
                "height": _p("int", default=800),
                "isolate_home": _p("bool", default=False),
                "enable_clipboard": _p("bool", default=False),
                "layout": _p("str"),
                "env": _p("str_map"),
                "kwin_binary": _p("str"),
                "keep_screenshots": _p("bool", default=False),
                "keep_home": _p("bool", default=False),
            },
        ),
        "session_stop": ActionSpec("Stop the active session.", {}),
        "launch_app": ActionSpec(
            "Launch an application inside the active session.",
            {"command": _p("str", required=True), "env": _p("str_map")},
        ),
        "wait_for_window": ActionSpec(
            "Poll KWin until a window matching app/title regex appears.",
            {
                "app": _p("str", regex=True),
                "title": _p("str", regex=True),
            },
        ),
        "window_list": ActionSpec(
            "List KWin windows (formatted text).",
            {"app": _p("str"), "title": _p("str")},
        ),
        "window_geometry": ActionSpec(
            "Report frame/client geometry in global coordinates.",
            {"app": _p("str")},
        ),
        "window_focus": ActionSpec(
            "Focus a window matching app/title regex and wait until it is active.",
            {"app": _p("str", regex=True), "title": _p("str", regex=True)},
        ),
        "window_resize": ActionSpec(
            "Move/resize a window matching app/title regex.",
            {
                "app": _p("str", regex=True),
                "title": _p("str", regex=True),
                "x": _p("int"),
                "y": _p("int"),
                "width": _p("int"),
                "height": _p("int"),
            },
        ),
        "window_close": ActionSpec(
            "Close a window matching app/title regex.",
            {"app": _p("str", regex=True), "title": _p("str", regex=True)},
        ),
        "wait_for": ActionSpec(
            "Wait for an AT-SPI2 element. Flat selector fields: app (substring), "
            "role/text (regex), states, visible, enabled, index; element = { ... } "
            "carries name/description regex and overrides flat fields.",
            {
                **flat_selector_params,
                "element": _p("selector", allow_selector_empty=True),
            },
        ),
        "expect_element": ActionSpec(
            "Auto-waiting assertion that a selector matches (present/visible/enabled/text) "
            "or is absent (present = false). Selector fields as for wait_for.",
            {
                **flat_selector_params,
                "element": _p("selector", allow_selector_empty=True),
                "present": _p("bool", default=True),
            },
        ),
        "expect_text": ActionSpec(
            "Auto-waiting assertion that an AT-SPI2 element name/description/text matches regex.",
            {"text": _p("str", required=True, regex=True), "app": _p("str")},
        ),
        "expect_window": ActionSpec(
            "Auto-waiting assertion that a window matching app/title regex exists or is absent.",
            {
                "app": _p("str", regex=True),
                "title": _p("str", regex=True),
                "present": _p("bool", default=True),
            },
        ),
        "expect_value": ActionSpec(
            "Assert a saved variable/value equals, contains or matches a regex.",
            {
                "var": _p("str"),
                "value": _p("str"),
                "equals": _p("str"),
                "contains": _p("str"),
                "matches": _p("str", regex=True),
                "not_equals": _p("str"),
                "not_contains": _p("str"),
                "not_matches": _p("str", regex=True),
            },
        ),
        "expect_exit_code": ActionSpec(
            "Assert the exit code of an exec step (default: the last exec).",
            {"equals": _p("int"), "not_equals": _p("int"), "step": _p("str")},
        ),
        "expect_screenshot_changed": ActionSpec(
            "Auto-waiting pixel assertion that the screen differs from a reference screenshot.",
            {
                "reference": _p("str", required=True),
                "region": _p("int_list"),
                "min_changed_pixels": _p("int", default=1),
                "tolerance": _p("int", default=8),
                "include_cursor": _p("bool", default=False),
            },
        ),
        "expect_pixel": ActionSpec(
            "Auto-waiting assertion that screen pixel (x, y) has the given colour.",
            {
                "x": _p("int", required=True),
                "y": _p("int", required=True),
                "color": _p("color", required=True),
                "tolerance": _p("int", default=8),
            },
        ),
        "click": ActionSpec(
            "Click at coordinates or the centre of a matching AT-SPI2 element.",
            move_click_params,
        ),
        "double_click": ActionSpec(
            "Double-click at coordinates or the centre of a matching AT-SPI2 element.",
            move_click_params,
        ),
        "move": ActionSpec(
            "Move the pointer to coordinates or the centre of a matching element.",
            {"x": _p("int"), "y": _p("int"), "element": _p("selector")},
        ),
        "mouse_down": ActionSpec(
            "Press a mouse button at coordinates.",
            {
                "x": _p("int", required=True),
                "y": _p("int", required=True),
                "button": _p("str", default="left"),
            },
        ),
        "mouse_up": ActionSpec(
            "Release a mouse button at coordinates.",
            {
                "x": _p("int", required=True),
                "y": _p("int", required=True),
                "button": _p("str", default="left"),
            },
        ),
        "drag": ActionSpec(
            "Drag between coordinates/element centres.",
            drag_params,
        ),
        "relative_move": ActionSpec(
            "Move the pointer by a relative delta.",
            {
                "dx": _p("int", required=True),
                "dy": _p("int", required=True),
                "steps": _p("int", default=1),
            },
        ),
        "scroll": ActionSpec(
            "Scroll at coordinates or at a matching element's centre.",
            {
                "x": _p("int"),
                "y": _p("int"),
                "element": _p("selector"),
                "delta": _p("int", required=True),
                "horizontal": _p("bool", default=False),
                "discrete": _p("bool", default=False),
                "steps": _p("int", default=1),
            },
        ),
        "type": ActionSpec(
            "Type text into the focused element (optional per-key delay and focus target).",
            {
                "text": _p("str", required=True),
                "delay_ms": _p("int", default=0),
                "unicode": _p("bool", default=False),
                "app": _p("str", regex=True),
            },
        ),
        "key": ActionSpec(
            "Press and release a key or combination.",
            {
                "key": _p("str", required=True),
                "app": _p("str", regex=True),
                "hold_ms": _p("int", default=0),
            },
        ),
        "key_down": ActionSpec(
            "Press and hold a key (with hold_ms, release after that duration).",
            {
                "key": _p("str", required=True),
                "app": _p("str", regex=True),
                "hold_ms": _p("int", default=0),
            },
        ),
        "key_up": ActionSpec(
            "Release a held key.",
            {"key": _p("str", required=True)},
        ),
        "key_hold": ActionSpec(
            "Hold a key for hold_ms then release.",
            {
                "key": _p("str", required=True),
                "app": _p("str", regex=True),
                "hold_ms": _p("int", required=True),
            },
        ),
        "sleep": ActionSpec("Sleep for ms milliseconds.", {"ms": _p("int", required=True)}),
        "screenshot": ActionSpec(
            "Capture a screenshot into the artifacts directory.",
            {
                "filename": _p("str"),
                "region": _p("int_list"),
                "window": _p("str"),
                "include_cursor": _p("bool", default=False),
            },
        ),
        "exec": ActionSpec(
            "Run a shell command in the session environment; saves stdout by default.",
            {"command": _p("str", required=True), "env": _p("str_map")},
        ),
        "cursor_position": ActionSpec("Report the global cursor position as x,y.", {}),
        "clipboard_set": ActionSpec(
            "Set the session clipboard (requires enable_clipboard).",
            {"text": _p("str", required=True)},
        ),
        "clipboard_get": ActionSpec(
            "Read the session clipboard (requires enable_clipboard).",
            {},
        ),
        "touch_tap": ActionSpec(
            "Tap at coordinates or the centre of a matching element.",
            {
                "x": _p("int"),
                "y": _p("int"),
                "element": _p("selector"),
                "hold_ms": _p("int", default=0),
            },
        ),
        "touch_swipe": ActionSpec(
            "Swipe between coordinates/element centres.",
            swipe_params,
        ),
    }


ACTION_SPECS: dict[str, ActionSpec] = _build_action_specs()

_SESSION_SPECS: dict[str, ParamSpec] = {
    "app": _p("str", default=""),
    "width": _p("int", default=1280),
    "height": _p("int", default=800),
    "isolate_home": _p("bool", default=False),
    "enable_clipboard": _p("bool", default=False),
    "layout": _p("str"),
    "env": _p("str_map"),
    "kwin_binary": _p("str"),
    "keep_screenshots": _p("bool", default=False),
    "keep_home": _p("bool", default=False),
}

_EXEC_ACTIONS = frozenset({"exec"})
_LOCATOR_ACTIONS = frozenset(
    {"wait_for", "expect_element", "expect_text", "expect_window", "expect_pixel"}
)


# ── Validated model ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class Step:
    """One validated scenario step (parameters are still unresolved templates)."""

    index: int
    action: str
    name: str
    description: str
    timeout_ms: int
    params: dict[str, object]
    save_as: str | None = None
    always: bool = False
    group: str = "main"

    @property
    def label(self) -> str:
        return self.name or self.action


@dataclass(frozen=True)
class Scenario:
    """A validated scenario document."""

    name: str
    description: str
    variables: dict[str, str]
    session: dict[str, object]
    has_session_table: bool
    steps: list[Step]
    teardown: list[Step]
    artifacts_dir: str | None
    trace: bool
    source_path: Path | None = None


@dataclass
class StepResult:
    """Outcome, timing and artifacts of one executed step."""

    index: int
    action: str
    name: str
    status: str
    duration_ms: int
    detail: str = ""
    error: str | None = None
    saved: dict[str, str] = field(default_factory=dict)
    artifacts: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    failure_screenshot: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "index": self.index,
            "action": self.action,
            "name": self.name,
            "status": self.status,
            "duration_ms": self.duration_ms,
            "detail": self.detail,
            "error": self.error,
            "saved": self.saved,
            "artifacts": self.artifacts,
            "warnings": self.warnings,
            "failure_screenshot": self.failure_screenshot,
        }


@dataclass
class ScenarioReport:
    """Machine-readable and human-readable result of a scenario run."""

    name: str
    description: str
    status: str
    artifacts_dir: Path
    started_at: str
    finished_at: str
    duration_ms: int
    scenario_path: str | None
    variables: dict[str, str]
    saved: dict[str, str]
    steps: list[StepResult]
    error: dict[str, object] | None
    warnings: list[str]
    trace: bool
    trace_skipped_reason: str | None
    report_json_path: Path | None = None
    report_txt_path: Path | None = None

    @property
    def ok(self) -> bool:
        return self.status == "passed"

    @property
    def exit_code(self) -> int:
        if self.status == "passed":
            return 0
        if self.status == "interrupted":
            return 130
        return 1

    def to_dict(self) -> dict[str, object]:
        return {
            "scenario": {
                "name": self.name,
                "description": self.description,
                "path": self.scenario_path,
            },
            "status": self.status,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_ms": self.duration_ms,
            "artifacts_dir": str(self.artifacts_dir),
            "report_json": str(self.report_json_path) if self.report_json_path else None,
            "report_txt": str(self.report_txt_path) if self.report_txt_path else None,
            "trace": self.trace,
            "trace_skipped_reason": self.trace_skipped_reason,
            "variables": self.variables,
            "saved": self.saved,
            "steps": [step.to_dict() for step in self.steps],
            "error": self.error,
            "warnings": self.warnings,
        }

    def summary_text(self) -> str:
        lines = [
            f"Scenario: {self.name}",
            f"Status: {self.status.upper()}",
            f"Duration: {self.duration_ms} ms",
            f"Artifacts: {self.artifacts_dir}",
        ]
        if self.report_json_path is not None:
            lines.append(f"Report: {self.report_json_path}")
        if self.trace_skipped_reason:
            lines.append(f"Trace: skipped ({self.trace_skipped_reason})")
        lines.append("Steps:")
        for step in self.steps:
            label = f" {step.name}" if step.name else ""
            suffix = (
                f" - {step.error}" if step.error else (f" - {step.detail}" if step.detail else "")
            )
            lines.append(
                f"  {step.index:02d}. {step.action}{label} "
                f"[{step.status}] {step.duration_ms} ms{suffix}"
            )
        if self.saved:
            lines.append("Saved:")
            for key, value in sorted(self.saved.items()):
                if key.endswith((".exit_code", ".stderr")):
                    continue
                lines.append(f"  {key} = {value}")
        if self.error is not None:
            lines.append(
                "Error: "
                f"step {self.error.get('step')} ({self.error.get('action')}): "
                f"{self.error.get('message')}"
            )
            screenshot = self.error.get("failure_screenshot")
            if screenshot:
                lines.append(f"Failure screenshot: {screenshot}")
        for warning in self.warnings:
            lines.append(f"Warning: {warning}")
        return "\n".join(lines)


# ── Loading and validation ───────────────────────────────────────────────


def _parse_format(path: Path) -> dict[str, object]:
    suffix = path.suffix.lower()
    if suffix not in _SUPPORTED_FORMATS:
        msg = (
            f"{path}: unsupported scenario format {suffix!r}; "
            f"supported formats are {', '.join(_SUPPORTED_FORMATS)}"
        )
        raise ScenarioValidationError(msg)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        msg = f"{path}: cannot read scenario: {exc}"
        raise ScenarioValidationError(msg) from exc
    try:
        data = json.loads(text) if suffix == ".json" else tomllib.loads(text)
    except (json.JSONDecodeError, tomllib.TOMLDecodeError) as exc:
        msg = f"{path}: invalid {suffix[1:].upper()}: {exc}"
        raise ScenarioValidationError(msg) from exc
    if not isinstance(data, dict):
        msg = f"{path}: top-level document must be a table/object"
        raise ScenarioValidationError(msg)
    return data


def load_scenario(source: str | Path) -> dict[str, object]:
    """Load a TOML or JSON scenario file into a plain dictionary."""
    return _parse_format(Path(source).expanduser())


def _placeholder_names(value: object) -> list[str]:
    if not isinstance(value, str):
        return []
    return [match.group(1) for match in _PLACEHOLDER_RE.finditer(value)]


def _is_placeholder_only(value: object) -> bool:
    return isinstance(value, str) and _PLACEHOLDER_ONLY_RE.match(value) is not None


def _scalar_to_str(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (str, int, float)):
        return str(value)
    msg = f"expected a scalar value, got {type(value).__name__}"
    raise ScenarioValidationError(msg)


def _validate_placeholder_syntax(name: str, path: str) -> None:
    stripped = name.strip()
    if stripped != name or not stripped:
        msg = f"{path}: malformed placeholder '${{{name}}}'"
        raise ScenarioValidationError(msg)
    if name.startswith("env:"):
        env_name = name[4:]
        if not _IDENTIFIER_RE.match(env_name):
            msg = f"{path}: malformed environment placeholder '${{{name}}}'"
            raise ScenarioValidationError(msg)
        return
    parts = name.split(".")
    if len(parts) > 2 or not all(_IDENTIFIER_RE.match(part) for part in parts):
        msg = f"{path}: malformed placeholder '${{{name}}}'"
        raise ScenarioValidationError(msg)


def _check_placeholders(
    value: object,
    path: str,
    allowed_names: set[str],
    save_names: set[str],
) -> None:
    if isinstance(value, str):
        for name in _placeholder_names(value):
            _validate_placeholder_syntax(name, path)
            if name.startswith("env:"):
                continue
            base = name.split(".", 1)[0]
            if base in allowed_names or base in save_names:
                continue
            msg = f"{path}: unknown variable '${{{name}}}'"
            raise ScenarioValidationError(msg)
    elif isinstance(value, dict):
        for key, item in value.items():
            _check_placeholders(item, f"{path}.{key}", allowed_names, save_names)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _check_placeholders(item, f"{path}[{index}]", allowed_names, save_names)


def _validate_regex_string(value: object, path: str) -> None:
    if not isinstance(value, str) or _HAS_PLACEHOLDER_RE.search(value):
        return
    try:
        re.compile(value)
    except re.error as exc:
        msg = f"{path}: invalid regular expression {value!r}: {exc}"
        raise ScenarioValidationError(msg) from exc


def _expect_kind(value: object, kind: str, path: str, *, allow_placeholder: bool = True) -> None:
    if kind == "str":
        if not isinstance(value, str):
            msg = f"{path}: expected a string, got {type(value).__name__}"
            raise ScenarioValidationError(msg)
        return
    if kind == "int":
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            msg = f"{path}: expected an integer, got {type(value).__name__}"
            raise ScenarioValidationError(msg)
        if isinstance(value, int):
            return
        if allow_placeholder and _is_placeholder_only(value):
            return
        msg = f"{path}: expected an integer, got {value!r}"
        raise ScenarioValidationError(msg)
    if kind == "bool":
        if isinstance(value, bool):
            return
        if allow_placeholder and _is_placeholder_only(value):
            return
        msg = f"{path}: expected a boolean, got {value!r}"
        raise ScenarioValidationError(msg)
    if kind == "int_list":
        if not isinstance(value, list):
            msg = f"{path}: expected a list of integers, got {type(value).__name__}"
            raise ScenarioValidationError(msg)
        for sub_index, item in enumerate(value):
            _expect_kind(item, "int", f"{path}[{sub_index}]", allow_placeholder=allow_placeholder)
        return
    if kind == "str_list":
        if not isinstance(value, list):
            msg = f"{path}: expected a list of strings, got {type(value).__name__}"
            raise ScenarioValidationError(msg)
        for sub_index, item in enumerate(value):
            if not isinstance(item, str):
                msg = f"{path}[{sub_index}]: expected a string, got {type(item).__name__}"
                raise ScenarioValidationError(msg)
        return
    if kind == "str_map":
        if not isinstance(value, dict):
            msg = f"{path}: expected a table/object, got {type(value).__name__}"
            raise ScenarioValidationError(msg)
        for key, item in value.items():
            if not isinstance(key, str):
                msg = f"{path}: map keys must be strings"
                raise ScenarioValidationError(msg)
            if isinstance(item, (str, int, float, bool)):
                continue
            msg = f"{path}.{key}: expected a scalar string value, got {type(item).__name__}"
            raise ScenarioValidationError(msg)
        return
    if kind == "waypoints":
        if not isinstance(value, list):
            msg = f"{path}: expected a list of [x, y, dwell_ms] entries"
            raise ScenarioValidationError(msg)
        for sub_index, item in enumerate(value):
            if not isinstance(item, list) or len(item) != 3:
                msg = f"{path}[{sub_index}]: expected [x, y, dwell_ms]"
                raise ScenarioValidationError(msg)
            for axis, part in enumerate(item):
                _expect_kind(part, "int", f"{path}[{sub_index}][{axis}]")
        return
    if kind == "color":
        if isinstance(value, str):
            if _HAS_PLACEHOLDER_RE.search(value):
                return
            try:
                _parse_color(value, path)
            except StepFailure as exc:
                raise ScenarioValidationError(str(exc)) from exc
            return
        if isinstance(value, list):
            _expect_kind(value, "int_list", path)
            if len(value) != 3:
                msg = f"{path}: colour list must have three integers [r, g, b]"
                raise ScenarioValidationError(msg)
            return
        msg = f"{path}: expected a colour string '#rrggbb' or [r, g, b], got {value!r}"
        raise ScenarioValidationError(msg)
    msg = f"internal error: unknown parameter kind {kind!r}"
    raise ScenarioValidationError(msg)


def _validate_selector(
    value: object,
    path: str,
    *,
    require_criterion: bool = True,
) -> dict[str, object]:
    if not isinstance(value, dict):
        msg = f"{path}: expected a selector table/object, got {type(value).__name__}"
        raise ScenarioValidationError(msg)
    for key in value:
        if key not in SELECTOR_KEYS:
            msg = (
                f"{path}: unknown selector key {key!r}; "
                f"allowed keys: {', '.join(sorted(SELECTOR_KEYS))}"
            )
            raise ScenarioValidationError(msg)
    for key, item in value.items():
        spec = _selector_params()[key]
        _expect_kind(item, spec.kind, f"{path}.{key}")
        if spec.regex:
            _validate_regex_string(item, f"{path}.{key}")
    if require_criterion:
        substantive = {
            "app",
            "role",
            "name",
            "description",
            "states",
            "text",
            "visible",
            "enabled",
        }
        if not any(key in value for key in substantive):
            msg = (
                f"{path}: selector must specify at least one of "
                "app, role, name, description, states, text, visible, enabled"
            )
            raise ScenarioValidationError(msg)
    return value


def _validate_param_value(
    spec: ParamSpec,
    value: object,
    path: str,
) -> None:
    if spec.kind == "selector":
        _validate_selector(value, path, require_criterion=not spec.allow_selector_empty)
        return
    _expect_kind(value, spec.kind, path)
    if spec.regex:
        _validate_regex_string(value, path)


def _validate_step_common(
    raw: object,
    path: str,
    *,
    allowed_keys: frozenset[str],
) -> tuple[str, str, str, int | None, str | None, dict[str, object]]:
    if not isinstance(raw, dict):
        msg = f"{path}: step must be a table/object, got {type(raw).__name__}"
        raise ScenarioValidationError(msg)
    action = raw.get("action")
    if not isinstance(action, str) or not action:
        msg = f"{path}: missing required string key 'action'"
        raise ScenarioValidationError(msg)
    if action not in ACTION_SPECS:
        suggestion = _closest_action(action)
        hint = f" (did you mean {suggestion!r}?)" if suggestion else ""
        msg = f"{path}: unknown action {action!r}{hint}"
        raise ScenarioValidationError(msg)
    spec = ACTION_SPECS[action]
    allowed = allowed_keys | frozenset(spec.params)
    for key in raw:
        if key not in allowed:
            msg = (
                f"{path}: unknown key {key!r} for action {action!r}; "
                f"allowed keys: {', '.join(sorted(allowed))}"
            )
            raise ScenarioValidationError(msg)

    name = raw.get("name", "")
    if not isinstance(name, str):
        msg = f"{path}.name: expected a string"
        raise ScenarioValidationError(msg)
    description = raw.get("description", "")
    if not isinstance(description, str):
        msg = f"{path}.description: expected a string"
        raise ScenarioValidationError(msg)
    timeout = raw.get("timeout")
    if timeout is not None:
        _expect_kind(timeout, "int", f"{path}.timeout")
        if isinstance(timeout, int) and not (0 < timeout <= _MAX_STEP_TIMEOUT_MS):
            msg = f"{path}.timeout: must be between 1 and {_MAX_STEP_TIMEOUT_MS} ms, got {timeout}"
            raise ScenarioValidationError(msg)
    save_as = raw.get("save_as")
    if save_as is not None and (not isinstance(save_as, str) or not _IDENTIFIER_RE.match(save_as)):
        msg = f"{path}.save_as: expected an identifier, got {save_as!r}"
        raise ScenarioValidationError(msg)
    params: dict[str, object] = {}
    for key, param_spec in spec.params.items():
        if key not in raw:
            if param_spec.required:
                msg = f"{path}: action {action!r} requires parameter {key!r}"
                raise ScenarioValidationError(msg)
            continue
        value = raw[key]
        _validate_param_value(param_spec, value, f"{path}.{key}")
        params[key] = value
    if action in {"session_start"}:
        for positive in ("width", "height"):
            value = params.get(positive)
            if isinstance(value, int) and value <= 0:
                msg = f"{path}.{positive}: must be positive"
                raise ScenarioValidationError(msg)
    if action in {"window_resize"}:
        for positive in ("width", "height"):
            value = params.get(positive)
            if isinstance(value, int) and value <= 0:
                msg = f"{path}.{positive}: must be positive"
                raise ScenarioValidationError(msg)
    if action in {"sleep"}:
        ms = params.get("ms")
        if isinstance(ms, int) and ms < 0:
            msg = f"{path}.ms: must be >= 0"
            raise ScenarioValidationError(msg)
    if action in {"type"}:
        delay = params.get("delay_ms")
        if isinstance(delay, int) and delay < 0:
            msg = f"{path}.delay_ms: must be >= 0"
            raise ScenarioValidationError(msg)
    if action in {"key_hold"}:
        hold = params.get("hold_ms")
        if isinstance(hold, int) and hold <= 0:
            msg = f"{path}.hold_ms: must be > 0"
            raise ScenarioValidationError(msg)
    if action in {"expect_screenshot_changed"}:
        for positive in ("min_changed_pixels",):
            value = params.get(positive)
            if isinstance(value, int) and value <= 0:
                msg = f"{path}.{positive}: must be > 0"
                raise ScenarioValidationError(msg)
        tolerance = params.get("tolerance")
        if isinstance(tolerance, int) and tolerance < 0:
            msg = f"{path}.tolerance: must be >= 0"
            raise ScenarioValidationError(msg)
    if action in {"expect_pixel"}:
        tolerance = params.get("tolerance")
        if isinstance(tolerance, int) and tolerance < 0:
            msg = f"{path}.tolerance: must be >= 0"
            raise ScenarioValidationError(msg)

    _validate_action_rules(action, params, path)
    return action, name, description, timeout if isinstance(timeout, int) else None, save_as, params


def _validate_action_rules(action: str, params: dict[str, object], path: str) -> None:
    def require_any(keys: tuple[str, ...], context: str) -> None:
        if not any(key in params for key in keys):
            msg = f"{path}: action {action!r} requires {context}; got none of: {', '.join(keys)}"
            raise ScenarioValidationError(msg)

    def require_both_or_neither(first: str, second: str, context: str) -> None:
        has_first = first in params
        has_second = second in params
        if has_first != has_second:
            msg = f"{path}: action {action!r} requires both {context}; got only one"
            raise ScenarioValidationError(msg)

    if action in {"wait_for_window", "window_focus", "window_close", "expect_window"}:
        require_any(("app", "title"), "at least one window pattern (app or title)")
    if action in {"window_resize"}:
        require_any(("app", "title"), "at least one window pattern (app or title)")
        require_any(("x", "y", "width", "height"), "at least one of x, y, width, height")
    if action in {"click", "double_click", "move", "scroll", "touch_tap"}:
        has_element = "element" in params
        has_x = "x" in params
        has_y = "y" in params
        if has_element and (has_x or has_y):
            msg = f"{path}: action {action!r} accepts either element or x/y, not both"
            raise ScenarioValidationError(msg)
        if not has_element and not (has_x and has_y):
            msg = f"{path}: action {action!r} requires either element or both x and y"
            raise ScenarioValidationError(msg)
    if action in {"drag", "touch_swipe"}:
        for prefix in ("from", "to"):
            has_element = f"{prefix}_element" in params
            has_x = f"{prefix}_x" in params
            has_y = f"{prefix}_y" in params
            if has_element and (has_x or has_y):
                msg = (
                    f"{path}: action {action!r} accepts either {prefix}_element or "
                    f"{prefix}_x/{prefix}_y, not both"
                )
                raise ScenarioValidationError(msg)
            if not has_element and not (has_x and has_y):
                require_both_or_neither(f"{prefix}_x", f"{prefix}_y", f"{prefix}_x and {prefix}_y")
                msg = (
                    f"{path}: action {action!r} requires either {prefix}_element or "
                    f"both {prefix}_x and {prefix}_y"
                )
                raise ScenarioValidationError(msg)
    if action == "expect_value":
        sources = [key for key in ("var", "value") if key in params]
        if len(sources) != 1:
            msg = f"{path}: action 'expect_value' requires exactly one of 'var' or 'value'"
            raise ScenarioValidationError(msg)
        matchers = [
            key
            for key in (
                "equals",
                "contains",
                "matches",
                "not_equals",
                "not_contains",
                "not_matches",
            )
            if key in params
        ]
        if len(matchers) != 1:
            msg = (
                f"{path}: action 'expect_value' requires exactly one matcher among "
                "equals, contains, matches, not_equals, not_contains, not_matches"
            )
            raise ScenarioValidationError(msg)
    if action == "expect_exit_code" and not any(key in params for key in ("equals", "not_equals")):
        msg = f"{path}: action 'expect_exit_code' requires 'equals' or 'not_equals'"
        raise ScenarioValidationError(msg)
    if action in {"wait_for", "expect_element"}:
        selector = {key: params[key] for key in FLAT_SELECTOR_KEYS if key in params}
        nested = params.get("element")
        if isinstance(nested, dict):
            selector.update(nested)
        _validate_selector(selector, path, require_criterion=True)
    if action == "expect_screenshot_changed":
        region = params.get("region")
        if isinstance(region, list):
            if len(region) != 4:
                msg = f"{path}.region: must be [x, y, width, height]"
                raise ScenarioValidationError(msg)
            if all(isinstance(v, int) for v in region) and (
                cast("int", region[2]) <= 0 or cast("int", region[3]) <= 0
            ):
                msg = f"{path}.region: width and height must be positive"
                raise ScenarioValidationError(msg)
    if action == "screenshot":
        region = params.get("region")
        if isinstance(region, list) and len(region) != 4:
            msg = f"{path}.region: must be [x, y, width, height]"
            raise ScenarioValidationError(msg)


def _closest_action(action: str) -> str | None:
    import difflib

    matches = difflib.get_close_matches(action, ACTION_SPECS, n=1, cutoff=0.6)
    return matches[0] if matches else None


def _check_variable_cycles(variables: dict[str, str]) -> None:
    """Reject `${a}` -> `${b}` -> `${a}` cycles statically at validation time."""
    edges: dict[str, set[str]] = {name: set() for name in variables}
    for name, value in variables.items():
        for placeholder in _placeholder_names(value):
            if placeholder.startswith("env:"):
                continue
            if placeholder in variables:
                edges[name].add(placeholder)
    visiting: set[str] = set()
    done: set[str] = set()

    def visit(name: str) -> None:
        if name in done:
            return
        if name in visiting:
            msg = f"vars.{name}: cyclic variable reference"
            raise ScenarioValidationError(msg)
        visiting.add(name)
        for target in sorted(edges[name]):
            visit(target)
        visiting.discard(name)
        done.add(name)

    for name in sorted(variables):
        visit(name)


def _validate_session_table(raw: object) -> dict[str, object]:
    if not isinstance(raw, dict):
        msg = f"session: expected a table/object, got {type(raw).__name__}"
        raise ScenarioValidationError(msg)
    for key in raw:
        if key not in SESSION_KEYS:
            msg = f"session: unknown key {key!r}; allowed keys: {', '.join(sorted(SESSION_KEYS))}"
            raise ScenarioValidationError(msg)
    params: dict[str, object] = {}
    for key, spec in _SESSION_SPECS.items():
        if key not in raw:
            continue
        _validate_param_value(spec, raw[key], f"session.{key}")
        params[key] = raw[key]
    for positive in ("width", "height"):
        value = params.get(positive)
        if isinstance(value, int) and value <= 0:
            msg = f"session.{positive}: must be positive"
            raise ScenarioValidationError(msg)
    layout = params.get("layout")
    if layout is not None:
        if isinstance(layout, str) and not layout.strip():
            msg = "session.layout: must not be blank (omit it to keep the system layout)"
            raise ScenarioValidationError(msg)
        isolate = params.get("isolate_home", False)
        if isolate is False:
            msg = (
                "session.layout requires session.isolate_home = true: writing kxkbrc "
                "with a shared HOME would change the user's real keyboard"
            )
            raise ScenarioValidationError(msg)
    return params


def _validate_variables(raw: object, path: str) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        msg = f"{path}: expected a table/object, got {type(raw).__name__}"
        raise ScenarioValidationError(msg)
    variables: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not _IDENTIFIER_RE.match(key):
            msg = f"{path}: variable name {key!r} must be an identifier"
            raise ScenarioValidationError(msg)
        if not isinstance(value, (str, int, float, bool)):
            msg = f"{path}.{key}: variable values must be scalars, got {type(value).__name__}"
            raise ScenarioValidationError(msg)
        variables[key] = _scalar_to_str(value)
    return variables


def _validate_steps(
    raw_steps: object,
    *,
    group: str,
    start_index: int,
    allowed_keys: frozenset[str],
) -> list[Step]:
    if not isinstance(raw_steps, list):
        msg = f"{group}: expected an array of step tables, got {type(raw_steps).__name__}"
        raise ScenarioValidationError(msg)
    steps: list[Step] = []
    for offset, raw_step in enumerate(raw_steps):
        path = f"{group}[{offset}]"
        index = start_index + offset
        (
            action,
            name,
            description,
            timeout,
            save_as,
            params,
        ) = _validate_step_common(raw_step, path, allowed_keys=allowed_keys)
        always = False
        assert isinstance(raw_step, dict)
        if "always" in raw_step:
            if group != "steps":
                msg = f"{path}.always: only main steps may be marked always"
                raise ScenarioValidationError(msg)
            always_value = raw_step["always"]
            if not isinstance(always_value, bool):
                msg = f"{path}.always: expected a boolean"
                raise ScenarioValidationError(msg)
            always = always_value
        if action == "session_start" and (group != "steps" or always):
            msg = (
                f"{path}: session_start must be a normal main step "
                "(not in teardown or marked always)"
            )
            raise ScenarioValidationError(msg)
        default_timeout = (
            _DEFAULT_EXEC_TIMEOUT_MS if action in _EXEC_ACTIONS else _DEFAULT_LOCATOR_TIMEOUT_MS
        )
        steps.append(
            Step(
                index=index,
                action=action,
                name=name,
                description=description,
                timeout_ms=timeout if timeout is not None else default_timeout,
                params=params,
                save_as=save_as,
                always=always,
                group=group,
            )
        )
    return steps


def validate_scenario(
    source: str | Path | Mapping[str, object],
    *,
    variables: Mapping[str, object] | None = None,
) -> Scenario:
    """Validate a scenario file/dict and return the normalized model.

    Raises ScenarioValidationError naming the offending top-level key or step.
    """
    raw_data: dict[str, object]
    source_path: Path | None = None
    if isinstance(source, (str, Path)):
        source_path = Path(source).expanduser()
        raw_data = load_scenario(source_path)
        default_name = source_path.stem
    elif isinstance(source, dict):
        raw_data = copy.deepcopy(source)
        default_name = "scenario"
    else:
        msg = f"scenario source must be a path or a dict/Mapping, got {type(source).__name__}"
        raise ScenarioValidationError(msg)

    for key in raw_data:
        if key not in TOP_LEVEL_KEYS:
            msg = (
                f"{key!r}: unknown top-level key; allowed keys: {', '.join(sorted(TOP_LEVEL_KEYS))}"
            )
            raise ScenarioValidationError(msg)

    name_value = raw_data.get("name", default_name)
    if not isinstance(name_value, str) or not name_value.strip():
        msg = "name: must be a non-empty string"
        raise ScenarioValidationError(msg)
    description = raw_data.get("description", "")
    if not isinstance(description, str):
        msg = "description: must be a string"
        raise ScenarioValidationError(msg)

    variables_declared = _validate_variables(raw_data.get("vars"), "vars")
    override_vars = _validate_variables(dict(variables or {}), "overrides")

    if "session" in raw_data:
        session_config = _validate_session_table(raw_data["session"])
        has_session_table = True
    else:
        session_config = {}
        has_session_table = False
    if not isinstance(raw_data.get("trace", True), bool):
        msg = "trace: expected a boolean"
        raise ScenarioValidationError(msg)
    trace = bool(raw_data.get("trace", True))
    artifacts_dir_value = raw_data.get("artifacts_dir")
    if artifacts_dir_value is not None and not isinstance(artifacts_dir_value, str):
        msg = "artifacts_dir: expected a string"
        raise ScenarioValidationError(msg)

    if "steps" not in raw_data:
        msg = "steps: required array of step tables is missing"
        raise ScenarioValidationError(msg)
    main_steps = _validate_steps(
        raw_data["steps"],
        group="steps",
        start_index=1,
        allowed_keys=MAIN_STEP_KEYS,
    )
    if not main_steps:
        msg = "steps: scenario must contain at least one step"
        raise ScenarioValidationError(msg)
    teardown_steps = _validate_steps(
        raw_data.get("teardown", []),
        group="teardown",
        start_index=len(main_steps) + 1,
        allowed_keys=COMMON_STEP_KEYS,
    )

    explicit_starts = [step for step in main_steps if step.action == "session_start"]
    if explicit_starts and has_session_table:
        msg = (
            f"steps[{explicit_starts[0].index - 1}]: session_start cannot be combined "
            "with a top-level [session] table"
        )
        raise ScenarioValidationError(msg)

    save_names = {
        step.save_as for step in [*main_steps, *teardown_steps] if step.save_as is not None
    }
    allowed_names = set(variables_declared) | set(override_vars) | set(save_names)
    for key, value in variables_declared.items():
        _check_placeholders(value, f"vars.{key}", allowed_names, save_names)
    for key, value in override_vars.items():
        _check_placeholders(value, f"overrides.{key}", allowed_names, save_names)
    _check_placeholders(session_config, "session", allowed_names, save_names)
    if artifacts_dir_value is not None:
        _check_placeholders(artifacts_dir_value, "artifacts_dir", allowed_names, save_names)
    all_steps = [*main_steps, *teardown_steps]
    for step in all_steps:
        group = step.group
        offset = step.index - (1 if group == "steps" else len(main_steps) + 1)
        path = f"{group}[{offset}]"
        _check_placeholders(step.name, f"{path}.name", allowed_names, save_names)
        _check_placeholders(step.description, f"{path}.description", allowed_names, save_names)
        _check_placeholders(step.params, f"{path}.params", allowed_names, save_names)

    merged_variables = {**variables_declared, **override_vars}
    _check_variable_cycles(merged_variables)
    return Scenario(
        name=name_value,
        description=description,
        variables=merged_variables,
        session=session_config,
        has_session_table=has_session_table,
        steps=main_steps,
        teardown=teardown_steps,
        artifacts_dir=artifacts_dir_value,
        trace=trace,
        source_path=source_path,
    )


# ── Interpolation and parameter resolution ───────────────────────────────


def _resolve_scalar(value: object, kind: str, path: str) -> object:
    if kind == "str":
        if not isinstance(value, str):
            msg = f"{path}: expected a string, got {type(value).__name__}"
            raise StepFailure(msg)
        return value
    if kind == "int":
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        if isinstance(value, str):
            try:
                return int(value.strip())
            except ValueError as exc:
                msg = f"{path}: cannot convert {value!r} to an integer"
                raise StepFailure(msg) from exc
        msg = f"{path}: expected an integer, got {type(value).__name__}"
        raise StepFailure(msg)
    if kind == "bool":
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in {"true", "1", "yes"}:
                return True
            if lowered in {"false", "0", "no"}:
                return False
            msg = f"{path}: cannot convert {value!r} to a boolean"
            raise StepFailure(msg)
        msg = f"{path}: expected a boolean, got {type(value).__name__}"
        raise StepFailure(msg)
    if kind == "color":
        return value
    msg = f"{path}: unsupported scalar kind {kind!r}"
    raise StepFailure(msg)


class _Interpolator:
    """Resolve `${var}`, `${env:NAME}` placeholders against vars and saved outputs."""

    def __init__(self, variables: dict[str, str]) -> None:
        self.variables = variables
        self.resolved: dict[str, str] = {}
        self.results: dict[str, str] = {}
        self._resolving: set[str] = set()

    def prepare(self) -> None:
        """Resolve the scenario's own variables (possibly referencing each other)."""
        for key in self.variables:
            self._resolve_variable(key)

    def _resolve_variable(self, name: str) -> str:
        if name in self.resolved:
            return self.resolved[name]
        if name in self._resolving:
            msg = f"vars.{name}: cyclic variable reference"
            raise ScenarioValidationError(msg)
        self._resolving.add(name)
        value = self._substitute_var(self.variables[name], f"vars.{name}")
        self._resolving.discard(name)
        self.resolved[name] = value
        return value

    def _substitute_var(self, text: str, path: str) -> str:
        def replace(match: re.Match[str]) -> str:
            name = match.group(1)
            if name.startswith("env:"):
                env_name = name[4:]
                if env_name not in os.environ:
                    msg = f"{path}: environment variable {env_name!r} is not set"
                    raise ScenarioValidationError(msg)
                return os.environ[env_name]
            if name in self.variables:
                return self._resolve_variable(name)
            msg = f"{path}: unknown variable '${{{name}}}'"
            raise ScenarioValidationError(msg)

        return _PLACEHOLDER_RE.sub(replace, text)

    def _lookup(self, name: str, path: str) -> str:
        if name.startswith("env:"):
            env_name = name[4:]
            if env_name not in os.environ:
                msg = f"{path}: environment variable {env_name!r} is not set"
                raise StepFailure(msg)
            return os.environ[env_name]
        if name in self.results:
            return self.results[name]
        if name in self.resolved:
            return self.resolved[name]
        msg = f"{path}: variable '${{{name}}}' is not defined or has not been saved yet"
        raise StepFailure(msg)

    def interpolate(self, value: object, path: str) -> object:
        if isinstance(value, str):
            return _PLACEHOLDER_RE.sub(lambda m: self._lookup(m.group(1), path), value)
        if isinstance(value, list):
            return [self.interpolate(item, f"{path}[{index}]") for index, item in enumerate(value)]
        if isinstance(value, dict):
            return {key: self.interpolate(item, f"{path}.{key}") for key, item in value.items()}
        return value

    def resolve_params(
        self,
        params: dict[str, object],
        specs: dict[str, ParamSpec],
        path: str,
        *,
        allow_selector_empty: bool = False,
    ) -> dict[str, object]:
        resolved: dict[str, object] = {}
        for key, spec in specs.items():
            if key in params:
                raw: object = params[key]
            elif spec.default is not None:
                raw = spec.default
            else:
                continue
            param_path = f"{path}.{key}"
            resolved[key] = self._resolve_kind(
                raw,
                spec,
                param_path,
                allow_selector_empty=allow_selector_empty or spec.allow_selector_empty,
            )
        return resolved

    def _resolve_kind(
        self,
        raw: object,
        spec: ParamSpec,
        path: str,
        *,
        allow_selector_empty: bool = False,
    ) -> object:
        kind = spec.kind
        if kind == "selector":
            if not isinstance(raw, dict):
                msg = f"{path}: expected a selector table"
                raise StepFailure(msg)
            selector: dict[str, object] = {}
            selector_specs = _selector_params()
            for key, item in raw.items():
                if key not in selector_specs:
                    msg = f"{path}.{key}: unknown selector key"
                    raise StepFailure(msg)
                selector[key] = self._resolve_kind(item, selector_specs[key], f"{path}.{key}")
            if not allow_selector_empty:
                substantive = {
                    "app",
                    "role",
                    "name",
                    "description",
                    "states",
                    "text",
                    "visible",
                    "enabled",
                }
                if not any(key in selector for key in substantive):
                    msg = f"{path}: selector must specify at least one criterion"
                    raise StepFailure(msg)
            return selector
        if kind == "str":
            interpolated = self.interpolate(raw, path)
            assert isinstance(interpolated, str)
            if spec.regex:
                _compile_regex(interpolated, path)
            return interpolated
        if kind in {"int", "bool"}:
            interpolated = self.interpolate(raw, path) if isinstance(raw, str) else raw
            return _resolve_scalar(interpolated, kind, path)
        if kind == "int_list":
            if not isinstance(raw, list):
                msg = f"{path}: expected a list"
                raise StepFailure(msg)
            result: list[int] = []
            for index, item in enumerate(raw):
                interpolated = self.interpolate(item, f"{path}[{index}]")
                result.append(cast("int", _resolve_scalar(interpolated, "int", f"{path}[{index}]")))
            return result
        if kind == "str_list":
            if not isinstance(raw, list):
                msg = f"{path}: expected a list"
                raise StepFailure(msg)
            return [
                str(self.interpolate(item, f"{path}[{index}]")) for index, item in enumerate(raw)
            ]
        if kind == "str_map":
            if not isinstance(raw, dict):
                msg = f"{path}: expected a table"
                raise StepFailure(msg)
            out: dict[str, str] = {}
            for key, item in raw.items():
                interpolated = self.interpolate(item, f"{path}.{key}")
                out[str(key)] = _scalar_to_str(interpolated)
            return out
        if kind == "waypoints":
            if not isinstance(raw, list):
                msg = f"{path}: expected a list of waypoints"
                raise StepFailure(msg)
            points: list[list[int]] = []
            for index, item in enumerate(raw):
                interpolated = self.interpolate(item, f"{path}[{index}]")
                if not isinstance(interpolated, list) or len(interpolated) != 3:
                    msg = f"{path}[{index}]: expected [x, y, dwell_ms]"
                    raise StepFailure(msg)
                points.append(
                    [
                        cast("int", _resolve_scalar(interpolated[axis], "int", f"{path}[{index}]"))
                        for axis in range(3)
                    ]
                )
            return points
        if kind == "color":
            interpolated = self.interpolate(raw, path)
            if isinstance(interpolated, list):
                if len(interpolated) != 3:
                    msg = f"{path}: colour list must have three integers"
                    raise StepFailure(msg)
                return tuple(
                    cast("int", _resolve_scalar(part, "int", f"{path}[{axis}]"))
                    for axis, part in enumerate(interpolated)
                )
            if isinstance(interpolated, str):
                return _parse_color(interpolated, path)
            msg = f"{path}: expected a colour"
            raise StepFailure(msg)
        msg = f"{path}: unsupported parameter kind {kind!r}"
        raise StepFailure(msg)


def _compile_regex(pattern: str, path: str) -> re.Pattern[str]:
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error as exc:
        msg = f"{path}: invalid regular expression {pattern!r}: {exc}"
        raise StepFailure(msg) from exc


def _parse_color(value: str, path: str) -> tuple[int, int, int]:
    text = value.strip()
    if text.startswith("#"):
        hex_part = text[1:]
        if len(hex_part) == 3:
            hex_part = "".join(char * 2 for char in hex_part)
        if len(hex_part) == 6 and re.fullmatch(r"[0-9a-fA-F]{6}", hex_part):
            return (int(hex_part[0:2], 16), int(hex_part[2:4], 16), int(hex_part[4:6], 16))
    msg = f"{path}: colour must be '#rrggbb' (or '#rgb'), got {value!r}"
    raise StepFailure(msg)


@dataclass
class _Selector:
    """Compiled element selector."""

    app: str = ""
    role: re.Pattern[str] | None = None
    name: re.Pattern[str] | None = None
    description: re.Pattern[str] | None = None
    text: re.Pattern[str] | None = None
    states: tuple[str, ...] = ()
    index: int = 0
    visible: bool | None = None
    enabled: bool | None = None
    window_app: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, object], path: str) -> _Selector:
        def pattern(key: str) -> re.Pattern[str] | None:
            value = data.get(key)
            if value is None:
                return None
            return _compile_regex(cast("str", value), f"{path}.{key}")

        states_value = data.get("states")
        states = tuple(cast("list[str]", states_value)) if states_value is not None else ()
        return cls(
            app=str(data.get("app", "")),
            role=pattern("role"),
            name=pattern("name"),
            description=pattern("description"),
            text=pattern("text"),
            states=states,
            index=int(cast("int", data.get("index", 0))),
            visible=cast("bool | None", data.get("visible")),
            enabled=cast("bool | None", data.get("enabled")),
            window_app=str(data.get("window_app", "")),
        )

    def describe(self) -> str:
        parts: list[str] = []
        if self.app:
            parts.append(f"app~{self.app!r}")
        if self.role is not None:
            parts.append(f"role~/{self.role.pattern}/")
        if self.name is not None:
            parts.append(f"name~/{self.name.pattern}/")
        if self.description is not None:
            parts.append(f"description~/{self.description.pattern}/")
        if self.text is not None:
            parts.append(f"text~/{self.text.pattern}/")
        if self.states:
            parts.append(f"states={list(self.states)}")
        if self.visible is not None:
            parts.append(f"visible={self.visible}")
        if self.enabled is not None:
            parts.append(f"enabled={self.enabled}")
        if self.index:
            parts.append(f"index={self.index}")
        return ", ".join(parts) if parts else "any element"

    def matches(self, element: dict[str, object]) -> bool:
        app_name = str(element.get("app_name", ""))
        if self.app and self.app.lower() not in app_name.lower():
            return False
        for pattern, field_name in (
            (self.role, "role"),
            (self.name, "name"),
            (self.description, "description"),
            (self.text, "text"),
        ):
            if pattern is not None and pattern.search(str(element.get(field_name, ""))) is None:
                return False
        states = set(cast("list[str]", element.get("states", [])))
        if self.states and not set(self.states) <= states:
            return False
        if self.visible is not None and ("visible" in states) != self.visible:
            return False
        return not (self.enabled is not None and ("enabled" in states) != self.enabled)

    def select(self, elements: list[dict[str, object]]) -> dict[str, object] | None:
        matches = [element for element in elements if self.matches(element)]
        if self.index < 0 or self.index >= len(matches):
            return None
        return matches[self.index]


# ── Runner ───────────────────────────────────────────────────────────────


class _ScenarioRunner:
    def __init__(
        self,
        scenario: Scenario,
        engine: AutomationEngine,
        *,
        artifacts_dir: Path,
        fail_fast: bool,
        trace: bool,
    ) -> None:
        self.scenario = scenario
        self.engine = engine
        self.artifacts_dir = artifacts_dir
        self.fail_fast = fail_fast
        self.trace_requested = trace
        self.interpolator = _Interpolator(scenario.variables)
        self.results: dict[str, str] = {}
        self.step_results: list[StepResult] = []
        self.warnings: list[str] = []
        self._last_exec_key: str | None = None
        self._exec_exit_codes: dict[str, int | None] = {}
        self._probe_path = artifacts_dir / ".probe.png"
        self._compositing = engine.compositing_type

    def _can_trace(self) -> bool:
        return self.trace_requested and self._compositing not in ("qpainter", "none")

    def _trace_skipped_reason(self) -> str | None:
        if self._can_trace():
            return None
        if not self.trace_requested:
            return "disabled by scenario"
        return f"software compositing ({self._compositing or 'unknown'})"

    # ── Helpers ──────────────────────────────────────────────────────────

    def _interp(self, value: object, path: str) -> object:
        return self.interpolator.interpolate(value, path)

    def _lookup_result(self, name: str, path: str) -> str:
        if name in self.results:
            return self.results[name]
        if name in self.interpolator.resolved:
            return self.interpolator.resolved[name]
        msg = f"{path}: variable {name!r} has not been saved yet"
        raise StepFailure(msg)

    def _store(self, key: str, value: str) -> None:
        self.results[key] = value
        self.interpolator.results[key] = value

    def _store_extras(self, save_as: str | None, extras: dict[str, str]) -> dict[str, str]:
        stored: dict[str, str] = {}
        if save_as is None:
            return stored
        for key, value in extras.items():
            full_key = f"{save_as}.{key}"
            self._store(full_key, value)
            stored[full_key] = value
        return stored

    def _slug(self, text: str) -> str:
        slug = re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_").lower()
        return slug[:60] or "step"

    def _artifact_name(self, step: Step, base: str) -> str:
        return f"{step.index:02d}_{base}.png"

    def _step_slug(
        self,
        step: Step,
        params: dict[str, object] | None = None,
        resolved_name: str | None = None,
    ) -> str:
        source = resolved_name if resolved_name is not None else step.name
        if not source and params is not None and isinstance(params.get("filename"), str):
            source = cast("str", params["filename"])
        if not source:
            source = step.action
        return self._slug(source)

    def _capture(
        self,
        step: Step,
        destination: Path,
        *,
        include_cursor: bool = False,
        region: list[int] | None = None,
        window: str = "",
    ) -> Path:
        return self.engine.capture_screenshot(
            include_cursor=include_cursor,
            region=region,
            window=window,
            destination=destination,
        )

    def _poll(
        self,
        target: str,
        timeout_ms: int,
        check: Callable[[], tuple[bool, object, str]],
        *,
        retry_errors: bool = True,
    ) -> object:
        started = time.monotonic()
        deadline = started + timeout_ms / 1000.0
        last = "no observation yet"
        while True:
            try:
                ok, value, observation = check()
            except RuntimeError as exc:
                if not retry_errors:
                    raise StepFailure(str(exc)) from exc
                ok, value, observation = False, None, f"engine error: {exc}"
            if ok:
                return value
            last = observation or last
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                elapsed = round((time.monotonic() - started) * 1000)
                msg = (
                    f"timed out after {elapsed}ms (limit {timeout_ms}ms) waiting for "
                    f"{target}; last observation: {last}"
                )
                raise StepFailure(msg)
            time.sleep(min(_POLL_INTERVAL_S, remaining))

    def _window_matches(
        self,
        window: dict[str, object],
        app_pattern: re.Pattern[str] | None,
        title_pattern: re.Pattern[str] | None,
    ) -> bool:
        app = str(window.get("app", ""))
        caption = str(window.get("caption", ""))
        if app_pattern is not None and (
            app_pattern.search(app) is None and app_pattern.search(caption) is None
        ):
            return False
        return not (title_pattern is not None and title_pattern.search(caption) is None)

    def _compile_window_patterns(
        self, params: dict[str, object], path: str
    ) -> tuple[re.Pattern[str] | None, re.Pattern[str] | None]:
        app_value = params.get("app")
        title_value = params.get("title")
        app_pattern = (
            _compile_regex(cast("str", app_value), f"{path}.app") if app_value is not None else None
        )
        title_pattern = (
            _compile_regex(cast("str", title_value), f"{path}.title")
            if title_value is not None
            else None
        )
        return app_pattern, title_pattern

    def _window_target(
        self, app_pattern: re.Pattern[str] | None, title_pattern: re.Pattern[str] | None
    ) -> str:
        parts: list[str] = []
        if app_pattern is not None:
            parts.append(f"window app~/{app_pattern.pattern}/")
        if title_pattern is not None:
            parts.append(f"title~/{title_pattern.pattern}/")
        return ", ".join(parts)

    def _find_window(
        self,
        app_pattern: re.Pattern[str] | None,
        title_pattern: re.Pattern[str] | None,
    ) -> dict[str, object] | None:
        windows = self.engine.query_windows()
        matches = [
            window for window in windows if self._window_matches(window, app_pattern, title_pattern)
        ]
        if not matches:
            return None
        active = [window for window in matches if window.get("active")]
        return active[0] if active else matches[0]

    def _window_for_element(
        self,
        element: dict[str, object],
        selector: _Selector,
    ) -> dict[str, object] | None:
        needle = selector.window_app or str(element.get("app_name", ""))
        windows = self.engine.query_windows()
        matches: list[dict[str, object]] = []
        for window in windows:
            app = str(window.get("app", "")).lower()
            caption = str(window.get("caption", "")).lower()
            needle_lower = needle.lower()
            if not needle_lower or needle_lower in app or needle_lower in caption:
                matches.append(window)
        if not matches:
            return None
        active = [window for window in matches if window.get("active")]
        return active[0] if active else matches[0]

    def _resolve_point(
        self,
        step: Step,
        params: dict[str, object],
        path: str,
        *,
        element_key: str = "element",
        x_key: str = "x",
        y_key: str = "y",
    ) -> tuple[int, int, dict[str, object] | None]:
        selector_raw = params.get(element_key)
        if selector_raw is not None:
            selector = _Selector.from_dict(
                cast("dict[str, object]", selector_raw), f"{path}.{element_key}"
            )
            target = selector.describe()
            found = self._poll(
                target,
                step.timeout_ms,
                lambda: self._element_point_check(selector),
            )
            element, _window, center_x, center_y = cast(
                "tuple[dict[str, object], dict[str, object], int, int]", found
            )
            return center_x, center_y, element
        return int(cast("int", params[x_key])), int(cast("int", params[y_key])), None

    def _element_point_check(self, selector: _Selector) -> tuple[bool, object, str]:
        elements = self.engine.query_elements(query="", app_name=selector.app)
        element = selector.select(elements)
        if element is None:
            return False, None, f"no element matching {selector.describe()}"
        window = self._window_for_element(element, selector)
        if window is None:
            return (
                False,
                None,
                f"element matched but no KWin window for app {element.get('app_name', '')!r}",
            )
        client = cast("dict[str, object]", window["client"])
        center_x = (
            int(cast("int", client["x"]))
            + int(cast("int", element.get("x", 0)))
            + int(cast("int", element.get("width", 0))) // 2
        )
        center_y = (
            int(cast("int", client["y"]))
            + int(cast("int", element.get("y", 0)))
            + int(cast("int", element.get("height", 0))) // 2
        )
        return True, (element, window, center_x, center_y), ""

    def _global_center_best_effort(
        self, element: dict[str, object], selector: _Selector | None = None
    ) -> tuple[int, int]:
        local_x = (
            int(cast("int", element.get("x", 0))) + int(cast("int", element.get("width", 0))) // 2
        )
        local_y = (
            int(cast("int", element.get("y", 0))) + int(cast("int", element.get("height", 0))) // 2
        )
        try:
            windows = self.engine.query_windows()
        except RuntimeError:
            return local_x, local_y
        needle = (selector.window_app if selector else "") or str(element.get("app_name", ""))
        matches = [
            window
            for window in windows
            if not needle
            or needle.lower() in str(window.get("app", "")).lower()
            or needle.lower() in str(window.get("caption", "")).lower()
        ]
        if not matches:
            return local_x, local_y
        active = [window for window in matches if window.get("active")]
        window = active[0] if active else matches[0]
        client = cast("dict[str, object]", window["client"])
        return int(cast("int", client["x"])) + local_x, int(cast("int", client["y"])) + local_y

    def _element_extras(self, element: dict[str, object]) -> dict[str, str]:
        return {
            "app": str(element.get("app_name", "")),
            "role": str(element.get("role", "")),
            "name": str(element.get("name", "")),
            "text": str(element.get("text", "")),
        }

    def _ensure_focused(self, step: Step, pattern: re.Pattern[str], path: str) -> None:
        target = f"active window matching /{pattern.pattern}/"

        def check() -> tuple[bool, object, str]:
            windows = self.engine.query_windows()
            matches = [
                window
                for window in windows
                if pattern.search(str(window.get("app", ""))) is not None
                or pattern.search(str(window.get("caption", ""))) is not None
            ]
            if not matches:
                return False, None, "no matching window"
            active = [window for window in matches if window.get("active")]
            if active:
                return True, active[0], ""
            target_window = matches[0]
            result = self.engine.focus_window(
                app_name=str(target_window.get("app", "")),
                title=str(target_window.get("caption", "")),
            )
            if result.startswith("Failed to focus"):
                return False, None, result
            return (
                False,
                None,
                f"window {target_window.get('app')} "
                f"{target_window.get('caption')!r} is not active yet",
            )

        self._poll(target, step.timeout_ms, check)

    # ── Session lifecycle ────────────────────────────────────────────────

    def _start_session(self, params: dict[str, object], path: str) -> str:
        env = cast("dict[str, str] | None", params.get("env"))
        layout = cast("str | None", params.get("layout"))
        kwin_binary = cast("str | None", params.get("kwin_binary"))
        result = self.engine.session_start(
            app_command=cast("str", params.get("app", "")),
            screen_width=cast("int", params.get("width", 1280)),
            screen_height=cast("int", params.get("height", 800)),
            enable_clipboard=cast("bool", params.get("enable_clipboard", False)),
            keep_screenshots=cast("bool", params.get("keep_screenshots", False)),
            isolate_home=cast("bool", params.get("isolate_home", False)),
            keep_home=cast("bool", params.get("keep_home", False)),
            layout=layout,
            env=env,
            kwin_binary=kwin_binary,
        )
        if not str(result).startswith("Session started"):
            msg = f"{path}: session_start failed: {result}"
            raise ScenarioExecutionError(msg)
        observed = self.engine.compositing_type
        if observed:
            self._compositing = observed
        return str(result)

    # ── Step execution ───────────────────────────────────────────────────

    def _execute(self, step: Step) -> StepResult:
        started = time.monotonic()
        result = StepResult(
            index=step.index,
            action=step.action,
            name=step.name,
            status="passed",
            duration_ms=0,
        )
        params: dict[str, object] | None = None
        try:
            step_name = cast("str", self._interp(step.name, f"step {step.index}.name"))
            result.name = step_name
            params = self.interpolator.resolve_params(
                step.params,
                ACTION_SPECS[step.action].params,
                f"steps[{step.index}] ({step.action})",
            )
            handler = _ACTION_HANDLERS[step.action]
            outcome = handler(self, step, params)
            result.detail = _truncate(outcome.detail)
            result.saved = {}
            if step.save_as is not None:
                if outcome.value is not None:
                    self._store(step.save_as, outcome.value)
                    result.saved[step.save_as] = outcome.value
                extras = self._store_extras(step.save_as, outcome.extras)
                result.saved.update(extras)
            if outcome.exec_key is not None or outcome.exec_exit_code is not None:
                key = step.save_as or f"step_{step.index}"
                self._last_exec_key = key
                self._exec_exit_codes[key] = outcome.exec_exit_code
        except StepFailure as exc:
            result.status = "failed"
            result.error = f"step {step.index} ({step.action}) failed: {exc}"
        except Exception as exc:
            result.status = "failed"
            result.error = f"step {step.index} ({step.action}) failed: {type(exc).__name__}: {exc}"
        result.duration_ms = round((time.monotonic() - started) * 1000)

        if result.status == "passed":
            self._auto_trace(step, result, params)
        else:
            self._failure_screenshot(step, result)
        return result

    def _auto_trace(
        self,
        step: Step,
        result: StepResult,
        params: dict[str, object] | None,
    ) -> None:
        if not self._can_trace() or not self.engine.has_active_session:
            return
        if step.action in {"screenshot", "session_stop"}:
            return
        destination = self.artifacts_dir / self._artifact_name(
            step, self._step_slug(step, params, result.name)
        )
        try:
            self._capture(step, destination)
        except Exception as exc:
            message = f"trace screenshot failed for step {step.index}: {exc}"
            result.warnings.append(message)
            self.warnings.append(message)
            return
        result.artifacts.append(str(destination))

    def _failure_screenshot(self, step: Step, result: StepResult) -> None:
        destination = self.artifacts_dir / (
            f"failure_{step.index:02d}_{self._step_slug(step, resolved_name=result.name)}.png"
        )
        try:
            self._capture(step, destination)
        except Exception as exc:
            message = f"failure screenshot failed for step {step.index}: {exc}"
            result.warnings.append(message)
            self.warnings.append(message)
            return
        result.failure_screenshot = str(destination)
        result.artifacts.append(str(destination))

    def _run_step(self, step: Step) -> StepResult:
        result = self._execute(step)
        self.step_results.append(result)
        return result

    def _skipped(self, step: Step, reason: str) -> StepResult:
        return StepResult(
            index=step.index,
            action=step.action,
            name=step.name,
            status="skipped",
            duration_ms=0,
            detail=reason,
        )

    def run(self) -> ScenarioReport:
        started_at = datetime.now(UTC).isoformat()
        started_monotonic = time.monotonic()
        interrupted = False
        top_error: dict[str, object] | None = None

        auto_start = not any(
            step.action == "session_start" for step in self.scenario.steps if not step.always
        )
        main_steps = [step for step in self.scenario.steps if not step.always]
        always_steps = [step for step in self.scenario.steps if step.always]
        teardown_steps = list(self.scenario.teardown)

        try:
            try:
                self.interpolator.prepare()
                if auto_start:
                    session_params = self.interpolator.resolve_params(
                        self.scenario.session, _SESSION_SPECS, "session"
                    )
                    self._start_session(session_params, "session")
                self._run_main_steps(main_steps)
            except KeyboardInterrupt:
                interrupted = True
                top_error = {
                    "step": None,
                    "action": None,
                    "message": "interrupted by SIGINT",
                    "failure_screenshot": None,
                }
            except (ScenarioExecutionError, ScenarioValidationError) as exc:
                top_error = {
                    "step": None,
                    "action": None,
                    "message": str(exc),
                    "failure_screenshot": None,
                }
            finally:
                try:
                    self._run_cleanup_steps(always_steps, teardown_steps)
                except KeyboardInterrupt:
                    interrupted = True
                    if top_error is None:
                        top_error = {
                            "step": None,
                            "action": None,
                            "message": "interrupted by SIGINT during teardown",
                            "failure_screenshot": None,
                        }
        finally:
            if self.engine.has_active_session:
                try:
                    self.engine.session_stop()
                except Exception as exc:
                    message = f"implicit session_stop failed: {exc}"
                    self.warnings.append(message)

        failed_steps = [step for step in self.step_results if step.status == "failed"]
        if failed_steps and top_error is None:
            first = failed_steps[0]
            top_error = {
                "step": first.index,
                "action": first.action,
                "message": first.error,
                "failure_screenshot": first.failure_screenshot,
            }
        status = "passed"
        if interrupted:
            status = "interrupted"
        elif failed_steps or top_error is not None:
            status = "failed"

        finished_at = datetime.now(UTC).isoformat()
        duration_ms = round((time.monotonic() - started_monotonic) * 1000)
        try:
            report_name = cast("str", self._interp(self.scenario.name, "name"))
        except StepFailure:
            report_name = self.scenario.name
        try:
            report_description = cast("str", self._interp(self.scenario.description, "description"))
        except StepFailure:
            report_description = self.scenario.description
        report = ScenarioReport(
            name=report_name,
            description=report_description,
            status=status,
            artifacts_dir=self.artifacts_dir,
            started_at=started_at,
            finished_at=finished_at,
            duration_ms=duration_ms,
            scenario_path=str(self.scenario.source_path) if self.scenario.source_path else None,
            variables=dict(self.interpolator.resolved),
            saved=dict(self.results),
            steps=self.step_results,
            error=top_error,
            warnings=self.warnings,
            trace=self._can_trace(),
            trace_skipped_reason=self._trace_skipped_reason(),
        )
        report.report_json_path = self.artifacts_dir / "report.json"
        report.report_txt_path = self.artifacts_dir / "report.txt"
        report.report_json_path.write_text(
            json.dumps(report.to_dict(), indent=2) + "\n", encoding="utf-8"
        )
        report.report_txt_path.write_text(report.summary_text() + "\n", encoding="utf-8")
        return report

    def _run_main_steps(self, steps: list[Step]) -> None:
        failed = False
        for step in steps:
            if failed and self.fail_fast:
                self.step_results.append(
                    self._skipped(step, "skipped after earlier failure (fail-fast)")
                )
                continue
            result = self._run_step(step)
            if result.status == "failed":
                failed = True

    def _run_cleanup_steps(self, always_steps: list[Step], teardown_steps: list[Step]) -> None:
        for step in [*always_steps, *teardown_steps]:
            self._run_step(step)


@dataclass
class _Outcome:
    detail: str
    value: str | None = None
    extras: dict[str, str] = field(default_factory=dict)
    exec_key: str | None = None
    exec_exit_code: int | None = None


def _truncate(text: str, limit: int = _DETAIL_LIMIT) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "… (truncated)"


# ── Action handlers ──────────────────────────────────────────────────────


def _action_session_start(
    runner: _ScenarioRunner, step: Step, params: dict[str, object]
) -> _Outcome:
    _ = step
    result = runner._start_session(params, "session_start")
    return _Outcome(detail=result.splitlines()[0], value=result)


def _action_session_stop(
    runner: _ScenarioRunner, step: Step, params: dict[str, object]
) -> _Outcome:
    _ = step, params
    result = runner.engine.session_stop()
    if result.startswith("No session running."):
        return _Outcome(detail=result, value=result)
    if "Session stopped" not in result and "Disconnected" not in result:
        msg = f"session_stop failed: {result}"
        raise StepFailure(msg)
    return _Outcome(detail=result, value=result)


def _action_launch_app(runner: _ScenarioRunner, step: Step, params: dict[str, object]) -> _Outcome:
    _ = step
    result = runner.engine.launch_app(
        command=cast("str", params["command"]),
        env=cast("dict[str, str] | None", params.get("env")),
    )
    extras: dict[str, str] = {}
    match = re.search(r"\(PID=(\d+)\)", result)
    if match is not None:
        extras["pid"] = match.group(1)
    return _Outcome(detail=result, value=result, extras=extras)


def _action_wait_for_window(
    runner: _ScenarioRunner, step: Step, params: dict[str, object]
) -> _Outcome:
    path = f"steps[{step.index}].wait_for_window"
    app_pattern, title_pattern = runner._compile_window_patterns(params, path)
    target = runner._window_target(app_pattern, title_pattern)

    def check() -> tuple[bool, object, str]:
        window = runner._find_window(app_pattern, title_pattern)
        if window is None:
            windows = runner.engine.query_windows()
            return False, None, f"no matching window among {len(windows)} present"
        return True, window, ""

    window = cast(
        "dict[str, object]",
        runner._poll(target, step.timeout_ms, check),
    )
    caption = str(window.get("caption", ""))
    client = cast("dict[str, object]", window.get("client", {}))
    frame = cast("dict[str, object]", window.get("frame", {}))
    extras = {
        "app": str(window.get("app", "")),
        "pid": str(window.get("pid", "")),
        "client": ",".join(str(client.get(key, "")) for key in ("x", "y", "width", "height")),
        "frame": ",".join(str(frame.get(key, "")) for key in ("x", "y", "width", "height")),
    }
    return _Outcome(
        detail=f"window appeared: {window.get('app')} {caption!r}",
        value=caption,
        extras=extras,
    )


def _action_window_list(runner: _ScenarioRunner, step: Step, params: dict[str, object]) -> _Outcome:
    _ = step
    result = runner.engine.window_list(
        app_name=cast("str", params.get("app", "")),
        title=cast("str", params.get("title", "")),
    )
    if result.startswith("Window list unavailable"):
        msg = f"window_list failed: {result}"
        raise StepFailure(msg)
    return _Outcome(detail=result, value=result)


def _action_window_geometry(
    runner: _ScenarioRunner, step: Step, params: dict[str, object]
) -> _Outcome:
    _ = step
    result = runner.engine.window_geometry(app_name=cast("str", params.get("app", "")))
    if result.startswith("Window geometry unavailable"):
        msg = f"window_geometry failed: {result}"
        raise StepFailure(msg)
    return _Outcome(detail=result, value=result)


def _action_window_focus(
    runner: _ScenarioRunner, step: Step, params: dict[str, object]
) -> _Outcome:
    path = f"steps[{step.index}].window_focus"
    app_pattern, title_pattern = runner._compile_window_patterns(params, path)
    target = runner._window_target(app_pattern, title_pattern)

    def check() -> tuple[bool, object, str]:
        window = runner._find_window(app_pattern, title_pattern)
        if window is None:
            return False, None, "no matching window"
        result = runner.engine.focus_window(
            app_name=str(window.get("app", "")),
            title=str(window.get("caption", "")),
        )
        if result.startswith("Failed to focus"):
            return False, None, result
        if result.startswith("No window matches"):
            return False, None, result
        return True, window, ""

    window = cast("dict[str, object]", runner._poll(target, step.timeout_ms, check))

    def active_check() -> tuple[bool, object, str]:
        windows = runner.engine.query_windows()
        for candidate in windows:
            if (
                str(candidate.get("app", "")) == str(window.get("app", ""))
                and str(candidate.get("caption", "")) == str(window.get("caption", ""))
                and candidate.get("active")
            ):
                return True, candidate, ""
        return False, None, "activation was requested but the window is not active yet"

    runner._poll(target, step.timeout_ms, active_check)
    caption = str(window.get("caption", ""))
    extras = {"app": str(window.get("app", "")), "pid": str(window.get("pid", ""))}
    return _Outcome(
        detail=f"focused: {window.get('app')} {caption!r}", value=caption, extras=extras
    )


def _action_window_resize(
    runner: _ScenarioRunner, step: Step, params: dict[str, object]
) -> _Outcome:
    path = f"steps[{step.index}].window_resize"
    app_pattern, title_pattern = runner._compile_window_patterns(params, path)
    target = runner._window_target(app_pattern, title_pattern)

    def check() -> tuple[bool, object, str]:
        window = runner._find_window(app_pattern, title_pattern)
        if window is None:
            return False, None, "no matching window"
        return True, window, ""

    window = cast("dict[str, object]", runner._poll(target, step.timeout_ms, check))
    result = runner.engine.window_move_resize(
        app_name=str(window.get("app", "")),
        title=str(window.get("caption", "")),
        x=cast("int | None", params.get("x")),
        y=cast("int | None", params.get("y")),
        width=cast("int | None", params.get("width")),
        height=cast("int | None", params.get("height")),
    )
    if not result.startswith("Moved/resized:"):
        msg = f"window_resize failed: {result}"
        raise StepFailure(msg)
    caption = str(window.get("caption", ""))
    return _Outcome(
        detail=result,
        value=caption,
        extras={"app": str(window.get("app", "")), "pid": str(window.get("pid", ""))},
    )


def _action_window_close(
    runner: _ScenarioRunner, step: Step, params: dict[str, object]
) -> _Outcome:
    path = f"steps[{step.index}].window_close"
    app_pattern, title_pattern = runner._compile_window_patterns(params, path)
    target = runner._window_target(app_pattern, title_pattern)

    def check() -> tuple[bool, object, str]:
        window = runner._find_window(app_pattern, title_pattern)
        if window is None:
            return False, None, "no matching window"
        return True, window, ""

    window = cast("dict[str, object]", runner._poll(target, step.timeout_ms, check))
    result = runner.engine.window_close(
        app_name=str(window.get("app", "")),
        title=str(window.get("caption", "")),
    )
    if not result.startswith("Closed:"):
        msg = f"window_close failed: {result}"
        raise StepFailure(msg)
    caption = str(window.get("caption", ""))
    return _Outcome(
        detail=result,
        value=caption,
        extras={"app": str(window.get("app", "")), "pid": str(window.get("pid", ""))},
    )


def _selector_from_step_params(params: dict[str, object], path: str) -> _Selector:
    selector_data = {key: params[key] for key in FLAT_SELECTOR_KEYS if key in params}
    nested = params.get("element")
    if isinstance(nested, dict):
        selector_data.update(nested)
    if not any(
        key in selector_data
        for key in (
            "app",
            "role",
            "name",
            "description",
            "states",
            "text",
            "visible",
            "enabled",
        )
    ):
        msg = f"{path}: selector must specify at least one criterion"
        raise StepFailure(msg)
    return _Selector.from_dict(selector_data, path)


def _action_wait_for(runner: _ScenarioRunner, step: Step, params: dict[str, object]) -> _Outcome:
    selector = _selector_from_step_params(params, f"steps[{step.index}].wait_for")
    target = selector.describe()

    def check() -> tuple[bool, object, str]:
        elements = runner.engine.query_elements(query="", app_name=selector.app)
        element = selector.select(elements)
        if element is None:
            return False, None, f"no element matching {target} ({len(elements)} elements scanned)"
        return True, element, ""

    element = cast("dict[str, object]", runner._poll(target, step.timeout_ms, check))
    center_x, center_y = runner._global_center_best_effort(element, selector)
    return _Outcome(
        detail=(f"found {element.get('role')} {element.get('name')!r} at ({center_x}, {center_y})"),
        value=f"{center_x},{center_y}",
        extras=runner._element_extras(element),
    )


def _action_expect_element(
    runner: _ScenarioRunner, step: Step, params: dict[str, object]
) -> _Outcome:
    selector = _selector_from_step_params(params, f"steps[{step.index}].expect_element")
    present = bool(params.get("present", True))
    target = f"element {selector.describe()} to be {'present' if present else 'absent'}"

    def check() -> tuple[bool, object, str]:
        elements = runner.engine.query_elements(query="", app_name=selector.app)
        element = selector.select(elements)
        if present:
            if element is None:
                return (
                    False,
                    None,
                    f"no element matching {selector.describe()} among {len(elements)}",
                )
            return True, element, ""
        if element is not None:
            return (
                False,
                None,
                f"element still matches: {element.get('role')} {element.get('name')!r}",
            )
        return True, None, ""

    found = runner._poll(target, step.timeout_ms, check)
    if not present:
        return _Outcome(detail=f"element absent: {selector.describe()}")
    element = cast("dict[str, object]", found)
    center_x, center_y = runner._global_center_best_effort(element, selector)
    return _Outcome(
        detail=(
            f"element present: {element.get('role')} {element.get('name')!r} "
            f"at ({center_x}, {center_y})"
        ),
        value=f"{center_x},{center_y}",
        extras=runner._element_extras(element),
    )


def _action_expect_text(runner: _ScenarioRunner, step: Step, params: dict[str, object]) -> _Outcome:
    text_pattern = _compile_regex(
        cast("str", params["text"]), f"steps[{step.index}].expect_text.text"
    )
    app_filter = cast("str", params.get("app", ""))
    target = f"AT-SPI2 text matching /{text_pattern.pattern}/"

    def check() -> tuple[bool, object, str]:
        elements = runner.engine.query_elements(query="", app_name=app_filter)
        for element in elements:
            for field_name in ("name", "description", "text"):
                value = str(element.get(field_name, ""))
                if value and text_pattern.search(value) is not None:
                    return True, (element, value, field_name), ""
        return False, None, f"{len(elements)} elements scanned, no match"

    element, matched_text, field_name = cast(
        "tuple[dict[str, object], str, str]",
        runner._poll(target, step.timeout_ms, check),
    )
    return _Outcome(
        detail=f"matched {field_name}={matched_text!r} on {element.get('role')}",
        value=matched_text,
        extras=runner._element_extras(element),
    )


def _action_expect_window(
    runner: _ScenarioRunner, step: Step, params: dict[str, object]
) -> _Outcome:
    path = f"steps[{step.index}].expect_window"
    app_pattern, title_pattern = runner._compile_window_patterns(params, path)
    present = bool(params.get("present", True))
    target = (
        f"{runner._window_target(app_pattern, title_pattern)} to be "
        f"{'present' if present else 'absent'}"
    )

    def check() -> tuple[bool, object, str]:
        windows = runner.engine.query_windows()
        matches = [
            window
            for window in windows
            if runner._window_matches(window, app_pattern, title_pattern)
        ]
        if present:
            if not matches:
                return False, None, f"no match among {len(windows)} windows"
            active = [window for window in matches if window.get("active")]
            return True, (active[0] if active else matches[0]), ""
        if matches:
            return (
                False,
                None,
                f"window still present: {matches[0].get('app')} {matches[0].get('caption')!r}",
            )
        return True, None, ""

    found = runner._poll(target, step.timeout_ms, check)
    if not present:
        return _Outcome(detail=f"window absent: {target}")
    window = cast("dict[str, object]", found)
    caption = str(window.get("caption", ""))
    return _Outcome(
        detail=f"window present: {window.get('app')} {caption!r}",
        value=caption,
        extras={"app": str(window.get("app", "")), "pid": str(window.get("pid", ""))},
    )


def _action_expect_value(
    runner: _ScenarioRunner, step: Step, params: dict[str, object]
) -> _Outcome:
    if "var" in params:
        variable_name = cast("str", params["var"])
        actual = runner._lookup_result(variable_name, f"steps[{step.index}].expect_value.var")
    else:
        actual = cast("str", params["value"])
    matcher_keys = (
        "equals",
        "contains",
        "matches",
        "not_equals",
        "not_contains",
        "not_matches",
    )
    matcher = next(key for key in matcher_keys if key in params)
    expected = cast("str", params[matcher])
    if matcher in {"equals", "not_equals"}:
        ok = actual == expected
    elif matcher in {"contains", "not_contains"}:
        ok = expected in actual
    else:
        pattern = _compile_regex(expected, f"steps[{step.index}].expect_value.{matcher}")
        ok = pattern.search(actual) is not None
    if matcher.startswith("not_"):
        ok = not ok
    if not ok:
        msg = (
            f"value {actual!r} does not satisfy {matcher} {expected!r}"
            if not matcher.startswith("not_")
            else f"value {actual!r} unexpectedly satisfies {matcher} {expected!r}"
        )
        raise StepFailure(msg)
    return _Outcome(
        detail=f"value {actual!r} satisfies {matcher} {expected!r}",
        value=actual,
    )


def _action_expect_exit_code(
    runner: _ScenarioRunner, step: Step, params: dict[str, object]
) -> _Outcome:
    key = cast("str", params.get("step", "")) or runner._last_exec_key
    if key is None:
        msg = "no exec step has run yet"
        raise StepFailure(msg)
    if key not in runner._exec_exit_codes:
        msg = f"no exec step named {key!r} (known: {sorted(runner._exec_exit_codes)})"
        raise StepFailure(msg)
    actual = runner._exec_exit_codes[key]
    if "equals" in params:
        expected = cast("int", params["equals"])
        if actual != expected:
            msg = f"exit code was {actual}, expected {expected}"
            raise StepFailure(msg)
        detail = f"exit code == {expected}"
    else:
        forbidden = cast("int", params["not_equals"])
        if actual == forbidden:
            msg = f"exit code was {actual}, expected it not to equal {forbidden}"
            raise StepFailure(msg)
        detail = f"exit code != {forbidden} (was {actual})"
    return _Outcome(detail=detail, value=str(actual))


def _action_expect_screenshot_changed(
    runner: _ScenarioRunner, step: Step, params: dict[str, object]
) -> _Outcome:
    from PIL import Image, ImageChops

    path = f"steps[{step.index}].expect_screenshot_changed"
    reference_text = cast("str", params["reference"])
    reference_path = Path(reference_text)
    if not reference_path.is_absolute():
        reference_path = runner.artifacts_dir / reference_path
    if not reference_path.is_file():
        msg = f"{path}.reference: reference screenshot not found: {reference_path}"
        raise StepFailure(msg)
    try:
        with Image.open(reference_path) as opened:
            reference = opened.convert("RGB")
    except OSError as exc:
        msg = f"{path}.reference: cannot read reference screenshot {reference_path}: {exc}"
        raise StepFailure(msg) from exc
    region = cast("list[int] | None", params.get("region"))
    if region is not None:
        ref_x, ref_y, ref_w, ref_h = region
        if ref_x < 0 or ref_y < 0 or ref_w <= 0 or ref_h <= 0:
            msg = f"{path}.region: invalid region {region}"
            raise StepFailure(msg)
        if ref_x + ref_w > reference.width or ref_y + ref_h > reference.height:
            msg = (
                f"{path}.region: region {region} exceeds reference image "
                f"{reference.width}x{reference.height}"
            )
            raise StepFailure(msg)
        reference = reference.crop((ref_x, ref_y, ref_x + ref_w, ref_y + ref_h))
    tolerance = cast("int", params.get("tolerance", 8))
    minimum = cast("int", params.get("min_changed_pixels", 1))
    include_cursor = cast("bool", params.get("include_cursor", False))

    def count_changed(current_path: Path) -> tuple[int, int, int]:
        with Image.open(current_path) as opened:
            current = opened.convert("RGB")
        if region is not None:
            x, y, width, height = region
            if x + width > current.width or y + height > current.height:
                msg = (
                    f"captured screenshot {current.width}x{current.height} is smaller "
                    f"than region {region}"
                )
                raise StepFailure(msg)
            current = current.crop((x, y, x + width, y + height))
        if current.size != reference.size:
            return -1, current.width, current.height
        diff = ImageChops.difference(reference, current)
        red, green, blue = diff.split()
        max_channel = ImageChops.lighter(ImageChops.lighter(red, green), blue)
        mask = max_channel.point(lambda value: 255 if value > tolerance else 0)
        return int(mask.histogram()[255]), current.width, current.height

    def check() -> tuple[bool, object, str]:
        runner._capture(step, runner._probe_path, include_cursor=include_cursor)
        changed, width, height = count_changed(runner._probe_path)
        if changed < 0:
            return (
                False,
                None,
                f"captured size {width}x{height} differs from reference "
                f"{reference.width}x{reference.height}",
            )
        if changed >= minimum:
            return True, changed, ""
        return False, None, f"only {changed} changed pixels (need >= {minimum})"

    target = f"screen to change by >= {minimum} pixel(s) vs {reference_path.name}"
    try:
        changed = cast("int", runner._poll(target, step.timeout_ms, check))
    finally:
        runner._probe_path.unlink(missing_ok=True)
    return _Outcome(
        detail=f"{changed} pixels changed (tolerance {tolerance}, need >= {minimum})",
        value=str(changed),
    )


def _action_expect_pixel(
    runner: _ScenarioRunner, step: Step, params: dict[str, object]
) -> _Outcome:
    from PIL import Image

    x = cast("int", params["x"])
    y = cast("int", params["y"])
    expected = cast("tuple[int, int, int]", params["color"])
    tolerance = cast("int", params.get("tolerance", 8))
    target = (
        f"pixel ({x}, {y}) to be within {tolerance} of "
        f"#{expected[0]:02x}{expected[1]:02x}{expected[2]:02x}"
    )

    def check() -> tuple[bool, object, str]:
        runner._capture(step, runner._probe_path)
        with Image.open(runner._probe_path) as opened:
            image = opened.convert("RGB")
        if x < 0 or y < 0 or x >= image.width or y >= image.height:
            return False, None, f"pixel ({x}, {y}) outside captured {image.width}x{image.height}"
        sample = cast("tuple[int, int, int]", image.getpixel((x, y)))
        if all(abs(sample[axis] - expected[axis]) <= tolerance for axis in range(3)):
            return True, sample, ""
        return (
            False,
            None,
            f"pixel ({x}, {y}) is #{sample[0]:02x}{sample[1]:02x}{sample[2]:02x}",
        )

    try:
        sample = cast("tuple[int, int, int]", runner._poll(target, step.timeout_ms, check))
    finally:
        runner._probe_path.unlink(missing_ok=True)
    return _Outcome(
        detail=(
            f"pixel ({x}, {y}) is #{sample[0]:02x}{sample[1]:02x}{sample[2]:02x} "
            f"(expected #{expected[0]:02x}{expected[1]:02x}{expected[2]:02x} ±{tolerance})"
        )
    )


def _click_action(
    runner: _ScenarioRunner, step: Step, params: dict[str, object], *, double: bool
) -> _Outcome:
    path = f"steps[{step.index}].{step.action}"
    x, y, element = runner._resolve_point(step, params, path)
    result = runner.engine.mouse_click(
        x=x,
        y=y,
        button=cast("str", params.get("button", "left")),
        double=double,
        modifiers=cast("list[str] | None", params.get("modifiers")),
        hold_ms=cast("int", params.get("hold_ms", 0)),
    )
    extras = runner._element_extras(element) if element is not None else {}
    return _Outcome(detail=result, value=f"{x},{y}", extras=extras)


def _action_click(runner: _ScenarioRunner, step: Step, params: dict[str, object]) -> _Outcome:
    return _click_action(runner, step, params, double=False)


def _action_double_click(
    runner: _ScenarioRunner, step: Step, params: dict[str, object]
) -> _Outcome:
    return _click_action(runner, step, params, double=True)


def _action_move(runner: _ScenarioRunner, step: Step, params: dict[str, object]) -> _Outcome:
    path = f"steps[{step.index}].move"
    x, y, element = runner._resolve_point(step, params, path)
    result = runner.engine.mouse_move(x=x, y=y)
    extras = runner._element_extras(element) if element is not None else {}
    return _Outcome(detail=result, value=f"{x},{y}", extras=extras)


def _action_mouse_down(runner: _ScenarioRunner, step: Step, params: dict[str, object]) -> _Outcome:
    _ = step
    x = cast("int", params["x"])
    y = cast("int", params["y"])
    result = runner.engine.mouse_button_down(
        x=x, y=y, button=cast("str", params.get("button", "left"))
    )
    return _Outcome(detail=result, value=f"{x},{y}")


def _action_mouse_up(runner: _ScenarioRunner, step: Step, params: dict[str, object]) -> _Outcome:
    _ = step
    x = cast("int", params["x"])
    y = cast("int", params["y"])
    result = runner.engine.mouse_button_up(
        x=x, y=y, button=cast("str", params.get("button", "left"))
    )
    return _Outcome(detail=result, value=f"{x},{y}")


def _drag_endpoints(
    runner: _ScenarioRunner, step: Step, params: dict[str, object], path: str
) -> tuple[tuple[int, int], tuple[int, int], list[list[int]] | None]:
    from_x, from_y, _ = runner._resolve_point(
        step, params, path, element_key="from_element", x_key="from_x", y_key="from_y"
    )
    to_x, to_y, _ = runner._resolve_point(
        step, params, path, element_key="to_element", x_key="to_x", y_key="to_y"
    )
    waypoints = cast("list[list[int]] | None", params.get("waypoints"))
    return (from_x, from_y), (to_x, to_y), waypoints


def _action_drag(runner: _ScenarioRunner, step: Step, params: dict[str, object]) -> _Outcome:
    path = f"steps[{step.index}].drag"
    (from_x, from_y), (to_x, to_y), waypoints = _drag_endpoints(runner, step, params, path)
    result = runner.engine.mouse_drag(
        from_x=from_x,
        from_y=from_y,
        to_x=to_x,
        to_y=to_y,
        button=cast("str", params.get("button", "left")),
        modifiers=cast("list[str] | None", params.get("modifiers")),
        waypoints=waypoints,
    )
    return _Outcome(detail=result, value=f"{from_x},{from_y},{to_x},{to_y}")


def _action_relative_move(
    runner: _ScenarioRunner, step: Step, params: dict[str, object]
) -> _Outcome:
    _ = step
    result = runner.engine.mouse_move_relative(
        dx=cast("int", params["dx"]),
        dy=cast("int", params["dy"]),
        steps=cast("int", params.get("steps", 1)),
    )
    return _Outcome(detail=result, value=result)


def _action_scroll(runner: _ScenarioRunner, step: Step, params: dict[str, object]) -> _Outcome:
    path = f"steps[{step.index}].scroll"
    x, y, element = runner._resolve_point(step, params, path)
    result = runner.engine.mouse_scroll(
        x=x,
        y=y,
        delta=cast("int", params["delta"]),
        horizontal=cast("bool", params.get("horizontal", False)),
        discrete=cast("bool", params.get("discrete", False)),
        steps=cast("int", params.get("steps", 1)),
    )
    extras = runner._element_extras(element) if element is not None else {}
    return _Outcome(detail=result, value=f"{x},{y}", extras=extras)


def _focus_if_requested(runner: _ScenarioRunner, step: Step, params: dict[str, object]) -> None:
    app_value = params.get("app")
    if app_value is None:
        return
    pattern = _compile_regex(cast("str", app_value), f"steps[{step.index}].app")
    runner._ensure_focused(step, pattern, f"steps[{step.index}]")


def _action_type(runner: _ScenarioRunner, step: Step, params: dict[str, object]) -> _Outcome:
    _focus_if_requested(runner, step, params)
    text = cast("str", params["text"])
    delay_ms = cast("int", params.get("delay_ms", 0))
    unicode_mode = cast("bool", params.get("unicode", False))
    if unicode_mode:
        result = runner.engine.keyboard_type_unicode(text=text)
        return _Outcome(detail=result, value=result)
    if delay_ms <= 0:
        result = runner.engine.keyboard_type(text=text)
        return _Outcome(detail=result, value=result)
    last_result = ""
    for char in text:
        last_result = runner.engine.keyboard_type(text=char)
        time.sleep(delay_ms / 1000.0)
    detail = f"Typed {len(text)} characters with {delay_ms}ms delay ({last_result})"
    return _Outcome(detail=detail, value=f"Typed {len(text)} characters")


def _action_key(runner: _ScenarioRunner, step: Step, params: dict[str, object]) -> _Outcome:
    _focus_if_requested(runner, step, params)
    result = runner.engine.keyboard_key(
        key=cast("str", params["key"]),
        hold_ms=cast("int", params.get("hold_ms", 0)),
    )
    return _Outcome(detail=result, value=result)


def _action_key_down(runner: _ScenarioRunner, step: Step, params: dict[str, object]) -> _Outcome:
    _focus_if_requested(runner, step, params)
    result = runner.engine.keyboard_key_down(
        key=cast("str", params["key"]),
        hold_ms=cast("int", params.get("hold_ms", 0)),
    )
    return _Outcome(detail=result, value=result)


def _action_key_up(runner: _ScenarioRunner, step: Step, params: dict[str, object]) -> _Outcome:
    _ = step
    result = runner.engine.keyboard_key_up(key=cast("str", params["key"]))
    return _Outcome(detail=result, value=result)


def _action_key_hold(runner: _ScenarioRunner, step: Step, params: dict[str, object]) -> _Outcome:
    _focus_if_requested(runner, step, params)
    hold_ms = cast("int", params["hold_ms"])
    if hold_ms <= 0:
        msg = "hold_ms must be > 0"
        raise StepFailure(msg)
    result = runner.engine.keyboard_key_down(
        key=cast("str", params["key"]),
        hold_ms=hold_ms,
    )
    return _Outcome(detail=result, value=result)


def _action_sleep(runner: _ScenarioRunner, step: Step, params: dict[str, object]) -> _Outcome:
    _ = runner, step
    ms = cast("int", params["ms"])
    if ms < 0:
        msg = "ms must be >= 0"
        raise StepFailure(msg)
    time.sleep(ms / 1000.0)
    return _Outcome(detail=f"slept {ms}ms", value=f"slept {ms}ms")


def _action_screenshot(runner: _ScenarioRunner, step: Step, params: dict[str, object]) -> _Outcome:
    base = step.name
    if not base:
        base = cast("str", params.get("filename", ""))
    slug_source = base or f"screenshot_{step.index}"
    slug = runner._slug(slug_source)
    destination = runner.artifacts_dir / runner._artifact_name(step, slug)
    region = cast("list[int] | None", params.get("region"))
    result_path = runner._capture(
        step,
        destination,
        include_cursor=cast("bool", params.get("include_cursor", False)),
        region=region,
        window=cast("str", params.get("window", "")),
    )
    from PIL import Image

    with Image.open(result_path) as image:
        width, height = image.size
    size_kb = result_path.stat().st_size / 1024
    return _Outcome(
        detail=f"Screenshot saved: {result_path} ({size_kb:.1f} KB, {width}x{height} px)",
        value=str(result_path),
    )


def _action_exec(runner: _ScenarioRunner, step: Step, params: dict[str, object]) -> _Outcome:
    result: ExecResult = runner.engine.run_in_session(
        command=cast("str", params["command"]),
        env=cast("dict[str, str] | None", params.get("env")),
        timeout_ms=step.timeout_ms,
    )
    if result.timed_out:
        msg = f"command timed out after {step.timeout_ms}ms and was killed"
        raise StepFailure(msg)
    stdout = result.stdout[:100_000].rstrip("\n")
    stderr = result.stderr[:100_000].rstrip("\n")
    detail = f"exit code {result.exit_code}"
    if stdout:
        detail += f"; stdout: {stdout}"
    if stderr:
        detail += f"; stderr: {stderr}"
    key = step.save_as or f"step_{step.index}"
    return _Outcome(
        detail=detail,
        value=stdout,
        extras={"exit_code": str(result.exit_code), "stderr": stderr},
        exec_key=key,
        exec_exit_code=result.exit_code,
    )


def _action_cursor_position(
    runner: _ScenarioRunner, step: Step, params: dict[str, object]
) -> _Outcome:
    _ = step, params
    text = runner.engine.cursor_position()
    match = re.search(r"\((-?\d+(?:\.\d+)?),\s*(-?\d+(?:\.\d+)?)\)", text)
    if match is None:
        msg = f"unexpected cursor_position output: {text!r}"
        raise StepFailure(msg)
    x_text = f"{float(match.group(1)):g}"
    y_text = f"{float(match.group(2)):g}"
    return _Outcome(detail=text, value=f"{x_text},{y_text}")


def _action_clipboard_set(
    runner: _ScenarioRunner, step: Step, params: dict[str, object]
) -> _Outcome:
    _ = step
    result = runner.engine.clipboard_set(text=cast("str", params["text"]))
    if result.startswith("Clipboard not enabled") or result.startswith("Failed to"):
        msg = f"clipboard_set failed: {result}"
        raise StepFailure(msg)
    return _Outcome(detail=result, value=result)


def _action_clipboard_get(
    runner: _ScenarioRunner, step: Step, params: dict[str, object]
) -> _Outcome:
    _ = step, params
    result = runner.engine.clipboard_get()
    if result.startswith("Clipboard not enabled") or result.startswith("Failed to"):
        msg = f"clipboard_get failed: {result}"
        raise StepFailure(msg)
    return _Outcome(detail=repr(result), value=result)


def _action_touch_tap(runner: _ScenarioRunner, step: Step, params: dict[str, object]) -> _Outcome:
    path = f"steps[{step.index}].touch_tap"
    x, y, element = runner._resolve_point(step, params, path)
    result = runner.engine.touch_tap(x=x, y=y, hold_ms=cast("int", params.get("hold_ms", 0)))
    extras = runner._element_extras(element) if element is not None else {}
    return _Outcome(detail=result, value=f"{x},{y}", extras=extras)


def _action_touch_swipe(runner: _ScenarioRunner, step: Step, params: dict[str, object]) -> _Outcome:
    path = f"steps[{step.index}].touch_swipe"
    (from_x, from_y), (to_x, to_y), _ = _drag_endpoints(runner, step, params, path)
    result = runner.engine.touch_swipe(
        from_x=from_x,
        from_y=from_y,
        to_x=to_x,
        to_y=to_y,
        duration_ms=cast("int", params.get("duration_ms", 300)),
    )
    return _Outcome(detail=result, value=f"{from_x},{from_y},{to_x},{to_y}")


_ACTION_HANDLERS: dict[str, Callable[[_ScenarioRunner, Step, dict[str, object]], _Outcome]] = {
    "session_start": _action_session_start,
    "session_stop": _action_session_stop,
    "launch_app": _action_launch_app,
    "wait_for_window": _action_wait_for_window,
    "window_list": _action_window_list,
    "window_geometry": _action_window_geometry,
    "window_focus": _action_window_focus,
    "window_resize": _action_window_resize,
    "window_close": _action_window_close,
    "wait_for": _action_wait_for,
    "expect_element": _action_expect_element,
    "expect_text": _action_expect_text,
    "expect_window": _action_expect_window,
    "expect_value": _action_expect_value,
    "expect_exit_code": _action_expect_exit_code,
    "expect_screenshot_changed": _action_expect_screenshot_changed,
    "expect_pixel": _action_expect_pixel,
    "click": _action_click,
    "double_click": _action_double_click,
    "move": _action_move,
    "mouse_down": _action_mouse_down,
    "mouse_up": _action_mouse_up,
    "drag": _action_drag,
    "relative_move": _action_relative_move,
    "scroll": _action_scroll,
    "type": _action_type,
    "key": _action_key,
    "key_down": _action_key_down,
    "key_up": _action_key_up,
    "key_hold": _action_key_hold,
    "sleep": _action_sleep,
    "screenshot": _action_screenshot,
    "exec": _action_exec,
    "cursor_position": _action_cursor_position,
    "clipboard_set": _action_clipboard_set,
    "clipboard_get": _action_clipboard_get,
    "touch_tap": _action_touch_tap,
    "touch_swipe": _action_touch_swipe,
}


# ── Public runner entry point ────────────────────────────────────────────


def _run_id(name: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_").lower()[:48] or "scenario"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return f"{slug}-{stamp}-{os.getpid()}"


def _resolve_artifacts_dir(scenario: Scenario, explicit: str | Path | None) -> Path:
    if explicit is not None and str(explicit):
        return Path(explicit).expanduser().resolve()
    base_dir = Path("./.kwin-scenario")
    if scenario.artifacts_dir:
        interpolator = _Interpolator(scenario.variables)
        try:
            interpolator.prepare()
            interpolated = interpolator.interpolate(scenario.artifacts_dir, "artifacts_dir")
        except (ScenarioValidationError, StepFailure) as exc:
            msg = f"cannot resolve artifacts_dir: {exc}"
            raise ScenarioExecutionError(msg) from exc
        base_dir = Path(str(interpolated)).expanduser()
    return (base_dir / _run_id(scenario.name)).resolve()


def run_scenario(
    source: str | Path | Mapping[str, object],
    *,
    overrides: Mapping[str, object] | None = None,
    artifacts_dir: str | Path | None = None,
    engine: AutomationEngine | None = None,
    fail_fast: bool = True,
    trace: bool | None = None,
) -> ScenarioReport:
    """Validate and run a scenario, returning its report.

    `artifacts_dir` is the exact run directory when given; otherwise the
    scenario's `artifacts_dir` (or `./.kwin-scenario`) is used as a base and a
    timestamped run directory is created inside it.

    The runner always stops the session it started, including on failure or
    SIGINT, and always writes report.json/report.txt to the artifacts directory.
    """
    scenario = validate_scenario(source, variables=overrides)
    if engine is None:
        engine = AutomationEngine()
    if engine.has_active_session:
        msg = (
            "run_scenario requires an idle AutomationEngine; stop the active session "
            "before running a scenario"
        )
        raise ScenarioExecutionError(msg)
    artifacts = _resolve_artifacts_dir(scenario, artifacts_dir)
    try:
        artifacts.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        msg = f"cannot create artifacts directory {artifacts}: {exc}"
        raise ScenarioExecutionError(msg) from exc
    runner = _ScenarioRunner(
        scenario,
        engine,
        artifacts_dir=artifacts,
        fail_fast=fail_fast,
        trace=scenario.trace if trace is None else trace,
    )
    return runner.run()


def format_actions() -> str:
    """Human-readable list of scenario actions and their parameters."""
    lines: list[str] = []
    for name in sorted(ACTION_SPECS):
        spec = ACTION_SPECS[name]
        params: list[str] = []
        for key, param in spec.params.items():
            suffix = "" if param.required else "?"
            default = ""
            if not param.required and param.default is not None:
                default = f"={param.default}"
            params.append(f"{key}{suffix}:{param.kind}{default}")
        signature = " ".join(params) if params else "(no parameters)"
        lines.append(f"{name}\n  {spec.description}\n  parameters: {signature}")
    return "\n".join(lines)
