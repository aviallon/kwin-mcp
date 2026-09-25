# NixOS packaging for kwin-mcp.
#
# The Python dependencies are taken from nixpkgs instead of being compiled by
# pip/uv. This matters twice over on NixOS:
#   * PyGObject and dbus-python are native extensions; building them from a
#     wheel needs dev headers, and the wheels still cannot see the distribution
#     `gi`/`dbus` modules.
#   * PyGObject loads AT-SPI2 through GObject-Introspection, so the Atspi typelib
#     must be reachable via GI_TYPELIB_PATH at runtime (the classic
#     "ModuleNotFoundError: No module named 'gi.repository'" / empty-tree trap).
#
# Everything below is wrapped per-executable; nothing is installed system-wide
# or into the user profile.
{
  lib,
  python3,
  makeWrapper,
  at-spi2-core,
  dbus,
  glib,
  gobject-introspection,
  wl-clipboard,
  wtype,
  wayland-utils,
  libei,
  kdePackages,
  coreutils,
  bash,
}:

let
  pp = python3.pkgs;

  # Binaries kwin_mcp shells out to at runtime, plus the AT-SPI2 bus launcher,
  # which upstream looks up with shutil.which() because its Debian location is
  # distro-specific.  On NixOS it lives in at-spi2-core's libexec output.
  runtimePath = lib.makeBinPath [
    at-spi2-core
    dbus
    wl-clipboard
    wtype
    wayland-utils
    kdePackages.kwin # kwin_wayland
    kdePackages.spectacle
    coreutils
    bash
  ];

  # Typelibs: Atspi-2.0 (and Atk-1.0) live in at-spi2-core; GObject/GLib/Gio in
  # glib; DBus-1.0 (imported transitively by Atspi) in gobject-introspection.
  # girepository has absolute shared-library paths baked in by the NixOS build,
  # so listing the typelib directories is enough to also load the libraries.
  giTypelibPath = lib.makeSearchPath "lib/girepository-1.0" [
    at-spi2-core
    glib
    gobject-introspection
  ];

  # input.py dlopen()s "libei.so.1" by soname, with no RPATH of its own.
  libeiLibPath = "${libei}/lib";

  # core.py re-invokes the interpreter as `python -m kwin_mcp.accessibility` /
  # `.geometry` for each query. wrapPythonPrograms injects the module search
  # path into the *script* via site.addsitedir(), not into the environment, so
  # that child process would not find kwin_mcp (or gi/dbus). Export the full
  # search path as PYTHONPATH so subprocesses inherit it.
  pythonPath = lib.makeSearchPath python3.sitePackages (
    [ (placeholder "out") ]
    ++ [
      pp.mcp
      pp.pygobject3
      pp.dbus-python
      pp.pillow
    ]
  );
in
pp.buildPythonApplication rec {
  pname = "kwin-mcp";
  version = "0.8.0";

  pyproject = true;

  src = lib.cleanSourceWith {
    src = ../.;
    filter =
      path: type:
      let
        base = baseNameOf path;
      in
      !(
        base == "result"
        || lib.hasPrefix "result-" base
        || base == ".git"
        || base == ".venv"
        || base == "__pycache__"
        || base == "artifacts"
        || base == "build"
        || base == "dist"
      );
  };

  build-system = [ pp.uv-build ];

  dependencies = [
    pp.mcp
    pp.pygobject3
    pp.dbus-python
    pp.pillow
  ];

  nativeBuildInputs = [ makeWrapper ];

  # Applied by wrapPythonPrograms on top of the Python site-packages wrapper.
  makeWrapperArgs = [
    "--prefix PATH : ${runtimePath}"
    "--prefix PATH : ${at-spi2-core}/libexec"
    "--prefix GI_TYPELIB_PATH : ${giTypelibPath}"
    "--prefix LD_LIBRARY_PATH : ${libeiLibPath}"
    "--prefix PYTHONPATH : ${pythonPath}"
    # Force the isolated session's AT-SPI bus onto dbus-daemon; dbus-broker
    # reuses the host's accessibility bus and breaks isolation.
    "--set ATSPI_DBUS_IMPLEMENTATION dbus-daemon"
  ];

  # Expose the same two search paths while the build runs so the import check
  # below can load libei and the Atspi typelib (neither is found by default).
  env = {
    LD_LIBRARY_PATH = libeiLibPath;
    GI_TYPELIB_PATH = giTypelibPath;
  };

  # The test suite under tests/e2e needs a live KWin Wayland compositor and is
  # run out-of-sandbox by tests/nixos/run.sh; the build sandbox has no display.
  doCheck = false;
  pythonImportsCheck = [
    "kwin_mcp"
    "kwin_mcp.core"
    "kwin_mcp.accessibility"
    "mcp"
  ];

  meta = {
    description = "MCP server for Linux desktop GUI automation on KDE Plasma 6 Wayland";
    homepage = "https://github.com/isac322/kwin-mcp";
    license = lib.licenses.mit;
    mainProgram = "kwin-mcp";
    platforms = lib.platforms.linux;
  };
}