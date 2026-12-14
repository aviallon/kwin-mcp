#!/usr/bin/env python3
"""Out-of-sandbox end-to-end test for the Nix-packaged kwin-mcp server.

Drives the **installed** ``kwin-mcp`` binary over the real MCP stdio transport
and exercises a **virtual** KWin session only.  ``session_connect`` is never
called: the user's live desktop is out of bounds for this test.

What is asserted (and why each can fail):

* the server really speaks MCP over stdio and exposes the full 41-tool surface;
* a virtual session starts and ``kwin_wayland --virtual`` is running for it;
* a GUI app (kcalc) renders and is observable through AT-SPI2 — the tree must
  contain the calculator's buttons, not merely "the call returned";
* mouse injection through KWin's EIS interface reaches the app: clicking
  ``2``, ``Add``, ``3``, ``Equals`` must make the display read exactly ``5``;
* ``screenshot`` produces a 1280x800 PNG above the project's 10 KB floor;
* ``session_stop`` really tears the session down: no ``kwin_wayland`` process
  left behind for our socket, the Wayland socket file is gone, the app process
  is reaped, and the server exits;
* the server's stderr contains no traceback.

It is stdlib-only on purpose: it can be run with any python3, against the built
store path, with no venv, so the thing under test is the packaged binary.

Exit code 0 only if every assertion holds.
"""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SCREEN_WIDTH = 1280
SCREEN_HEIGHT = 800
EXPECTED_TOOLS = 41
MIN_SCREENSHOT_BYTES = 10_000
TIMEOUT_S = 30.0

# Absolute path to the test app (built by tests/nixos/run.sh) or a bare name
# resolved from the server's PATH.
APP_COMMAND = os.environ.get("KWIN_MCP_E2E_APP", "kcalc")
APP_NAME = Path(APP_COMMAND).stem


class Failure(AssertionError):  # noqa: N818 - local test failure sentinel
    """Raised when an end-to-end expectation does not hold."""


# ── Minimal MCP stdio client ──────────────────────────────────────────────


class McpStdioClient:
    """Just enough MCP: newline-delimited JSON-RPC over a child's stdin/stdout."""

    def __init__(self, command: list[str]) -> None:
        self._stderr_file = tempfile.TemporaryFile()  # noqa: SIM115 - kept open for the process lifetime
        self.proc = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._stderr_file,
            text=True,
            bufsize=1,
        )
        if self.proc.stdin is None or self.proc.stdout is None:
            raise Failure("failed to open kwin-mcp stdio pipes")
        self._next_id = 1

    # -- transport --------------------------------------------------------

    def _send(self, message: dict) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()

    def _receive(self, request_id: int) -> dict:
        assert self.proc.stdout is not None
        deadline = time.monotonic() + TIMEOUT_S
        while time.monotonic() < deadline:
            line = self.proc.stdout.readline()
            if not line:
                raise Failure(
                    f"kwin-mcp closed stdout while waiting for id={request_id}.\n"
                    f"stderr:\n{self.stderr_text()[-4000:]}"
                )
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                # Servers may emit non-JSON on stdout before MCP starts.
                print(f"  [client] ignoring non-JSON stdout line: {line[:120]!r}")
                continue
            if message.get("id") == request_id:
                return message
        raise Failure(f"timed out waiting for a reply to id={request_id}")

    def request(self, method: str, params: dict | None = None) -> dict:
        request_id = self._next_id
        self._next_id += 1
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}})
        message = self._receive(request_id)
        if "error" in message:
            raise Failure(f"MCP {method} failed: {message['error']}")

        return message["result"]

    def notify(self, method: str, params: dict | None = None) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    # -- high level -------------------------------------------------------

    def initialize(self) -> dict:
        result = self.request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "kwin-mcp-nixos-e2e", "version": "1.0"},
            },
        )
        self.notify("notifications/initialized")
        return result

    def list_tool_names(self) -> list[str]:
        return [tool["name"] for tool in self.request("tools/list")["tools"]]

    def call_tool(self, name: str, arguments: dict | None = None) -> str:
        result = self.request("tools/call", {"name": name, "arguments": arguments or {}})
        text = "\n".join(content.get("text", "") for content in result.get("content", []))
        if result.get("isError"):
            raise Failure(
                f"MCP tool {name!r} reported an error:\n{text}\n\n"
                f"stderr:\n{self.stderr_text()[-4000:]}"
            )
        return text

    # -- lifecycle --------------------------------------------------------

    def stderr_text(self) -> str:
        self._stderr_file.flush()
        self._stderr_file.seek(0)
        return self._stderr_file.read().decode(errors="replace")

    def close(self) -> int | None:
        try:
            if self.proc.stdin is not None:
                self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        self._stderr_file.close()
        return self.proc.returncode


# ── Process / geometry helpers ────────────────────────────────────────────


