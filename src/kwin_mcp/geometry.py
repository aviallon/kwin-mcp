"""Global window geometry and control via KWin scripting.

AT-SPI2 reports surface-local coordinates because a Wayland client cannot know
where the compositor placed it, so element rectangles from `find_ui_elements`
and `accessibility_tree` cannot be clicked directly. KWin does know, and its
scripting engine can hand the numbers back over D-Bus. The same scripting bridge
also activates, moves/resizes, closes windows and reads the cursor position.

The query runs in a subprocess (like the AT-SPI2 queries in `accessibility.py`)
so the GLib main loop it needs never touches the caller's process.

Usage: `echo '{"app_name": "kcalc"}' | python -m kwin_mcp.geometry`
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

import dbus
import dbus.bus
import dbus.service
from dbus.mainloop.glib import DBusGMainLoop

SINK_NAME = "io.github.kwin_mcp.Geometry"
SINK_PATH = "/geometry"
_FIELD_SEPARATOR = "\x1f"
_RECORD_SEPARATOR = "\x1e"

# KWin scripts run in a sandboxed QJSEngine with no file or socket access, so
# callDBus back into this process is the only way out.
_LIST_SCRIPT = f"""
var out = [];
var windows = workspace.windowList();
for (var i = 0; i < windows.length; i++) {{
    var w = windows[i];
    if (!w.normalWindow) {{
        continue;
    }}
    var f = w.frameGeometry;
    var c = w.clientGeometry;
    out.push([
        w.resourceClass, w.caption, String(w.pid), w.active ? "1" : "0",
        f.x, f.y, f.width, f.height,
        c.x, c.y, c.width, c.height
    ].join({_FIELD_SEPARATOR!r}));
}}
callDBus("{SINK_NAME}", "{SINK_PATH}", "{SINK_NAME}", "Report",
         out.join({_RECORD_SEPARATOR!r}));
"""

# Activation must go through KWin too: AT-SPI's grab_focus does not raise or
# activate windows on Wayland, so focus_window used to report success while the
# previously active window kept both focus and the foreground.
_MATCH_PREAMBLE = """
var needle = {needle};
var titleNeedle = {title_needle};
function matches(w) {{
    var app = String(w.resourceClass).toLowerCase();
    var caption = String(w.caption).toLowerCase();
    if (needle !== "" && (app + " " + caption).indexOf(needle) === -1) {{
        return false;
    }}
    if (titleNeedle !== "" && caption.indexOf(titleNeedle) === -1) {{
        return false;
    }}
    return true;
}}
"""

_ACTIVATE_SCRIPT_TEMPLATE = (
    _MATCH_PREAMBLE
    + """
var activated = "";
var windows = workspace.windowList();
for (var i = 0; i < windows.length; i++) {{
    var w = windows[i];
    if (!w.normalWindow || !matches(w)) {{
        continue;
    }}
    workspace.activeWindow = w;
    activated = w.resourceClass + " " + w.caption;
    break;
}}
callDBus("{sink}", "{path}", "{sink}", "Report", activated);
"""
)

_MOVE_RESIZE_SCRIPT_TEMPLATE = (
    _MATCH_PREAMBLE
    + """
var newX = {new_x};
var newY = {new_y};
var newW = {new_width};
var newH = {new_height};
var result = "";
var windows = workspace.windowList();
for (var i = 0; i < windows.length; i++) {{
    var w = windows[i];
    if (!w.normalWindow || !matches(w)) {{
        continue;
    }}
    var f = w.frameGeometry;
    var nx = newX !== null ? newX : f.x;
    var ny = newY !== null ? newY : f.y;
    var nw = newW !== null ? newW : f.width;
    var nh = newH !== null ? newH : f.height;
    var r = workspace.clientArea(KWin.FullArea, w);
    r.x = nx;
    r.y = ny;
    r.width = nw;
    r.height = nh;
    w.frameGeometry = r;
    result = w.resourceClass + " " + w.caption;
    break;
}}
callDBus("{sink}", "{path}", "{sink}", "Report", result);
"""
)

_CLOSE_SCRIPT_TEMPLATE = (
    _MATCH_PREAMBLE
    + """
