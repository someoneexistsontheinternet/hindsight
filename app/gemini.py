from __future__ import annotations

import json
import logging
import time
from typing import Any, TypeVar

from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import BaseModel

from app.config import DEEP_MODEL, FAST_MODEL, GCP_LOCATION, GCP_PROJECT, MAX_FILE_BYTES
from app.models import (
    HookEventPayload,
    IncidentRecord,
    InstructionFile,
    InvestigationResult,
    MonitoringCheck,
    TurnClassification,
)

logger = logging.getLogger("hindsight.gemini")

T = TypeVar("T", bound=BaseModel)

FAST_FALLBACKS = ["gemini-3-flash-preview"]
DEEP_FALLBACKS = ["gemini-4-carbon", "gemini-3-flash-preview"]

_client: genai.Client | None = None
_cooldown_until: dict[str, float] = {}


def get_client() -> genai.Client:
    global _client
    if _client is None:
        _client = genai.Client(
            vertexai=True,
            project=GCP_PROJECT,
            location=GCP_LOCATION,
        )
    return _client


def _generate_structured(
    model: str,
    prompt: str,
    schema: type[T],
    temperature: float,
    fallbacks: list[str],
) -> tuple[T, str]:
    """Call Vertex AI Gemini with fast 429 cooldown failover."""
    models_to_try = [model] + [m for m in fallbacks if m != model]
    now = time.monotonic()
    # Deprioritize models currently in a short 429 cooldown so judges never wait on repeated 429s
    active = [m for m in models_to_try if _cooldown_until.get(m, 0) <= now]
    cooled = [m for m in models_to_try if _cooldown_until.get(m, 0) > now]
    ordered = active + cooled

    last_err: Exception | None = None
    for idx, m in enumerate(ordered):
        delays = [0.35] if idx == 0 else []
        for attempt in range(len(delays) + 1):
            try:
                resp = get_client().models.generate_content(
                    model=m,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=schema,
                        temperature=temperature,
                    ),
                )
                return schema.model_validate_json(resp.text), m
            except genai_errors.APIError as e:
                last_err = e
                code = getattr(e, "code", None)
                if code in (429, 500, 503):
                    if attempt < len(delays):
                        wait = delays[attempt]
                        logger.warning("Vertex %s returned %s, retrying in %.2fs...", m, code, wait)
                        time.sleep(wait)
                        continue
                    _cooldown_until[m] = time.monotonic() + 30.0
                    logger.warning("Vertex %s hit %s (cooling 30s), failing over...", m, code)
                    break
                raise
    assert last_err is not None
    raise last_err


def _format_transcript(items: list[dict[str, Any]], max_chars: int = 18_000) -> str:
    lines: list[str] = []
    for it in items:
        step = it.get("step_index", "?")
        role = str(it.get("role", "unknown")).upper()
        tool = f" [{it['tool_name']}]" if it.get("tool_name") else ""
        err = f" [ERROR: {it['error']}]" if it.get("error") else ""
        text = str(it.get("text", "")).strip()
        if len(text) > 1500:
            text = text[:1500] + "... [truncated]"
        lines.append(f"[step {step}] {role}{tool}{err}: {text}")
    joined = "\n".join(lines)
    if len(joined) > max_chars:
        joined = "... [earlier turns omitted]\n" + joined[-max_chars:]
    return joined or "(no transcript available)"


def _format_instruction_files(files: list[InstructionFile]) -> str:
    if not files:
        return "(none found yet in workspace or ~/.gemini/config/)"
    chunks: list[str] = []
    for f in files:
        content = f.content.strip() if f.content else "(empty file)"
        if len(content) > 12_000:
            content = content[:12_000] + "\n... [truncated]"
        chunks.append(f"=== FILE: {f.path} (scope={f.scope}, bytes={len(f.content.encode('utf-8'))}) ===\n{content}")
    return "\n\n".join(chunks)


