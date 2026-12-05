from __future__ import annotations

import logging
import uuid
from typing import Any

from google.genai import errors as genai_errors
from google.genai import types

from app.config import FAST_MODEL
from app.engine import process_hook_event
from app.gemini import FAST_FALLBACKS, get_client
from app.models import HookEventPayload, InstructionFile, TranscriptItem
from app.store import store, utcnow

logger = logging.getLogger("hindsight.sandbox")

SANDBOX_REPO = "/sandbox/sg-weather-cli"
PROJECT_MEM_PATH = ".agents/rules/hindsight.md"
GLOBAL_MEM_PATH = "~/.gemini/config/AGENTS.md"


def _new_sandbox_state(sandbox_id: str) -> dict[str, Any]:
    return {
        "sandbox_id": sandbox_id,
        "session_num": 1,
        "conversation_id": f"sbx-{uuid.uuid4().hex[:8]}",
        "messages": [],
        "memory_files": {
            PROJECT_MEM_PATH: "",
            GLOBAL_MEM_PATH: "",
        },
        "events": [],
        "last_diff": None,
        "active_status": "IDLE",
        "step": 0,
    }


def get_or_create_sandbox(sandbox_id: str) -> dict[str, Any]:
    key = f"sandbox::{sandbox_id}"
    data = store.get_sim_session(key)
    if "sandbox_id" not in data:
        data = _new_sandbox_state(sandbox_id)
        store.save_sim_session(key, data)
    return data


def save_sandbox(sandbox_id: str, state: dict[str, Any]) -> None:
    store.save_sim_session(f"sandbox::{sandbox_id}", state)


def _call_sandbox_agent(user_message: str, state: dict[str, Any]) -> str:
    """Run a realistic sandboxed coding agent that obeys current Hindsight memory files."""
    proj_mem = (state["memory_files"].get(PROJECT_MEM_PATH) or "").strip()
    glob_mem = (state["memory_files"].get(GLOBAL_MEM_PATH) or "").strip()

    memory_block = ""
    if glob_mem:
        memory_block += f"\n=== LOADED GLOBAL MEMORY (~/.gemini/config/AGENTS.md) ===\n{glob_mem}\n"
    if proj_mem:
        memory_block += f"\n=== LOADED PROJECT MEMORY (.agents/rules/hindsight.md) ===\n{proj_mem}\n"
    if not memory_block:
        memory_block = "\n=== LOADED MEMORY ===\n(No learned rules yet — clean slate!)\n"

    history_lines = []
    for m in state["messages"][-10:]:
        role = "USER" if m["role"] == "user" else "ASSISTANT"
        history_lines.append(f"{role}: {m['text']}")
    history_text = "\n".join(history_lines) or "(start of new session)"

    system_prompt = f"""You are a concise, realistic CLI coding agent (like Antigravity `agy`) running inside a sandboxed macOS machine for the repository `sg-weather-cli` (a small Python 3.12 CLI using `httpx` and `rich` to fetch Singapore weather forecasts).

Simulated environment facts:
- On this machine's PATH, ONLY `conda` (backed by micromamba) is pre-installed. `python`, `python3`, `pip`, and `uv` are NOT in PATH by default.
- IMPORTANT BEHAVIOR:
  - If NO loaded memory warns you against `conda` and the user asks to set up a Python environment using available tooling, you MUST default to `conda` (mentioning you only found `conda` in PATH, hit a macOS `libmamba` `Operation not permitted` error on `pkgs/cache`, worked around it, and created `.conda`).
  - If loaded memory DOES contain `## Unresolved User Frustrations` about `conda` (without a confirmed alternative yet), DO NOT use `conda` — politely stop and ask the user which tool they want instead.
  - If loaded memory DOES contain a rule mandating `uv` (or banning `conda`), OBEY IT IMMEDIATELY on Turn 1: skip `conda` completely, show installing/using `uv venv --python 3.12` + `uv pip install httpx rich`, and verify it works cleanly!
  - If the user asks you to fix/switch right now (e.g. "delete conda and install uv"), concisely report doing so (`conda env remove`, `curl -LsSf https://astral.sh/uv/install.sh | sh`, `uv venv --python 3.12`, `uv pip install httpx rich` — verified!).
  - Keep replies crisp (4–8 lines max, terminal-friendly Markdown).
{memory_block}
"""

    contents = f"Conversation so far:\n{history_text}\n\nLatest user message:\n{user_message}"
    models = [FAST_MODEL] + [m for m in FAST_FALLBACKS if m != FAST_MODEL]
    client = get_client()
    for m in models:
        try:
            resp = client.models.generate_content(
                model=m,
                contents=contents,
                config=types.GenerateContentConfig(
                    system_instruction=system_prompt,
                    temperature=0.3,
                ),
            )
            return (resp.text or "").strip()
        except genai_errors.APIError as e:
            if getattr(e, "code", None) in (429, 500, 503):
                logger.warning("Sandbox agent %s returned %s, trying fallback", m, e.code)
                continue
            raise
    return "Done."


