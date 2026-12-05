#!/usr/bin/env python3
"""Detached background worker for Hindsight plugin (Python stdlib only).

Reads hook payload, gathers transcript tail + git context + existing AGENTS.md files,
calls the Hindsight Cloud Run backend, and safely applies returned Markdown patches.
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


def _load_config() -> dict:
    cfg = {"serverUrl": "http://127.0.0.1:8080", "autoApply": True}
    cfg_file = PLUGIN_ROOT / "config.json"
    if cfg_file.exists():
        try:
            cfg.update(json.loads(cfg_file.read_text(encoding="utf-8")))
        except Exception:
            pass
    if os.environ.get("HINDSIGHT_SERVER_URL"):
        cfg["serverUrl"] = os.environ["HINDSIGHT_SERVER_URL"]
    return cfg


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


def _parse_transcript_tail(transcript_path: str, max_items: int = 25) -> list[dict]:
    p = Path(transcript_path)
    if not transcript_path or not p.exists():
        return []
    items: list[dict] = []
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        for raw in lines[-60:]:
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
                    "text": content[:2000],
                    "tool_name": obj.get("tool_name") or (step_type if role == "tool" else None),
                    "error": obj.get("error"),
                    "created_at": obj.get("created_at"),
                }
            )
    except Exception as e:
        _log(f"transcript parse error: {e}")
    return items[-max_items:]


def _collect_instruction_files(git_root: Path | None, cwd: Path | None) -> list[dict]:
    files: list[dict] = []
    seen: set[Path] = set()

    def add_file(path: Path, rel_label: str, scope: str) -> None:
        rp = path.resolve()
        if rp in seen or not path.is_file():
            return
        seen.add(rp)
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
            files.append({"path": rel_label, "scope": scope, "content": text[:24000]})
        except Exception:
            pass

    if git_root and git_root.is_dir():
        for name in ("AGENTS.md", "GEMINI.md"):
            add_file(git_root / name, name, "project")
        rules_dir = git_root / ".agents" / "rules"
        if rules_dir.is_dir():
            for rf in sorted(rules_dir.glob("*.md"))[:10]:
                add_file(rf, f".agents/rules/{rf.name}", "rule")
        if cwd and cwd.is_dir() and cwd.resolve() != git_root.resolve():
            try:
                rel = cwd.resolve().relative_to(git_root.resolve())
                for name in ("AGENTS.md", "GEMINI.md"):
                    add_file(cwd / name, str(rel / name), "subdir")
            except ValueError:
                pass

    global_dir = Path.home() / ".gemini" / "config"
    for name in ("AGENTS.md", "GEMINI.md"):
        add_file(global_dir / name, f"~/.gemini/config/{name}", "user")
    return files


def _collect_manifests(root: Path | None) -> list[str]:
    if not root or not root.is_dir():
        return []
    known = [
        "pyproject.toml",
        "uv.lock",
        "package.json",
        "pnpm-lock.yaml",
        "Cargo.toml",
        "go.mod",
        "Dockerfile",
        "Makefile",
        "alembic.ini",
        "docker-compose.yml",
        "AGENTS.md",
        "GEMINI.md",
    ]
    return [n for n in known if (root / n).exists()]


def _resolve_safe_target(target_path: str, target_scope: str, git_root: Path | None, cwd: Path | None) -> Path | None:
    """Strict allowlist: only AGENTS.md, GEMINI.md, or .agents/rules/*.md inside git_root or ~/.gemini/config/."""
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

    base = (git_root or cwd)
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


def _apply_patch(patch: dict, git_root: Path | None, cwd: Path | None) -> Path | None:
    dest = _resolve_safe_target(
        patch.get("target_path", ""),
        patch.get("target_scope", "project"),
        git_root,
        cwd,
    )
    if not dest:
        _log(f"Refused unsafe target path: {patch.get('target_path')} ({patch.get('target_scope')})")
        return None

    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        backup_dir = PLUGIN_DATA / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        shutil.copy2(dest, backup_dir / f"{stamp}_{dest.name}.{patch.get('id', 'bak')}")

    tmp = dest.with_suffix(dest.suffix + ".hindsight.tmp")
    tmp.write_text(patch.get("after_content", ""), encoding="utf-8")
    tmp.replace(dest)
    return dest


def _queue_toast(conv_id: str, markdown: str) -> None:
    toast_file = PLUGIN_DATA / "toasts.json"
    try:
        toasts = json.loads(toast_file.read_text(encoding="utf-8")) if toast_file.exists() else []
    except Exception:
        toasts = []
    toasts.append({"conversationId": conv_id, "markdown": markdown})
    toast_file.parent.mkdir(parents=True, exist_ok=True)
    toast_file.write_text(json.dumps(toasts[-10:]), encoding="utf-8")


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

    ws_list = payload.get("workspacePaths") or []
    cwd_str = payload.get("cwd") or (ws_list[0] if ws_list else "")
    cwd_path = Path(cwd_str) if cwd_str and Path(cwd_str).is_dir() else None
    git_root_str = _run_git(cwd_path, ["rev-parse", "--show-toplevel"]) if cwd_path else ""
    git_root = Path(git_root_str) if git_root_str else cwd_path

    git_diff = ""
    if git_root and git_root_str:
        stat = _run_git(git_root, ["diff", "--stat"])
        diff = _run_git(git_root, ["diff", "-U2"])
        git_diff = (stat + "\n\n" + diff).strip()[:5000]

    # Attach recent local tool errors for this conversation
    err_file = PLUGIN_DATA / "tool_errors.json"
    tool_errors = []
    if err_file.exists():
        try:
            tool_errors = json.loads(err_file.read_text(encoding="utf-8")).get(conv_id, [])
        except Exception:
            pass

    transcript_path = payload.get("transcriptPath", "")
    source = "agy-cli" if "antigravity-cli" in transcript_path else "antigravity-app"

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
        "gitDiff": git_diff,
        "manifests": _collect_manifests(git_root),
        "instructionFiles": _collect_instruction_files(git_root, cwd_path),
        "source": source,
    }

    try:
        res = _http_post_json(f"{server_url}/api/events?sync=true", body, timeout=90)
        _log(f"event={body['hookEventName']} conv={conv_id[:8]} -> action={res.get('action')}")
    except Exception as e:
        _log(f"POST /api/events failed: {e}")
        return

    patch = res.get("patch")
    if patch and cfg.get("autoApply", True):
        written = _apply_patch(patch, git_root, cwd_path)
        if written:
            try:
                _http_post_json(f"{server_url}/api/patches/{patch['id']}/ack?status=APPLIED", {}, timeout=10)
            except Exception as e:
                _log(f"ack failed: {e}")
            summary = patch.get("change_summary") or "Updated rules"
            _queue_toast(
                conv_id,
                f"> **Hindsight** updated `{patch.get('target_path')}`: {summary}",
            )
            _log(f"Applied patch {patch['id']} -> {written}")


if __name__ == "__main__":
    main()
