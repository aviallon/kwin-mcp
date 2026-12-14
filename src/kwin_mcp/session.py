"""KWin Wayland session management.

Manages the lifecycle of KWin Wayland sessions:
- Virtual sessions: isolated via dbus-run-session + kwin_wayland --virtual
- Live sessions: connecting to an existing KWin compositor (real desktop or container)
"""

from __future__ import annotations

import contextlib
import os
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

# at-spi-bus-launcher is not on PATH and its location is distro-specific:
# /usr/lib on Arch, /usr/libexec on Debian/Ubuntu/Fedora.
_AT_SPI_LAUNCHER_CANDIDATES = (
    "/usr/libexec/at-spi-bus-launcher",
    "/usr/lib/at-spi-bus-launcher",
    "/usr/lib/at-spi2-core/at-spi-bus-launcher",
)

# Directories searched for a host-provided kwin_wayland when the one chosen from
# PATH cannot render with the host GPU stack. On NixOS, /run/current-system/sw/bin
# is the system profile whose KWin is built against the same glibc and graphics
# drivers exposed through /run/opengl-driver.
_SYSTEM_KWIN_DIRS = ("/run/current-system/sw/bin", "/usr/local/bin", "/usr/bin", "/bin")

# Compositing types KWin reports on its org.kde.kwin.Compositing D-Bus property.
# "qpainter" and "none" are software; "gl2" and "gles" are hardware OpenGL.
_SOFTWARE_COMPOSITING_TYPES = frozenset({"qpainter", "none"})


def _at_spi_bus_launcher() -> str:
    """Locate the AT-SPI bus launcher binary for the current distribution."""
    for candidate in _AT_SPI_LAUNCHER_CANDIDATES:
        if Path(candidate).exists():
            return candidate
    return shutil.which("at-spi-bus-launcher") or _AT_SPI_LAUNCHER_CANDIDATES[0]


class SessionType(Enum):
    """Type of KWin session."""

    VIRTUAL = "virtual"
    LIVE = "live"


@dataclass
class SessionConfig:
    """Configuration for an isolated KWin session."""

    socket_name: str = ""
    screen_width: int = 1920
    screen_height: int = 1080
    enable_clipboard: bool = False
    keep_screenshots: bool = False
    isolate_home: bool = False
    keep_home: bool = False
    layout: str | None = None
    kwin_binary: str | None = None
    extra_env: dict[str, str] = field(default_factory=dict)


@dataclass
class AppInfo:
    """Tracking info for a launched application."""

    pid: int
    command: str
    log_path: Path
    process: subprocess.Popen[bytes]


@dataclass
class SessionInfo:
    """Runtime information about a running session."""

    dbus_address: str
    wayland_socket: str
    kwin_pid: int
    screenshot_dir: Path = field(default_factory=lambda: Path("/tmp"))
    home_dir: Path | None = None
    app_pid: int | None = None
    wrapper_pid: int | None = None
    apps: dict[int, AppInfo] = field(default_factory=dict)
    session_type: SessionType = SessionType.VIRTUAL
    kwin_binary: str = ""
    compositing_type: str = ""
    gpu_render_node: str | None = None
    screen_width: int = 0
    screen_height: int = 0
    extra_env: dict[str, str] = field(default_factory=dict)


def gpu_render_nodes() -> list[str]:
    """List accessible DRM render nodes without opening any DRM device.

    Opening a render node can block or require permissions, so existence and
    mode bits via ``os.access`` are all this check uses. An empty list means the
    host has no usable GPU render node (CI containers, software-only machines),
    where QPainter compositing is the expected fallback rather than a failure.
    """
    dri = Path("/dev/dri")
    if not dri.is_dir():
        return []
    nodes: list[str] = []
    for path in sorted(dri.glob("renderD*")):
        if os.access(path, os.R_OK | os.W_OK):
            nodes.append(str(path))
    return nodes


