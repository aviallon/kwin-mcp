#!/usr/bin/env bash
# Run the out-of-sandbox NixOS end-to-end test against the Nix-built kwin-mcp.
#
# It builds the flake's default package, then drives it over MCP stdio in a
# virtual KWin session. Virtual sessions only: the test never attaches to the
# live desktop.
#
# Usage: tests/nixos/run.sh
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$repo_root"

echo "==> nix build .#"
store_path="$(nix build --no-link --print-out-paths .#)"
echo "    built: $store_path"

echo "==> nix build .#kcalc"
kcalc_path="$(nix build --no-link --print-out-paths .#kcalc)"
echo "    kcalc: $kcalc_path/bin/kcalc"

export KWIN_MCP_BIN="$store_path/bin/kwin-mcp"
export KWIN_MCP_E2E_APP="${KWIN_MCP_E2E_APP:-$kcalc_path/bin/kcalc}"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"

echo "==> e2e: $KWIN_MCP_BIN"
exec python3 tests/nixos/e2e_kwin_mcp.py "$@"