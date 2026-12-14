"""Ordering test: the keyboard config must exist when kwin_wayland is spawned.

KWin reads ``kxkbrc`` only at startup (``Xkb::loadKeymapFromConfig``); it does
not re-read a plain file write while running (its KConfigWatcher is driven by
KConfig's D-Bus notifications).  A kxkbrc written *after* the compositor was
spawned therefore has NO effect on that compositor — measured live: a session
started with ``layout: "us"`` on a French host turned the injected US-QWERTY
letters ``abc`` into ``qbc``.

These tests replace the spawner (``subprocess.Popen`` as used by
``Session.start``) and snapshot the isolated home's ``.config/kxkbrc`` at the
exact moment the session process is spawned.  If the write is moved after the
spawn again, ``test_kxkbrc_exists_at_the_moment_kwin_is_spawned`` fails.

Run with: ``nix develop -c pytest tests/unit -q``
"""

from __future__ import annotations

import stat
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from kwin_mcp.session import (
    LayoutRefusedError,
    Session,
    SessionConfig,
    assert_layout_allowed,
    kxkbrc_content,
    normalize_layout,
)

EXPECTED_CONTENT = "[Layout]\nUse=true\nLayoutList=us\n"


class FakeProcess:
    """Stands in for the ``dbus-run-session`` wrapper Popen."""

    def __init__(self, args: list[str]) -> None:
        self.args = list(args)
        self.pid = 4242
        self.stdout = self
        self._lines = [
            b"DBUS_SESSION_BUS_ADDRESS=unix:path=/tmp/fake-bus\n",
            b"READY\n",
        ]

    def readline(self) -> bytes:
        return self._lines.pop(0) if self._lines else b""

    def poll(self) -> int:
        return 0

    def wait(self, timeout: float | None = None) -> int:
        return 0

    def kill(self) -> None:
        pass

    def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
        return (b"", b"")


class SpawnRecorder:
    """Replaces ``subprocess.Popen``; snapshots kxkbrc AT SPAWN TIME."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, args, **kwargs) -> FakeProcess:
        env = kwargs.get("env") or {}
        home = env.get("HOME")
        record = {
            "args": list(args),
            "home": home,
            "kxkbrc_exists": False,
            "kxkbrc_content": None,
            "kxkbrc_mode": None,
        }
        if home:
            kxkbrc = Path(home) / ".config" / "kxkbrc"
            if kxkbrc.exists():
                record["kxkbrc_exists"] = True
                record["kxkbrc_content"] = kxkbrc.read_text()
                record["kxkbrc_mode"] = stat.S_IMODE(kxkbrc.stat().st_mode)
        self.calls.append(record)
        return FakeProcess(args)


@pytest.fixture
def spawned(tmp_path, monkeypatch):
    """A recording spawner, with the rest of Session.start's world faked out."""
    recorder = SpawnRecorder()
    monkeypatch.setattr(subprocess, "Popen", recorder)
    monkeypatch.setattr(Session, "_wait_for_socket", lambda self, socket_path, timeout: True)
    monkeypatch.setattr(Session, "_signal_process_group", lambda self, sig: None)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    yield recorder


def test_kxkbrc_exists_at_the_moment_kwin_is_spawned(spawned):
    """THE ORDER ASSERTION: kxkbrc must be on disk when the spawn happens.

    Moving the write after the spawn makes this fail: the recorder snapshots
    the file at the moment subprocess.Popen is called (the spawn of the
    dbus-run-session wrapper that runs kwin_wayland).
    """
    session = Session()
    try:
        info = session.start(SessionConfig(isolate_home=True, layout="us"))
    finally:
        session.stop()

    assert len(spawned.calls) == 1, f"expected exactly one spawn, got {len(spawned.calls)}"
    record = spawned.calls[0]
    # This spawn is the compositor spawn: the wrapper runs kwin_wayland.
    assert any("kwin_wayland" in str(arg) for arg in record["args"]), record["args"]

    assert record["kxkbrc_exists"], (
        "kxkbrc did not exist when kwin_wayland was spawned — KWin starts with the "
        "system layout and the layout parameter has no effect"
    )
    assert record["kxkbrc_content"] == EXPECTED_CONTENT
    assert record["kxkbrc_mode"] == 0o600
    # The snapshot is taken inside the isolated home, not anywhere shared.
    assert Path(record["home"]) == info.home_dir


