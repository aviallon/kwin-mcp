#!/usr/bin/env python3
"""Reproduce + time the /tmp/kwin-mcp-home-* leftover after session_stop.

Starts virtual sessions (isolate_home=True, optional app), stops each, then
polls the EXACT isolated home path for 8s to see whether/when a late writer
recreates it. Virtual sessions only. Run in the repo's nix dev shell.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, "src")

from kwin_mcp.core import AutomationEngine  # noqa: E402

RUNS = int(sys.argv[1]) if len(sys.argv) > 1 else 3
APP = sys.argv[2] if len(sys.argv) > 2 else ""


def snapshot(path: Path) -> str:
    if not path.exists():
        return "absent"
    entries = sorted(p.name for p in path.iterdir())
    return f"present(empty={not entries}, entries={entries[:8]})"


for run in range(1, RUNS + 1):
    engine = AutomationEngine()
    start = engine.session_start(isolate_home=True, app_command=APP)
    home = None
    for line in start.splitlines():
        if line.startswith("Isolated home:"):
            home = Path(line.split(" ", 2)[2])
    assert home is not None, start
    t0 = time.monotonic()
    stop = engine.session_stop()
    states = []
    for _ in range(40):
        states.append((round(time.monotonic() - t0, 1), snapshot(home)))
        time.sleep(0.2)
    # collapse unchanged runs of states
    collapsed = []
    for ts, s in states:
        if not collapsed or collapsed[-1][1] != s:
            collapsed.append([ts, s, ts])
        else:
            collapsed[-1][2] = ts
    timeline = " | ".join(f"{a}-{c}s: {s}" for a, s, c in collapsed)
    print(f"run {run} (app={APP or 'none'}): stop={stop!r}")
    print(f"  {timeline}")