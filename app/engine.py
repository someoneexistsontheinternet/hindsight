from __future__ import annotations

import difflib
import logging
import uuid
from typing import Any

from app.config import DEEP_MODEL, FAST_MODEL
from app.gemini import check_monitoring_turn, classify_turn, investigate_incident
from app.models import (
    HookEventPayload,
    IncidentRecord,
    IncidentTimelineEntry,
    PatchRecord,
)
from app.store import store, utcnow

logger = logging.getLogger("hindsight.engine")


def _make_diff(path: str, before: str, after: str) -> str:
    before_lines = before.splitlines(keepends=True)
    after_lines = after.splitlines(keepends=True)
    diff = difflib.unified_diff(
        before_lines,
        after_lines,
        fromfile=f"a/{path}",
        tofile=f"b/{path}",
        n=3,
    )
    return "".join(diff)


def _find_before_content(payload: HookEventPayload, target_path: str) -> str:
    norm = target_path.strip()
    for f in payload.instructionFiles:
        if f.path.strip() == norm:
            return f.content
    return ""


def _merge_transcript(existing: list[dict[str, Any]], incoming: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen_keys = {
        (it.get("step_index"), it.get("role"), str(it.get("text", ""))[:120]) for it in existing
    }
    merged = list(existing)
    for it in incoming:
        k = (it.get("step_index"), it.get("role"), str(it.get("text", ""))[:120])
        if k not in seen_keys:
            merged.append(it)
            seen_keys.add(k)
    return merged[-60:]


def _apply_investigation_outcome(
    inc: IncidentRecord,
    payload: HookEventPayload,
    from_monitoring: bool,
) -> dict[str, Any]:
    result = investigate_incident(inc, payload, from_monitoring=from_monitoring)
    inc.valence = result.valence
    inc.headline = result.headline
    inc.what_went_wrong_or_right = result.what_went_wrong_or_right
    inc.root_cause = result.root_cause
    inc.waiting_for = result.waiting_for
    inc.target_scope = result.target_scope
    inc.target_path = result.target_path
    inc.target_rationale = result.target_rationale
    inc.change_summary = result.change_summary
    inc.deep_model = DEEP_MODEL

    if result.decision == "MONITOR":
        inc.status = "MONITORING"
        inc.timeline.append(
            IncidentTimelineEntry(
                ts=utcnow(),
                kind="monitoring",
                summary=f"No confirmed fix yet — monitoring conversation ({DEEP_MODEL})",
                detail=f"Watching for: {result.waiting_for or 'user confirmation of working fix'}",
            )
        )
        store.save_incident(inc)
        return {"action": "monitoring", "incident": inc.model_dump(), "patch": None}

    if result.decision == "NO_CHANGE" or not result.updated_content.strip():
        inc.status = "NO_CHANGE"
        inc.timeline.append(
            IncidentTimelineEntry(
                ts=utcnow(),
                kind="no_change",
                summary=result.change_summary or "Closed without editing AGENTS.md (no durable lesson)",
                detail=result.root_cause,
            )
        )
        store.save_incident(inc)
        return {"action": "no_change", "incident": inc.model_dump(), "patch": None}

    before = _find_before_content(payload, result.target_path)
    after = result.updated_content.rstrip() + "\n"
    diff = _make_diff(result.target_path, before, after)

    patch = PatchRecord(
        id=f"pat_{uuid.uuid4().hex[:10]}",
        incident_id=inc.id,
        conversation_id=inc.conversation_id,
        workspace_path=inc.workspace_path,
        target_scope=result.target_scope,
        target_path=result.target_path,
        before_content=before,
        after_content=after,
        unified_diff=diff,
        change_summary=result.change_summary or result.headline,
        status="PENDING",
        created_at=utcnow(),
    )
    store.save_patch(patch)

    inc.status = "PATCHED"
    inc.patch_id = patch.id
    inc.timeline.append(
        IncidentTimelineEntry(
            ts=utcnow(),
            kind="patched",
            summary=f"Synthesized memory update for {result.target_path} ({result.target_scope})",
            detail=result.change_summary or result.headline,
        )
    )
    store.save_incident(inc)
    return {"action": "patched", "incident": inc.model_dump(), "patch": patch.model_dump()}


def process_hook_event(payload: HookEventPayload) -> dict[str, Any]:
    """Core state machine entry point (safe to run in background thread or synchronously)."""
    conv_id = payload.conversationId
    active = store.get_active_incident(conv_id)
    incoming_tail = [t.model_dump() for t in payload.transcriptTail]

    # 1. Handle Stop events (USER_CANCELED / ERROR)
    if payload.hookEventName == "Stop":
        reason = (payload.terminationReason or "").upper()
        if reason not in ("USER_CANCELED", "ERROR", "MAX_INVOCATIONS"):
            return {"action": "ignored", "reason": f"normal stop ({reason})"}

        if active:
            active.transcript_arc = _merge_transcript(active.transcript_arc, incoming_tail)
            active.timeline.append(
                IncidentTimelineEntry(
                    ts=utcnow(),
                    kind="stop_signal",
                    summary=f"Turn ended with {reason} while monitoring",
                    detail=payload.error or "User interrupted execution mid-run.",
                )
            )
            store.save_incident(active)
            return {"action": "monitoring_updated", "incident": active.model_dump(), "patch": None}

        inc = IncidentRecord(
            id=f"inc_{uuid.uuid4().hex[:10]}",
            conversation_id=conv_id,
            workspace_path=payload.workspacePath or payload.cwd,
            git_root=payload.gitRoot,
            source=payload.source,
            status="MONITORING",
            valence="negative",
            trigger_kind=reason,
            trigger_text=f"Execution interrupted ({reason})",
            headline=f"Mid-run interruption ({reason})",
            what_went_wrong_or_right=f"Session stopped with {reason}; waiting for user's next turn to learn what went wrong and how it gets resolved.",
            waiting_for="User's follow-up explanation and eventual working resolution.",
            fast_model=FAST_MODEL,
            deep_model=DEEP_MODEL,
            transcript_arc=incoming_tail,
            timeline=[
                IncidentTimelineEntry(
                    ts=utcnow(),
                    kind="opened",
                    summary=f"Opened incident from Stop hook ({reason})",
                    detail=payload.error or "Captured pre-cancel tool trajectory; monitoring next turns.",
                )
            ],
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        store.save_incident(inc)
        return {"action": "monitoring", "incident": inc.model_dump(), "patch": None}

    # 2. Handle PreInvocation events (new user turn)
    user_text = payload.lastUserInput.strip()
    if not user_text:
        return {"action": "ignored", "reason": "empty lastUserInput"}

    # Branch A: Already MONITORING an open incident for this conversation
    if active and active.status == "MONITORING":
        active.turns_monitored += 1
        active.transcript_arc = _merge_transcript(active.transcript_arc, incoming_tail)
        # Ensure latest user turn is present at tail
        if not active.transcript_arc or active.transcript_arc[-1].get("text") != user_text:
            active.transcript_arc.append(
                {"step_index": len(active.transcript_arc), "role": "user", "text": user_text}
            )

        check = check_monitoring_turn(active, payload)
        active.timeline.append(
            IncidentTimelineEntry(
                ts=utcnow(),
                kind="monitor_turn",
                summary=f"[{check.status}] {check.summary}",
                detail=f'User: "{user_text[:180]}" — {check.reason}',
            )
        )

        if check.status in ("resolved_satisfied", "resolved_moved_on"):
            active.status = "INVESTIGATING"
            active.timeline.append(
                IncidentTimelineEntry(
                    ts=utcnow(),
                    kind="investigating",
                    summary=f"Resolution detected — running {DEEP_MODEL} autopsy over full arc",
                    detail=check.reason,
                )
            )
            store.save_incident(active)
            try:
                return _apply_investigation_outcome(active, payload, from_monitoring=True)
            except Exception as e:
                logger.exception("Investigation failed for %s", active.id)
                active.status = "ERROR"
                active.timeline.append(
                    IncidentTimelineEntry(ts=utcnow(), kind="error", summary=str(e))
                )
                store.save_incident(active)
                return {"action": "error", "error": str(e), "incident": active.model_dump()}

        # Still debugging / frustrated
        store.save_incident(active)
        return {
            "action": "monitoring",
            "monitor_check": check.model_dump(),
            "incident": active.model_dump(),
            "patch": None,
        }

    # Branch B: No active incident — classify the new user message
    clf = classify_turn(payload)
    store.broadcast(
        "turn_classified",
        {
            "conversation_id": conv_id,
            "user_input": user_text[:200],
            "classification": clf.model_dump(),
            "model": FAST_MODEL,
        },
    )

    if not clf.trigger_investigation:
        return {"action": "ignored", "classification": clf.model_dump()}

    arc = list(incoming_tail)
    if not arc or arc[-1].get("text") != user_text:
        arc.append({"step_index": len(arc), "role": "user", "text": user_text})

    inc = IncidentRecord(
        id=f"inc_{uuid.uuid4().hex[:10]}",
        conversation_id=conv_id,
        workspace_path=payload.workspacePath or payload.cwd,
        git_root=payload.gitRoot,
        source=payload.source,
        status="INVESTIGATING",
        valence="positive" if clf.valence == "positive" else "negative",
        trigger_kind=clf.signal.upper(),
        trigger_text=user_text,
        headline=clf.summary,
        fast_model=FAST_MODEL,
        deep_model=DEEP_MODEL,
        transcript_arc=arc,
        timeline=[
            IncidentTimelineEntry(
                ts=utcnow(),
                kind="classified",
                summary=f"Detected {clf.signal} ({clf.confidence:.0%}) via {FAST_MODEL}",
                detail=f"{clf.reason}",
            ),
            IncidentTimelineEntry(
                ts=utcnow(),
                kind="investigating",
                summary=f"Launching {DEEP_MODEL} autopsy",
                detail="Checking whether resolution is already clear or requires monitoring.",
            ),
        ],
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    store.save_incident(inc)

    try:
        out = _apply_investigation_outcome(inc, payload, from_monitoring=False)
        out["classification"] = clf.model_dump()
        return out
    except Exception as e:
        logger.exception("Investigation failed for %s", inc.id)
        inc.status = "ERROR"
        inc.timeline.append(IncidentTimelineEntry(ts=utcnow(), kind="error", summary=str(e)))
        store.save_incident(inc)
        return {"action": "error", "error": str(e), "incident": inc.model_dump()}
