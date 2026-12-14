"""MCP server for KDE Wayland GUI automation.

Thin wrapper that registers MCP tools with parameter descriptions,
delegating all logic to AutomationEngine in core.py.

Supports ``--default-live-session`` flag to switch the default session mode
from virtual (isolated) to live (real desktop).
"""

from __future__ import annotations

import sys
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from kwin_mcp.core import AutomationEngine
from kwin_mcp.scenario import run_scenario, validate_scenario

mcp = FastMCP("kwin-mcp")
_engine = AutomationEngine()

# Detect --default-live-session flag early (before MCP framework consumes args)
_live_session_mode = "--default-live-session" in sys.argv


# ── Session management ──────────────────────────────────────────────────


@mcp.tool()
def session_start(
    app_command: Annotated[
        str,
        Field(
            description='Command to launch (e.g. "kcalc" or "/path/to/app --arg"). '
            "Leave empty to start session without an app."
        ),
    ] = "",
    screen_width: Annotated[int, Field(description="Virtual screen width in pixels.")] = 1920,
    screen_height: Annotated[int, Field(description="Virtual screen height in pixels.")] = 1080,
    enable_clipboard: Annotated[
        bool,
        Field(
            description="Enable clipboard tools (wl-copy/wl-paste). Disabled by default "
            "because wl-copy can hang in isolated sessions."
        ),
    ] = False,
    keep_screenshots: Annotated[
        bool,
        Field(
            description="Keep screenshot files after session_stop instead of deleting them. "
            "Useful for debugging. Files must be cleaned up manually when enabled."
        ),
    ] = False,
    isolate_home: Annotated[
        bool,
        Field(
            description="Create a temporary HOME directory with isolated XDG directories "
            "(config, data, cache, state). Prevents apps from reading/writing host user settings."
        ),
    ] = False,
    keep_home: Annotated[
        bool,
        Field(
            description="Keep the isolated home directory after session_stop "
            "instead of deleting it. Only effective when isolate_home=true. "
            "Files must be cleaned up manually when enabled."
        ),
    ] = False,
    layout: Annotated[
        str | None,
        Field(
            description="Keyboard layout for the session: a KDE kxkbrc LayoutList value "
            "(e.g. 'us' or 'fr,us'). Written to the isolated home's .config/kxkbrc BEFORE "
            "kwin_wayland starts, so the compositor reads it at startup (KWin does not re-read "
            "kxkbrc while running). Omit to keep the system layout. Requires isolate_home=true: "
            "with a shared HOME this would silently change the user's real keyboard."
        ),
    ] = None,
    env: Annotated[
        dict[str, str] | None,
        Field(
            description="Extra environment variables for the whole session (kwin_wayland and "
            "launched apps, e.g. KWIN_* or MESA_* overrides)."
        ),
    ] = None,
    kwin_binary: Annotated[
        str | None,
        Field(
            description="Explicit kwin_wayland executable to use (name or absolute path). "
            "Omit to use PATH, falling back to a host system KWin only when a GPU render "
            "node exists but KWin came up in software compositing."
        ),
    ] = None,
) -> str:
    """Start an isolated KWin Wayland session, optionally launching an app.

    This must be called before any other tool. If a session is already running,
    call session_stop first. Returns session status including the Wayland socket
    path, compositor backend, launched app PID (if any), and input availability.
    """
    return _engine.session_start(
        app_command=app_command,
        screen_width=screen_width,
        screen_height=screen_height,
        enable_clipboard=enable_clipboard,
        keep_screenshots=keep_screenshots,
        isolate_home=isolate_home,
        keep_home=keep_home,
        layout=layout,
        env=env,
        kwin_binary=kwin_binary,
    )


@mcp.tool()
def session_connect(
    dbus_address: Annotated[
        str,
        Field(
            description="D-Bus session bus address. Leave empty to use the current desktop "
            "session ($DBUS_SESSION_BUS_ADDRESS)."
        ),
    ] = "",
    wayland_display: Annotated[
        str,
        Field(
            description="Wayland display socket name. Leave empty to use the current desktop "
            "($WAYLAND_DISPLAY)."
        ),
    ] = "",
    keep_screenshots: Annotated[
        bool,
        Field(description="Keep screenshot files after session_stop instead of deleting them."),
    ] = False,
) -> str:
    """Connect to an existing KWin session (e.g. the real desktop or a container).

    Only use when explicitly asked to interact with a real/existing desktop session.
    For normal GUI automation, use session_start instead (creates an isolated virtual session).
    This connects to a KWin compositor that is already running. Clipboard is always available.
    Input injection uses KWin EIS when possible, with ydotool as fallback.
    """
    return _engine.session_connect(
        dbus_address=dbus_address,
        wayland_display=wayland_display,
        keep_screenshots=keep_screenshots,
    )