def classify_turn(payload: HookEventPayload) -> TurnClassification:
    """Fast pass (gemini-4-hydrogen): decide if the user's message warrants investigation."""
    recent = _format_transcript([t.model_dump() for t in payload.transcriptTail[-6:]], max_chars=4000)
    tool_err_note = ""
    if payload.toolErrors:
        tool_err_note = f"\nRecent consecutive tool errors: {json.dumps(payload.toolErrors[-4:])}"

    prompt = f"""You are Hindsight's fast turn classifier for a coding-agent CLI.
Analyze the user's latest message in context and decide whether it signals:
1. "frustrated" — anger, annoyance, exasperation, blaming the agent, repeated failure ("wtf", "why did you touch that", "still broken", "again??").
2. "corrective" — calm or direct correction of agent behavior, tooling, style, or constraints ("no, use uv run pytest not pytest", "never edit migrations/ directly", "don't do X, do Y").
3. "positive_praise" — notable, specific satisfaction or praise for an approach/pattern worth remembering ("damn that's super clean, keep doing it like that", "love how you structured that with stdlib only"). Do NOT trigger on generic polite "thanks" or "ok".
4. "casual_profanity_neutral" — casual swearing that is NOT angry at the agent and NOT praising a reusable pattern (e.g. "holy shit finally my internet came back", "damn it's late").
5. "neutral" — ordinary task request, question, or routine confirmation ("ok", "next add tests").

Set trigger_investigation=true ONLY for "frustrated", "corrective", or specific "positive_praise".
Set valence="negative" for frustrated/corrective, "positive" for positive_praise, "neutral" otherwise.
Set resolution_present=true ONLY if:
- This is "positive_praise" (what worked is already visible), OR
- The user ALREADY stated the concrete fix, alternative tool, or clear rule to follow (e.g., "never use conda, install and use uv instead" or "always run uv run pytest").
Set resolution_present=false if the user is merely complaining, ranting, or reporting that something is broken WITHOUT yet stating or confirming what should be done instead (e.g., "wtf conda sucks and always breaks", "this is still broken, figure out why"). When resolution_present=false, populate waiting_for with what resolution signal we should monitor for.

Recent context:
{recent}{tool_err_note}

Latest user message:
{payload.lastUserInput}
"""

    result, _used = _generate_structured(
        FAST_MODEL, prompt, TurnClassification, temperature=0.1, fallbacks=FAST_FALLBACKS
    )
    return result


def check_monitoring_turn(incident: IncidentRecord, payload: HookEventPayload) -> MonitoringCheck:
    """Fast pass (gemini-4-hydrogen): while MONITORING an open incident, check if resolved."""
    recent = _format_transcript(incident.transcript_arc[-10:], max_chars=6000)

    prompt = f"""You are Hindsight's incident monitor for a coding-agent CLI.
An open incident is currently being monitored to see when the problem gets resolved so we can learn from the full failure -> fix arc.

Open incident summary:
- Trigger ({incident.trigger_kind}): {incident.trigger_text}
- What went wrong: {incident.what_went_wrong_or_right or "(initial cancel / not yet diagnosed)"}
- Waiting for: {incident.waiting_for or "confirmation that the issue is fixed or user moves on cleanly"}

Recent conversation arc:
{recent}

Latest user message:
{payload.lastUserInput}

Classify the current state:
- "resolved_satisfied": User confirms the fix ALREADY worked, expresses relief/satisfaction, or accepts the completed solution ("nice works now", "perfect", "tests pass, great", "awesome").
- "resolved_moved_on": User clearly moved on to an unrelated new task without lingering complaints about the open issue.
- "fix_directed_pending_verification": User has NOW explicitly revealed/stated the concrete preferred fix, tool, or rule to resolve the open issue (e.g. "just delete conda and use uv instead", "use --pool=forks from now on") and the agent is about to execute it on this turn.
- "still_frustrated": User is still ranting, angry, hitting the same error, or complaining about the problem WITHOUT giving a concrete resolution yet.
- "debugging_in_progress": User is actively giving logs or exploratory hints to keep investigating, without a confirmed fix yet.
"""

    result, _used = _generate_structured(
        FAST_MODEL, prompt, MonitoringCheck, temperature=0.1, fallbacks=FAST_FALLBACKS
    )
    return result


