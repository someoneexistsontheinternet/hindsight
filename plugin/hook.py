#!/usr/bin/env python3
"""Ultra-fast (<30ms) Antigravity lifecycle hook for Hindsight (Python stdlib only)."""
from __future__ import annotations

import hashlib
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

READ_ONLY_TOOLS = {
    "read_file",
    "view_file",
    "view_file_outline",
    "view_code_item",
    "list_dir",
    "find_by_name",
    "grep_search",
    "grep",
    "glob",
    "code_search",
    "search_files",
}

WRITE_TOOLS = {
    "write_file",
    "edit_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
}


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


def _is_allowed_memory_write(raw_path: str, allowed_root: str) -> bool:
    """Strict write allowlist for the Hindsight agy -p investigator:
    - Global user profile: ~/.gemini/config/AGENTS.md, GEMINI.md, or rules/*.md
    - Local per-project memory: <git_root>/.agents/rules/*.md (keeps committed AGENTS.md untouched!)
    """
    if not raw_path:
        return False
    try:
        expanded = Path(os.path.expanduser(raw_path))
        if not expanded.is_absolute() and allowed_root:
            expanded = Path(allowed_root) / expanded
        resolved = expanded.resolve()
    except Exception:
        return False

    # 1. Global user memory under ~/.gemini/config/
    home_cfg = (Path.home() / ".gemini" / "config").resolve()
    try:
        rel_home = resolved.relative_to(home_cfg)
        if rel_home.as_posix() in ("AGENTS.md", "GEMINI.md"):
            return True
        if len(rel_home.parts) == 2 and rel_home.parts[0] == "rules" and rel_home.suffix == ".md":
            return True
    except ValueError:
        pass

    # 2. Local per-project memory under <allowed_root>/.agents/rules/*.md
    if allowed_root:
        try:
            root = Path(allowed_root).resolve()
            rel = resolved.relative_to(root)
            if (
                len(rel.parts) == 3
                and rel.parts[0] == ".agents"
                and rel.parts[1] == "rules"
                and resolved.suffix == ".md"
            ):
                return True
        except ValueError:
            pass

    return False


def _handle_pre_tool_use(payload: dict) -> dict:
    # Normal user sessions: delegate untouched to default policy
    if os.environ.get("HINDSIGHT_WRITE_GUARD") != "1":
        return {"decision": "allow"}

    tc = payload.get("toolCall") or {}
    name = str(tc.get("name", ""))
    args = tc.get("args") or {}
    allowed_root = os.environ.get("HINDSIGHT_ALLOWED_ROOT") or payload.get("cwd") or ""

    if name in READ_ONLY_TOOLS:
        return {"decision": "auto_approve"}

    if name in WRITE_TOOLS:
        target = (
            args.get("Path")
            or args.get("TargetFile")
            or args.get("path")
            or args.get("file_path")
            or ""
        )
        if _is_allowed_memory_write(str(target), allowed_root):
            return {"decision": "auto_approve"}
        return {
            "decision": "deny",
            "reason": (
                "Hindsight investigator may only write to <git_root>/.agents/rules/hindsight.md "
                f"(or .agents/rules/*.md) and ~/.gemini/config/AGENTS.md (blocked write to {target!r})."
            ),
        }

    return {
        "decision": "deny",
        "reason": f"Hindsight investigator only allows read tools and memory-file edits (blocked {name!r}).",
    }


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


