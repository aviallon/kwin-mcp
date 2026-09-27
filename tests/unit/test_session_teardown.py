"""Teardown test: a straggler that outlives session_stop must not resurrect the home.

Measured bug: ``session_stop`` returned with the isolated home removed, then
``kwin_wayland`` — still shutting down, alive *after* ``dbus-run-session`` had
died — recreated ``.config/kwinoutputconfig.json`` inside it, leaving a stray
``/tmp/kwin-mcp-home-*`` behind (3 of 3 sessions observed with a launched app).

The fake session below reproduces that shape exactly: the direct child (the
``dbus-run-session`` role) dies on SIGTERM immediately, orphaning a grandchild
(the ``kwin_wayland`` role) which flushes its config into the home and exits
0.3s later.  ``stop()`` must not finish cleanup before the grandchild is gone.

Run with: ``nix develop -c pytest tests/unit -q``
"""

from __future__ import annotations

import os
import shlex
import subprocess
import threading
import time
from typing import TYPE_CHECKING

from kwin_mcp.session import Session, SessionConfig, _remove_tree

if TYPE_CHECKING:
    from pathlib import Path

# The grandchild ("kwin_wayland"): on SIGTERM it flushes its shutdown config
# into $HOME/.config and exits — recreating the tree after a naive rmtree.
# It touches $HOME/straggler-ready once its trap is installed.
STRAGGLER = (
    "trap 'sleep 0.3; mkdir -p \"$HOME/.config\"; "
    "echo \"{}\" > \"$HOME/.config/kwinoutputconfig.json\"; exit 0' TERM; "
    "touch \"$HOME/straggler-ready\"; while true; do sleep 0.05; done"
)

# The direct child ("dbus-run-session"): dies on SIGTERM without waiting for
# the grandchild it spawned.
WRAPPER = f'trap "exit 0" TERM; bash -c {shlex.quote(STRAGGLER)} & wait $!'


def spawn_fake_session(home: Path) -> tuple[Session, subprocess.Popen[bytes]]:
    """A session whose child dies on SIGTERM, orphaning a config-flushing straggler."""
    proc = subprocess.Popen(
        ["bash", "-c", WRAPPER],
        env={**os.environ, "HOME": str(home)},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    session = Session()
    # Wire a real child into the session: the internals are the teardown under
    # test, so the test reaches them directly.
    session._process = proc
    session._pgid = proc.pid
    session._config = SessionConfig(isolate_home=True)
    session._home_dir = home
    session._socket_name = "kwin-mcp-test-socket"
    # Do not signal before the straggler installed its trap: an instantly-killed
    # straggler never writes, and the test would pass without testing anything.
    ready = home / "straggler-ready"
    deadline = time.monotonic() + 5.0
    while not ready.exists():
        if time.monotonic() > deadline:
            proc.kill()
            raise AssertionError("straggler never became ready")
        time.sleep(0.01)
    return session, proc


def test_stop_waits_for_a_shutdown_straggler_before_removing_the_home(tmp_path):
    home = tmp_path / "kwin-mcp-home-test"
    (home / ".config").mkdir(parents=True)

    session, _proc = spawn_fake_session(home)
    session.stop()

    assert not home.exists(), (
        f"a shutdown straggler recreated {home} after session_stop "
        f"(entries: {sorted(p.name for p in home.iterdir())})"
    )


def test_stop_leaves_no_group_member_behind(tmp_path):
    """stop() must return only once the session's process group is empty."""
    home = tmp_path / "kwin-mcp-home-test"
    home.mkdir()

    session, proc = spawn_fake_session(home)
    session.stop()

    # After stop() the group must be gone: killpg(0) must not find anyone.
    try:
        os.killpg(proc.pid, 0)
    except ProcessLookupError:
        pass
    else:  # pragma: no cover - only when teardown regressed
        raise AssertionError(f"process group {proc.pid} still has members after stop()")


def test_remove_tree_survives_a_late_straggler_write(tmp_path):
    """_remove_tree must out-wait a writer that lands right after removal.

    Models the measured race directly: the tree vanishes, then 0.05s later a
    surviving writer recreates ``.config/kwinoutputconfig.json`` in it (the
    exact shape of the stray ``/tmp/kwin-mcp-home-*`` directories).
    """
    home = tmp_path / "kwin-mcp-home-test"
    (home / ".config").mkdir(parents=True)
    recreated = threading.Event()

    def straggler() -> None:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if not home.exists():
                time.sleep(0.05)  # the measured lag before the late write
                (home / ".config").mkdir(parents=True)
                (home / ".config" / "kwinoutputconfig.json").write_text("{}")
                recreated.set()
                return
            time.sleep(0.005)

    thread = threading.Thread(target=straggler)
    thread.start()
    _remove_tree(home)
    thread.join(6)
    assert recreated.is_set(), "test bug: the straggler never recreated the tree"
    assert not home.exists(), (
        f"the late straggler write survived _remove_tree "
        f"(entries: {sorted(p.name for p in home.iterdir())})"
    )
