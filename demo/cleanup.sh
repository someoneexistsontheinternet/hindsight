#!/usr/bin/env bash
# Restores ~/.gemini/config/AGENTS.md from backup and removes /tmp/hindsight-demo.
set -euo pipefail

DEMO_ROOT="/tmp/hindsight-demo"
GLOBAL_AGENTS="$HOME/.gemini/config/AGENTS.md"
BACKUP_AGENTS="$DEMO_ROOT/AGENTS.md.backup"

if [ -f "$BACKUP_AGENTS" ]; then
  mkdir -p "$(dirname "$GLOBAL_AGENTS")"
  cp "$BACKUP_AGENTS" "$GLOBAL_AGENTS"
  echo "Restored $GLOBAL_AGENTS from $BACKUP_AGENTS"
elif [ -f "$DEMO_ROOT/.no_prior_global_agents" ]; then
  rm -f "$GLOBAL_AGENTS"
  echo "Removed demo-created $GLOBAL_AGENTS (none existed before demo)"
else
  echo "No backup marker found in $DEMO_ROOT; leaving $GLOBAL_AGENTS untouched"
fi

rm -rf "$DEMO_ROOT"
echo "Removed $DEMO_ROOT"
