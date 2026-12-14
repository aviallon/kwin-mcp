# NixOS packaging + end-to-end testing, and the pi integration gap

This document records how `kwin-mcp` is packaged and verified on NixOS, the
observed results, and what it would take to call it **from pi**.

## 1. Packaging

A real derivation, not a hand-rolled venv:

- `flake.nix` — pins nixpkgs (`github:NixOS/nixpkgs/86098a4`), exposes
  `packages.<system>.kwinMcp` (default), a test-only `packages.<system>.kcalc`,
  `apps.<system>.kwin-mcp`, and a `devShells.default`.
- `nix/package.nix` — `python3.pkgs.buildPythonApplication` with
  `pyproject = true`, `build-system = [ uv-build ]` (the project's own backend)
  and `dependencies = [ mcp pygobject3 dbus-python pillow ]`.
- `nix/shell.nix` — dev shell only; not used by the package.

```bash
cd ~/Programing/Opensource/kwin-mcp        # branch: nixos-packaging
nix build .#                               # -> .../bin/kwin-mcp, .../bin/kwin-mcp-cli
nix run .# --help                          # stdio MCP server
nix develop                                # python + kwin_wayland + kcalc + tools
tests/nixos/run.sh                         # the end-to-end test (see §2)
```

The wrapper (`makeWrapperArgs`) is what makes a Nix package work where a PyPI
install does not:

| Variable | Value | Why |
| --- | --- | --- |
| `PATH` | `at-spi2-core dbus wl-clipboard wtype wayland-utils kwin spectacle coreutils bash` **plus `at-spi2-core/libexec`** | `session.py` starts `kwin_wayland`, `dbus-run-session`, `dbus-update-activation-environment`, `at-spi-bus-launcher`, `spectacle`, `wl-copy`, `wtype`, `wayland-info` |
| `GI_TYPELIB_PATH` | `at-spi2-core gobject-introspection glib` `.../lib/girepository-1.0` | PyGObject needs `Atspi-2.0`, its transitive `DBus-1.0`, and `GObject/GLib/Gio` |
| `LD_LIBRARY_PATH` | `${libei}/lib` | `input.py` `dlopen()`s `libei.so.1` by soname |
| `PYTHONPATH` | package + mcp + pygobject + dbus-python + pillow site-packages | `core.py` re-invokes `python -m kwin_mcp.accessibility` / `.geometry`; `wrapPythonPrograms` injects the module path into the *script* with `site.addsitedir()`, **not** into the environment, so the child process cannot import `kwin_mcp` without this |
| `ATSPI_DBUS_IMPLEMENTATION` | `dbus-daemon` | upstream requires it so the isolated AT-SPI bus is not the host's |

`pythonImportsCheck` imports `kwin_mcp`, `kwin_mcp.core`,
`kwin_mcp.accessibility` and `mcp`, so a broken GI/libei wiring fails the
**build**, with the same `env = { LD_LIBRARY_PATH; GI_TYPELIB_PATH; }` set.

## 2. End-to-end test

`tests/nixos/run.sh` builds the flake and runs
`tests/nixos/e2e_kwin_mcp.py` (stdlib only) against the **installed** binary
over the real MCP stdio transport (newline-delimited JSON-RPC 2.0).

It uses **virtual sessions only** and never calls `session_connect`.

What it asserts:

1. `initialize` + `tools/list` == 39 tools, with the required tool names.
2. `session_start` starts a virtual session, reports `Input backend: KWin EIS`,
   and a `kwin_wayland ... --socket <ours>` process exists (matched by cmdline,
   because on NixOS the process is `kwin_wayland_wrapper`, comm
   `.kwin_wayland-w`).
3. `launch_app` starts kcalc (`LC_ALL=C` for stable accessible names) and
   `wait_for_element` sees the AT-SPI2 tree.
4. Real mouse injection over KWin EIS: clicking `Two`, `Add`, `Three`,
   `Equals` makes the display read exactly `5`.
5. `screenshot` writes a `1280x800` PNG larger than 10 KB.
6. `session_stop` really stops: the `kwin_wayland` for our socket is gone, the
   Wayland socket file is gone, the kcalc PID is reaped; the server exits.
7. The server's stderr contains no traceback.

### Observed values (one run)

```
tools/list: 39 tools
session_start: Session started. Wayland socket: wayland-mcp-544637-1790276957
               Input backend: KWin EIS
kwin_wayland PID for that socket: 544652
wait_for_element: Found 237 elements matching (all):
list_windows:  kcalc (1 windows) / "KCalc" [active]
kcalc display after 2 + 3 = : '5'
screenshot: 29688 bytes, 1280x800 (PNG IHDR)
session_stop: Session stopped.
cleanup verified: no kwin_wayland for socket, socket file gone, kcalc reaped
PASS
```

### The test can fail

Two cheap negative runs, both exit 1:

- expect `6` instead of `5` → `FAIL: expected kcalc display '5', got '5'`
  (the assertion, not just "the tool returned", fails);
- `KWIN_MCP_E2E_APP=/nonexistent/kcacl` →
  `FAIL: MCP tool 'launch_app' reported an error: [Errno 2] No such file or directory`,
  and the `finally` still stops the session.

A "pass" therefore requires the app to have rendered, input to have landed, the
specific value to be right, and the session to be gone afterwards.

## 3. What did not work / traps hit

- `buildPythonApplication` is not a top-level `callPackage` argument; use
  `python3.pkgs.buildPythonApplication`.
- `wait_for_element` failed with `No module named 'kwin_mcp'` until
  `PYTHONPATH` was exported (see table above).
- Then it failed with `Typelib file for namespace 'DBus', version '1.0' not
  found` until `gobject-introspection` and `glib` were added to
  `GI_TYPELIB_PATH` (`at-spi2-core` alone is not enough).
- kcalc's accessible names are localized; the test forces `LC_ALL=C`.
- The `nix develop` shell prints a spurious `WARN | failed to send message:
  Broken pipe` line; it is from the shell wrapper, not kwin-mcp.

## 4. The pi integration gap

pi has **no built-in MCP client**, by design — `docs/usage.md`:
"*It intentionally does not include built-in MCP ... You can build or install
those workflows as extensions or packages*", and the README points at
`pi.registerTool()` for exactly this.

So the packaged server is runnable but *not reachable* from pi as-is. The
missing piece is a pi extension that:

1. spawns `kwin-mcp` once per session (a child process, stdio transport);
2. performs the MCP handshake (`initialize`, `notifications/initialized`) and
   reads newline-delimited JSON-RPC 2.0 from stdout;
3. calls `tools/list` and, for each MCP tool, calls `pi.registerTool({ name,
   description, parameters, execute })`, where `execute` forwards to
   `tools/call` and returns the `content[].text`; or registers a single
   multiplexer tool if 39 tools is too many;
4. keeps the child alive across calls and kills it on `session_shutdown`;
5. **must not expose `session_connect`** (or must refuse it), so the harness can
   never attach to the user's live desktop.

`tests/nixos/e2e_kwin_mcp.py`'s `McpStdioClient` is a working, dependency-free
reference for steps 1–3 (about 70 lines of stdlib). The only pi-specific work
left is `pi.registerTool()` wiring and lifecycle/error rendering.

## 5. Remaining unknowns

- The `screenshot` assertion checks size/dimensions/PNG validity, not pixel
  content (the test is stdlib-only). It cannot detect a correctly-sized but
  visually wrong frame.
- Only kcalc was driven. Clipboard, touch, drag, `dbus_call`, `read_app_log`
  and `wayland_info` are not exercised by this test.
- `aarch64-linux` is declared in the flake but not built or tested here.
- The pi extension described in §4 was **not** written or tested.