def kwin_pids_for_socket(socket_name: str) -> list[int]:
    """PIDs of kwin_wayland processes started with ``--socket <socket_name>``."""
    pids: list[int] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            comm = (entry / "comm").read_text().strip()
            # The NixOS kwin lives in a wrapper process (comm is truncated to
            # ".kwin_wayland-w"), so match the substring rather than the exact name.
            if "kwin_wayland" not in comm:
                continue
            cmdline = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode()
        except (FileNotFoundError, PermissionError, ProcessLookupError, UnicodeDecodeError):
            continue
        if f"--socket {socket_name}" in cmdline:
            pids.append(int(entry.name))
    return pids


def process_alive(pid: int) -> bool:
    return Path(f"/proc/{pid}").exists()


def wait_until(predicate, timeout_s: float = 10.0, interval_s: float = 0.2) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval_s)
    return predicate()


def field(output: str, prefix: str) -> str:
    for line in output.splitlines():
        if line.startswith(prefix):
            return line.removeprefix(prefix)
    raise Failure(f"missing {prefix!r} in output:\n{output[:800]}")


def launched_pid(output: str) -> int:
    marker = "(PID="
    start = output.index(marker) + len(marker)
    end = output.index(")", start)
    return int(output[start:end])


_RECT = r"\((-?\d+), (-?\d+), (\d+)x(\d+)\)"


def rect(text: str, pattern: str) -> tuple[int, int, int, int]:
    matches = re.findall(pattern, text, re.MULTILINE)
    if len(matches) != 1:
        raise Failure(f"expected exactly one rectangle for {pattern!r}, got {matches}")
    return tuple(int(value) for value in matches[0])  # type: ignore[return-value]


def button_center(client: McpStdioClient, name: str) -> tuple[int, int]:
    """Global click point for a named kcalc button.

    AT-SPI2 rectangles are surface-local; KWin's client geometry supplies the
    compositor-placed origin that has to be added before clicking.
    """
    elements = client.call_tool("find_ui_elements", {"query": name, "app_name": "kcalc"})
    local_x, local_y, width, height = rect(
        elements, rf'^- \[button] "{re.escape(name)}" @ {_RECT}(?:\s|$)'
    )
    geometry = client.call_tool("window_geometry", {"app_name": "kcalc"})
    client_x, client_y, _, _ = rect(geometry, rf"client:\s+{_RECT}")
    return client_x + local_x + width // 2, client_y + local_y + height // 2


def png_dimensions(path: Path) -> tuple[int, int]:
    data = path.read_bytes()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise Failure(f"{path} is not a PNG")
    if data[12:16] != b"IHDR":
        raise Failure(f"{path} has no IHDR chunk")
    width, height = struct.unpack(">II", data[16:24])
    return width, height


def kcalc_display_text(client: McpStdioClient) -> str:
    tree = client.call_tool("accessibility_tree", {"app_name": "kcalc"})
    match = re.search(r'\[text\] "[^"]*"[^\n]*? text=(.*?)(?: \[actions|\n|$)', tree)
    if match is None:
        raise Failure(f"kcalc exposes no display [text] element:\n{tree[:1500]}")
    # The tree prints Python reprs, not JSON.
    return ast.literal_eval(match.group(1))


# ── The actual test ───────────────────────────────────────────────────────