def resolve_kwin_candidates(explicit: str | None = None) -> list[str]:
    """Return the kwin_wayland binaries to try, in preference order.

    An explicit path (or ``KWIN_MCP_KWIN_WAYLAND``) is used alone. Otherwise the
    PATH binary comes first, followed by host system directories, deduplicated by
    realpath. Session startup probes each candidate and only falls back to the
    next one when a GPU render node exists but KWin came up in software mode.
    """
    if explicit:
        resolved = explicit if os.sep in explicit else shutil.which(explicit)
        if not resolved or not Path(resolved).is_file():
            msg = f"kwin_wayland binary not found or not executable: {explicit}"
            raise RuntimeError(msg)
        return [resolved]

    candidates: list[str] = []
    seen: set[str] = set()
    search_paths = ":".join(_SYSTEM_KWIN_DIRS)
    for found in (shutil.which("kwin_wayland"), shutil.which("kwin_wayland", path=search_paths)):
        if not found:
            continue
        key = os.path.realpath(found)
        if key in seen:
            continue
        seen.add(key)
        candidates.append(found)
    if not candidates:
        msg = (
            "kwin_wayland not found on PATH or in system paths "
            f"({', '.join(_SYSTEM_KWIN_DIRS)}). Install KDE Plasma 6 KWin."
        )
        raise RuntimeError(msg)
    return candidates


def query_compositing_type(dbus_address: str, timeout: float = 2.0) -> str:
    """Ask KWin which compositing backend it actually initialized.

    Returns ``gl2``/``gles`` for hardware OpenGL, ``qpainter``/``none`` for
    software, or an empty string when the property cannot be read (bus not up
    yet, KWin not reachable). Never blocks past ``timeout``.
    """
    if not dbus_address:
        return ""
    deadline = time.monotonic() + timeout
    while True:
        try:
            import dbus
            import dbus.bus

            bus = dbus.bus.BusConnection(dbus_address)
            obj = bus.get_object("org.kde.KWin", "/Compositor")
            props = dbus.Interface(obj, "org.freedesktop.DBus.Properties")
            value = props.Get("org.kde.kwin.Compositing", "compositingType", timeout=1.5)
            return str(value)
        except Exception:
            if time.monotonic() >= deadline:
                return ""
            time.sleep(0.1)


class LayoutRefusedError(ValueError):
    """A requested keyboard layout must not be written (refused on purpose)."""


def normalize_layout(value: str | None) -> str | None:
    """Trim, and reject a blank value: ``layout=" "`` is a mistake, not "omitted"."""
    if value is None:
        return None
    trimmed = value.strip()
    if not trimmed:
        msg = (
            "session_start layout must not be blank. Omit it to keep the system layout, "
            'or pass a KDE LayoutList value such as "us" or "fr,us".'
        )
        raise LayoutRefusedError(msg)
    return trimmed


def assert_layout_allowed(layout: str | None, isolate_home: bool) -> str | None:
    """The hard safety rule: never write kxkbrc when the session shares the user's HOME.

    With a shared HOME the file written would be the user's *real*
    ``~/.config/kxkbrc``, silently changing their live keyboard. A no-op when
    ``layout`` is omitted — the honest default is to do nothing at all.
    Returns the normalized layout (or ``None``).
    """
    wanted = normalize_layout(layout)
    if wanted is None:
        return None
    if not isolate_home:
        msg = (
            "Refusing session_start layout with isolate_home=False. With a shared HOME the "
            "session's config directory is your real KDE config, so writing kxkbrc there would "
            "silently change your keyboard. Pass isolate_home=True (or omit layout to keep the "
            "system layout)."
        )
        raise LayoutRefusedError(msg)
    return wanted


def kxkbrc_content(layout: str) -> str:
    """The exact kxkbrc body KWin reads at startup (Xkb::loadKeymapFromConfig)."""
    return f"[Layout]\nUse=true\nLayoutList={layout}\n"


def write_kxkbrc(home_dir: Path, layout: str) -> Path:
    """Write kxkbrc into an isolated home's config dir. Returns the file path."""
    config_dir = home_dir / ".config"
    config_dir.mkdir(parents=True, exist_ok=True)
    file = config_dir / "kxkbrc"
    file.write_text(kxkbrc_content(layout))
    file.chmod(0o600)
    return file