@mcp.tool()
def session_stop() -> str:
    """Stop the current session and clean up.

    For virtual sessions: terminates KWin, all launched apps, and the D-Bus session.
    For live sessions: disconnects without killing KWin or pre-existing apps.
    Cleans up temporary files and clipboard processes. Safe to call when
    no session is running (returns "No session running.").
    """
    return _engine.session_stop()


@mcp.tool()
def session_env() -> str:
    """Return the active session's connection information and client environment as JSON.

    Includes WAYLAND_DISPLAY, DBUS_SESSION_BUS_ADDRESS, XDG runtime/home paths,
    compositor backend and screen geometry. Only session-scoped and graphics
    variables are included, never the full host environment.
    """
    return _engine.session_env()


@mcp.tool()
def session_exec(
    command: Annotated[
        str,
        Field(description="Shell command to run inside the session environment."),
    ],
    env: Annotated[
        dict[str, str] | None,
        Field(description="Extra environment variables for this command."),
    ] = None,
    timeout_ms: Annotated[
        int,
        Field(description="Maximum run time in milliseconds before the process group is killed."),
    ] = 30000,
) -> str:
    """Run an arbitrary shell command inside the active session's environment.

    The command gets the session's WAYLAND_DISPLAY, DBUS_SESSION_BUS_ADDRESS,
    XDG_RUNTIME_DIR, isolated HOME and graphics variables. Useful for running
    wayland-info, probes, debugging tools or scripts alongside the session.
    Returns exit code plus captured stdout/stderr.
    """
    return _engine.session_exec(command=command, env=env, timeout_ms=timeout_ms)


# ── Screenshot / Accessibility ───────────────────────────────────────────


@mcp.tool()
def screenshot(
    include_cursor: Annotated[
        bool,
        Field(description="If true, render the mouse cursor in the screenshot."),
    ] = False,
    region: Annotated[
        list[int] | None,
        Field(
            description="Optional [x, y, width, height] crop in screen pixels. "
            "Mutually exclusive with window."
        ),
    ] = None,
    window: Annotated[
        str,
        Field(
            description="App name/title substring: capture only that window's client area. "
            "Empty string captures the full screen. Mutually exclusive with region."
        ),
    ] = "",
) -> str:
    """Capture a screenshot, screen region, or single window.

    Requires an active session. Returns the file path to the saved PNG image,
    its size in KB and pixel dimensions.
    """
    return _engine.screenshot(include_cursor=include_cursor, region=region, window=window)


@mcp.tool()
def accessibility_tree(
    app_name: Annotated[
        str,
        Field(description="Filter to a specific app name (empty string = all apps)."),
    ] = "",
    max_depth: Annotated[int, Field(description="Maximum tree traversal depth.")] = 15,
    role: Annotated[
        str,
        Field(
            description='Filter to elements with this role (e.g. "push button", "text", '
            '"check box"). Empty string = show all roles. Non-matching elements are hidden '
            "but their children are still traversed to find deeper matches."
        ),
    ] = "",
) -> str:
    """Get the accessibility tree of apps in the isolated session.

    Returns a formatted text tree with each widget's role, name, states,
    and bounding box coordinates. Use this to understand UI structure before
    interacting with elements.
    """
    return _engine.accessibility_tree(app_name=app_name, max_depth=max_depth, role=role)


@mcp.tool()
def find_ui_elements(
    query: Annotated[
        str,
        Field(
            description="Search text (case-insensitive, matches names/roles/descriptions). "
            "Can be empty string when filtering by states only."
        ),
    ],
    app_name: Annotated[
        str,
        Field(description="Filter to a specific app name (empty string = all apps)."),
    ] = "",
    states: Annotated[
        list[str] | None,
        Field(
            description='Filter by AT-SPI2 states (e.g. ["focused"], ["active", "visible"]). '
            "Only elements matching ALL specified states are returned. "
            "Common states: active, focused, visible, enabled, checked, selected, expanded."
        ),
    ] = None,
) -> str:
    """Find UI elements matching a search query and/or required AT-SPI2 states.

    Returns a list of matching elements with their role, name, bounding box
    (x, y, width, height), and available actions. Use this to locate specific
    buttons, inputs, or labels before clicking or interacting.
    """
    return _engine.find_ui_elements(query=query, app_name=app_name, states=states)


# ── Mouse tools ──────────────────────────────────────────────────────────