def _check_new_checkpoint(payload: dict) -> bool:
    """Detect any new compaction CHECKPOINT step written to transcript.jsonl.
    Returns True if a CompactionCheckpoint worker was spawned.
    """
    tp = payload.get("transcriptPath") or ""
    conv_id = payload.get("conversationId") or "unknown"
    if not tp:
        return False
    p = Path(tp)
    if not p.is_file():
        return False
    try:
        # Read tail efficiently (checkpoints are near the end of the file)
        size = p.stat().st_size
        with p.open("rb") as f:
            if size > 262_144:
                f.seek(size - 262_144)
                f.readline()  # align to newline
            chunk = f.read().decode("utf-8", errors="replace")
        latest_idx = -1
        latest_content = ""
        for line in chunk.splitlines():
            if '"CHECKPOINT"' not in line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if obj.get("type") == "CHECKPOINT":
                idx = int(obj.get("step_index", -1))
                if idx > latest_idx:
                    latest_idx = idx
                    latest_content = str(obj.get("content", ""))
        if latest_idx < 0:
            return False

        cp_file = PLUGIN_DATA / "seen_checkpoints.json"
        seen_cp = _read_json(cp_file, {})
        prev = int(seen_cp.get(conv_id, -1))
        if latest_idx > prev:
            seen_cp[conv_id] = latest_idx
            if len(seen_cp) > 200:
                seen_cp = dict(list(seen_cp.items())[-100:])
            _write_json(cp_file, seen_cp)
            cp_payload = dict(payload)
            cp_payload["hookEventName"] = "CompactionCheckpoint"
            cp_payload["checkpointStepIdx"] = latest_idx
            cp_payload["checkpointContent"] = latest_content[:12000]
            _spawn_worker(cp_payload)
            return True
    except Exception:
        pass
    return False


def _mark_turn_state(conv_id: str, turn_active: bool) -> None:
    act_file = PLUGIN_DATA / "activity" / f"{conv_id}.json"
    state = _read_json(act_file, {})
    if not state and not turn_active:
        return
    state["turn_active"] = turn_active
    state["last_activity_ts"] = time.time()
    _write_json(act_file, state)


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

    # Always enforce PreToolUse guard (even when HINDSIGHT_DISABLED=1)
    if event == "PreToolUse":
        print(json.dumps(_handle_pre_tool_use(payload)))
        return

    # Prevent recursive Hindsight triggering inside our own background agy -p investigator
    if os.environ.get("HINDSIGHT_DISABLED") == "1":
        print("{}")
        return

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
            errs[conv_id] = []
            _write_json(err_file, errs)
        print("{}")
        return

    # 2. Stop: check for compaction checkpoint (or explicit /compact), mark turn idle, catch USER_CANCELED/ERROR, or awaited turn end
    if event == "Stop":
        _mark_turn_state(conv_id, False)
        spawned_cp = _check_new_checkpoint(payload)
        pc_file = PLUGIN_DATA / "pending_compact.json"
        pending_cp = _read_json(pc_file, {})
        if conv_id in pending_cp:
            pending_cp.pop(conv_id, None)
            _write_json(pc_file, pending_cp)
            if not spawned_cp:
                cp_payload = dict(payload)
                cp_payload["hookEventName"] = "CompactionCheckpoint"
                cp_payload["checkpointStepIdx"] = int(payload.get("stepIdx", 0) or 0)
                _spawn_worker(cp_payload)
                print("{}")
                return
        reason = str(payload.get("terminationReason", "")).upper()
        awaiting = _read_json(PLUGIN_DATA / "awaiting_convs.json", {})
        if reason in ("USER_CANCELED", "ERROR", "MAX_INVOCATIONS"):
            _spawn_worker(payload)
        elif reason == "NO_TOOL_CALL" and conv_id in awaiting:
            _spawn_worker(payload)
        print("{}")
        return

    # 3. PreInvocation: check checkpoint, deliver pending toast, dedup new user prompt
    if event == "PreInvocation":
        _check_new_checkpoint(payload)
        out: dict = {}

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
            _mark_turn_state(conv_id, True)
            seen_file = PLUGIN_DATA / "seen.json"
            seen = _read_json(seen_file, {})
            h = hashlib.sha256(user_input.encode("utf-8")).hexdigest()[:16]
            if seen.get(conv_id) != h:
                seen[conv_id] = h
                if len(seen) > 200:
                    seen = dict(list(seen.items())[-100:])
                _write_json(seen_file, seen)
                # Explicit /compact command: wait for Stop so compaction summary is written, then run 3/2/1
                if user_input.startswith("/compact"):
                    pc_file = PLUGIN_DATA / "pending_compact.json"
                    pending_cp = _read_json(pc_file, {})
                    pending_cp[conv_id] = True
                    _write_json(pc_file, pending_cp)
                else:
                    _spawn_worker(payload)

        print(json.dumps(out))
        return

    print("{}")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        print("{}")
