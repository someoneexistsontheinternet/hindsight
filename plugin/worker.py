#!/usr/bin/env python3
"""Detached background worker for Hindsight plugin (Python stdlib only).

Coordinates turn classification & incident monitoring with the Hindsight Cloud Run
service (Vertex AI), and delegates actual repo/transcript investigation + AGENTS.md
edits directly to an unmodified, write-constrained `agy -p` Antigravity CLI agent.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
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


def _snapshot_memory_files(git_root: Path | None, cwd: Path | None) -> dict[str, dict]:
    """Snapshot all existing memory files (label -> {abs_path, scope, content})."""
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
        for name in ("AGENTS.md", "GEMINI.md"):
            add(git_root / name, name, "project")
        rules_dir = git_root / ".agents" / "rules"
        if rules_dir.is_dir():
            for rf in sorted(rules_dir.glob("*.md")):
                add(rf, f".agents/rules/{rf.name}", "rule")
        # Also scan immediate subdirs for AGENTS.md / GEMINI.md
        try:
            for sub in git_root.iterdir():
                if sub.is_dir() and not sub.name.startswith("."):
                    for name in ("AGENTS.md", "GEMINI.md"):
                        add(sub / name, f"{sub.name}/{name}", "subdir")
        except Exception:
            pass
        if cwd and cwd.is_dir() and cwd.resolve() != git_root.resolve():
            try:
                rel = cwd.resolve().relative_to(git_root.resolve())
                for name in ("AGENTS.md", "GEMINI.md"):
                    add(cwd / name, str(rel / name), "subdir")
            except ValueError:
                pass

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
    transcript_path: str,
    git_root: Path | None,
    cwd: Path | None,
    existing_labels: list[str],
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
    existing_str = ", ".join(existing_labels) if existing_labels else "(none yet)"

    return f"""You are Hindsight's background memory investigator. A user session just completed an incident that warrants curating durable agent memory.

=== INCIDENT CONTEXT ===
- Original conversation ID: {conv_id}
- Transcript file (read this with read_file to inspect the full conversation arc): {transcript_path}
- Workspace git root: {str(git_root) if git_root else "(none)"}
- Working directory: {str(cwd) if cwd else "(none)"}
- Valence: {valence}
- Trigger ({trigger_kind}): {trigger_text}
- Initial summary: {headline}
- Existing instruction files: {existing_str}
- Monitoring timeline:
{timeline_str}

=== YOUR TASK ===
1. Read `{transcript_path}` (and any relevant repo files with read-only tools) to understand the FULL story: what the user wanted, what went wrong (or went notably right), any intermediate failed attempts/rants during monitoring, and what specifically resolved or validated it.
2. Decide whether there is a genuinely durable, reusable lesson worth persisting across future sessions. If it was a pure transient one-off with no lasting lesson, make NO edits and explain why.
3. Choose the exact right memory file(s) to update (you may edit one or more if both user and project lessons emerged):
   - Global user preferences / cross-project rules (e.g., "never use conda in ANY of my projects", personal style/safety rules): `{Path.home() / '.gemini' / 'config' / 'AGENTS.md'}` (or `GEMINI.md` there if it already exists).
   - Project-wide conventions / build & test commands / repo pitfalls: `{str(git_root / 'AGENTS.md') if git_root else 'AGENTS.md'}` (or existing `GEMINI.md` if the repo already uses `GEMINI.md`).
   - Monorepo subpackage-specific rules: `<subdir>/AGENTS.md`.
   - Heavy domain runbooks (or if an AGENTS.md approaches 24 KB): `.agents/rules/<topic>.md` with YAML frontmatter (`trigger: model_decision` and `description`).
4. Read the target file first (if it exists). Preserve ALL existing human-written content and prior rules intact. If a Main Rule covering this topic already exists, MERGE and enrich it rather than duplicating headings. Keep highest-importance rules near the top.
5. Format every new or updated entry using this hierarchical, detailed Markdown structure (write thorough 3–5+ sentence prose per bullet/sub-bullet—do NOT compress into terse one-liners):
   ```markdown
   ### <Main Rule Title>
   - <Detailed rule/guidance — 3–5+ sentences explaining the mechanism, scope, why this pitfall happens or why this approach works well, and boundaries/edge cases.>
     - **Evidence & incident context:** <3–5+ sentences grounded in conversation `{conv_id}`: what the user was doing, what the agent tried, how the user reacted, any multi-turn troubleshooting or frustrations along the way, and what specifically resolved or validated it.>
     - **Examples & operational guidance:** <3–5+ sentences with concrete commands, file paths, snippets, or Do/Don't contrasts pulled directly from the session.>
   ```