def run(binary: str) -> int:
    print(f"kwin-mcp binary: {binary}")
    observed: dict[str, object] = {}

    client = McpStdioClient([binary])
    session_started = False
    socket_name = ""
    kwin_pids: list[int] = []
    app_pid = 0
    screenshot_path: Path | None = None
    failures: list[str] = []

    try:
        info = client.initialize()
        print(f"initialize: serverInfo={info.get('serverInfo')}")

        tools = client.list_tool_names()
        print(f"tools/list: {len(tools)} tools")
        observed["tool_count"] = len(tools)
        if len(tools) != EXPECTED_TOOLS:
            raise Failure(f"expected {EXPECTED_TOOLS} tools, got {len(tools)}")
        for required in (
            "session_start",
            "accessibility_tree",
            "mouse_click",
            "screenshot",
            "session_stop",
            "scenario_run",
            "scenario_validate",
        ):
            if required not in tools:
                raise Failure(f"tool {required!r} missing from tools/list")

        start_output = client.call_tool(
            "session_start", {"screen_width": SCREEN_WIDTH, "screen_height": SCREEN_HEIGHT}
        )
        session_started = "Session started" in start_output
        print(f"session_start:\n{start_output}")
        if not session_started:
            raise Failure(f"session_start did not report a session:\n{start_output}")
        if "Input backend: KWin EIS" not in start_output:
            raise Failure(f"no EIS input backend — input injection cannot work:\n{start_output}")
        socket_name = field(start_output, "Session started. Wayland socket: ")
        observed["wayland_socket"] = socket_name

        kwin_pids = kwin_pids_for_socket(socket_name)
        print(f"kwin_wayland PIDs for {socket_name}: {kwin_pids}")
        if not kwin_pids:
            raise Failure(f"no kwin_wayland process found for socket {socket_name}")
        observed["kwin_pids"] = kwin_pids

        app_output = client.call_tool(
            "launch_app", {"command": APP_COMMAND, "env": {"LC_ALL": "C", "LANG": "C"}}
        )
        app_pid = launched_pid(app_output)
        print(f"launch_app: {app_output.strip()}")

        found = client.call_tool(
            "wait_for_element", {"query": "", "app_name": "kcalc", "timeout_ms": 25000}
        )
        print(f"wait_for_element: {found.splitlines()[0]}")
        window_title = client.call_tool("list_windows")
        print(f"list_windows:\n{window_title}")
        if "kcalc" not in window_title.lower():
            raise Failure("kcalc never appeared on the accessibility bus")

        # Drive 2 + 3 = with real mouse injection over KWin EIS.
        for button in ("Two", "Add", "Three", "Equals"):
            x, y = button_center(client, button)
            print(f"mouse_click {button!r} at ({x}, {y})")
            client.call_tool("mouse_click", {"x": x, "y": y})
            time.sleep(0.4)

        deadline = time.monotonic() + 5.0
        display = ""
        while time.monotonic() < deadline:
            display = kcalc_display_text(client)
            if display == "5":
                break
            time.sleep(0.2)
        print(f"kcalc display after 2 + 3 = : {display!r}")
        observed["display"] = display
        if display != "5":
            tree = client.call_tool("accessibility_tree", {"app_name": "kcalc"})
            raise Failure(f"expected kcalc display '5', got {display!r}\n{tree[:1500]}")

        # Screenshot: must be a real 1280x800 render, not a stub file.
        screenshot_output = client.call_tool("screenshot", {})
        print(f"screenshot: {screenshot_output}")
        screenshot_path = Path(
            screenshot_output.removeprefix("Screenshot saved: ").rsplit(" (", 1)[0]
        )
        if not screenshot_path.is_file():
            raise Failure(f"screenshot file missing: {screenshot_path}")
        size = screenshot_path.stat().st_size
        width, height = png_dimensions(screenshot_path)
        observed["screenshot_bytes"] = size
        observed["screenshot_dimensions"] = [width, height]
        print(f"screenshot bytes={size} dimensions={width}x{height}")
        if size < MIN_SCREENSHOT_BYTES:
            raise Failure(f"screenshot too small ({size} bytes < {MIN_SCREENSHOT_BYTES})")
        if (width, height) != (SCREEN_WIDTH, SCREEN_HEIGHT):
            raise Failure(
                f"screenshot is {width}x{height}, expected {SCREEN_WIDTH}x{SCREEN_HEIGHT}"
            )

        stop_output = client.call_tool("session_stop", {})
        session_started = False
        print(f"session_stop: {stop_output}")
        if "Session stopped" not in stop_output:
            raise Failure(f"session_stop did not stop the session:\n{stop_output}")

        if not wait_until(lambda: not kwin_pids_for_socket(socket_name)):
            raise Failure(
                f"kwin_wayland still running for {socket_name}: {kwin_pids_for_socket(socket_name)}"
            )
        runtime_dir = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
        socket_path = Path(runtime_dir) / socket_name
        if socket_path.exists():
            raise Failure(f"Wayland socket still present after stop: {socket_path}")
        if not wait_until(lambda: not process_alive(app_pid), timeout_s=8.0):
            raise Failure(f"kcalc process {app_pid} was not reaped after session_stop")
        observed["cleanup"] = "kwin_wayland gone, socket gone, app reaped"
        print("cleanup verified: no kwin_wayland for socket, socket file gone, kcalc reaped")

    except BaseException as error:
        failures.append(f"{type(error).__name__}: {error}")
        if isinstance(error, Failure):
            print(f"\nFAIL: {error}", file=sys.stderr)
        else:
            import traceback

            traceback.print_exc()
    finally:
        # Never leave a virtual compositor behind, even on failure.
        if session_started:
            try:
                print("cleanup: best-effort session_stop after failure")
                print(client.call_tool("session_stop", {}))
            except BaseException as stop_error:
                print(f"cleanup session_stop failed: {stop_error!r}", file=sys.stderr)
        # Read stderr before close(), which closes the backing file.
        stderr = client.stderr_text()
        returncode = client.close()
        if stderr.strip():
            print(f"\n--- kwin-mcp stderr ({len(stderr)} bytes) ---\n{stderr[-6000:]}")

        if "Traceback (most recent call last)" in stderr:
            failures.append("kwin-mcp wrote a traceback to stderr")
        if returncode not in (0, None) and not failures:
            failures.append(f"kwin-mcp exited with code {returncode}")

    print("\nOBSERVED " + json.dumps(observed, sort_keys=True))
    if failures:
        print(f"\nFAILED ({len(failures)}):", file=sys.stderr)
        for failure in failures:
            print(f"  - {failure}", file=sys.stderr)
        return 1

    print("\nPASS: virtual session drove kcalc to '5', screenshot valid, cleanup verified")
    return 0


def main() -> int:
    binary = os.environ.get("KWIN_MCP_BIN") or shutil.which("kwin-mcp")
    if not binary:
        print("KWIN_MCP_BIN is unset and 'kwin-mcp' is not on PATH", file=sys.stderr)
        return 2
    return run(binary)


if __name__ == "__main__":
    raise SystemExit(main())
