from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from app.config import DB_PATH
from app.models import IncidentRecord, IncidentTimelineEntry, PatchRecord


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class HindsightStore:
    def __init__(self, db_path: Path = DB_PATH) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._subscribers: set[asyncio.Queue[str]] = set()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._init_db()

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS incidents (
                    id TEXT PRIMARY KEY,
                    conversation_id TEXT NOT NULL,
                    workspace_path TEXT NOT NULL,
                    git_root TEXT NOT NULL,
                    source TEXT NOT NULL,
                    status TEXT NOT NULL,
                    valence TEXT NOT NULL,
                    data_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_incidents_conv ON incidents(conversation_id, updated_at);
                CREATE TABLE IF NOT EXISTS patches (
                    id TEXT PRIMARY KEY,
                    incident_id TEXT NOT NULL,
                    conversation_id TEXT NOT NULL,
                    workspace_path TEXT NOT NULL,
                    status TEXT NOT NULL,
                    data_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_patches_conv ON patches(conversation_id, status);
                CREATE TABLE IF NOT EXISTS sim_sessions (
                    conversation_id TEXT PRIMARY KEY,
                    data_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )

    def broadcast(self, event_type: str, payload: dict[str, Any]) -> None:
        msg = json.dumps({"type": event_type, "ts": utcnow(), "data": payload})
        if self._loop and not self._loop.is_closed():
            for q in list(self._subscribers):
                try:
                    self._loop.call_soon_threadsafe(q.put_nowait, msg)
                except Exception:
                    pass

    def subscribe(self) -> asyncio.Queue[str]:
        q: asyncio.Queue[str] = asyncio.Queue(maxsize=100)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[str]) -> None:
        self._subscribers.discard(q)

    def save_incident(self, inc: IncidentRecord) -> None:
        inc.updated_at = utcnow()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO incidents (id, conversation_id, workspace_path, git_root, source, status, valence, data_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    status=excluded.status,
                    valence=excluded.valence,
                    data_json=excluded.data_json,
                    updated_at=excluded.updated_at
                """,
                (
                    inc.id,
                    inc.conversation_id,
                    inc.workspace_path,
                    inc.git_root,
                    inc.source,
                    inc.status,
                    inc.valence,
                    inc.model_dump_json(),
                    inc.created_at,
                    inc.updated_at,
                ),
            )
        self.broadcast("incident_updated", inc.model_dump())

    def get_incident(self, incident_id: str) -> Optional[IncidentRecord]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT data_json FROM incidents WHERE id = ?", (incident_id,)).fetchone()
            return IncidentRecord.model_validate_json(row["data_json"]) if row else None

    def get_active_incident(self, conversation_id: str) -> Optional[IncidentRecord]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT data_json FROM incidents
                WHERE conversation_id = ? AND status IN ('MONITORING', 'AWAITING_TURN_END', 'INVESTIGATING')
                ORDER BY updated_at DESC LIMIT 1
                """,
                (conversation_id,),
            ).fetchone()
            return IncidentRecord.model_validate_json(row["data_json"]) if row else None

    def list_incidents(self, limit: int = 50) -> list[IncidentRecord]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT data_json FROM incidents ORDER BY updated_at DESC LIMIT ?", (limit,)
            ).fetchall()
            return [IncidentRecord.model_validate_json(r["data_json"]) for r in rows]

    def save_patch(self, patch: PatchRecord) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO patches (id, incident_id, conversation_id, workspace_path, status, data_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    status=excluded.status,
                    data_json=excluded.data_json
                """,
                (
                    patch.id,
                    patch.incident_id,
                    patch.conversation_id,
                    patch.workspace_path,
                    patch.status,
                    patch.model_dump_json(),
                    patch.created_at,
                ),
            )
        self.broadcast("patch_updated", patch.model_dump())

    def get_patch(self, patch_id: str) -> Optional[PatchRecord]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT data_json FROM patches WHERE id = ?", (patch_id,)).fetchone()
            return PatchRecord.model_validate_json(row["data_json"]) if row else None

    def list_patches(
        self,
        conversation_id: Optional[str] = None,
        workspace_path: Optional[str] = None,
        status: Optional[str] = "PENDING",
    ) -> list[PatchRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if conversation_id:
            clauses.append("conversation_id = ?")
            params.append(conversation_id)
        if workspace_path:
            clauses.append("workspace_path = ?")
            params.append(workspace_path)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"SELECT data_json FROM patches {where} ORDER BY created_at ASC", params
            ).fetchall()
            return [PatchRecord.model_validate_json(r["data_json"]) for r in rows]

    def ack_patch(self, patch_id: str, new_status: str = "APPLIED") -> Optional[PatchRecord]:
        patch = self.get_patch(patch_id)
        if not patch:
            return None
        patch.status = new_status  # type: ignore[assignment]
        if new_status == "APPLIED":
            patch.applied_at = utcnow()
        self.save_patch(patch)
        inc = self.get_incident(patch.incident_id)
        if inc and new_status == "APPLIED":
            inc.status = "APPLIED"
            inc.timeline.append(
                IncidentTimelineEntry(
                    ts=utcnow(),
                    kind="applied",
                    summary=f"Applied patch to {patch.target_path}",
                )
            )
            self.save_incident(inc)
        return patch

    def get_sim_session(self, conversation_id: str) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT data_json FROM sim_sessions WHERE conversation_id = ?", (conversation_id,)
            ).fetchone()
            if row:
                return json.loads(row["data_json"])
            return {"transcript": [], "instruction_files": {}, "step": 0}

    def save_sim_session(self, conversation_id: str, data: dict[str, Any]) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO sim_sessions (conversation_id, data_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(conversation_id) DO UPDATE SET
                    data_json=excluded.data_json,
                    updated_at=excluded.updated_at
                """,
                (conversation_id, json.dumps(data), utcnow()),
            )

    def clear_sim_session(self, conversation_id: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM sim_sessions WHERE conversation_id = ?", (conversation_id,))

    def stats(self) -> dict[str, int]:
        incidents = self.list_incidents(limit=500)
        return {
            "total": len(incidents),
            "monitoring": sum(1 for i in incidents if i.status == "MONITORING"),
            "investigating": sum(1 for i in incidents if i.status == "INVESTIGATING"),
            "patched": sum(1 for i in incidents if i.status in ("PATCHED", "APPLIED")),
            "no_change": sum(1 for i in incidents if i.status == "NO_CHANGE"),
            "positive": sum(1 for i in incidents if i.valence == "positive"),
            "negative": sum(1 for i in incidents if i.valence == "negative"),
        }


store = HindsightStore()