6. Apply the edit directly using `edit_file` or `write_file`. (Note: a PreToolUse guard restricts your writes strictly to memory files and blocks shell commands.)
7. Finish with a concise 2-sentence summary stating which file(s) you updated and why (or why you made no changes).
"""


def _run_local_agy_investigator(
    agy_bin: str,
    cfg: dict,
    incident: dict,
    transcript_path: str,
    git_root: Path | None,
    cwd: Path | None,
    server_url: str,
) -> None:
    inc_id = incident["id"]
    conv_id = incident["conversation_id"]
    before_snap = _snapshot_memory_files(git_root, cwd)
    _backup_snapshot(before_snap, inc_id)

    prompt = _build_investigator_prompt(
        incident=incident,
        transcript_path=transcript_path,
        git_root=git_root,
        cwd=cwd,
        existing_labels=list(before_snap.keys()),
    )

    env = os.environ.copy()
    env["HINDSIGHT_DISABLED"] = "1"
    env["HINDSIGHT_WRITE_GUARD"] = "1"
    env["HINDSIGHT_ALLOWED_ROOT"] = str(git_root) if git_root else (str(cwd) if cwd else "")
    # Ensure standard paths are available for agy hooks even if parent session had a stripped PATH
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
        "--model",
        model,
        "--output-format",
        "json",
        "--print-timeout",
        "180s",
    ]
    _log(f"Launching local agy investigator for {inc_id} (model={model}, cwd={run_cwd})")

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
        agy_response = (res.stdout or res.stderr or "")[:1000]

    after_snap = _snapshot_memory_files(git_root, cwd)
    edits: list[dict] = []
    all_labels = sorted(set(before_snap.keys()) | set(after_snap.keys()))
    for label in all_labels:
        b = before_snap.get(label, {}).get("content", "")
        a = after_snap.get(label, {}).get("content", "")
        if b != a:
            scope = (after_snap.get(label) or before_snap.get(label) or {}).get("scope", "project")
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
                "agy_response": agy_response[:1500],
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
            "agy_response": agy_response[:2000],
            "edits": edits,
        }
        _post_report(server_url, inc_id, report)
        paths_str = ", ".join(f"`{e['target_path']}`" for e in edits)
        _queue_toast(conv_id, f"> **Hindsight** (via `agy`) updated {paths_str}: {report['change_summary']}")
        _log(f"Local agy investigator updated {[e['target_path'] for e in edits]} (agy_conv={agy_conv_id[:8]})")
    else:
        report = {
            "status": "NO_CHANGE",
            "change_summary": summary_line or "No durable memory update needed.",
            "agy_conversation_id": agy_conv_id,
            "agy_response": agy_response[:2000],
            "edits": [],
        }
        _post_report(server_url, inc_id, report)
        _log(f"Local agy investigator made no edits (agy_conv={agy_conv_id[:8]})")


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


def _resolve_safe_target(target_path: str, target_scope: str, git_root: Path | None, cwd: Path | None) -> Path | None:
    tp = target_path.strip()
    if not tp:
        return None
    home_cfg = (Path.home() / ".gemini" / "config").resolve()
    if tp.startswith("~/.gemini/config/") or target_scope == "user":
        expanded = Path(os.path.expanduser(tp)).resolve()
        try:
            rel = expanded.relative_to(home_cfg)
        except ValueError:
            return None
        if rel.as_posix() in ("AGENTS.md", "GEMINI.md") or (
            len(rel.parts) == 2 and rel.parts[0] == "rules" and rel.suffix == ".md"
        ):
            return expanded
        return None
    base = git_root or cwd
    if not base:
        return None
    base_resolved = base.resolve()
    candidate = (base_resolved / tp).resolve()
    try:
        rel = candidate.relative_to(base_resolved)
    except ValueError:
        return None
    if candidate.name in ("AGENTS.md", "GEMINI.md"):
        return candidate
    if len(rel.parts) == 3 and rel.parts[0] == ".agents" and rel.parts[1] == "rules" and candidate.suffix == ".md":
        return candidate
    return None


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

    snap = _snapshot_memory_files(git_root, cwd_path)
    inst_files = [
        {"path": label, "scope": meta["scope"], "content": meta["content"][:24000]}
        for label, meta in snap.items()
    ]

    body = {
        "hookEventName": payload.get("hookEventName", "PreInvocation"),
        "conversationId": conv_id,
        "workspacePath": ws_list[0] if ws_list else cwd_str,
        "gitRoot": str(git_root) if git_root else "",
        "cwd": cwd_str,
        "lastUserInput": payload.get("lastUserInput", ""),
        "terminationReason": payload.get("terminationReason", ""),
        "error": payload.get("error", ""),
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
        _log(f"event={body['hookEventName']} mode={mode} conv={conv_id[:8]} -> action={action}")
    except Exception as e:
        _log(f"POST /api/events failed: {e}")
        return

    if action == "awaiting_turn_end":
        _set_awaiting(conv_id, True)
        return

    if action == "investigate_local" and agy_bin and res.get("incident"):
        _set_awaiting(conv_id, False)
        _run_local_agy_investigator(
            agy_bin=agy_bin,
            cfg=cfg,
            incident=res["incident"],
            transcript_path=transcript_path,
            git_root=git_root,
            cwd=cwd_path,
            server_url=server_url,
        )
        return

    if action in ("ignored", "no_change", "error"):
        _set_awaiting(conv_id, False)

    # Fallback path when agy binary is absent (cloud_neon mode)
    patch = res.get("patch")
    if patch and cfg.get("autoApply", True):
        dest = _resolve_safe_target(
            patch.get("target_path", ""),
            patch.get("target_scope", "project"),
            git_root,
            cwd_path,
        )
        if dest:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(patch.get("after_content", ""), encoding="utf-8")
            try:
                _http_post_json(f"{server_url}/api/patches/{patch['id']}/ack?status=APPLIED", {}, timeout=10)
            except Exception:
                pass
            _queue_toast(
                conv_id,
                f"> **Hindsight** updated `{patch.get('target_path')}`: {patch.get('change_summary') or 'Updated rules'}",
            )


if __name__ == "__main__":
    main()
