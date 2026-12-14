"""Unit coverage for compositor selection, software fallback and client env."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

import kwin_mcp.core as core
import kwin_mcp.session as session_module
from kwin_mcp.session import (
    Session,
    SessionConfig,
    SessionInfo,
    resolve_kwin_candidates,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


class FakeProcess:
    """Minimal Popen stand-in used by the candidate-selection tests."""

    pid = 4242
    stdout = None
    stderr = None

    def poll(self) -> int | None:
        return None

    def wait(self, timeout: float | None = None) -> int:
        return 0

    def kill(self) -> None:
        pass

    def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
        return (b"", b"")


def _wire_selection(
    monkeypatch: pytest.MonkeyPatch,
    *,
    candidates: list[str],
    gpu_nodes: list[str],
    compositing_types: list[str],
) -> list[str]:
    spawned: list[str] = []

    def fake_spawn(self: Session, config: SessionConfig, kwin_binary: str, runtime_dir: str) -> str:
        spawned.append(kwin_binary)
        proc = FakeProcess()
        self._process = proc  # type: ignore[assignment]
        self._pgid = proc.pid
        return f"unix:path=/tmp/fake-bus-{len(spawned)}"

    types: Iterator[str] = iter(compositing_types)
    monkeypatch.setattr(Session, "_spawn_candidate", fake_spawn)
    monkeypatch.setattr(Session, "_stop_process_group", lambda self: None)
    monkeypatch.setattr(
        session_module, "resolve_kwin_candidates", lambda explicit: list(candidates)
    )
    monkeypatch.setattr(session_module, "gpu_render_nodes", lambda: list(gpu_nodes))
    monkeypatch.setattr(session_module, "query_compositing_type", lambda address: next(types))
    return spawned


def test_start_retries_next_kwin_when_gpu_present_but_compositor_is_software(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    spawned = _wire_selection(
        monkeypatch,
        candidates=["/fake/old/kwin_wayland", "/fake/system/kwin_wayland"],
        gpu_nodes=["/dev/dri/renderD128"],
        compositing_types=["qpainter", "gl2"],
    )
    session = Session()
    try:
        info = session.start(SessionConfig(screen_width=1280, screen_height=800))
        assert spawned == ["/fake/old/kwin_wayland", "/fake/system/kwin_wayland"]
        assert info.kwin_binary == "/fake/system/kwin_wayland"
        assert info.compositing_type == "gl2"
        assert info.gpu_render_node == "/dev/dri/renderD128"
        script = session._build_wrapper_script(SessionConfig(), "/fake/system/kwin_wayland")
        assert "/fake/system/kwin_wayland" in script
    finally:
        session.stop()


def test_start_accepts_software_fallback_when_no_gpu_exists(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    spawned = _wire_selection(
        monkeypatch,
        candidates=["/fake/only/kwin_wayland"],
        gpu_nodes=[],
        compositing_types=["qpainter"],
    )
    session = Session()
    try:
        info = session.start(SessionConfig(screen_width=640, screen_height=480))
        assert spawned == ["/fake/only/kwin_wayland"]
        assert info.compositing_type == "qpainter"
        assert info.gpu_render_node is None
    finally:
        session.stop()


def test_start_keeps_software_session_on_gpu_host_when_no_candidate_is_hardware(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    spawned = _wire_selection(
        monkeypatch,
        candidates=["/fake/a/kwin_wayland", "/fake/b/kwin_wayland"],
        gpu_nodes=["/dev/dri/renderD128"],
        compositing_types=["qpainter", "none"],
    )
    session = Session()
    try:
        info = session.start(SessionConfig())
        assert spawned == ["/fake/a/kwin_wayland", "/fake/b/kwin_wayland"]
        assert info.kwin_binary == "/fake/b/kwin_wayland"
        assert info.compositing_type == "none"
    finally:
        session.stop()


def test_resolve_kwin_candidates_explicit_path(tmp_path: Path) -> None:
    binary = tmp_path / "kwin_wayland"
    binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    binary.chmod(0o755)
    assert resolve_kwin_candidates(str(binary)) == [str(binary)]

    with pytest.raises(RuntimeError, match="not found or not executable"):
        resolve_kwin_candidates(str(tmp_path / "missing"))


def test_client_env_applies_session_overrides_and_hides_host_display(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("VK_ICD_FILENAMES", "/opt/radeon_icd.json")
    session = Session()
    session._socket_name = "wayland-test"
    session._config = SessionConfig(extra_env={"SESSION_VAR": "from-session"})
    session._info = SessionInfo(
        dbus_address="unix:path=/tmp/fake-bus",
        wayland_socket="wayland-test",
        kwin_pid=1,
        screenshot_dir=tmp_path,
    )
    env = session.client_env(extra_env={"CALL_VAR": "from-call"})
    assert env["WAYLAND_DISPLAY"] == "wayland-test"
    assert env["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/tmp/fake-bus"
    assert env["QT_QPA_PLATFORM"] == "wayland"
    assert env["VK_ICD_FILENAMES"] == "/opt/radeon_icd.json"
    assert env["SESSION_VAR"] == "from-session"
    assert env["CALL_VAR"] == "from-call"
    assert "DISPLAY" not in env


def test_engine_session_start_wires_env_and_reports_software_warning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured: dict[str, object] = {}

    class FakeSession:
        def __init__(self) -> None:
            self.is_running = True

        def start(self, config: SessionConfig) -> SessionInfo:
            captured["config"] = config
            return SessionInfo(
                dbus_address="unix:path=/tmp/fake-bus",
                wayland_socket="wayland-fake",
                kwin_pid=123,
                screenshot_dir=tmp_path,
                kwin_binary="/fake/kwin_wayland",
                compositing_type="qpainter",
                gpu_render_node="/dev/dri/renderD128",
                screen_width=config.screen_width,
                screen_height=config.screen_height,
                extra_env=dict(config.extra_env),
            )

        def stop(self) -> None:
            pass

    monkeypatch.setattr(core, "Session", FakeSession)
    monkeypatch.setattr(core.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        core, "InputBackend", lambda _address: (_ for _ in ()).throw(RuntimeError())
    )

    engine = core.AutomationEngine()
    output = engine.session_start(
        screen_width=640,
        screen_height=480,
        env={"KWIN_TEST": "1"},
        kwin_binary="/fake/kwin_wayland",
    )
    config = captured["config"]
    assert isinstance(config, SessionConfig)
    assert config.extra_env == {"KWIN_TEST": "1"}
    assert config.kwin_binary == "/fake/kwin_wayland"
    assert "Screen: 640x480" in output
    assert "Compositor: /fake/kwin_wayland (compositing: qpainter)" in output
    assert "Compositor warning:" in output
    assert "GPU-accelerated Wayland clients" in output
    assert engine.session_stop() == "Session stopped."
