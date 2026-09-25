# Development shell for working on kwin-mcp and running the out-of-sandbox
# NixOS end-to-end test (tests/nixos/run.sh). Not used by the package itself.
{
  lib,
  mkShell,
  python3,
  at-spi2-core,
  dbus,
  wl-clipboard,
  wtype,
  wayland-utils,
  libei,
  kdePackages,
  coreutils,
  bash,
  kwinMcp,
}:

let
  pythonEnv = python3.withPackages (
    ps: with ps; [
      mcp
      pygobject3
      dbus-python
      pillow
      pytest
    ]
  );
in
mkShell {
  packages = [
    pythonEnv
    at-spi2-core
    dbus
    wl-clipboard
    wtype
    wayland-utils
    libei
    kdePackages.kwin
    kdePackages.kcalc
    kdePackages.spectacle
    coreutils
    bash
    kwinMcp
  ];

  shellHook = ''
    # Atspi-2.0 typelib for PyGObject (import gi.repository.Atspi).
    export GI_TYPELIB_PATH="${at-spi2-core}/lib/girepository-1.0''${GI_TYPELIB_PATH:+:$GI_TYPELIB_PATH}"
    # input.py dlopen()s libei.so.1 by soname.
    export LD_LIBRARY_PATH="${libei}/lib''${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
    # session.py looks up at-spi-bus-launcher via shutil.which().
    export PATH="${at-spi2-core}/libexec:$PATH"
    # Import kwin_mcp from the checkout rather than an installed copy.
    export PYTHONPATH="$PWD/src''${PYTHONPATH:+:$PYTHONPATH}"
    export ATSPI_DBUS_IMPLEMENTATION=dbus-daemon

    echo "kwin-mcp dev shell — 'kwin-mcp' / 'kwin-mcp-cli' on PATH, PYTHONPATH=$PYTHONPATH"
  '';
}