def _remove_tree(path: Path, attempts: int = 3) -> None:
    """Remove a directory tree, retrying while stragglers finish writing.

    Silently ignoring errors here once hid a leaked isolated home for a whole
    session, so the last attempt reports what is left behind.  The path is
    also re-checked after a settle delay: a straggler that outlived teardown
    recreates the tree right after removal (measured: ``.config`` came back
    0.05s later with KWin's shutdown config).
    """
    for _attempt in range(attempts):
        shutil.rmtree(path, ignore_errors=True)
        if not path.exists():
            time.sleep(0.3)
            if not path.exists():
                return
        time.sleep(0.3)
    left = sorted(p.name for p in path.iterdir()) if path.exists() else []
    msg = f"could not remove {path}; left behind: {left}"
    raise OSError(msg)


class Session:
    """An isolated KWin Wayland session.

    Uses dbus-run-session to create an isolated D-Bus session bus,
    then starts kwin_wayland --virtual inside it. Apps launched in
    this session are completely isolated from the host desktop.
    """

    def __init__(self) -> None:
        self._process: subprocess.Popen[bytes] | None = None
        self._pgid: int | None = None
        self._info: SessionInfo | None = None
        self._socket_name: str = ""
        self._app_counter: int = 0
        self._config: SessionConfig | None = None
        self._home_dir: Path | None = None

    @property
    def is_running(self) -> bool:
        if self._process is None:
            return False
        return self._process.poll() is None

    @property
    def info(self) -> SessionInfo | None:
        return self._info

    @property
    def wayland_socket(self) -> str:
        return self._socket_name

    def _xdg_isolation_env(self) -> dict[str, str]:
        """Build XDG environment overrides for home directory isolation."""
        if self._home_dir is None:
            return {}
        home = str(self._home_dir)
        return {
            "HOME": home,
            "XDG_CONFIG_HOME": str(self._home_dir / ".config"),
            "XDG_DATA_HOME": str(self._home_dir / ".local" / "share"),
            "XDG_CACHE_HOME": str(self._home_dir / ".cache"),
            "XDG_STATE_HOME": str(self._home_dir / ".local" / "state"),
        }

    def start(self, config: SessionConfig | None = None) -> SessionInfo:
        """Start an isolated KWin Wayland session.

        Returns SessionInfo with connection details.
        """
        if self.is_running:
            msg = "Session is already running"
            raise RuntimeError(msg)

        if config is None:
            config = SessionConfig()
        self._config = config

        self._socket_name = config.socket_name or f"wayland-mcp-{os.getpid()}-{int(time.time())}"

        # Refuse an unsafe layout BEFORE any side effect: no temp home, no
        # spawn, and never a write to the real ~/.config/kxkbrc.
        layout = assert_layout_allowed(config.layout, config.isolate_home)
        candidates = resolve_kwin_candidates(config.kwin_binary)
        gpu_nodes = gpu_render_nodes()

        # Create isolated home directory if requested
        if config.isolate_home:
            self._home_dir = Path(tempfile.mkdtemp(prefix="kwin-mcp-home-"))
            for subdir in (
                ".config",
                Path(".local") / "share",
                Path(".local") / "state",
                ".cache",
                ".screenshots",
            ):
                (self._home_dir / subdir).mkdir(parents=True, exist_ok=True)
            # Seed the keyboard config BEFORE kwin_wayland is spawned. KWin
            # reads kxkbrc only at startup (Xkb::loadKeymapFromConfig); it does
            # not re-read a plain file write while running (its KConfigWatcher
            # is driven by KConfig's D-Bus notifications). Written into the
            # ISOLATED home — that is what makes the layout change safe.
            if layout is not None:
                write_kxkbrc(self._home_dir, layout)

        # Clean up any stale socket files
        runtime_dir = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
        for suffix in ("", ".lock"):
            path = Path(runtime_dir) / f"{self._socket_name}{suffix}"
            path.unlink(missing_ok=True)

        chosen_binary = ""
        chosen_type = ""
        dbus_address = ""
        last_start_error: RuntimeError | None = None
        for index, binary in enumerate(candidates):
            last_candidate = index == len(candidates) - 1
            try:
                dbus_address = self._spawn_candidate(config, binary, runtime_dir)
            except RuntimeError as exc:
                last_start_error = exc
                if last_candidate:
                    self.stop()
                    raise
                self._abandon_candidate(runtime_dir)
                continue

            compositing_type = query_compositing_type(dbus_address)
            # A GPU render node exists, yet KWin came up in software QPainter
            # mode: the compositor cannot expose linux-dmabuf, so Vulkan/OpenGL
            # clients crash. Try the next candidate (on NixOS, the host system
            # KWin is built against the same glibc/graphics stack as Mesa).
            software_with_gpu = bool(gpu_nodes) and (
                compositing_type in _SOFTWARE_COMPOSITING_TYPES
            )
            if software_with_gpu and not last_candidate:
                self._abandon_candidate(runtime_dir)
                continue

            chosen_binary = binary
            chosen_type = compositing_type
            break

        if not chosen_binary:
            # Defensive: the loop above always either raises or selects one.
            msg = str(last_start_error) if last_start_error else "KWin failed to start"
            self.stop()
            raise RuntimeError(msg)

        if self._home_dir is not None:
            screenshot_dir = self._home_dir / ".screenshots"
        else:
            screenshot_dir = Path(tempfile.mkdtemp(prefix="kwin-mcp-screenshots-"))

        assert self._process is not None
        self._info = SessionInfo(
            dbus_address=dbus_address,
            wayland_socket=self._socket_name,
            kwin_pid=self._process.pid,
            screenshot_dir=screenshot_dir,
            home_dir=self._home_dir,
            kwin_binary=chosen_binary,
            compositing_type=chosen_type,
            gpu_render_node=gpu_nodes[0] if gpu_nodes else None,
            screen_width=config.screen_width,
            screen_height=config.screen_height,
            extra_env=dict(config.extra_env),
        )
        return self._info

    def _spawn_candidate(self, config: SessionConfig, kwin_binary: str, runtime_dir: str) -> str:
        """Spawn one dbus-run-session/kwin_wayland attempt and return its bus address."""
        wrapper_script = self._build_wrapper_script(config, kwin_binary)
        self._process = subprocess.Popen(
            ["dbus-run-session", "bash", "-c", wrapper_script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self._build_env(config),
            start_new_session=True,
        )
        # start_new_session makes the child a process-group leader.
        self._pgid = self._process.pid

        # Read startup output from the wrapper script.
        # Expected lines: DBUS_SESSION_BUS_ADDRESS=..., READY
        # Any other lines (e.g. from D-Bus activation) are ignored.
        dbus_address = ""
        got_ready = False
        if self._process.stdout:
            while True:
                line = self._process.stdout.readline().decode().strip()
                if not line and self._process.poll() is not None:
                    break
                if line.startswith("DBUS_SESSION_BUS_ADDRESS="):
                    dbus_address = line.split("=", 1)[1]
                elif line == "READY":
                    got_ready = True
                    break
                elif line == "FAILED":
                    # KWin died during startup; stop reading so the caller can
                    # surface the error instead of blocking on READY forever.
                    break

        # Wait for kwin to be ready (socket file appears)
        socket_path = Path(runtime_dir) / self._socket_name
        socket_ready = self._wait_for_socket(socket_path, timeout=10.0)
        if not socket_ready or not got_ready:
            # stderr.read() blocks until EOF, so terminate the session first.
            self._signal_process_group(signal.SIGTERM)
            try:
                _, stderr_bytes = self._process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                self._signal_process_group(signal.SIGKILL)
                _, stderr_bytes = self._process.communicate(timeout=5)
            stderr = stderr_bytes.decode(errors="replace")
            reason = (
                "KWin failed to start"
                if not socket_ready
                else "Session setup failed: did not receive READY signal"
            )
            msg = f"{reason}. stderr: {stderr}"
            raise RuntimeError(msg)
        return dbus_address

    def _abandon_candidate(self, runtime_dir: str) -> None:
        """Tear down a rejected startup attempt but keep the isolated home."""
        self._stop_process_group()
        if self._process is not None:
            for stream in (self._process.stdout, self._process.stderr):
                if stream is not None:
                    with contextlib.suppress(Exception):
                        stream.close()
        self._process = None
        self._pgid = None
        self._info = None
        for suffix in ("", ".lock"):
            path = Path(runtime_dir) / f"{self._socket_name}{suffix}"
            path.unlink(missing_ok=True)

    def client_env(self, extra_env: dict[str, str] | None = None) -> dict[str, str]:
        """Environment for clients launched into this session.

        Inherits the caller's environment (including graphics variables such as
        VK_ICD_FILENAMES, LIBGL_DRIVERS_PATH and LD_LIBRARY_PATH), points Wayland
        and D-Bus at this session, applies XDG home isolation, and overrides with
        session-level then call-level extra_env. The host DISPLAY is removed: a
        virtual session has no XWayland, so leaking it would let apps escape to
        the host X server.
        """
        env = {**os.environ}
        env.update(self._xdg_isolation_env())
        env["WAYLAND_DISPLAY"] = self._socket_name
        env["QT_QPA_PLATFORM"] = "wayland"
        env["QT_LINUX_ACCESSIBILITY_ALWAYS_ON"] = "1"
        env["QT_ACCESSIBILITY"] = "1"
        if self._info is not None and self._info.dbus_address:
            env["DBUS_SESSION_BUS_ADDRESS"] = self._info.dbus_address
        env.pop("DISPLAY", None)
        if self._config is not None:
            env.update(self._config.extra_env)
        if extra_env:
            env.update(extra_env)
        return env

    def launch_app(self, command: list[str], extra_env: dict[str, str] | None = None) -> AppInfo:
        """Launch an application inside the isolated session.

        Returns AppInfo with pid, command, and log_path.
        """
        if not self.is_running or self._info is None:
            msg = "Session is not running"
            raise RuntimeError(msg)

        env = self.client_env(extra_env)

        # Create log file for stdout/stderr capture
        app_name = Path(command[0]).stem if command else "unknown"
        self._app_counter += 1
        log_path = self._info.screenshot_dir / f"app_{app_name}_{self._app_counter}.log"
        log_file = log_path.open("ab")

        proc = subprocess.Popen(
            command,
            env=env,
            stdout=log_file,
            stderr=log_file,
        )
        # Close the fd in the parent; child has inherited it
        log_file.close()

        app_info = AppInfo(
            pid=proc.pid,
            command=" ".join(command),
            log_path=log_path,
            process=proc,
        )
        self._info.app_pid = proc.pid
        self._info.apps[proc.pid] = app_info
        return app_info

    def read_app_log(self, pid: int, last_n_lines: int = 50) -> str:
        """Read the log output of a launched app.

        Args:
            pid: PID of the app (from launch_app).
            last_n_lines: Number of trailing lines to return (0 = all).

        Returns:
            The app's stdout/stderr output.
        """
        if self._info is None:
            msg = "Session is not running"
            raise RuntimeError(msg)

        app = self._info.apps.get(pid)
        if app is None:
            available = list(self._info.apps.keys())
            msg = f"No app with PID {pid}. Available PIDs: {available}"
            raise ValueError(msg)

        if not app.log_path.exists():
            return "(no log output yet)"

        text = app.log_path.read_text(errors="replace")
        if last_n_lines > 0:
            lines = text.splitlines()
            text = "\n".join(lines[-last_n_lines:])
        return text or "(no log output yet)"

    def _terminate_apps(self) -> None:
        """Stop applications started through launch_app and reap them."""
        if self._info is None:
            return
        for app in list(self._info.apps.values()):
            if app.process.poll() is not None:
                continue
            with contextlib.suppress(ProcessLookupError):
                app.process.terminate()
        for app in list(self._info.apps.values()):
            try:
                app.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
                    app.process.kill()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    app.process.wait(timeout=2)

    def _stop_process_group(self) -> None:
        """Terminate apps and the session process group, waiting for it to drain."""
        # Apps started by launch_app are children of this process, not of the
        # session's process group, so the signal below never reaches them. A
        # surviving app keeps writing into the isolated home and defeats its
        # removal, which shows up as a leaked directory after session_stop.
        self._terminate_apps()

        # Send SIGTERM to the entire process group (all children)
        self._signal_process_group(signal.SIGTERM)

        if self._process is not None:
            try:
                self._process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                # Force kill the entire process group
                self._signal_process_group(signal.SIGKILL)
                with contextlib.suppress(ProcessLookupError):
                    self._process.kill()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    self._process.wait(timeout=3)

        # dbus-run-session can die on SIGTERM without its children (measured:
        # kwin_wayland outlived session_stop and wrote its shutdown config into
        # the isolated home AFTER it had been removed, leaving a stray
        # kwin-mcp-home-* behind).  Wait for the whole group to drain before
        # touching the home again.
        if not self._wait_process_group_gone(timeout=5.0):
            self._signal_process_group(signal.SIGKILL)
            self._wait_process_group_gone(timeout=2.0)

    def stop(self) -> None:
        """Stop the isolated session and clean up all processes."""
        if self._process is None:
            return

        self._stop_process_group()

        # Clean up home directory and/or screenshot directory
        if self._home_dir is not None:
            keep_home = self._config is not None and self._config.keep_home
            keep_screenshots = self._config is not None and self._config.keep_screenshots
            if not keep_home:
                _remove_tree(self._home_dir)
            elif not keep_screenshots:
                # Keep home but remove screenshots subdirectory
                screenshots = self._home_dir / ".screenshots"
                if screenshots.exists():
                    shutil.rmtree(screenshots, ignore_errors=True)
        else:
            # No isolated home — use original screenshot cleanup logic
            keep = self._config is not None and self._config.keep_screenshots
            if not keep and self._info and self._info.screenshot_dir.exists():
                shutil.rmtree(self._info.screenshot_dir, ignore_errors=True)

        # Clean up socket files
        runtime_dir = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
        for suffix in ("", ".lock"):
            path = Path(runtime_dir) / f"{self._socket_name}{suffix}"
            path.unlink(missing_ok=True)

        self._process = None
        self._pgid = None
        self._info = None
        self._home_dir = None

    def _signal_process_group(self, sig: int) -> None:
        """Signal the whole session process group, ignoring races."""
        if self._pgid is None:
            return
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(self._pgid, sig)

    def _wait_process_group_gone(self, timeout: float) -> bool:
        """Wait until no process remains in the session's process group."""
        if self._pgid is None:
            return True
        deadline = time.monotonic() + timeout
        while True:
            try:
                os.killpg(self._pgid, 0)
            except ProcessLookupError:
                return True
            except PermissionError:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)

    def _build_wrapper_script(self, config: SessionConfig, kwin_binary: str) -> str:
        """Build the bash script that runs inside dbus-run-session."""
        return f"""\
echo "DBUS_SESSION_BUS_ADDRESS=$DBUS_SESSION_BUS_ADDRESS"

# Ensure all child processes are cleaned up on exit
cleanup() {{
    kill $KWIN_PID $AT_SPI_PID 2>/dev/null
    wait $KWIN_PID $AT_SPI_PID 2>/dev/null
}}
trap cleanup EXIT TERM INT HUP

# Start the AT-SPI accessibility bus.
# ATSPI_DBUS_IMPLEMENTATION is set in _build_env() to force dbus-daemon
# instead of dbus-broker (which reuses the host's AT-SPI bus).
{_at_spi_bus_launcher()} --launch-immediately &
AT_SPI_PID=$!
sleep 0.2

# Pre-set D-Bus activation environment BEFORE starting KWin.
# When KWin triggers portal auto-activation, portal-kde will get
# WAYLAND_DISPLAY pointing to our isolated compositor socket.
# The socket doesn't exist yet, but portal-kde will be activated
# only after KWin creates it.
dbus-update-activation-environment WAYLAND_DISPLAY={self._socket_name} QT_QPA_PLATFORM=wayland

# Start KWin WITHOUT WAYLAND_DISPLAY to prevent nesting attempt.
# KWin with --virtual creates its own compositor, it must not try
# to connect to another compositor as a client.
# KDE_FULL_SESSION / KDE_SESSION_VERSION are also stripped: they make KWin take
# the full Plasma session startup path (ksmserver, kded, plasma-workspace),
# which is absent in minimal environments such as CI containers and makes the
# compositor crash on startup. Apps launched into the session still see them.
# Explicitly pass KWIN_ permission env vars to ensure they reach the
# KWin process (environment inheritance through dbus-run-session can be unreliable).
env -u WAYLAND_DISPLAY -u QT_QPA_PLATFORM -u KDE_FULL_SESSION -u KDE_SESSION_VERSION \
    KWIN_WAYLAND_NO_PERMISSION_CHECKS=1 \
    KWIN_SCREENSHOT_NO_PERMISSION_CHECKS=1 \
    {shlex.quote(kwin_binary)} --virtual --no-lockscreen \
    --width {config.screen_width} --height {config.screen_height} \
    --socket {self._socket_name} &
KWIN_PID=$!

# Wait for the KWin socket to appear, but never block forever: give up as soon
# as KWin dies, or after 30s. Exiting here lets the parent report the failure
# (including KWin's stderr) instead of hanging on the READY handshake.
for _ in $(seq 1 300); do
    [ -e "$XDG_RUNTIME_DIR/{self._socket_name}" ] && break
    kill -0 $KWIN_PID 2>/dev/null || break
    sleep 0.1
done
if [ ! -e "$XDG_RUNTIME_DIR/{self._socket_name}" ]; then
    echo "FAILED"
    echo "kwin_wayland exited before creating socket {self._socket_name}" >&2
    exit 1
fi
sleep 0.3

# Signal parent that setup is complete
echo "READY"

# Block until kwin exits
wait $KWIN_PID
"""

    def _build_env(self, config: SessionConfig) -> dict[str, str]:
        """Build the environment for the isolated session."""
        env = {
            **os.environ,
            "KDE_FULL_SESSION": "true",
            "KDE_SESSION_VERSION": "6",
            "XDG_SESSION_TYPE": "wayland",
            "XDG_CURRENT_DESKTOP": "KDE",
            "QT_LINUX_ACCESSIBILITY_ALWAYS_ON": "1",
            "QT_ACCESSIBILITY": "1",
            # Force dbus-daemon for the AT-SPI bus instead of dbus-broker.
            # dbus-broker with --scope=user reuses the host's existing AT-SPI bus,
            # breaking accessibility isolation. Verified as REQUIRED.
            "ATSPI_DBUS_IMPLEMENTATION": "dbus-daemon",
            # Allow direct D-Bus screenshot capture without portal authorization.
            # Safe in isolated virtual sessions where there is no user desktop to protect.
            "KWIN_SCREENSHOT_NO_PERMISSION_CHECKS": "1",
            # Allow clients to bind restricted Wayland protocols (e.g. plasma_window_management).
            # Safe in isolated virtual sessions where there is no user desktop to protect.
            "KWIN_WAYLAND_NO_PERMISSION_CHECKS": "1",
        }
        # Remove host display references to avoid kwin connecting to host
        env.pop("WAYLAND_DISPLAY", None)
        env.pop("DISPLAY", None)

        env.update(self._xdg_isolation_env())
        env.update(config.extra_env)
        return env

    def _wait_for_socket(self, socket_path: Path, timeout: float) -> bool:
        """Wait for the Wayland socket file to appear."""
        start = time.monotonic()
        while time.monotonic() - start < timeout:
            if socket_path.exists():
                return True
            # Check if process died
            if self._process and self._process.poll() is not None:
                return False
            time.sleep(0.2)
        return False

    def __enter__(self) -> Session:
        return self

    def __exit__(self, *_: object) -> None:
        self.stop()