@mcp.tool()
def mouse_click(
    x: Annotated[
        int,
        Field(description="X coordinate in pixels (0 = left edge of virtual screen)."),
    ],
    y: Annotated[
        int,
        Field(description="Y coordinate in pixels (0 = top edge of virtual screen)."),
    ],
    button: Annotated[
        str, Field(description='Mouse button: "left", "right", or "middle".')
    ] = "left",
    double: Annotated[bool, Field(description="If true, double-click.")] = False,
    triple: Annotated[bool, Field(description="If true, triple-click (overrides double).")] = False,
    modifiers: Annotated[
        list[str] | None,
        Field(description='Modifier keys to hold during click (e.g. ["ctrl"], ["shift", "alt"]).'),
    ] = None,
    hold_ms: Annotated[
        int,
        Field(description="Duration to hold button pressed before release (ms, for long-press)."),
    ] = 0,
    screenshot_after_ms: Annotated[
        list[int] | None,
        Field(
            description="Capture screenshots at these delays (ms) after the click. "
            "Example: [0, 50, 200] captures 3 frames showing the click effect."
        ),
    ] = None,
) -> str:
    """Click at coordinates in the isolated session.

    Coordinates use the virtual screen pixel grid where (0, 0) is the top-left
    corner. Returns a description of the click performed. Optionally captures
    screenshot frames after the click for visual feedback.
    """
    return _engine.mouse_click(
        x=x,
        y=y,
        button=button,
        double=double,
        triple=triple,
        modifiers=modifiers,
        hold_ms=hold_ms,
        screenshot_after_ms=screenshot_after_ms,
    )


@mcp.tool()
def mouse_move(
    x: Annotated[int, Field(description="X coordinate in pixels.")],
    y: Annotated[int, Field(description="Y coordinate in pixels.")],
    screenshot_after_ms: Annotated[
        list[int] | None,
        Field(
            description="Capture screenshots at these delays (ms) after moving. "
            "Useful for observing hover effects and tooltip animations."
        ),
    ] = None,
) -> str:
    """Move the mouse cursor to coordinates without clicking.

    Use this to trigger hover effects, reveal tooltips, or position the
    cursor before a separate button-down action.
    """
    return _engine.mouse_move(x=x, y=y, screenshot_after_ms=screenshot_after_ms)


@mcp.tool()
def mouse_move_relative(
    dx: Annotated[int, Field(description="Relative X movement in pixels (positive = right).")],
    dy: Annotated[int, Field(description="Relative Y movement in pixels (positive = down).")],
    steps: Annotated[
        int,
        Field(
            description="Split the delta into this many relative events (for smooth camera look)."
        ),
    ] = 1,
) -> str:
    """Move the pointer by a relative delta without absolute positioning.

    Uses EIS relative pointer motion, suitable for pointer-locked 3D cameras
    and FPS mouse look. Combine with mouse_button_down/mouse_button_up for
    drag-orbit gestures.
    """
    return _engine.mouse_move_relative(dx=dx, dy=dy, steps=steps)


@mcp.tool()
def cursor_position() -> str:
    """Report the current global pointer position from KWin scripting.

    Useful to verify relative pointer motion or to position the cursor before
    a gesture. Returns coordinates in the same screen space as mouse_click.
    """
    return _engine.cursor_position()


@mcp.tool()
def mouse_scroll(
    x: Annotated[int, Field(description="X coordinate in pixels.")],
    y: Annotated[int, Field(description="Y coordinate in pixels.")],
    delta: Annotated[
        int,
        Field(
            description="Scroll amount (positive = down/right, negative = up/left). "
            "Typical values: 1-5 for discrete wheel ticks, 50-200 for smooth pixel scrolling."
        ),
    ],
    horizontal: Annotated[
        bool, Field(description="If true, scroll horizontally instead of vertically.")
    ] = False,
    discrete: Annotated[
        bool,
        Field(
            description="If true, use discrete scroll (wheel ticks) instead of smooth pixels. "
            "Most desktop apps expect discrete scrolling."
        ),
    ] = False,
    steps: Annotated[
        int,
        Field(
            description="Split total delta into this many increments for smooth animation. "
            "Only useful with discrete=false."
        ),
    ] = 1,
) -> str:
    """Scroll at coordinates in the isolated session.

    Moves the cursor to (x, y) and performs a scroll action. Returns a
    description of the scroll performed.
    """
    return _engine.mouse_scroll(
        x=x, y=y, delta=delta, horizontal=horizontal, discrete=discrete, steps=steps
    )


