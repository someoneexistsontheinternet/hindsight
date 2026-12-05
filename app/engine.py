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
    LocalInvestigationReport,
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


def _apply_cloud_investigation(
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


def record_local_report(incident_id: str, report: LocalInvestigationReport) -> dict[str, Any]:
    """Record the outcome of a local `agy -p` investigation back onto Cloud Run."""
    inc = store.get_incident(incident_id)
    if not inc:
        return {"error": "Incident not found"}

    if report.headline:
        inc.headline = report.headline
    if report.what_went_wrong_or_right:
        inc.what_went_wrong_or_right = report.what_went_wrong_or_right
    if report.root_cause:
        inc.root_cause = report.root_cause
    if report.change_summary:
        inc.change_summary = report.change_summary
    inc.deep_model = "agy-cli (local)"

    if report.status == "ERROR":
        inc.status = "ERROR"
        inc.timeline.append(
            IncidentTimelineEntry(
                ts=utcnow(),
                kind="error",
                summary="Local agy investigator failed",
                detail=report.error or report.agy_response[:300],
            )
        )
        store.save_incident(inc)
        return {"incident": inc.model_dump(), "patches": []}

    if report.status == "NO_CHANGE" or not report.edits:
        inc.status = "NO_CHANGE"
        inc.timeline.append(
            IncidentTimelineEntry(
                ts=utcnow(),
                kind="no_change",
                summary=report.change_summary or "Local agy investigator made no memory edits",
                detail=report.agy_response[:400],
            )
        )
        store.save_incident(inc)
        return {"incident": inc.model_dump(), "patches": []}

    patches: list[dict[str, Any]] = []
    paths: list[str] = []
    scopes: list[str] = []
    for edit in report.edits:
        diff = _make_diff(edit.target_path, edit.before_content, edit.after_content)
        patch = PatchRecord(
            id=f"pat_{uuid.uuid4().hex[:10]}",
            incident_id=inc.id,
            conversation_id=inc.conversation_id,
            workspace_path=inc.workspace_path,
            target_scope=edit.target_scope,
            target_path=edit.target_path,
            before_content=edit.before_content,
            after_content=edit.after_content,
            unified_diff=diff,
            change_summary=report.change_summary or report.headline or f"Updated {edit.target_path}",
            status="APPLIED",
            created_at=utcnow(),
            applied_at=utcnow(),
        )
        store.save_patch(patch)
        patches.append(patch.model_dump())
        paths.append(edit.target_path)
        scopes.append(edit.target_scope)

    inc.status = "APPLIED"
    inc.patch_id = patches[0]["id"]
    inc.target_path = ", ".join(paths)
    inc.target_scope = ", ".join(dict.fromkeys(scopes))
    inc.target_rationale = (
        f"Edited directly by local agy investigator (conv {report.agy_conversation_id[:8]})"
        if report.agy_conversation_id
        else "Edited directly by local agy investigator"
    )
    inc.timeline.append(
        IncidentTimelineEntry(
            ts=utcnow(),
            kind="applied",
            summary=f"Local agy updated {', '.join(paths)}",
            detail=report.change_summary or report.agy_response[:400],
        )
    )
    store.save_incident(inc)
    return {"incident": inc.model_dump(), "patches": patches}


def process_hook_event(payload: HookEventPayload) -> dict[str, Any]:
    """Core state machine entry point."""
    conv_id = payload.conversationId
    active = store.get_active_incident(conv_id)
    incoming_tail = [t.model_dump() for t in payload.transcriptTail]
    is_local_agy = payload.mode == "local_agy"

    # 1. Handle Stop events
    if payload.hookEventName == "Stop":
        reason = (payload.terminationReason or "").upper()

        # If we were waiting for the fix turn to finish executing, trigger local agy now!
        if active and active.status == "AWAITING_TURN_END" and reason == "NO_TOOL_CALL":
            active.transcript_arc = _merge_transcript(active.transcript_arc, incoming_tail)
            active.status = "INVESTIGATING"
            active.timeline.append(
                IncidentTimelineEntry(
                    ts=utcnow(),
                    kind="investigating",
                    summary="Fix turn finished — dispatching local agy investigator over full transcript",
                    detail="Main turn completed cleanly; agy -p will inspect full transcript and update memory files.",
                )
            )
            store.save_incident(active)
            if is_local_agy:
                return {"action": "investigate_local", "incident": active.model_dump(), "patch": None}
            return _apply_cloud_investigation(active, payload, from_monitoring=True)

        if reason not in ("USER_CANCELED", "ERROR", "MAX_INVOCATIONS"):
            return {"action": "ignored", "reason": f"normal stop ({reason})"}

        if active:
            active.transcript_arc = _merge_transcript(active.transcript_arc, incoming_tail)
            if active.status == "AWAITING_TURN_END":
                active.status = "MONITORING"
            active.timeline.append(
                IncidentTimelineEntry(
                    ts=utcnow(),
                    kind="stop_signal",
                    summary=f"Turn ended with {reason} while monitoring",
                    detail=payload.error or "User interrupted execution mid-run.",
                )
            )
            store.save_incident(active)
            return {"action": "monitoring", "incident": active.model_dump(), "patch": None}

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
            deep_model="agy-cli (local)" if is_local_agy else DEEP_MODEL,
            transcript_arc=incoming_tail,
            timeline=[
                IncidentTimelineEntry(
                    ts=utcnow(),
                    kind="opened",
                    summary=f"Opened incident from Stop hook ({reason})",
                    detail=payload.error or "Captured pre-cancel trajectory; monitoring next turns.",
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

    # If a previous turn was AWAITING_TURN_END and Stop never fired, evaluate whether it's still unresolved or ready now
    if active and active.status in ("MONITORING", "AWAITING_TURN_END"):
        active.turns_monitored += 1
        active.transcript_arc = _merge_transcript(active.transcript_arc, incoming_tail)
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

        # User just revealed the concrete fix/preference (agent is about to execute it on this turn)
        if check.status == "fix_directed_pending_verification":
            if is_local_agy:
                active.status = "AWAITING_TURN_END"
                active.waiting_for = "Waiting for current turn to finish applying the user's fix before running agy investigator."
                store.save_incident(active)
                return {
                    "action": "awaiting_turn_end",
                    "monitor_check": check.model_dump(),
                    "incident": active.model_dump(),
                    "patch": None,
                }
            # In simulator/cloud mode, proceed to investigate immediately
            active.status = "INVESTIGATING"
            store.save_incident(active)
            return _apply_cloud_investigation(active, payload, from_monitoring=True)

        # User confirmed satisfaction or moved on cleanly -> investigate full arc right now!
        if check.status in ("resolved_satisfied", "resolved_moved_on"):
            active.status = "INVESTIGATING"
            active.timeline.append(
                IncidentTimelineEntry(
                    ts=utcnow(),
                    kind="investigating",
                    summary=(
                        "Resolution detected — dispatching local agy investigator over full arc"
                        if is_local_agy
                        else f"Resolution detected — running {DEEP_MODEL} autopsy over full arc"
                    ),
                    detail=check.reason,
                )
            )
            store.save_incident(active)
            if is_local_agy:
                return {
                    "action": "investigate_local",
                    "monitor_check": check.model_dump(),
                    "incident": active.model_dump(),
                    "patch": None,
                }
            try:
                return _apply_cloud_investigation(active, payload, from_monitoring=True)
            except Exception as e:
                logger.exception("Investigation failed for %s", active.id)
                active.status = "ERROR"
                active.timeline.append(IncidentTimelineEntry(ts=utcnow(), kind="error", summary=str(e)))
                store.save_incident(active)
                return {"action": "error", "error": str(e), "incident": active.model_dump()}

        # Still frustrated / debugging
        active.status = "MONITORING"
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
        status="MONITORING" if not clf.resolution_present else "INVESTIGATING",
        valence="positive" if clf.valence == "positive" else "negative",
        trigger_kind=clf.signal.upper(),
        trigger_text=user_text,
        headline=clf.summary,
        what_went_wrong_or_right=clf.reason,
        waiting_for=clf.waiting_for or "User to reveal preferred fix or confirm resolution.",
        fast_model=FAST_MODEL,
        deep_model="agy-cli (local)" if is_local_agy else DEEP_MODEL,
        transcript_arc=arc,
        timeline=[
            IncidentTimelineEntry(
                ts=utcnow(),
                kind="classified",
                summary=f"Detected {clf.signal} ({clf.confidence:.0%}, resolution_present={clf.resolution_present}) via {FAST_MODEL}",
                detail=clf.reason,
            )
        ],
        created_at=utcnow(),
        updated_at=utcnow(),
    )

    # Unresolved frustration/rant -> stay in MONITORING without running investigator yet!
    if not clf.resolution_present:
        inc.status = "MONITORING"
        inc.timeline.append(
            IncidentTimelineEntry(
                ts=utcnow(),
                kind="monitoring",
                summary="No resolution stated yet — monitoring subsequent turns",
                detail=f"Waiting for: {inc.waiting_for}",
            )
        )
        store.save_incident(inc)
        return {
            "action": "monitoring",
            "classification": clf.model_dump(),
            "incident": inc.model_dump(),
            "patch": None,
        }

    # Resolution IS present
    if is_local_agy:
        if clf.valence == "positive":
            # Positive praise: pattern already happened, run agy investigator immediately
            inc.status = "INVESTIGATING"
            inc.timeline.append(
                IncidentTimelineEntry(
                    ts=utcnow(),
                    kind="investigating",
                    summary="Positive pattern detected — dispatching local agy investigator",
                    detail=clf.reason,
                )
            )
            store.save_incident(inc)
            return {
                "action": "investigate_local",
                "classification": clf.model_dump(),
                "incident": inc.model_dump(),
                "patch": None,
            }
        # Negative correction with fix stated: wait for this turn's Stop so agy finishes executing the fix first
        inc.status = "AWAITING_TURN_END"
        inc.waiting_for = "Waiting for current turn to finish applying the correction before launching agy investigator."
        inc.timeline.append(
            IncidentTimelineEntry(
                ts=utcnow(),
                kind="awaiting_turn_end",
                summary="Fix stated in prompt — waiting for turn Stop before running local agy investigator",
                detail=clf.reason,
            )
        )
        store.save_incident(inc)
        return {
            "action": "awaiting_turn_end",
            "classification": clf.model_dump(),
            "incident": inc.model_dump(),
            "patch": None,
        }

    # Cloud / simulator mode: run Vertex AI Gemini 4 Neon directly
    inc.timeline.append(
        IncidentTimelineEntry(
            ts=utcnow(),
            kind="investigating",
            summary=f"Launching {DEEP_MODEL} autopsy",
            detail="Synthesizing memory edit from transcript and repo context.",
        )
    )
    store.save_incident(inc)
    try:
        out = _apply_cloud_investigation(inc, payload, from_monitoring=False)
        out["classification"] = clf.model_dump()
        return out
    except Exception as e:
        logger.exception("Investigation failed for %s", inc.id)
        inc.status = "ERROR"
        inc.timeline.append(IncidentTimelineEntry(ts=utcnow(), kind="error", summary=str(e)))
        store.save_incident(inc)
        return {"action": "error", "error": str(e), "incident": inc.model_dump()}