def investigate_incident(
    incident: IncidentRecord,
    payload: HookEventPayload,
    from_monitoring: bool = False,
    investigation_mode: str = "standard",
) -> InvestigationResult:
    """Deep pass (gemini-4-neon): autopsy the full context and curate hindsight.md / global AGENTS.md."""
    transcript_text = _format_transcript(incident.transcript_arc, max_chars=24_000)
    files_text = _format_instruction_files(payload.instructionFiles)
    manifests_text = ", ".join(payload.manifests) if payload.manifests else "(unknown)"
    diff_text = payload.gitDiff[:6000] if payload.gitDiff else "(no git diff captured)"

    if investigation_mode == "compaction_321":
        mode_note = (
            "COMPACTION 3/2/1 REFLECTION: Review the compacted stretch using the 3/2/1 framework: "
            "(3) three things the agent did well, (2) two things that didn't go as expected, "
            "(1) ONE concrete thing to improve/do moving forward. Summarize the 3/2/1 briefly in root_cause, "
            "and save ONLY that 1 actionable improvement into the target memory file."
        )
    elif investigation_mode == "idle_unresolved_or_resolve":
        mode_note = (
            "IDLE TIMEOUT WITH OPEN INCIDENT: The conversation went idle. Check the full transcript: "
            "if a resolution emerged in later turns, graduate the rule into Project Learnings / User Profile; "
            "if STILL unresolved, record what the user heavily disliked under '## Unresolved User Frustrations' "
            "(project) or '## Open Questions About User' (global) so future sessions avoid repeating it."
        )
    elif investigation_mode == "idle_profile":
        mode_note = (
            "IDLE PREFERENCE PROFILING: Infer durable user preferences (global ~/.gemini/config/AGENTS.md) "
            "or project learnings (.agents/rules/hindsight.md) from this conversation. Return NO_CHANGE if routine."
        )
    elif from_monitoring:
        mode_note = (
            "This incident was MONITORED across multiple turns and now appears resolved. "
            "Synthesize the FULL failure -> debugging -> working resolution arc into Project Learnings / User Profile."
        )
    else:
        mode_note = (
            "This incident was JUST triggered. If a concrete resolution/rule is already stated (or positive praise), "
            "return APPLY_EDIT. If unresolved, return MONITOR."
        )

    prompt = f"""You are Hindsight, a deep engineering autopsy and memory curator powered by Gemini 4.
Your job is to investigate why a user became frustrated, corrected the coding agent, aborted mid-run, OR expressed strong satisfaction with an approach, and—when a durable lesson is confirmed—curate rich, evidence-backed Markdown directly into the right instruction file (`AGENTS.md`, `GEMINI.md`, `.agents/rules/<slug>.md`, or `~/.gemini/config/AGENTS.md`).

=== MODE ===
{mode_note}

=== WORKSPACE & ENVIRONMENT ===
- conversation_id: {incident.conversation_id}
- git_root: {payload.gitRoot or "(none)"}
- cwd: {payload.cwd or payload.workspacePath or "(unknown)"}
- top-level manifests: {manifests_text}
- trigger: {incident.trigger_kind} ({incident.valence}) -> {incident.trigger_text}
- recent tool errors: {json.dumps(payload.toolErrors[-6:]) if payload.toolErrors else "none"}

=== GIT DIFF ===
{diff_text}

=== TRANSCRIPT EVIDENCE ===
{transcript_text}

=== EXISTING INSTRUCTION FILES (SINGLE SOURCE OF TRUTH) ===
{files_text}

=== TARGET FILE SELECTION RULES ("THE RIGHT PLACE") ===
Choose target_scope and target_path carefully:
1. "user" -> "~/.gemini/config/AGENTS.md": Cross-project user profile, personal habits, global tooling mandates, open questions about the user.
   Use two top-level sections: `## Open Questions About User` and `## User Profile`.
2. "rule" -> ".agents/rules/hindsight.md" (local, git-excluded per-project memory — start with YAML frontmatter `trigger: always_on` and `description`): Project-specific frustrations, quirks, commands, and learnings (do NOT modify committed repo `AGENTS.md`).
   Use two top-level sections: `## Unresolved User Frustrations` and `## Project Learnings`.

=== MARKDOWN CURATION & DETAIL REQUIREMENTS (CRITICAL) ===
When decision == "APPLY_EDIT":
- The target Markdown file itself is the SINGLE SOURCE OF TRUTH. Preserve ALL existing human-written sections and prior rules intact (never delete unrelated content, never add HTML comments or robotic boilerplate).
- Organize rules hierarchically by importance (most critical / repeatedly hit rules near the top):
  ### <Main Rule Title>
  - <Detailed rule / aspect — write 3 to 5+ substantive sentences explaining the exact technical mechanism, codebase or workflow context, why the pitfall occurs or why the praised approach succeeds, and any relevant boundaries or caveats.>
    - **Evidence & incident context:** Write 3 to 5+ substantive sentences grounded in this exact conversation (`{incident.conversation_id[:8]}`): what the user was trying to accomplish, what specific commands/files/actions the agent took, how the user reacted (frustration, Ctrl-C abort, explicit correction, multi-turn debugging struggle, or genuine praise), what failed along the way, and what specifically resolved or validated it.
    - **Examples & operational guidance:** Write 3 to 5+ substantive sentences with concrete commands, file paths, patterns, or Do vs. Don't contrasts pulled directly from the session so a future agent can follow the rule immediately without guessing.
- If a Main Rule covering the same topic ALREADY exists in the target file, MERGE and enrich that existing Main Rule (adding a new detail bullet or expanding/refining an existing one, and moving the Main Rule higher if it's recurring/critical) rather than creating a duplicate heading.
- Return the COMPLETE updated Markdown file content in `updated_content` (only when decision == "APPLY_EDIT"; leave `updated_content` empty for MONITOR or NO_CHANGE).
"""

    result, _used = _generate_structured(
        DEEP_MODEL, prompt, InvestigationResult, temperature=0.2, fallbacks=DEEP_FALLBACKS
    )
    return result