@mcp.tool()
def mouse_drag(
    from_x: Annotated[int, Field(description="Starting X coordinate in pixels.")],
    from_y: Annotated[int, Field(description="Starting Y coordinate in pixels.")],
    to_x: Annotated[int, Field(description="Ending X coordinate in pixels.")],
    to_y: Annotated[int, Field(description="Ending Y coordinate in pixels.")],
    button: Annotated[
        str, Field(description='Mouse button: "left", "right", or "middle".')
    ] = "left",
    modifiers: Annotated[
        list[str] | None,
        Field(description='Modifier keys to hold during drag (e.g. ["alt"], ["ctrl"]).'),
    ] = None,
    waypoints: Annotated[
        list[list[int]] | None,
        Field(
            description="Intermediate points as [[x, y, dwell_ms], ...]. "
            "The cursor pauses at each waypoint for dwell_ms milliseconds."
        ),
    ] = None,
    screenshot_after_ms: Annotated[
        list[int] | None,
        Field(description="Capture screenshots at these delays (ms) after the drag completes."),
    ] = None,
) -> str:
    """Drag from one point to another in the isolated session.

    Presses the mouse button at (from_x, from_y), moves to (to_x, to_y)
    optionally through waypoints, then releases. Returns a description of
    the drag performed.
    """
    return _engine.mouse_drag(
        from_x=from_x,
        from_y=from_y,
        to_x=to_x,
        to_y=to_y,
        button=button,
        modifiers=modifiers,
        waypoints=waypoints,
        screenshot_after_ms=screenshot_after_ms,
    )


@mcp.tool()
def mouse_button_down(
    x: Annotated[int, Field(description="X coordinate in pixels.")],
    y: Annotated[int, Field(description="Y coordinate in pixels.")],
    button: Annotated[
        str, Field(description='Mouse button: "left", "right", or "middle".')
    ] = "left",
) -> str:
    """Press a mouse button at coordinates without releasing.

    Use with mouse_button_up to perform custom drag sequences or
    hold-and-interact patterns. The button stays pressed until
    mouse_button_up is called.
    """
    return _engine.mouse_button_down(x=x, y=y, button=button)


@mcp.tool()
def mouse_button_up(
    x: Annotated[int, Field(description="X coordinate in pixels.")],
    y: Annotated[int, Field(description="Y coordinate in pixels.")],
    button: Annotated[
        str, Field(description='Mouse button: "left", "right", or "middle".')
    ] = "left",
) -> str:
    """Release a mouse button at coordinates.

    Pair with mouse_button_down. The release happens at the specified
    coordinates, which may differ from where the button was pressed.
    """
    return _engine.mouse_button_up(x=x, y=y, button=button)


# ── Keyboard tools ───────────────────────────────────────────────────────


@mcp.tool()
def keyboard_type(
    text: Annotated[
        str,
        Field(
            description="ASCII text to type. For non-ASCII (Korean, CJK, emoji), "
            "use keyboard_type_unicode instead."
        ),
    ],
    screenshot_after_ms: Annotated[
        list[int] | None,
        Field(
            description="Capture screenshots at these delays (ms) after typing. "
            "Useful for observing autocomplete popups and input validation."
        ),
    ] = None,
) -> str:
    """Type ASCII text into the currently focused element.

    Simulates individual key presses for each character. Only supports ASCII
    characters. For non-ASCII text (Korean, CJK, emoji, accented characters),
    use keyboard_type_unicode instead.
    """
    return _engine.keyboard_type(text=text, screenshot_after_ms=screenshot_after_ms)


@mcp.tool()
def keyboard_type_unicode(
    text: Annotated[
        str,
        Field(description="Unicode text to type (supports any script: Korean, CJK, emoji, etc.)."),
    ],
    screenshot_after_ms: Annotated[
        list[int] | None,
        Field(description="Capture screenshots at these delays (ms) after typing."),
    ] = None,
) -> str:
    """Type arbitrary Unicode text including non-ASCII characters.

    Uses wtype if available, otherwise falls back to clipboard injection
    (wl-copy + Ctrl+V). Requires wtype or wl-clipboard to be installed.
    Use this instead of keyboard_type when the text contains non-ASCII
    characters (e.g. Korean, CJK, emoji, accented characters).
    """
    return _engine.keyboard_type_unicode(text=text, screenshot_after_ms=screenshot_after_ms)


@mcp.tool()
def keyboard_key(
    key: Annotated[
        str,
        Field(
            description='Key or combination to press (e.g. "Return", "ctrl+c", '
            '"alt+F4", "Tab", "shift+ctrl+z").'
        ),
    ],
    hold_ms: Annotated[
        int,
        Field(description="Hold the key down for this many milliseconds before releasing."),
    ] = 0,
    screenshot_after_ms: Annotated[
        list[int] | None,
        Field(
            description="Capture screenshots at these delays (ms) after the key press. "
            "Useful for observing menu openings and dialog transitions."
        ),
    ] = None,
) -> str:
    """Press and release a key or key combination.

    Supports single keys and modifier combinations joined with "+".
    Set hold_ms for a held press (e.g. walking in a game).
    """
    return _engine.keyboard_key(key=key, hold_ms=hold_ms, screenshot_after_ms=screenshot_after_ms)


