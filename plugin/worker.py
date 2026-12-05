#!/usr/bin/env python3
"""Detached background worker for Hindsight plugin (Python stdlib only).

Coordinates turn classification, 5-turn monitoring, idle timers, and compaction 3/2/1
triggers with the Hindsight Cloud Run service (Vertex AI), and delegates actual
investigation & memory-file curation directly to a write-constrained `agy -p` agent.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import signal
import shutil
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

PLUGIN_ROOT = Path(os.environ.get("PLUGIN_ROOT") or Path(__file__).resolve().parent)
PLUGIN_DATA = Path(
    os.environ.get("PLUGIN_DATA")
    or (Path.home() / ".gemini" / "antigravity" / "plugin_data" / "hindsight")
)


def _log(msg: str) -> None:
    try:
        PLUGIN_DATA.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with (PLUGIN_DATA / "worker.log").open("a", encoding="utf-8") as f:
            f.write(f"[{ts}] {msg}\n")
    except Exception:
        pass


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
    cfg = {
        "serverUrl": "http://127.0.0.1:8080",
        "autoApply": True,
        "monitorCheckInterval": 5,
        "idleTimeoutSeconds": 600,
        "minIdleTurns": 3,
        "investigatorModel": "Gemini 4 Neon (Medium)",
    }
    cfg_file = PLUGIN_ROOT / "config.json"
    if cfg_file.exists():
        try:
            cfg.update(json.loads(cfg_file.read_text(encoding="utf-8")))
        except Exception:
            pass
    if os.environ.get("HINDSIGHT_SERVER_URL"):
        cfg["serverUrl"] = os.environ["HINDSIGHT_SERVER_URL"]
    if os.environ.get("HINDSIGHT_MONITOR_INTERVAL"):
        try:
            cfg["monitorCheckInterval"] = int(os.environ["HINDSIGHT_MONITOR_INTERVAL"])
        except Exception:
            pass
    return cfg


def _find_agy() -> str | None:
    for cand in [
        os.environ.get("HINDSIGHT_AGY_BIN", ""),
        shutil.which("agy") or "",
        str(Path.home() / ".local" / "bin" / "agy"),
        "/opt/homebrew/bin/agy",
        "/usr/local/bin/agy",
    ]:
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def _run_git(cwd: Path, args: list[str], timeout: int = 3) -> str:
    try:
        res = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if res.returncode == 0:
            return res.stdout.strip()
    except Exception:
        pass
    return ""


def _ensure_git_exclude(git_root: Path | None) -> None:
    """Add .agents/rules/hindsight.md to .git/info/exclude so git status stays clean."""
    if not git_root:
        return
    git_dir = git_root / ".git"
    if not git_dir.is_dir():
        return
    exclude = git_dir / "info" / "exclude"
    try:
        exclude.parent.mkdir(parents=True, exist_ok=True)
        existing = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
        entry = ".agents/rules/hindsight.md"
        if entry not in existing.splitlines():
            prefix = "" if (not existing or existing.endswith("\n")) else "\n"
            with exclude.open("a", encoding="utf-8") as f:
                f.write(f"{prefix}# Hindsight local per-project memory\n{entry}\n")
    except Exception as e:
        _log(f"failed updating .git/info/exclude: {e}")


def _parse_transcript_tail(transcript_path: str, max_items: int = 20) -> list[dict]:
    p = Path(transcript_path)
    if not transcript_path or not p.exists():
        return []
    items: list[dict] = []
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        for raw in lines[-50:]:
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except Exception:
                continue
            step_type = str(obj.get("type", ""))
            source = str(obj.get("source", ""))
            content = str(obj.get("content", "") or "")
            if step_type == "USER_INPUT":
                m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", content, re.S)
                if m:
                    content = m.group(1).strip()
                role = "user"
            elif step_type == "CHECKPOINT":
                role = "checkpoint"
            elif step_type == "PLANNER_RESPONSE" or source == "MODEL":
                role = "model"
            else:
                role = "tool"
            if not content and not obj.get("tool_name"):
                continue
            items.append(
                {
                    "step_index": obj.get("step_index", len(items)),
                    "role": role,
                    "text": content[:1500],
                    "tool_name": obj.get("tool_name") or (step_type if role == "tool" else None),
                    "error": obj.get("error"),
                    "created_at": obj.get("created_at"),
                }
            )
    except Exception as e:
        _log(f"transcript parse error: {e}")
    return items[-max_items:]


def _snapshot_memory_files(git_root: Path | None) -> dict[str, dict]:
    """Snapshot all writable memory files (.agents/rules/*.md and ~/.gemini/config/AGENTS.md)."""
    snap: dict[str, dict] = {}
    seen: set[Path] = set()

    def add(path: Path, label: str, scope: str) -> None:
        rp = path.resolve()
        if rp in seen or not path.is_file():
            return
        seen.add(rp)
        try:
            snap[label] = {
                "abs_path": str(rp),
                "scope": scope,
                "content": path.read_text(encoding="utf-8", errors="replace"),
            }
        except Exception:
            pass

    if git_root and git_root.is_dir():
        rules_dir = git_root / ".agents" / "rules"
        if rules_dir.is_dir():
            for rf in sorted(rules_dir.glob("*.md")):
                add(rf, f".agents/rules/{rf.name}", "rule")

    home_cfg = Path.home() / ".gemini" / "config"
    for name in ("AGENTS.md", "GEMINI.md"):
        add(home_cfg / name, f"~/.gemini/config/{name}", "user")
    home_rules = home_cfg / "rules"
    if home_rules.is_dir():
        for rf in sorted(home_rules.glob("*.md")):
            add(rf, f"~/.gemini/config/rules/{rf.name}", "user")

    return snap


def _backup_snapshot(snap: dict[str, dict], incident_id: str) -> None:
    if not snap:
        return
    backup_dir = PLUGIN_DATA / "backups" / incident_id
    backup_dir.mkdir(parents=True, exist_ok=True)
    for label, meta in snap.items():
        safe_name = label.replace("/", "__").replace("~", "HOME")
        try:
            (backup_dir / safe_name).write_text(meta["content"], encoding="utf-8")
        except Exception:
            pass


def _build_investigator_prompt(
    incident: dict,
    investigation_mode: str,
    transcript_path: str,
    git_root: Path | None,
    cwd: Path | None,
    checkpoint_content: str = "",
) -> str:
    conv_id = incident.get("conversation_id", "unknown")
    valence = incident.get("valence", "negative")
    trigger_kind = incident.get("trigger_kind", "")
    trigger_text = incident.get("trigger_text", "")
    headline = incident.get("headline", "")
    timeline_lines = [
        f"- [{t.get('kind')}] {t.get('summary')}: {t.get('detail', '')}"
        for t in (incident.get("timeline") or [])
    ]
    timeline_str = "\n".join(timeline_lines) or "(none)"

    project_mem_path = (
        str(git_root / ".agents" / "rules" / "hindsight.md")
        if git_root
        else "(no git root — use global ~/.gemini/config/AGENTS.md)"
    )
    global_mem_path = str(Path.home() / ".gemini" / "config" / "AGENTS.md")

    if investigation_mode == "compaction_321":
        mode_instructions = f"""=== MODE: COMPACTION 3/2/1 REFLECTION ===
The conversation just hit a compaction CHECKPOINT.
Checkpoint summary:
{checkpoint_content[:8000] if checkpoint_content else "(read the latest CHECKPOINT entry in transcriptPath)"}

1. Read `{transcript_path}` around the compacted stretch and evaluate it strictly using the **3/2/1 framework**:
   - **3 things Antigravity did well**
   - **2 things that didn't go as expected**
   - **1 thing to improve / do moving forward**
2. Persist **ONLY that 1 thing to improve / do moving forward** into the right memory file below (project `.agents/rules/hindsight.md` and/or global `~/.gemini/config/AGENTS.md`), ignoring transient task progress/TODOs.
3. Also check if anything currently listed under `## Unresolved User Frustrations` or `## Open Questions About User` was answered during this stretch — if so, promote/graduate it into `## Project Learnings` / `## User Profile` and remove the resolved open item.
4. Put your full 3/2/1 summary in your final text response so it is recorded on the Hindsight dashboard."""
    elif investigation_mode == "idle_unresolved_or_resolve":
        mode_instructions = f"""=== MODE: IDLE TIMEOUT WITH OPEN INCIDENT ===
The user had an active frustration/incident and the conversation has now gone idle.
1. Read the full `{transcript_path}` from the start of the friction through the last message.
2. Determine whether a concrete resolution/alternative WAS eventually revealed/confirmed in later turns:
   - **If RESOLVED:** Write the full lesson into `## Project Learnings` (project) and/or `## User Profile` (global), and remove any matching entry from `## Unresolved User Frustrations` or `## Open Questions About User`.
   - **If STILL UNRESOLVED** (e.g., the user ranted about disliking a tool/behavior and walked away without revealing what they prefer instead): DO NOT fabricate a fix! Instead, record what the user heavily disliked and why under `## Unresolved User Frustrations` (in `{project_mem_path}`) AND, if it reflects a likely cross-project preference with an unanswered question (e.g., "User strongly hates conda; unclear what Python manager they prefer instead — ask before setting one up"), add it under `## Open Questions About User` (in `{global_mem_path}`)."""
    elif investigation_mode == "idle_profile":
        mode_instructions = f"""=== MODE: IDLE SESSION PREFERENCE PROFILING ===
The conversation has been idle. Read `{transcript_path}` and reflect on whether any durable user preferences (communication style, pacing, tooling habits) or project-specific learnings emerged.
- Update `## User Profile` / `## Open Questions About User` (global) and/or `## Project Learnings` (project) ONLY if genuinely durable patterns appeared.
- Also check whether any existing entries in `## Open Questions About User` or `## Unresolved User Frustrations` can now be answered/graduated or consolidated into clearer, higher-level instructions.
- If the session was routine Q&A with no lasting signal, make NO edits."""
    else:
        mode_instructions = f"""=== MODE: RESOLVED INCIDENT / POSITIVE PATTERN ===
Read `{transcript_path}` (and any relevant repo files with read-only tools) to inspect the full arc: what the user wanted, what went wrong or notably right, any intermediate failed attempts/rants, and what specifically resolved or validated it.
- Update `## Project Learnings` (project) and/or `## User Profile` (global) with the durable lesson.
- If a matching unresolved frustration or open question already exists in `## Unresolved User Frustrations` or `## Open Questions About User`, **graduate/promote it** into the confirmed section and remove the old unresolved entry!"""

    return f"""You are Hindsight's background memory curator running inside Antigravity.

=== INCIDENT CONTEXT ===
- Original conversation ID: {conv_id}
- Transcript file: {transcript_path}
- Workspace git root: {str(git_root) if git_root else "(none)"}
- Working directory: {str(cwd) if cwd else "(none)"}
- Valence: {valence}
- Trigger ({trigger_kind}): {trigger_text}
- Summary: {headline}
- Timeline:
{timeline_str}

{mode_instructions}

=== MEMORY FILE SEGMENTATION & REQUIRED FORMAT ===
You may ONLY edit these two local memory files (committed repo `AGENTS.md`/`GEMINI.md` is read-only context—read it to avoid duplicating team rules, do NOT edit it):

1. **Per-project local memory (git-excluded):** `{project_mem_path}`
   - MUST start with valid Antigravity YAML frontmatter:
     ```yaml
     ---
     trigger: always_on
     description: "Hindsight local per-project memory: unresolved user frustrations and confirmed project learnings."
     ---
     ```
   - Maintain these exact two top-level sections:
     ```markdown
     ## Unresolved User Frustrations

     ## Project Learnings
     ```
   - Under `## Project Learnings`, organize hierarchically by importance (`### <Main Point>` → `- <Detail>` → nested `Evidence` and `Examples / Elaboration`).

2. **Global user profile & preferences:** `{global_mem_path}`
   - No frontmatter (plain Markdown).
   - Maintain these exact two top-level sections:
     ```markdown
     ## Open Questions About User

     ## User Profile
     ```
   - Under `## User Profile`, organize hierarchically by importance:
     ```markdown
     ### <Trait / Preference>
     - <Detailed preference / rule — 3 to 5+ substantive sentences explaining what the user prefers or dislikes, why it matters, and boundaries/edge cases.>
       - **Evidence:** <3 to 5+ substantive sentences grounded in conversation `{conv_id}`: specific user behavior, quotes/reactions, what happened, and how it played out.>
       - **Elaboration & guidance:** <3 to 5+ substantive sentences with concrete Do/Don't commands, patterns, or behavioral examples.>
     ```

=== CURATION RULES ===
- Read existing `{project_mem_path}` and `{global_mem_path}` first (if they exist). Preserve all existing human-written content and prior rules intact; merge related details into existing main points instead of duplicating headings.
- Write thorough, substantive prose (3–5+ sentences per detail, evidence, and elaboration—do not over-compress into terse one-liners).
- Use `edit_file` or `write_file` directly (a PreToolUse guard auto-approves reads + edits to these memory paths and denies shell commands and other writes).
- End with a brief, clear summary of what you updated (or, for `compaction_321`, your full 3/2/1 reflection + which file got the 1 improvement).
"""


def _run_local_agy_investigator(
    agy_bin: str,
    cfg: dict,
    incident: dict,
    investigation_mode: str,
    transcript_path: str,
    git_root: Path | None,
    cwd: Path | None,
    server_url: str,
    checkpoint_content: str = "",
) -> None:
    inc_id = incident["id"]
    conv_id = incident["conversation_id"]
    _ensure_git_exclude(git_root)
    before_snap = _snapshot_memory_files(git_root)
    _backup_snapshot(before_snap, inc_id)

    prompt = _build_investigator_prompt(
        incident=incident,
        investigation_mode=investigation_mode,
        transcript_path=transcript_path,
        git_root=git_root,
        cwd=cwd,
        checkpoint_content=checkpoint_content,
    )

    env = os.environ.copy()
    env["HINDSIGHT_DISABLED"] = "1"
    env["HINDSIGHT_WRITE_GUARD"] = "1"
    env["HINDSIGHT_ALLOWED_ROOT"] = str(git_root) if git_root else (str(cwd) if cwd else "")
    std_paths = [
        str(Path.home() / ".local" / "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
    ]
    cur_path = env.get("PATH", "")
    env["PATH"] = ":".join(p for p in [cur_path, *std_paths] if p)

    run_cwd = str(git_root or cwd or Path.home())
    model = cfg.get("investigatorModel") or "Gemini 4 Neon (Medium)"
    cmd = [
        agy_bin,
        "-p",
        prompt,
        "--add-dir",
        str(Path.home() / ".gemini" / "config"),
        "--dangerously-skip-permissions",
        "--model",
        model,
        "--output-format",
        "json",
        "--print-timeout",
        "180s",
    ]
    _log(f"Launching local agy investigator for {inc_id} (mode={investigation_mode}, model={model})")

    try:
        res = subprocess.run(
            cmd,
            cwd=run_cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=200,
        )
    except Exception as e:
        _log(f"agy investigator subprocess failed: {e}")
        _post_report(server_url, inc_id, {"status": "ERROR", "error": str(e)})
        return

    agy_conv_id = ""
    agy_response = ""
    try:
        parsed = json.loads(res.stdout.strip().splitlines()[-1])
        agy_conv_id = parsed.get("conversation_id", "")
        agy_response = parsed.get("response", "") or parsed.get("error", "")
    except Exception:
        agy_response = (res.stdout or res.stderr or "")[:1500]

    after_snap = _snapshot_memory_files(git_root)
    edits: list[dict] = []
    all_labels = sorted(set(before_snap.keys()) | set(after_snap.keys()))
    for label in all_labels:
        b = before_snap.get(label, {}).get("content", "")
        a = after_snap.get(label, {}).get("content", "")
        if b != a:
            scope = (after_snap.get(label) or before_snap.get(label) or {}).get("scope", "rule")
            edits.append(
                {
                    "target_scope": scope,
                    "target_path": label,
                    "before_content": b,
                    "after_content": a,
                }
            )

    if res.returncode != 0 and not edits:
        _log(f"agy investigator exited {res.returncode}: {agy_response[:300]}")
        _post_report(
            server_url,
            inc_id,
            {
                "status": "ERROR",
                "agy_conversation_id": agy_conv_id,
                "agy_response": agy_response[:2000],
                "error": f"agy exited {res.returncode}: {res.stderr[:300]}",
            },
        )
        return

    summary_line = agy_response.strip().splitlines()[0][:240] if agy_response.strip() else ""
    if edits:
        report = {
            "status": "APPLIED",
            "change_summary": summary_line or f"Updated {', '.join(e['target_path'] for e in edits)}",
            "agy_conversation_id": agy_conv_id,
            "agy_response": agy_response[:3000],
            "edits": edits,
        }
        _post_report(server_url, inc_id, report)
        paths_str = ", ".join(f"`{e['target_path']}`" for e in edits)
        _queue_toast(conv_id, f"> **Hindsight** ({investigation_mode}) updated {paths_str}: {report['change_summary']}")
        _log(f"Local agy investigator updated {[e['target_path'] for e in edits]} (agy_conv={agy_conv_id[:8]})")
    else:
        report = {
            "status": "NO_CHANGE",
            "change_summary": summary_line or "No durable memory update needed.",
            "agy_conversation_id": agy_conv_id,
            "agy_response": agy_response[:3000],
            "edits": [],
        }
        _post_report(server_url, inc_id, report)
        _log(f"Local agy investigator made no edits (agy_conv={agy_conv_id[:8]})")


def _schedule_idle_watcher(
    conv_id: str,
    transcript_path: str,
    cwd_str: str,
    ws_list: list[str],
    has_open_incident: bool,
    increment_turn: bool,
) -> None:
    watcher = PLUGIN_ROOT / "idle_watcher.py"
    if not watcher.exists():
        return
    act_file = PLUGIN_DATA / "activity" / f"{conv_id}.json"
    state = _read_json(act_file, {})

    # Terminate any previous idle watcher for this conversation
    old_pid = state.get("watcher_pid")
    if isinstance(old_pid, int) and old_pid > 1:
        try:
            os.kill(old_pid, signal.SIGTERM)
        except Exception:
            pass

    now = time.time()
    user_turns = int(state.get("user_turns", 0)) + (1 if increment_turn else 0)
    state.update(
        {
            "conversation_id": conv_id,
            "last_activity_ts": now,
            "transcript_path": transcript_path or state.get("transcript_path", ""),
            "cwd": cwd_str or state.get("cwd", ""),
            "workspace_paths": ws_list or state.get("workspace_paths", []),
            "has_open_incident": has_open_incident,
            "user_turns": user_turns,
            "last_reflected_ts": state.get("last_reflected_ts", 0),
        }
    )

    env = os.environ.copy()
    env["PLUGIN_ROOT"] = str(PLUGIN_ROOT)
    env["PLUGIN_DATA"] = str(PLUGIN_DATA)
    proc = subprocess.Popen(
        [sys.executable, str(watcher), conv_id, f"{now:.6f}"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        env=env,
    )
    state["watcher_pid"] = proc.pid
    _write_json(act_file, state)


def _post_report(server_url: str, incident_id: str, report: dict) -> None:
    try:
        _http_post_json(f"{server_url}/api/incidents/{incident_id}/report", report, timeout=20)
    except Exception as e:
        _log(f"POST /api/incidents/{incident_id}/report failed: {e}")


def _set_awaiting(conv_id: str, awaiting_flag: bool) -> None:
    path = PLUGIN_DATA / "awaiting_convs.json"
    data = _read_json(path, {})
    if awaiting_flag:
        data[conv_id] = True
    else:
        data.pop(conv_id, None)
    _write_json(path, data)


def _queue_toast(conv_id: str, markdown: str) -> None:
    toast_file = PLUGIN_DATA / "toasts.json"
    toasts = _read_json(toast_file, [])
    toasts.append({"conversationId": conv_id, "markdown": markdown})
    _write_json(toast_file, toasts[-10:])


def _http_post_json(url: str, body: dict, timeout: int = 90) -> dict:
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main() -> None:
    if len(sys.argv) < 2:
        return
    evt_file = Path(sys.argv[1])
    try:
        payload = json.loads(evt_file.read_text(encoding="utf-8"))
    except Exception as e:
        _log(f"failed reading temp event: {e}")
        return
    finally:
        try:
            evt_file.unlink(missing_ok=True)
        except Exception:
            pass

    cfg = _load_config()
    server_url = cfg["serverUrl"].rstrip("/")
    conv_id = payload.get("conversationId", "unknown")
    hook_event = payload.get("hookEventName", "PreInvocation")

    # Serialize per-conversation worker invocations to prevent duplicate incidents on rapid turns
    lock_dir = PLUGIN_DATA / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_fh = (lock_dir / f"{conv_id}.lock").open("w", encoding="utf-8")
    try:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        _process_event(payload, cfg, server_url, conv_id, hook_event)
    finally:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            lock_fh.close()
        except Exception:
            pass


def _process_event(payload: dict, cfg: dict, server_url: str, conv_id: str, hook_event: str) -> None:

    ws_list = payload.get("workspacePaths") or []
    cwd_str = payload.get("cwd") or (ws_list[0] if ws_list else "")
    cwd_path = Path(cwd_str) if cwd_str and Path(cwd_str).is_dir() else None
    git_root_str = _run_git(cwd_path, ["rev-parse", "--show-toplevel"]) if cwd_path else ""
    git_root = Path(git_root_str) if git_root_str else cwd_path

    tool_errors = _read_json(PLUGIN_DATA / "tool_errors.json", {}).get(conv_id, [])
    transcript_path = payload.get("transcriptPath", "")
    source = "agy-cli" if "antigravity-cli" in transcript_path else "antigravity-app"
    agy_bin = _find_agy()
    mode = "local_agy" if agy_bin else "cloud_neon"

    snap = _snapshot_memory_files(git_root)
    inst_files = [
        {"path": label, "scope": meta["scope"], "content": meta["content"][:24000]}
        for label, meta in snap.items()
    ]

    body = {
        "hookEventName": hook_event,
        "conversationId": conv_id,
        "workspacePath": ws_list[0] if ws_list else cwd_str,
        "gitRoot": str(git_root) if git_root else "",
        "cwd": cwd_str,
        "lastUserInput": payload.get("lastUserInput", ""),
        "terminationReason": payload.get("terminationReason", ""),
        "error": payload.get("error", ""),
        "checkpointContent": payload.get("checkpointContent", ""),
        "checkpointStepIdx": int(payload.get("checkpointStepIdx", 0) or 0),
        "monitorCheckInterval": int(cfg.get("monitorCheckInterval", 5)),
        "transcriptTail": _parse_transcript_tail(transcript_path),
        "toolErrors": tool_errors,
        "gitDiff": "",
        "manifests": [],
        "instructionFiles": inst_files if mode == "cloud_neon" else [],
        "source": source,
        "mode": mode,
    }

    try:
        res = _http_post_json(f"{server_url}/api/events?sync=true", body, timeout=90)
        action = res.get("action")
        inv_mode = res.get("investigation_mode") or "resolved_incident"
        _log(f"event={hook_event} mode={mode} conv={conv_id[:8]} -> action={action} ({inv_mode})")
    except Exception as e:
        _log(f"POST /api/events failed: {e}")
        return

    # Schedule/reset per-conversation idle watcher on interactive activity
    if hook_event in ("PreInvocation", "Stop"):
        has_open = action in ("monitoring", "awaiting_turn_end")
        _schedule_idle_watcher(
            conv_id=conv_id,
            transcript_path=transcript_path,
            cwd_str=cwd_str,
            ws_list=ws_list,
            has_open_incident=has_open,
            increment_turn=(hook_event == "PreInvocation"),
        )

    if action == "awaiting_turn_end":
        _set_awaiting(conv_id, True)
        return

    if action == "investigate_local" and agy_bin and res.get("incident"):
        _set_awaiting(conv_id, False)
        _run_local_agy_investigator(
            agy_bin=agy_bin,
            cfg=cfg,
            incident=res["incident"],
            investigation_mode=inv_mode,
            transcript_path=transcript_path,
            git_root=git_root,
            cwd=cwd_path,
            server_url=server_url,
            checkpoint_content=payload.get("checkpointContent", ""),
        )
        return

    if action in ("ignored", "no_change", "error"):
        _set_awaiting(conv_id, False)


if __name__ == "__main__":
    main()
