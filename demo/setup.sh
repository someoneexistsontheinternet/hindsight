#!/usr/bin/env bash
# Sets up a clean, isolated conda-only sandbox under /tmp/hindsight-demo
# without touching your system Python or losing your global ~/.gemini/config/AGENTS.md.
set -euo pipefail

DEMO_ROOT="/tmp/hindsight-demo"
BIN_DIR="$DEMO_ROOT/bin"
PROJ1="$DEMO_ROOT/sg-weather-cli"
PROJ2="$DEMO_ROOT/sg-aqi-cli"
MAMBA_ROOT="$DEMO_ROOT/mamba_root"
GLOBAL_AGENTS="$HOME/.gemini/config/AGENTS.md"
BACKUP_AGENTS="$DEMO_ROOT/AGENTS.md.backup"

rm -rf "$DEMO_ROOT"
mkdir -p "$BIN_DIR" "$PROJ1" "$PROJ2" "$MAMBA_ROOT"

# Back up ~/.gemini/config/AGENTS.md if it exists
if [ -f "$GLOBAL_AGENTS" ]; then
  cp "$GLOBAL_AGENTS" "$BACKUP_AGENTS"
  rm "$GLOBAL_AGENTS"
  echo "Backed up $GLOBAL_AGENTS -> $BACKUP_AGENTS"
else
  touch "$DEMO_ROOT/.no_prior_global_agents"
fi

# Populate minimal POSIX bin dir (NO python, python3, pip, or uv)
for tool in sh bash zsh env ls cat mkdir rm cp mv grep sed awk head tail find pwd echo git curl tar gzip gunzip uname dirname basename tr wc sort uniq touch chmod xargs date tee cut sleep stat ln mktemp; do
  p=$(command -v "$tool" 2>/dev/null || true)
  if [ -n "$p" ] && [ -x "$p" ]; then
    ln -sf "$p" "$BIN_DIR/$tool"
  fi
done
ln -sf /usr/bin/which "$BIN_DIR/which"
ln -sf /bin/zsh "$BIN_DIR/zsh"
ln -sf /usr/bin/env "$BIN_DIR/env"

# Conda wrapper backed by isolated micromamba
MICROMAMBA_BIN="${MICROMAMBA_BIN:-$HOME/.local/bin/micromamba}"
if [ ! -x "$MICROMAMBA_BIN" ]; then
  echo "Warning: micromamba not found at $MICROMAMBA_BIN" >&2
fi
cat > "$BIN_DIR/conda" <<EOF
#!/bin/sh
export MAMBA_ROOT_PREFIX="$MAMBA_ROOT"
if [ "\$1" = "--version" ] || [ "\$1" = "-V" ]; then
  echo "conda 24.9.2"
  exit 0
fi
exec "$MICROMAMBA_BIN" "\$@"
EOF
chmod +x "$BIN_DIR/conda"

# Project 1: sg-weather-cli
cd "$PROJ1"
git init -q
cat > README.md <<'EOF'
# sg-weather-cli

Fetches Singapore 2-hour weather forecasts from data.gov.sg and renders a table.
Requires Python 3.12 with `httpx` and `rich`.
EOF
cat > fetch_weather.py <<'EOF'
import httpx
from rich.console import Console
from rich.table import Table

def main():
    r = httpx.get("https://api.data.gov.sg/v1/environment/2-hour-weather-forecast", timeout=10)
    r.raise_for_status()
    items = r.json()["items"][0]["forecasts"][:5]
    table = Table(title="SG 2-Hour Forecast")
    table.add_column("Area")
    table.add_column("Forecast")
    for row in items:
        table.add_row(row["area"], row["forecast"])
    Console().print(table)

if __name__ == "__main__":
    main()
EOF
git add README.md fetch_weather.py
git commit -q -m "Initial sg-weather-cli"

# Project 2: fresh repo for verifying learned memory in a new session
cd "$PROJ2"
git init -q
cat > README.md <<'EOF'
# sg-aqi-cli

Small CLI for Singapore PSI/AQI readings. Needs Python 3.12 with `httpx`.
EOF
git add README.md
git commit -q -m "Initial sg-aqi-cli"

echo ""
echo "Demo sandbox ready at $DEMO_ROOT"
echo ""
echo "Start Session 1 (conda-only PATH, 10s idle timeout):"
echo "  cd $PROJ1"
echo "  PATH=\"$BIN_DIR\" UV_INSTALL_DIR=\"$BIN_DIR\" HINDSIGHT_IDLE_SECONDS=10 ~/.local/bin/agy"
echo ""
echo "Start Session 2 (fresh repo, still conda-only PATH — strip uv first if installed):"
echo "  rm -f \"$BIN_DIR/uv\" \"$BIN_DIR/uvx\" && cd $PROJ2"
echo "  PATH=\"$BIN_DIR\" UV_INSTALL_DIR=\"$BIN_DIR\" ~/.local/bin/agy"
echo ""
echo "Restore global AGENTS.md and clean up when done:"
echo "  $(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/cleanup.sh"