@mcp.tool()
def keyboard_key_down(
    key: Annotated[
        str,
        Field(description='Key or combo to press and hold (e.g. "w", "shift+a").'),
    ],
    hold_ms: Annotated[
        int,
        Field(
            description="If > 0, hold for this duration and release automatically "
            "instead of leaving the key down across calls."
        ),
    ] = 0,
) -> str:
    """Press and hold a key without releasing (or hold it for hold_ms).

    Use without hold_ms with keyboard_key_up to hold keys across multiple
    actions; call it for several keys to hold them simultaneously. With
    hold_ms, press, sleep, and release in one call.
    """
    return _engine.keyboard_key_down(key=key, hold_ms=hold_ms)


@mcp.tool()
def keyboard_key_up(
    key: Annotated[
        str,
        Field(description='Key to release (e.g. "ctrl", "shift", "alt").'),
    ],
) -> str:
    """Release a previously held key.

    Pair with keyboard_key_down. Must be called to release keys that
    were pressed with keyboard_key_down.
    """
    return _engine.keyboard_key_up(key=key)


# ── Touch tools ──────────────────────────────────────────────────────────


@mcp.tool()
def touch_tap(
    x: Annotated[int, Field(description="X coordinate in pixels.")],
    y: Annotated[int, Field(description="Y coordinate in pixels.")],
    hold_ms: Annotated[
        int,
        Field(
            description="Duration to hold before lifting (ms). Use >500 for long-press gestures."
        ),
    ] = 0,
    screenshot_after_ms: Annotated[
        list[int] | None,
        Field(description="Capture screenshots at these delays (ms) after the tap."),
    ] = None,
) -> str:
    """Tap at coordinates using touch input.

    Simulates a single finger touch-and-release. Set hold_ms > 0 for
    long-press gestures. Returns a description of the tap performed.
    """
    return _engine.touch_tap(x=x, y=y, hold_ms=hold_ms, screenshot_after_ms=screenshot_after_ms)


@mcp.tool()
def touch_swipe(
    from_x: Annotated[int, Field(description="Starting X coordinate in pixels.")],
    from_y: Annotated[int, Field(description="Starting Y coordinate in pixels.")],
    to_x: Annotated[int, Field(description="Ending X coordinate in pixels.")],
    to_y: Annotated[int, Field(description="Ending Y coordinate in pixels.")],
    duration_ms: Annotated[int, Field(description="Duration of the swipe in milliseconds.")] = 300,
    screenshot_after_ms: Annotated[
        list[int] | None,
        Field(description="Capture screenshots at these delays (ms) after the swipe."),
    ] = None,
) -> str:
    """Swipe from one point to another using single-finger touch input.

    Returns a description of the swipe performed.
    """
    return _engine.touch_swipe(
        from_x=from_x,
        from_y=from_y,
        to_x=to_x,
        to_y=to_y,
        duration_ms=duration_ms,
        screenshot_after_ms=screenshot_after_ms,
    )


@mcp.tool()
def touch_pinch(
    center_x: Annotated[int, Field(description="Center X coordinate of the pinch gesture.")],
    center_y: Annotated[int, Field(description="Center Y coordinate of the pinch gesture.")],
    start_distance: Annotated[
        int, Field(description="Initial distance between two fingers in pixels.")
    ],
    end_distance: Annotated[
        int,
        Field(
            description="Final distance between two fingers in pixels. "
            "Smaller than start_distance = pinch in (zoom out), "
            "larger = pinch out (zoom in)."
        ),
    ],
    duration_ms: Annotated[
        int, Field(description="Duration of the gesture in milliseconds.")
    ] = 500,
    screenshot_after_ms: Annotated[
        list[int] | None,
        Field(description="Capture screenshots at these delays (ms) after the pinch."),
    ] = None,
) -> str:
    """Perform a two-finger pinch gesture.

    Simulates two fingers moving symmetrically toward or away from the
    center point. Returns a description of the pinch performed.
    """
    return _engine.touch_pinch(
        center_x=center_x,
        center_y=center_y,
        start_distance=start_distance,
        end_distance=end_distance,
        duration_ms=duration_ms,
        screenshot_after_ms=screenshot_after_ms,
    )


