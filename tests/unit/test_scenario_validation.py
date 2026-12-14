"""Unit tests for scenario loading, validation and placeholder checking."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, cast

import pytest

from kwin_mcp.scenario import (
    ACTION_SPECS,
    ScenarioValidationError,
    format_actions,
    load_scenario,
    validate_scenario,
)

if TYPE_CHECKING:
    from pathlib import Path


def _scenario(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"steps": [{"action": "sleep", "ms": 1}]}
    base.update(overrides)
    return base


def test_loads_toml_and_json_and_dict(tmp_path: Path) -> None:
    toml_path = tmp_path / "calc.toml"
    toml_path.write_text('name = "calc"\n[[steps]]\naction = "sleep"\nms = 1\n', encoding="utf-8")
    loaded = load_scenario(toml_path)
    assert loaded["name"] == "calc"
    validated = validate_scenario(toml_path)
    assert validated.name == "calc"
    assert len(validated.steps) == 1

    json_path = tmp_path / "sequence.json"
    json_path.write_text(json.dumps(_scenario(name="json-sequence")), encoding="utf-8")
    validated_json = validate_scenario(json_path)
    assert validated_json.name == "json-sequence"

    from_dict = validate_scenario(_scenario(vars={"answer": 5}))
    assert from_dict.variables == {"answer": "5"}


def test_default_name_comes_from_file_stem(tmp_path: Path) -> None:
    path = tmp_path / "my_flow.toml"
    path.write_text('[[steps]]\naction = "sleep"\nms = 1\n', encoding="utf-8")
    assert validate_scenario(path).name == "my_flow"


def test_unsupported_extension_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "scenario.yaml"
    path.write_text("name: x\n", encoding="utf-8")
    with pytest.raises(ScenarioValidationError, match=r"unsupported scenario format"):
        load_scenario(path)


def test_invalid_toml_names_the_file(tmp_path: Path) -> None:
    path = tmp_path / "broken.toml"
    path.write_text("[[steps]\naction = ", encoding="utf-8")
    with pytest.raises(ScenarioValidationError, match=r"broken\.toml: invalid TOML"):
        load_scenario(path)


def test_step_metadata_timeout_and_teardown_parse() -> None:
    scenario = validate_scenario(
        {
            "name": "flow",
            "description": "desc",
            "vars": {"who": "world"},
            "session": {"width": 800, "height": 600, "isolate_home": True},
            "steps": [
                {"action": "wait_for_window", "app": "app", "timeout": 100, "save_as": "win"},
                {"action": "sleep", "ms": 1, "always": True},
            ],
            "teardown": [{"action": "session_stop"}],
        }
    )
    assert scenario.has_session_table
    assert scenario.steps[0].timeout_ms == 100
    assert scenario.steps[0].save_as == "win"
    assert scenario.steps[1].always
    assert scenario.teardown[0].index == 3
    assert scenario.teardown[0].action == "session_stop"
    assert "session_stop" in ACTION_SPECS
    assert "expect_element" in ACTION_SPECS


def test_default_timeouts_are_bounded() -> None:
    scenario = validate_scenario(
        {
            "steps": [
                {"action": "wait_for_window", "app": "app"},
                {"action": "exec", "command": "true"},
            ]
        }
    )
    assert scenario.steps[0].timeout_ms == 5_000
    assert scenario.steps[1].timeout_ms == 30_000


@pytest.mark.parametrize(
    ("raw", "needle"),
    [
        ({"stpes": []}, "stpes"),
        ({"steps": [{"action": "clcik"}]}, r"steps\[0\]: unknown action 'clcik'"),
        ({"steps": [{"action": "launch_app"}]}, "requires parameter 'command'"),
        ({"steps": [{"action": "sleep", "ms": 1, "timout": 5}]}, "unknown key 'timout'"),
        ({"steps": [{"action": "sleep", "ms": "ten"}]}, r"steps\[0\]\.ms: expected an integer"),
        ({"steps": [{"action": "sleep", "ms": 0, "timeout": 0}]}, r"steps\[0\]\.timeout"),
        ({"steps": [{"action": "wait_for", "role": "("}]}, "invalid regular expression"),
        ({"steps": [{"action": "wait_for"}]}, "selector must specify at least one"),
        ({"steps": [{"action": "click"}]}, "requires either element or both x and y"),
        (
            {"steps": [{"action": "click", "x": 1, "y": 2, "element": {"role": "button"}}]},
            "either element or x/y",
        ),
        (
            {"steps": [{"action": "drag", "from_x": 1, "to_x": 2, "to_y": 3}]},
            "from_x and from_y",
        ),
        (
            {"steps": [{"action": "expect_value", "var": "x", "value": "y", "equals": "z"}]},
            "exactly one of 'var' or 'value'",
        ),
        (
            {"steps": [{"action": "expect_value", "var": "x"}]},
            "exactly one matcher",
        ),
        (
            {"steps": [{"action": "expect_exit_code"}]},
            "requires 'equals' or 'not_equals'",
        ),
        (
            {"session": {"layout": "us"}, "steps": [{"action": "sleep", "ms": 1}]},
            "session.layout requires session.isolate_home = true",
        ),
        (
            {"session": {"unknown": 1}, "steps": [{"action": "sleep", "ms": 1}]},
            "session: unknown key 'unknown'",
        ),
        (
            {
                "session": {"app": "x"},
                "steps": [{"action": "session_start"}],
            },
            "session_start cannot be combined with a top-level \\[session\\] table",
        ),
        (
            {"steps": [{"action": "sleep", "ms": 1}], "teardown": [{"action": "session_start"}]},
            "session_start must be a normal main step",
        ),
        ({"steps": []}, "at least one step"),
        (
            {"steps": [{"action": "sleep", "ms": 1}], "teardown": [{"action": "x"}]},
            r"teardown\[0\]",
        ),
        (
            {"vars": {"a": "${missing}"}, "steps": [{"action": "sleep", "ms": 1}]},
            "vars.a: unknown variable",
        ),
        (
            {"steps": [{"action": "sleep", "ms": "${missing}"}]},
            r"unknown variable '\$\{missing\}'",
        ),
        (
            {"vars": {"a": "${b}", "b": "${a}"}, "steps": [{"action": "sleep", "ms": 1}]},
            "cyclic variable reference",
        ),
        (
            {"steps": [{"action": "key_hold", "key": "a", "hold_ms": 0}]},
            r"steps\[0\]\.hold_ms: must be > 0",
        ),
        (
            {"steps": [{"action": "expect_pixel", "x": 0, "y": 0, "color": "#zz0000"}]},
            "colour must be",
        ),
        (
            {"steps": [{"action": "screenshot", "region": [1, 2, 3]}]},
            "region: must be \\[x, y, width, height\\]",
        ),
        (
            {"steps": [{"action": "sleep", "ms": 1, "save_as": "bad name"}]},
            "save_as: expected an identifier",
        ),
    ],
)
def test_validation_errors_name_the_offending_key_or_step(raw: dict[str, Any], needle: str) -> None:
    with pytest.raises(ScenarioValidationError, match=needle):
        validate_scenario(raw)


def test_unknown_variable_is_allowed_when_declared_as_save_as() -> None:
    scenario = validate_scenario(
        {
            "steps": [
                {"action": "exec", "command": "printf 5", "save_as": "out"},
                {
                    "action": "expect_value",
                    "var": "out",
                    "contains": "${out}",
                },
            ]
        }
    )
    assert len(scenario.steps) == 2


def test_placeholders_can_fill_typed_parameters() -> None:
    scenario = validate_scenario(
        {
            "vars": {"milliseconds": "5"},
            "steps": [
                {"action": "sleep", "ms": "${milliseconds}"},
                {"action": "click", "x": "${milliseconds}", "y": 0},
                {"action": "screenshot", "region": [0, 0, "${milliseconds}", 10]},
            ],
        }
    )
    assert scenario.steps[0].params["ms"] == "${milliseconds}"
    assert scenario.steps[1].params["x"] == "${milliseconds}"


def test_selector_flat_fields_and_nested_element_combine() -> None:
    scenario = validate_scenario(
        {
            "steps": [
                {
                    "action": "wait_for",
                    "name": "step label",
                    "description": "step description",
                    "app": "kcalc",
                    "role": "^button$",
                    "element": {"name": "^Two$"},
                }
            ]
        }
    )
    assert scenario.steps[0].name == "step label"
    assert scenario.steps[0].params["element"] == {"name": "^Two$"}


def test_expect_screenshot_changed_region_is_validated() -> None:
    with pytest.raises(ScenarioValidationError, match=r"width and height must be positive"):
        validate_scenario(
            {
                "steps": [
                    {
                        "action": "expect_screenshot_changed",
                        "reference": "a.png",
                        "region": [0, 0, 0, 10],
                    }
                ]
            }
        )


def test_format_actions_lists_every_action_and_parameters() -> None:
    text = format_actions()
    for name in ACTION_SPECS:
        assert name in text
    assert "element?:selector" in text
    assert "requires parameter" not in text


def test_inline_scenario_must_be_a_mapping() -> None:
    with pytest.raises(ScenarioValidationError, match=r"path or a dict/Mapping"):
        validate_scenario(cast("Any", ["not", "a", "dict"]))
