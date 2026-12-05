#!/usr/bin/env python3
"""Detached per-conversation idle watcher for Hindsight (Python stdlib only).

Sleeps `idleTimeoutSeconds` (default 600s = 10 min, override via HINDSIGHT_IDLE_SECONDS).
If no new activity occurred on the conversation, dispatches an `IdleTimeout` event
through worker.py to either resolve/record an open incident or infer user/project preferences.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

PLUGIN_ROOT = Path(os.environ.get("PLUGIN_ROOT") or Path(__file__).resolve().parent)
PLUGIN_DATA = Path(
    os.environ.get("PLUGIN_DATA")
    or (Path.home() / ".gemini" / "antigravity" / "plugin_data" / "hindsight")
)


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    tmp.replace(path)


def _load_config() -> dict:
    cfg = {"idleTimeoutSeconds": 600, "minIdleTurns": 3}
    cfg_file = PLUGIN_ROOT / "config.json"
    if cfg_file.exists():
        try:
            cfg.update(json.loads(cfg_file.read_text(encoding="utf-8")))
        except Exception:
            pass
    if os.environ.get("HINDSIGHT_IDLE_SECONDS"):
        try:
            cfg["idleTimeoutSeconds"] = float(os.environ["HINDSIGHT_IDLE_SECONDS"])
        except Exception:
            pass
    if os.environ.get("HINDSIGHT_MIN_IDLE_TURNS"):
        try:
            cfg["minIdleTurns"] = int(os.environ["HINDSIGHT_MIN_IDLE_TURNS"])
        except Exception:
            pass
    return cfg


def main() -> None:
    if len(sys.argv) < 3:
        return
    conv_id = sys.argv[1]
    expected_ts = float(sys.argv[2])

    cfg = _load_config()
    timeout_s = max(1.0, float(cfg.get("idleTimeoutSeconds", 600)))
    min_turns = max(1, int(cfg.get("minIdleTurns", 3)))

    time.sleep(timeout_s)

    act_file = PLUGIN_DATA / "activity" / f"{conv_id}.json"
    # Wait if the agent is still actively executing a turn, then ensure full idle window elapsed
    for _ in range(60):
        state = _read_json(act_file, {})
        if not state:
            return
        # If another newer watcher took over (watcher_pid changed), exit cleanly
        if state.get("watcher_pid") and state.get("watcher_pid") != os.getpid():
            return
        if state.get("turn_active"):
            time.sleep(min(timeout_s, 3.0))
            continue
        elapsed = time.time() - float(state.get("last_activity_ts", 0))
        if elapsed < timeout_s:
            time.sleep(max(0.5, timeout_s - elapsed))
            continue
        break
    else:
        return

    state = _read_json(act_file, {})
    if not state or (state.get("watcher_pid") and state.get("watcher_pid") != os.getpid()):
        return

    has_open = bool(state.get("has_open_incident", False))
    user_turns = int(state.get("user_turns", 0))
    last_reflected = float(state.get("last_reflected_ts", 0))
    last_act = float(state.get("last_activity_ts", 0))

    if not has_open and (user_turns < min_turns or last_reflected >= last_act):
        return

    state["last_reflected_ts"] = time.time()
    state["has_open_incident"] = False
    _write_json(act_file, state)

    payload = {
        "hookEventName": "IdleTimeout",
        "conversationId": conv_id,
        "workspacePaths": state.get("workspace_paths") or [],
        "cwd": state.get("cwd") or "",
        "transcriptPath": state.get("transcript_path") or "",
    }
    fd, tmp_path = tempfile.mkstemp(prefix="hs_idle_", suffix=".json", dir=str(PLUGIN_DATA))
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(payload, f)

    env = os.environ.copy()
    env["PLUGIN_ROOT"] = str(PLUGIN_ROOT)
    env["PLUGIN_DATA"] = str(PLUGIN_DATA)
    subprocess.run(
        [sys.executable, str(PLUGIN_ROOT / "worker.py"), tmp_path],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
        check=False,
    )


if __name__ == "__main__":
    main()