class LiveSession:
    """Connection to an existing (non-virtual) KWin session.

    Attaches to a KWin compositor that is already running, such as
    the user's real desktop or a KWin instance inside a container.
    Does NOT manage the compositor lifecycle — stop() only disconnects.
    """

    def __init__(
        self,
        dbus_address: str,
        wayland_socket: str,
        screenshot_dir: Path,
    ) -> None:
        self._info = SessionInfo(
            dbus_address=dbus_address,
            wayland_socket=wayland_socket,
            kwin_pid=0,
            screenshot_dir=screenshot_dir,
            session_type=SessionType.LIVE,
        )
        self._running = True
        self._app_counter: int = 0
        self._keep_screenshots: bool = False

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def info(self) -> SessionInfo | None:
        return self._info if self._running else None

    @property
    def wayland_socket(self) -> str:
        return self._info.wayland_socket

    def client_env(self, extra_env: dict[str, str] | None = None) -> dict[str, str]:
        """Environment for clients launched into this live session."""
        env = {**os.environ}
        env["WAYLAND_DISPLAY"] = self._info.wayland_socket
        env["QT_QPA_PLATFORM"] = "wayland"
        env["QT_LINUX_ACCESSIBILITY_ALWAYS_ON"] = "1"
        env["QT_ACCESSIBILITY"] = "1"
        if self._info.dbus_address:
            env["DBUS_SESSION_BUS_ADDRESS"] = self._info.dbus_address
        if extra_env:
            env.update(extra_env)
        return env

    def launch_app(self, command: list[str], extra_env: dict[str, str] | None = None) -> AppInfo:
        """Launch an application in the live session.

        Returns AppInfo with pid, command, and log_path.
        """
        if not self._running:
            msg = "Session is not running"
            raise RuntimeError(msg)

        env = self.client_env(extra_env)

        app_name = Path(command[0]).stem if command else "unknown"
        self._app_counter += 1
        log_path = self._info.screenshot_dir / f"app_{app_name}_{self._app_counter}.log"
        log_file = log_path.open("ab")

        proc = subprocess.Popen(
            command,
            env=env,
            stdout=log_file,
            stderr=log_file,
        )
        log_file.close()

        app_info = AppInfo(
            pid=proc.pid,
            command=" ".join(command),
            log_path=log_path,
            process=proc,
        )
        self._info.app_pid = proc.pid
        self._info.apps[proc.pid] = app_info
        return app_info

    def read_app_log(self, pid: int, last_n_lines: int = 50) -> str:
        """Read the log output of a launched app."""
        app = self._info.apps.get(pid)
        if app is None:
            available = list(self._info.apps.keys())
            msg = f"No app with PID {pid}. Available PIDs: {available}"
            raise ValueError(msg)

        if not app.log_path.exists():
            return "(no log output yet)"

        text = app.log_path.read_text(errors="replace")
        if last_n_lines > 0:
            lines = text.splitlines()
            text = "\n".join(lines[-last_n_lines:])
        return text or "(no log output yet)"

    def stop(self, *, keep_screenshots: bool = False) -> None:
        """Disconnect from the live session.

        Only cleans up screenshot directory. Does NOT kill KWin or any apps
        that were already running before the connection.
        """
        if not self._running:
            return
        self._running = False

        # Terminate apps launched by us
        for app in self._info.apps.values():
            with contextlib.suppress(ProcessLookupError, PermissionError):
                app.process.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                app.process.wait(timeout=3)

        if not keep_screenshots and self._info.screenshot_dir.exists():
            shutil.rmtree(self._info.screenshot_dir, ignore_errors=True)