var closed = "";
var windows = workspace.windowList();
for (var i = 0; i < windows.length; i++) {{
    var w = windows[i];
    if (!w.normalWindow || !matches(w)) {{
        continue;
    }}
    closed = w.resourceClass + " " + w.caption;
    w.closeWindow();
    break;
}}
callDBus("{sink}", "{path}", "{sink}", "Report", closed);
"""
)

_CURSOR_SCRIPT = f"""
var p = workspace.cursorPos;
callDBus("{SINK_NAME}", "{SINK_PATH}", "{SINK_NAME}", "Report", p.x + "," + p.y);
"""


def _parse(payload: str) -> list[dict[str, object]]:
    windows: list[dict[str, object]] = []
    for record in payload.split(_RECORD_SEPARATOR):
        if not record:
            continue
        fields = record.split(_FIELD_SEPARATOR)
        if len(fields) != 12:
            continue
        app, caption, pid, active, fx, fy, fw, fh, cx, cy, cw, ch = fields
        windows.append(
            {
                "app": app,
                "caption": caption,
                "pid": int(pid),
                "active": active == "1",
                "frame": {"x": int(fx), "y": int(fy), "width": int(fw), "height": int(fh)},
                "client": {"x": int(cx), "y": int(cy), "width": int(cw), "height": int(ch)},
            }
        )
    return windows


def run_kwin_script(js_source: str, timeout: float = 5.0) -> str:
    """Run a KWin script and return the payload it reports back over D-Bus."""
    from gi.repository import GLib

    DBusGMainLoop(set_as_default=True)
    address = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "")
    bus = dbus.bus.BusConnection(address) if address else dbus.SessionBus()
    # Both references must outlive the wait: dropping the BusName releases the
    # well-known name, and dropping the object unexports it, either of which
    # makes KWin's callDBus land nowhere.
    bus_name = dbus.service.BusName(SINK_NAME, bus)
    received: list[str] = []

    class _Sink(dbus.service.Object):
        @dbus.service.method(SINK_NAME, in_signature="s", out_signature="")
        def Report(self, payload: str) -> None:  # noqa: N802 - D-Bus method name
            received.append(str(payload))

    sink = _Sink(bus, SINK_PATH)
    loop = GLib.MainLoop()
    threading.Thread(target=loop.run, daemon=True).start()

    script_path = Path(tempfile.mkdtemp(prefix="kwin-mcp-script-")) / "script.js"
    script_path.write_text(js_source)
    scripting = dbus.Interface(
        bus.get_object("org.kde.KWin", "/Scripting"), "org.kde.kwin.Scripting"
    )
    try:
        scripting.loadScript(str(script_path))
        scripting.start()

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not received:
            time.sleep(0.05)
    finally:
        loop.quit()
        with contextlib.suppress(dbus.DBusException):
            scripting.unloadScript(str(script_path))
        script_path.unlink(missing_ok=True)
        script_path.parent.rmdir()
        sink.remove_from_connection()
        del bus_name

    if not received:
        msg = f"KWin did not answer the script within {timeout:.0f}s"
        raise RuntimeError(msg)
    return received[0]


def query(app_name: str = "", title: str = "", timeout: float = 5.0) -> list[dict[str, object]]:
    """Ask KWin for the geometry, pid and active state of every normal window."""
    windows = _parse(run_kwin_script(_LIST_SCRIPT, timeout))
    app_needle = app_name.lower()
    title_needle = title.lower()
    if app_needle:
        windows = [
            w
            for w in windows
            if app_needle in str(w["app"]).lower() or app_needle in str(w["caption"]).lower()
        ]
    if title_needle:
        windows = [w for w in windows if title_needle in str(w["caption"]).lower()]
    return windows


def activate(app_name: str = "", title: str = "", timeout: float = 5.0) -> str:
    """Activate the first window whose app name or caption matches."""
    script = _ACTIVATE_SCRIPT_TEMPLATE.format(
        needle=json.dumps(app_name.lower()),
        title_needle=json.dumps(title.lower()),
        sink=SINK_NAME,
        path=SINK_PATH,
    )
    return run_kwin_script(script, timeout)


def move_resize(
    app_name: str = "",
    title: str = "",
    x: int | None = None,
    y: int | None = None,
    width: int | None = None,
    height: int | None = None,
    timeout: float = 5.0,
) -> str:
    """Move and/or resize the first matching window by setting its frame geometry."""
    script = _MOVE_RESIZE_SCRIPT_TEMPLATE.format(
        needle=json.dumps(app_name.lower()),
        title_needle=json.dumps(title.lower()),
        new_x=json.dumps(x),
        new_y=json.dumps(y),
        new_width=json.dumps(width),
        new_height=json.dumps(height),
        sink=SINK_NAME,
        path=SINK_PATH,
    )
    return run_kwin_script(script, timeout)


def close(app_name: str = "", title: str = "", timeout: float = 5.0) -> str:
    """Ask the first matching window to close."""
    script = _CLOSE_SCRIPT_TEMPLATE.format(
        needle=json.dumps(app_name.lower()),
        title_needle=json.dumps(title.lower()),
        sink=SINK_NAME,
        path=SINK_PATH,
    )
    return run_kwin_script(script, timeout)


def cursor_position(timeout: float = 5.0) -> tuple[float, float]:
    """Return the global pointer position reported by KWin."""
    raw = run_kwin_script(_CURSOR_SCRIPT, timeout)
    x_text, y_text = raw.split(",", 1)
    return float(x_text), float(y_text)


def main() -> None:
    """Entry point for `python -m kwin_mcp.geometry`."""
    try:
        request = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError:
        request = {}
    app_name = str(request.get("app_name", ""))
    title = str(request.get("title", ""))
    op = request.get("op")
    try:
        if op == "activate":
            result: object = activate(app_name, title=title)
        elif op == "move_resize":
            x = request.get("x")
            y = request.get("y")
            width = request.get("width")
            height = request.get("height")
            result = move_resize(
                app_name,
                title=title,
                x=None if x is None else int(x),
                y=None if y is None else int(y),
                width=None if width is None else int(width),
                height=None if height is None else int(height),
            )
        elif op == "close":
            result = close(app_name, title=title)
        elif op == "cursor":
            result = list(cursor_position())
        else:
            result = query(app_name=app_name, title=title)
        print(json.dumps({"ok": True, "result": result}))
    except (RuntimeError, ValueError, dbus.DBusException) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))


if __name__ == "__main__":
    main()