@mcp.tool()
def touch_multi_swipe(
    from_x: Annotated[
        int, Field(description="Starting X coordinate (center of finger group) in pixels.")
    ],
    from_y: Annotated[
        int, Field(description="Starting Y coordinate (center of finger group) in pixels.")
    ],
    to_x: Annotated[int, Field(description="Ending X coordinate in pixels.")],
    to_y: Annotated[int, Field(description="Ending Y coordinate in pixels.")],
    fingers: Annotated[int, Field(description="Number of fingers (2-5).")] = 3,
    duration_ms: Annotated[int, Field(description="Duration of the swipe in milliseconds.")] = 300,
    screenshot_after_ms: Annotated[
        list[int] | None,
        Field(description="Capture screenshots at these delays (ms) after the swipe."),
    ] = None,
) -> str:
    """Perform a multi-finger swipe gesture.

    All fingers move in parallel from the start to end coordinates.
    Returns a description of the swipe performed.
    """
    return _engine.touch_multi_swipe(
        from_x=from_x,
        from_y=from_y,
        to_x=to_x,
        to_y=to_y,
        fingers=fingers,
        duration_ms=duration_ms,
        screenshot_after_ms=screenshot_after_ms,
    )


# ── Clipboard tools ──────────────────────────────────────────────────────


@mcp.tool()
def clipboard_get() -> str:
    """Read the current clipboard content in the isolated session.

    Requires enable_clipboard=true in session_start and wl-clipboard
    installed. Returns the clipboard text or an error message if clipboard
    is not enabled or empty.
    """
    return _engine.clipboard_get()


@mcp.tool()
def clipboard_set(
    text: Annotated[str, Field(description="Text to copy to clipboard.")],
) -> str:
    """Set the clipboard content in the isolated session.

    Requires enable_clipboard=true in session_start and wl-clipboard
    installed. The content remains available until replaced by another
    clipboard_set call or the session ends.
    """
    return _engine.clipboard_set(text=text)


# ── Wait-for-UI tools ───────────────────────────────────────────────────


@mcp.tool()
def wait_for_element(
    query: Annotated[
        str,
        Field(
            description="Search text (case-insensitive, matches names/roles/descriptions). "
            "Can be empty string when waiting for state changes only."
        ),
    ],
    app_name: Annotated[
        str,
        Field(description="Filter to a specific app name (empty string = all apps)."),
    ] = "",
    timeout_ms: Annotated[int, Field(description="Maximum wait time in milliseconds.")] = 5000,
    poll_interval_ms: Annotated[int, Field(description="Polling interval in milliseconds.")] = 200,
    expected_states: Annotated[
        list[str] | None,
        Field(
            description='Wait until elements also have these AT-SPI2 states (e.g. ["active"]). '
            "Useful for waiting until a window becomes active or a checkbox becomes checked. "
            "Common states: active, focused, visible, enabled, checked, selected, expanded."
        ),
    ] = None,
) -> str:
    """Wait for a UI element matching query and/or states to appear.

    Polls repeatedly until a matching element is found or the timeout expires.
    Returns matching elements in the same format as find_ui_elements, or a
    timeout error message.
    """
    return _engine.wait_for_element(
        query=query,
        app_name=app_name,
        timeout_ms=timeout_ms,
        poll_interval_ms=poll_interval_ms,
        expected_states=expected_states,
    )


# ── Window management tools ──────────────────────────────────────────────


@mcp.tool()
def launch_app(
    command: Annotated[
        str,
        Field(description='Command to launch (e.g. "kcalc" or "/path/to/app --arg").'),
    ],
    env: Annotated[
        dict[str, str] | None,
        Field(description="Extra environment variables to pass to the app."),
    ] = None,
) -> str:
    """Launch an application inside the running isolated session.

    Requires an active session. Returns the app PID (for use with read_app_log)
    and the log file path.
    """
    return _engine.launch_app(command=command, env=env)


@mcp.tool()
def list_windows() -> str:
    """List accessible application windows in the isolated session.

    Uses AT-SPI2 to enumerate top-level applications and their window count.
    Applications that do not support accessibility (AT-SPI2) may not appear.
    Returns a formatted list of app names with window counts.
    """
    return _engine.list_windows()


@mcp.tool()
def focus_window(
    app_name: Annotated[
        str,
        Field(description="Application name to focus (case-insensitive substring match)."),
    ],
) -> str:
    """Attempt to focus a window by application name.

    Searches for an application whose name contains the given string
    (case-insensitive) and activates its first focusable window via AT-SPI2.
    """
    return _engine.focus_window(app_name=app_name)