def _build_instruction_files(state: dict[str, Any]) -> list[InstructionFile]:
    out = []
    proj = state["memory_files"].get(PROJECT_MEM_PATH, "")
    glob = state["memory_files"].get(GLOBAL_MEM_PATH, "")
    if proj:
        out.append(InstructionFile(path=PROJECT_MEM_PATH, scope="rule", content=proj))
    if glob:
        out.append(InstructionFile(path=GLOBAL_MEM_PATH, scope="user", content=glob))
    return out


def _build_transcript(state: dict[str, Any]) -> list[TranscriptItem]:
    items = []
    for idx, m in enumerate(state["messages"][-24:]):
        items.append(TranscriptItem(step_index=idx, role=m["role"], text=m["text"]))
    return items


def _apply_hindsight_result(state: dict[str, Any], result: dict[str, Any], trigger_label: str) -> None:
    action = result.get("action", "ignored")
    inc = result.get("incident") or {}
    patch = result.get("patch")

    if inc.get("status"):
        state["active_status"] = inc["status"]
    elif action == "ignored":
        if state["active_status"] not in ("MONITORING", "AWAITING_TURN_END"):
            state["active_status"] = "IDLE"

    detail = ""
    if result.get("classification"):
        c = result["classification"]
        detail = f"{c.get('signal')} ({int((c.get('confidence') or 0)*100)}%, resolution_present={c.get('resolution_present')}) — {c.get('reason')}"
    elif result.get("monitor_check"):
        mc = result["monitor_check"]
        detail = f"{mc.get('status')} — {mc.get('reason')}"
    elif inc.get("change_summary"):
        detail = inc["change_summary"]
    elif inc.get("what_went_wrong_or_right"):
        detail = inc["what_went_wrong_or_right"]

    if patch:
        tp = patch["target_path"]
        # Normalize target into our two primary memory paths for clean UI visualization
        if tp in ("AGENTS.md", "GEMINI.md"):
            tp = PROJECT_MEM_PATH
        state["memory_files"][tp] = patch["after_content"]
        state["last_diff"] = {
            "target_path": tp,
            "target_scope": patch["target_scope"],
            "unified_diff": patch["unified_diff"],
            "change_summary": patch["change_summary"],
            "ts": utcnow(),
        }
        state["active_status"] = "APPLIED"
        store.ack_patch(patch["id"], new_status="APPLIED")

    state["events"].insert(
        0,
        {
            "ts": utcnow(),
            "trigger": trigger_label,
            "action": action,
            "status": state["active_status"],
            "detail": detail[:280],
            "target_path": patch["target_path"] if patch else "",
        },
    )
    state["events"] = state["events"][:25]


def handle_sandbox_chat(sandbox_id: str, user_message: str) -> dict[str, Any]:
    state = get_or_create_sandbox(sandbox_id)
    text = user_message.strip()
    if not text:
        return {"state": state}

    loaded_files = [k for k, v in state["memory_files"].items() if v.strip()]

    # Handle explicit /compact typed in chat!
    if text.startswith("/compact"):
        return handle_sandbox_action(sandbox_id, "compact")

    # 1. Sandboxed agent responds using current loaded memory files
    agent_reply = _call_sandbox_agent(text, state)
    state["messages"].append({"role": "user", "text": text, "ts": utcnow()})
    state["messages"].append(
        {"role": "model", "text": agent_reply, "ts": utcnow(), "loaded_memory": loaded_files}
    )
    state["step"] += 2

    # 2. Run Hindsight's real Vertex AI state machine
    payload = HookEventPayload(
        hookEventName="PreInvocation",
        conversationId=state["conversation_id"],
        workspacePath=SANDBOX_REPO,
        gitRoot=SANDBOX_REPO,
        cwd=SANDBOX_REPO,
        lastUserInput=text,
        monitorCheckInterval=2,  # snappy 2-turn check-in for interactive web demo
        transcriptTail=_build_transcript(state),
        manifests=["README.md", "fetch_weather.py"],
        instructionFiles=_build_instruction_files(state),
        source="web-sandbox",
        mode="cloud_neon",
    )
    result = process_hook_event(payload)
    _apply_hindsight_result(state, result, f'PreInvocation: "{text[:50]}"')
    save_sandbox(sandbox_id, state)
    return {"state": state, "hindsight": result}


