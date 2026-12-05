from __future__ import annotations

from typing import Literal, Optional
from pydantic import BaseModel, Field


class TranscriptItem(BaseModel):
    step_index: int = 0
    role: str = "user"  # user | model | tool | system | checkpoint
    text: str = ""
    tool_name: Optional[str] = None
    error: Optional[str] = None
    created_at: Optional[str] = None


class InstructionFile(BaseModel):
    path: str  # e.g. ".agents/rules/hindsight.md", "AGENTS.md", "~/.gemini/config/AGENTS.md"
    scope: Literal["project", "subdir", "rule", "user"] = "rule"
    content: str = ""


class HookEventPayload(BaseModel):
    hookEventName: Literal["PreInvocation", "Stop", "IdleTimeout", "CompactionCheckpoint"]
    conversationId: str
    workspacePath: str = ""
    gitRoot: str = ""
    cwd: str = ""
    lastUserInput: str = ""
    terminationReason: str = ""
    error: str = ""
    checkpointContent: str = ""
    checkpointStepIdx: int = 0
    monitorCheckInterval: int = 5
    transcriptTail: list[TranscriptItem] = Field(default_factory=list)
    toolErrors: list[dict] = Field(default_factory=list)
    gitDiff: str = ""
    manifests: list[str] = Field(default_factory=list)
    instructionFiles: list[InstructionFile] = Field(default_factory=list)
    source: str = "agy-cli"  # agy-cli | antigravity-app | simulator
    mode: Literal["local_agy", "cloud_neon"] = "cloud_neon"


class TurnClassification(BaseModel):
    signal: Literal["frustrated", "corrective", "positive_praise", "neutral", "casual_profanity_neutral"]
    trigger_investigation: bool
    valence: Literal["negative", "positive", "neutral"]
    resolution_present: bool = False
    confidence: float = Field(ge=0.0, le=1.0)
    summary: str
    reason: str
    waiting_for: str = ""


class MonitoringCheck(BaseModel):
    status: Literal[
        "resolved_satisfied",
        "resolved_moved_on",
        "fix_directed_pending_verification",
        "still_frustrated",
        "debugging_in_progress",
    ]
    confidence: float = Field(ge=0.0, le=1.0)
    summary: str
    reason: str


class InvestigationResult(BaseModel):
    decision: Literal["APPLY_EDIT", "MONITOR", "NO_CHANGE"]
    valence: Literal["negative", "positive", "neutral"] = "negative"
    headline: str
    what_went_wrong_or_right: str
    root_cause: str = ""
    waiting_for: str = ""
    target_scope: Literal["project", "subdir", "rule", "user"] = "rule"
    target_path: str = ".agents/rules/hindsight.md"
    target_rationale: str = ""
    main_rule_title: str = ""
    change_summary: str = ""
    updated_content: str = ""


class IncidentTimelineEntry(BaseModel):
    ts: str
    kind: str
    summary: str
    detail: str = ""


class PatchRecord(BaseModel):
    id: str
    incident_id: str
    conversation_id: str
    workspace_path: str
    target_scope: str
    target_path: str
    before_content: str
    after_content: str
    unified_diff: str
    change_summary: str
    status: Literal["PENDING", "APPLIED", "DISMISSED"] = "PENDING"
    created_at: str
    applied_at: Optional[str] = None


class IncidentRecord(BaseModel):
    id: str
    conversation_id: str
    workspace_path: str
    git_root: str
    source: str
    status: Literal[
        "INVESTIGATING",
        "MONITORING",
        "AWAITING_TURN_END",
        "PATCHED",
        "APPLIED",
        "NO_CHANGE",
        "ERROR",
    ]
    valence: Literal["negative", "positive", "neutral"] = "negative"
    trigger_kind: str
    trigger_text: str
    headline: str = ""
    what_went_wrong_or_right: str = ""
    root_cause: str = ""
    waiting_for: str = ""
    target_path: str = ""
    target_scope: str = ""
    target_rationale: str = ""
    change_summary: str = ""
    fast_model: str = ""
    deep_model: str = ""
    turns_monitored: int = 0
    transcript_arc: list[dict] = Field(default_factory=list)
    timeline: list[IncidentTimelineEntry] = Field(default_factory=list)
    patch_id: Optional[str] = None
    created_at: str
    updated_at: str


class LocalFileEdit(BaseModel):
    target_scope: str = "rule"
    target_path: str
    before_content: str = ""
    after_content: str = ""


class LocalInvestigationReport(BaseModel):
    status: Literal["APPLIED", "NO_CHANGE", "ERROR"] = "APPLIED"
    headline: str = ""
    what_went_wrong_or_right: str = ""
    root_cause: str = ""
    change_summary: str = ""
    agy_conversation_id: str = ""
    agy_response: str = ""
    edits: list[LocalFileEdit] = Field(default_factory=list)
    error: str = ""


class DemoStepRequest(BaseModel):
    conversationId: str
    userMessage: str = ""
    agentReply: str = ""
    toolSummary: str = ""
    hookEventName: Literal["PreInvocation", "Stop", "IdleTimeout", "CompactionCheckpoint"] = "PreInvocation"
    terminationReason: str = ""
    checkpointContent: str = ""
    monitorCheckInterval: int = 1
    gitDiff: str = ""
    workspacePath: str = "/demo/payments-api"
    gitRoot: str = "/demo/payments-api"
    cwd: str = "/demo/payments-api"
    manifests: list[str] = Field(default_factory=lambda: ["pyproject.toml", "uv.lock", "Dockerfile"])
    instructionFiles: list[InstructionFile] = Field(default_factory=list)