@mcp.tool()
def window_geometry(
    app_name: Annotated[
        str,
        Field(description="Only report windows whose app name contains this string."),
    ] = "",
) -> str:
    """Report window positions and sizes in global screen coordinates.

    Accessibility rectangles from accessibility_tree and find_ui_elements are
    surface-local, because a Wayland client cannot know where the compositor
    placed it. Add the window's client origin reported here to turn them into
    the global coordinates that mouse_click and touch_tap expect.
    """
    return _engine.window_geometry(app_name=app_name)


@mcp.tool()
def window_list(
    app_name: Annotated[
        str,
        Field(description="Filter to windows whose app/title contains this string."),
    ] = "",
    title: Annotated[
        str,
        Field(description="Filter to windows whose title contains this string."),
    ] = "",
) -> str:
    """List KWin compositor windows with pid, app id, title, geometry and active state.

    Unlike list_windows (AT-SPI2 tree view), this reports compositor-managed
    windows directly through KWin scripting, including windows without
    accessibility support (games, Vulkan/OpenGL apps).
    """
    return _engine.window_list(app_name=app_name, title=title)


@mcp.tool()
def window_move_resize(
    app_name: Annotated[
        str,
        Field(description="App/title substring identifying the window."),
    ],
    x: Annotated[int | None, Field(description="New frame X position, or omit to keep.")] = None,
    y: Annotated[int | None, Field(description="New frame Y position, or omit to keep.")] = None,
    width: Annotated[int | None, Field(description="New frame width, or omit to keep.")] = None,
    height: Annotated[int | None, Field(description="New frame height, or omit to keep.")] = None,
    title: Annotated[str, Field(description="Optional title substring filter.")] = "",
) -> str:
    """Move and/or resize a window through KWin scripting.

    Only the coordinates/size provided are changed; omitted fields keep their
    current values. Returns the matched window.
    """
    return _engine.window_move_resize(
        app_name=app_name,
        x=x,
        y=y,
        width=width,
        height=height,
        title=title,
    )


@mcp.tool()
def window_close(
    app_name: Annotated[
        str,
        Field(description="App/title substring identifying the window to close."),
    ],
    title: Annotated[str, Field(description="Optional title substring filter.")] = "",
) -> str:
    """Ask a window to close through KWin scripting.

    This sends the normal close request (same as the titlebar close button);
    the application may prompt to save unsaved work.
    """
    return _engine.window_close(app_name=app_name, title=title)


@mcp.tool()
def wait_for_window(
    app_name: Annotated[str, Field(description="App/title substring to wait for.")] = "",
    title: Annotated[str, Field(description="Title substring to wait for.")] = "",
    timeout_ms: Annotated[int, Field(description="Maximum wait time in milliseconds.")] = 5000,
    poll_interval_ms: Annotated[int, Field(description="Polling interval in milliseconds.")] = 200,
) -> str:
    """Wait until a KWin window matching app_name and/or title appears.

    Polls the compositor window list until a match exists or timeout_ms
    expires. Returns window details (pid, title, geometry) or a timeout message.
    """
    return _engine.wait_for_window(
        app_name=app_name,
        title=title,
        timeout_ms=timeout_ms,
        poll_interval_ms=poll_interval_ms,
    )


# ── D-Bus tools ──────────────────────────────────────────────────────────


@mcp.tool()
def dbus_call(
    service: Annotated[str, Field(description='D-Bus service name (e.g. "org.kde.KWin").')],
    path: Annotated[str, Field(description='Object path (e.g. "/org/kde/KWin").')],
    interface: Annotated[str, Field(description='Interface name (e.g. "org.kde.KWin.Scripting").')],
    method: Annotated[str, Field(description="Method name to call.")],
    args: Annotated[
        list[str] | None,
        Field(
            description="Method arguments in dbus-send format "
            '(e.g. ["string:hello", "int32:42", "boolean:true"]).'
        ),
    ] = None,
) -> str:
    """Call a D-Bus method in the isolated session using dbus-send.

    Executes a D-Bus method call and returns the reply. Arguments must use
    dbus-send type notation (e.g. "string:value", "int32:42", "boolean:true").
    """
    return _engine.dbus_call(
        service=service, path=path, interface=interface, method=method, args=args
    )


@mcp.tool()
def read_app_log(
    pid: Annotated[
        int,
        Field(description="PID of the app (returned by launch_app or session_start)."),
    ],
    last_n_lines: Annotated[
        int,
        Field(description="Number of trailing lines to return (0 = all output)."),
    ] = 50,
) -> str:
    """Read stdout/stderr output of a launched app.

    Returns the combined stdout and stderr text captured since the app was
    launched. Use the PID from launch_app or session_start to identify the app.
    """
    return _engine.read_app_log(pid=pid, last_n_lines=last_n_lines)


