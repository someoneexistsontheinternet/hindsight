#!/usr/bin/env python3
"""Ultra-fast (<30ms) Antigravity lifecycle hook for Hindsight (Python stdlib only)."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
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


def _spawn_worker(payload: dict) -> None:
    worker = PLUGIN_ROOT / "worker.py"
    if not worker.exists():
        return
    PLUGIN_DATA.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix="hs_evt_", suffix=".json", dir=str(PLUGIN_DATA))
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(payload, f)
    env = os.environ.copy()
    env["PLUGIN_ROOT"] = str(PLUGIN_ROOT)
    env["PLUGIN_DATA"] = str(PLUGIN_DATA)
    subprocess.Popen(
        [sys.executable, str(worker), tmp_path],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        env=env,
    )


def main() -> None:
    raw = sys.stdin.read().strip()
    if not raw:
        print("{}")
        return
    try:
        payload = json.loads(raw)
    except Exception:
        print("{}")
        return

    event = payload.get("hookEventName", "")
    conv_id = payload.get("conversationId", "unknown")

    # 1. PostToolUse: purely local ring buffer for consecutive tool errors (0ms, no network)
    if event == "PostToolUse":
        err = payload.get("error") or ""
        err_file = PLUGIN_DATA / "tool_errors.json"
        errs = _read_json(err_file, {})
        conv_errs = errs.get(conv_id, [])
        if err:
            tc = payload.get("toolCall") or {}
            conv_errs.append(
                {
                    "tool": tc.get("name", "unknown"),
                    "error": str(err)[:300],
                    "stepIdx": payload.get("stepIdx", 0),
                }
            )
            errs[conv_id] = conv_errs[-10:]
            _write_json(err_file, errs)
        elif conv_errs:
            # Reset consecutive error streak on clean tool success
            errs[conv_id] = []
            _write_json(err_file, errs)
        print("{}")
        return

    # 2. Stop: catch USER_CANCELED / ERROR / MAX_INVOCATIONS
    if event == "Stop":
        reason = str(payload.get("terminationReason", "")).upper()
        if reason in ("USER_CANCELED", "ERROR", "MAX_INVOCATIONS"):
            _spawn_worker(payload)
        print("{}")
        return

    # 3. PreInvocation: dedup per new user prompt + deliver any pending toast
    if event == "PreInvocation":
        out: dict = {}

        # Surface any pending toast from a completed background memory update
        toast_file = PLUGIN_DATA / "toasts.json"
        toasts = _read_json(toast_file, [])
        if toasts:
            keep = []
            mine = []
            for t in toasts:
                if t.get("conversationId") in (conv_id, "*"):
                    mine.append(t.get("markdown", ""))
                else:
                    keep.append(t)
            if mine:
                _write_json(toast_file, keep)
                out["injectSteps"] = [
                    {
                        "systemMessage": {
                            "systemMessage": "",
                            "metadata": {"user_markdown": "\n".join(mine)},
                        }
                    }
                ]

        user_input = str(payload.get("lastUserInput", "")).strip()
        if user_input:
            seen_file = PLUGIN_DATA / "seen.json"
            seen = _read_json(seen_file, {})
            h = hashlib.sha256(user_input.encode("utf-8")).hexdigest()[:16]
            if seen.get(conv_id) != h:
                seen[conv_id] = h
                # Trim map so it never grows unbounded
                if len(seen) > 200:
                    seen = dict(list(seen.items())[-100:])
                _write_json(seen_file, seen)
                _spawn_worker(payload)

        print(json.dumps(out))
        return

    print("{}")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        print("{}")
