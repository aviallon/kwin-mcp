#!/usr/bin/env python3
"""Who recreates the isolated home after session_stop? Name the writer.

After session_stop, poll the home path; when it reappears, scan /proc for
processes whose environment references the home (HOME=...) or that have files
open under it. Virtual sessions only. Run in the repo's nix dev shell.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, "src")

from kwin_mcp.core import AutomationEngine  # noqa: E402

APP = sys.argv[1] if len(sys.argv) > 1 else "kcalc"

engine = AutomationEngine()
start = engine.session_start(isolate_home=True, app_command=APP)
home = None
for line in start.splitlines():
    if line.startswith("Isolated home:"):
        home = Path(line.split(" ", 2)[2])
assert home is not None, start
stop = engine.session_stop()
print(f"stop={stop!r} home={home}")

deadline = time.monotonic() + 5.0
seen = False
while time.monotonic() < deadline:
    if home.exists():
        seen = True
        print(f"reappeared at +{5.0 - (deadline - time.monotonic()):.2f}s")
        for entry in sorted(home.rglob("*")):
            print(f"  {entry.relative_to(home)} mtime={entry.stat().st_mtime:.3f}")
        break
    time.sleep(0.01)

if not seen:
    print("did not reappear in 5s")

home_s = str(home).encode()
for proc in sorted(Path("/proc").iterdir()):
    if not proc.name.isdigit():
        continue
    try:
        env = (proc / "environ").read_bytes()
        cmd = (proc / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
        comm = (proc / "comm").read_text().strip()
    except (FileNotFoundError, PermissionError, ProcessLookupError):
        continue
    if home_s in env or str(home) in cmd:
        hit = b"HOME=" + home_s in env
        print(f"pid {proc.name} comm={comm!r} home_in_env={hit} cmd={cmd[:120]!r}")