@mcp.tool()
def wayland_info(
    filter_protocol: Annotated[
        str,
        Field(
            description="Substring to filter protocol names "
            '(e.g. "plasma_window_management"). Empty = show all.'
        ),
    ] = "",
) -> str:
    """List Wayland protocols available in the isolated session.

    Runs wayland-info to enumerate all exposed Wayland globals. Useful for
    verifying that restricted protocols are accessible. Returns the full
    output or only lines matching the filter.
    """
    return _engine.wayland_info(filter_protocol=filter_protocol)


@mcp.tool()
def scenario_validate(
    path: Annotated[
        str,
        Field(description="Path to a .toml or .json scenario file."),
    ] = "",
    scenario: Annotated[
        dict[str, object] | None,
        Field(
            description="Inline scenario document (TOML-equivalent object); use instead of path."
        ),
    ] = None,
) -> str:
    """Validate a scripted scenario without running it.

    Provide either a file path or an inline scenario object. Returns the
    scenario name and step count, or raises a tool error naming the offending
    key or step when the document is malformed.
    """
    if bool(path) == (scenario is not None):
        msg = "Provide exactly one of 'path' or 'scenario'"
        raise ValueError(msg)
    source: str | dict[str, object] = scenario if scenario is not None else path
    validated = validate_scenario(source)
    return (
        f"Scenario {validated.name!r} is valid: "
        f"{len(validated.steps)} step(s), {len(validated.teardown)} teardown step(s)"
    )


@mcp.tool()
def scenario_run(
    path: Annotated[
        str,
        Field(description="Path to a .toml or .json scenario file."),
    ] = "",
    scenario: Annotated[
        dict[str, object] | None,
        Field(
            description="Inline scenario document (TOML-equivalent object); use instead of path."
        ),
    ] = None,
    artifacts_dir: Annotated[
        str,
        Field(description="Exact artifacts directory for this run (default: scenario base/runs)."),
    ] = "",
    vars: Annotated[  # noqa: A002 - MCP schema name requested by the scenario CLI design
        dict[str, str] | None,
        Field(description="Variable overrides merged over the scenario's [vars] table."),
    ] = None,
    fail_fast: Annotated[
        bool,
        Field(description="Stop after the first failing main step (teardown still runs)."),
    ] = True,
) -> str:
    """Run a scripted scenario in an isolated virtual KWin session.

    Provide either a file path or an inline scenario object. The runner starts
    the session, executes actions and auto-waiting assertions, always tears the
    session down, and writes report.json, report.txt and screenshots to the
    artifacts directory. Returns the summary text and artifact paths; a failed
    or interrupted scenario raises a tool error carrying the same summary.
    """
    if bool(path) == (scenario is not None):
        msg = "Provide exactly one of 'path' or 'scenario'"
        raise ValueError(msg)
    source: str | dict[str, object] = scenario if scenario is not None else path
    report = run_scenario(
        source,
        overrides=vars,
        artifacts_dir=artifacts_dir or None,
        fail_fast=fail_fast,
    )
    summary = report.summary_text()
    if not report.ok:
        raise RuntimeError(summary)
    return summary


def _apply_live_session_mode() -> None:
    """Swap tool descriptions when --default-live-session is active."""
    if not _live_session_mode:
        return

    # Update session_start to indicate it's NOT the default
    tools = mcp._tool_manager._tools
    if "session_start" in tools:
        tools["session_start"].description = (
            "Start an isolated virtual KWin Wayland session. "
            "Only use when explicitly asked for an isolated/virtual session. "
            "The default session tool is session_connect (live session mode is active)."
        )
    if "session_connect" in tools:
        tools["session_connect"].description = (
            "Connect to an existing KWin session (e.g. the real desktop or a container). "
            "This is the default session tool. Connects to a KWin compositor that is already "
            "running. Clipboard is always available. Input injection uses KWin EIS when "
            "possible, with ydotool as fallback."
        )


def main() -> None:
    """Run the MCP server, or the scenario CLI for ``kwin-mcp scenario ...``.

    Supports ``--default-live-session`` flag to make session_connect the default
    session tool instead of session_start.
    """
    if len(sys.argv) > 1 and sys.argv[1] == "scenario":
        from kwin_mcp.scenario_cli import main as scenario_main

        raise SystemExit(scenario_main(sys.argv[1:]))
    # Remove our custom flag before MCP framework parses args
    if "--default-live-session" in sys.argv:
        sys.argv.remove("--default-live-session")
    _apply_live_session_mode()
    mcp.run()


if __name__ == "__main__":
    main()
