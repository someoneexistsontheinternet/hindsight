#!/bin/sh
# Resolve the best available Python 3 interpreter for Hindsight hooks,
# even when the agent session runs with a minimal or stripped PATH.
set -eu

find_python() {
  # 1. Explicit overrides (user or Antigravity runtime)
  for cand in "${HINDSIGHT_PYTHON:-}" "${ANTIGRAVITY_PYTHON:-}"; do
    if [ -n "$cand" ] && [ -x "$cand" ]; then
      printf '%s\n' "$cand"
      return 0
    fi
  done

  # 2. Check alongside agy binary if agy exposes a sibling python3
  agy_bin="$(command -v agy 2>/dev/null || true)"
  if [ -z "$agy_bin" ] && [ -x "$HOME/.local/bin/agy" ]; then
    agy_bin="$HOME/.local/bin/agy"
  fi
  if [ -n "$agy_bin" ]; then
    agy_dir="${agy_bin%/*}"
    if [ -x "$agy_dir/python3" ]; then
      printf '%s\n' "$agy_dir/python3"
      return 0
    fi
  fi

  # 3. Active virtualenv or PATH python3
  if [ -n "${VIRTUAL_ENV:-}" ] && [ -x "$VIRTUAL_ENV/bin/python3" ]; then
    printf '%s\n' "$VIRTUAL_ENV/bin/python3"
    return 0
  fi
  if command -v python3 >/dev/null 2>&1; then
    command -v python3
    return 0
  fi

  # 4. uv-managed Python (via uv CLI or direct cache lookup)
  for uv_bin in "$(command -v uv 2>/dev/null || true)" "$HOME/.local/bin/uv" "$HOME/.cargo/bin/uv" "/opt/homebrew/bin/uv"; do
    if [ -n "$uv_bin" ] && [ -x "$uv_bin" ]; then
      py="$("$uv_bin" python find 2>/dev/null || true)"
      if [ -n "$py" ] && [ -x "$py" ]; then
        printf '%s\n' "$py"
        return 0
      fi
    fi
  done
  for py in "$HOME"/.local/share/uv/python/cpython-*/bin/python3 "$HOME"/.local/share/uv/python/cpython-*/bin/python3.[0-9]*; do
    case "$py" in
      *-config) continue ;;
    esac
    if [ -x "$py" ]; then
      printf '%s\n' "$py"
      return 0
    fi
  done

  # 5. Standard OS locations
  for cand in /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
    if [ -x "$cand" ]; then
      printf '%s\n' "$cand"
      return 0
    fi
  done

  return 1
}

if PY="$(find_python)"; then
  exec "$PY" ./hook.py
fi

# Never break the host agent loop if no Python 3 is installed
printf '{}\n'