def test_kxkbrc_stays_in_the_isolated_home(spawned):
    session = Session()
    try:
        info = session.start(SessionConfig(isolate_home=True, layout="fr,us"))
    finally:
        session.stop()

    home = info.home_dir
    assert home is not None and home != Path.home()
    record = spawned.calls[0]
    assert Path(record["home"]) == home
    assert record["kxkbrc_content"] == "[Layout]\nUse=true\nLayoutList=fr,us\n"


def test_no_layout_writes_nothing(spawned):
    """Omitted layout: do nothing at all — the honest default, not a guess."""
    session = Session()
    try:
        info = session.start(SessionConfig(isolate_home=True))
    finally:
        session.stop()

    assert spawned.calls[0]["kxkbrc_exists"] is False
    assert info.home_dir is not None
    assert not (info.home_dir / ".config" / "kxkbrc").exists()


def test_layout_refused_without_isolate_home(spawned, tmp_path):
    """The kept guard: never write the real ~/.config/kxkbrc.

    A shared HOME means the write would silently change the USER'S live
    keyboard.  The refusal must happen before any side effect: no spawn.
    """
    session = Session()
    with pytest.raises(LayoutRefusedError, match="silently change your keyboard"):
        session.start(SessionConfig(isolate_home=False, layout="us"))

    assert spawned.calls == [], "refused layout must not spawn a session"
    assert session.info is None


def test_blank_layout_is_refused(spawned):
    """layout=' ' is a mistake, not 'omitted' — and not a LayoutList value."""
    session = Session()
    with pytest.raises(LayoutRefusedError, match="must not be blank"):
        session.start(SessionConfig(isolate_home=True, layout="   "))
    assert spawned.calls == []


def test_guard_is_a_noop_without_layout():
    assert assert_layout_allowed(None, False) is None
    assert assert_layout_allowed(None, True) is None


def test_guard_normalizes_and_allows_isolated_layout():
    assert assert_layout_allowed("  us  ", True) == "us"
    with pytest.raises(LayoutRefusedError):
        assert_layout_allowed("us", False)
    with pytest.raises(LayoutRefusedError):
        normalize_layout("")


def test_kxkbrc_content_format():
    assert kxkbrc_content("us") == EXPECTED_CONTENT


def test_engine_session_start_passes_layout_through(spawned):
    """The tool path: AutomationEngine.session_start -> SessionConfig.layout.

    Can disagree with the fix if the parameter is dropped between the engine
    and the session, or if the report claims the layout was seeded when it was
    not.
    """
    core = pytest.importorskip("kwin_mcp.core")
    with (
        patch("kwin_mcp.core.time.sleep"),
        patch("kwin_mcp.core.InputBackend", side_effect=RuntimeError("no bus in unit test")),
    ):
        engine = core.AutomationEngine()
        out = engine.session_start(isolate_home=True, layout="us")
        try:
            assert "Keyboard layout: 'us'" in out
            assert "seeded before kwin_wayland start" in out
            record = spawned.calls[0]
            assert record["kxkbrc_exists"], "layout was not seeded before the spawn"
            assert record["kxkbrc_content"] == EXPECTED_CONTENT
        finally:
            engine.session_stop()


def test_mcp_tool_exposes_layout():
    server = pytest.importorskip("kwin_mcp.server")
    import inspect

    assert "layout" in inspect.signature(server.session_start).parameters