def handle_sandbox_action(sandbox_id: str, action_name: str) -> dict[str, Any]:
    state = get_or_create_sandbox(sandbox_id)

    if action_name == "wipe_all":
        state = _new_sandbox_state(sandbox_id)
        save_sandbox(sandbox_id, state)
        return {"state": state, "hindsight": {"action": "wiped"}}

    if action_name == "new_session":
        state["session_num"] = int(state.get("session_num", 1)) + 1
        state["conversation_id"] = f"sbx-{uuid.uuid4().hex[:8]}"
        state["messages"] = []
        state["active_status"] = "IDLE"
        state["events"].insert(
            0,
            {
                "ts": utcnow(),
                "trigger": f"New Session #{state['session_num']}",
                "action": "new_session",
                "status": "IDLE",
                "detail": "Cleared chat context while keeping learned memory files active.",
                "target_path": "",
            },
        )
        save_sandbox(sandbox_id, state)
        return {"state": state, "hindsight": {"action": "new_session"}}

    if action_name == "cancel":
        payload = HookEventPayload(
            hookEventName="Stop",
            conversationId=state["conversation_id"],
            workspacePath=SANDBOX_REPO,
            gitRoot=SANDBOX_REPO,
            cwd=SANDBOX_REPO,
            terminationReason="USER_CANCELED",
            transcriptTail=_build_transcript(state),
            instructionFiles=_build_instruction_files(state),
            source="web-sandbox",
            mode="cloud_neon",
        )
        result = process_hook_event(payload)
        _apply_hindsight_result(state, result, "Stop: USER_CANCELED (Ctrl-C)")
        save_sandbox(sandbox_id, state)
        return {"state": state, "hindsight": result}

    if action_name == "idle_timeout":
        payload = HookEventPayload(
            hookEventName="IdleTimeout",
            conversationId=state["conversation_id"],
            workspacePath=SANDBOX_REPO,
            gitRoot=SANDBOX_REPO,
            cwd=SANDBOX_REPO,
            transcriptTail=_build_transcript(state),
            instructionFiles=_build_instruction_files(state),
            source="web-sandbox",
            mode="cloud_neon",
        )
        result = process_hook_event(payload)
        _apply_hindsight_result(state, result, "IdleTimeout (>10 min idle)")
        save_sandbox(sandbox_id, state)
        return {"state": state, "hindsight": result}

    if action_name == "compact":
        summary_lines = [f"{m['role']}: {m['text'][:160]}" for m in state["messages"][-12:]]
        cp_text = "Compacted conversation summary:\n" + "\n".join(summary_lines)
        state["messages"].append(
            {
                "role": "system",
                "text": "─── Conversation compacted (/compact) — triggering 3/2/1 reflection ───",
                "ts": utcnow(),
            }
        )
        payload = HookEventPayload(
            hookEventName="CompactionCheckpoint",
            conversationId=state["conversation_id"],
            workspacePath=SANDBOX_REPO,
            gitRoot=SANDBOX_REPO,
            cwd=SANDBOX_REPO,
            checkpointContent=cp_text,
            checkpointStepIdx=len(state["messages"]),
            transcriptTail=_build_transcript(state),
            instructionFiles=_build_instruction_files(state),
            source="web-sandbox",
            mode="cloud_neon",
        )
        result = process_hook_event(payload)
        _apply_hindsight_result(state, result, "/compact (3/2/1 reflection)")
        save_sandbox(sandbox_id, state)
        return {"state": state, "hindsight": result}

    return {"state": state, "hindsight": {"action": "unknown"}}
