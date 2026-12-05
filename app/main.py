from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, StreamingResponse

from app.config import DEEP_MODEL, FAST_MODEL, GCP_LOCATION, GCP_PROJECT
from app.engine import process_hook_event, record_local_report
from app.models import (
    DemoStepRequest,
    HookEventPayload,
    InstructionFile,
    LocalInvestigationReport,
    TranscriptItem,
)
from app.sandbox import get_or_create_sandbox, handle_sandbox_action, handle_sandbox_chat
from app.simulator import SCENARIOS
from app.store import store
from pydantic import BaseModel

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("hindsight.api")

ROOT_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = Path(__file__).resolve().parent / "static"
PLUGIN_DIR = ROOT_DIR / "plugin"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    store.bind_loop(asyncio.get_running_loop())
    logger.info(
        "Hindsight started (project=%s, location=%s, fast=%s, deep=%s)",
        GCP_PROJECT,
        GCP_LOCATION,
        FAST_MODEL,
        DEEP_MODEL,
    )
    yield


app = FastAPI(title="Hindsight", version="0.1.0", lifespan=lifespan)


@app.get("/", response_class=HTMLResponse)
async def index():
    return (STATIC_DIR / "index.html").read_text(encoding="utf-8")


@app.get("/healthz")
async def healthz():
    return {
        "status": "ok",
        "project": GCP_PROJECT,
        "location": GCP_LOCATION,
        "fast_model": FAST_MODEL,
        "deep_model": DEEP_MODEL,
    }


@app.get("/api/stats")
async def api_stats():
    return {
        "stats": store.stats(),
        "models": {"fast": FAST_MODEL, "deep": DEEP_MODEL, "project": GCP_PROJECT},
    }


@app.post("/api/events")
async def ingest_event(
    payload: HookEventPayload,
    background_tasks: BackgroundTasks,
    sync: bool = Query(default=False),
):
    if sync:
        result = await asyncio.to_thread(process_hook_event, payload)
        return result
    background_tasks.add_task(process_hook_event, payload)
    return {"accepted": True, "conversationId": payload.conversationId, "hookEventName": payload.hookEventName}


@app.get("/api/events/stream")
async def stream_events(request: Request):
    q = store.subscribe()

    async def gen():
        try:
            yield 'data: {"type":"connected"}\n\n'
            while True:
                if await request.is_disconnected():
                    break
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=20.0)
                    yield f"data: {msg}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            store.unsubscribe(q)

    return StreamingResponse(gen(), media_type="text/event-stream")


@app.get("/api/incidents")
async def list_incidents(limit: int = Query(default=50, ge=1, le=200)):
    incidents = store.list_incidents(limit=limit)
    out = []
    for inc in incidents:
        d = inc.model_dump()
        if inc.patch_id:
            p = store.get_patch(inc.patch_id)
            if p:
                d["patch"] = p.model_dump()
        out.append(d)
    return {"incidents": out, "stats": store.stats()}


@app.get("/api/incidents/{incident_id}")
async def get_incident(incident_id: str):
    inc = store.get_incident(incident_id)
    if not inc:
        raise HTTPException(status_code=404, detail="Incident not found")
    d = inc.model_dump()
    if inc.patch_id:
        p = store.get_patch(inc.patch_id)
        if p:
            d["patch"] = p.model_dump()
    return d


@app.post("/api/incidents/{incident_id}/report")
async def report_local_investigation(incident_id: str, report: LocalInvestigationReport):
    res = record_local_report(incident_id, report)
    if "error" in res:
        raise HTTPException(status_code=404, detail=res["error"])
    return res


@app.get("/api/patches")
async def list_patches(
    conversation_id: Optional[str] = None,
    workspace_path: Optional[str] = None,
    status: Optional[str] = "PENDING",
):
    patches = store.list_patches(
        conversation_id=conversation_id,
        workspace_path=workspace_path,
        status=status if status != "ALL" else None,
    )
    return {"patches": [p.model_dump() for p in patches]}


@app.post("/api/patches/{patch_id}/ack")
async def ack_patch(patch_id: str, status: str = Query(default="APPLIED")):
    if status not in ("APPLIED", "DISMISSED"):
        raise HTTPException(status_code=400, detail="status must be APPLIED or DISMISSED")
    patch = store.ack_patch(patch_id, new_status=status)
    if not patch:
        raise HTTPException(status_code=404, detail="Patch not found")
    return {"patch": patch.model_dump()}


class SandboxChatRequest(BaseModel):
    sandboxId: str
    message: str


class SandboxActionRequest(BaseModel):
    sandboxId: str
    action: str


@app.get("/api/sandbox/state")
async def sandbox_state(sandbox_id: str = Query(...)):
    return {"state": get_or_create_sandbox(sandbox_id)}


@app.post("/api/sandbox/chat")
async def sandbox_chat(req: SandboxChatRequest):
    return await asyncio.to_thread(handle_sandbox_chat, req.sandboxId, req.message)


@app.post("/api/sandbox/action")
async def sandbox_action(req: SandboxActionRequest):
    return await asyncio.to_thread(handle_sandbox_action, req.sandboxId, req.action)


@app.get("/api/demo/scenarios")
async def demo_scenarios():
    return {"scenarios": SCENARIOS}


@app.post("/api/demo/reset")
async def demo_reset(conversation_id: str = Query(...)):
    store.clear_sim_session(conversation_id)
    return {"cleared": conversation_id}


@app.post("/api/demo/step")
async def demo_step(req: DemoStepRequest):
    sess = store.get_sim_session(req.conversationId)
    transcript: list[dict] = sess.get("transcript", [])
    files_map: dict[str, dict] = sess.get("instruction_files", {})
    step_num: int = sess.get("step", 0)

    for f in req.instructionFiles:
        if f.path not in files_map:
            files_map[f.path] = f.model_dump()

    if req.toolSummary:
        transcript.append(
            {"step_index": step_num, "role": "tool", "text": req.toolSummary, "tool_name": "run_command"}
        )
        step_num += 1
    if req.agentReply and req.hookEventName == "Stop":
        transcript.append({"step_index": step_num, "role": "model", "text": req.agentReply})
        step_num += 1
    if req.userMessage:
        transcript.append({"step_index": step_num, "role": "user", "text": req.userMessage})
        step_num += 1
    if req.agentReply and req.hookEventName != "Stop":
        transcript.append({"step_index": step_num, "role": "model", "text": req.agentReply})
        step_num += 1

    inst_files = [InstructionFile.model_validate(v) for v in files_map.values()]
    payload = HookEventPayload(
        hookEventName=req.hookEventName,
        conversationId=req.conversationId,
        workspacePath=req.workspacePath,
        gitRoot=req.gitRoot,
        cwd=req.cwd,
        lastUserInput=req.userMessage,
        terminationReason=req.terminationReason,
        checkpointContent=req.checkpointContent,
        monitorCheckInterval=req.monitorCheckInterval,
        transcriptTail=[TranscriptItem.model_validate(t) for t in transcript[-25:]],
        gitDiff=req.gitDiff,
        manifests=req.manifests,
        instructionFiles=inst_files,
        source="simulator",
    )

    result = await asyncio.to_thread(process_hook_event, payload)

    # If a patch was generated, update the simulator's virtual file state so follow-up turns see it!
    patch_dict = result.get("patch")
    if patch_dict:
        files_map[patch_dict["target_path"]] = {
            "path": patch_dict["target_path"],
            "scope": patch_dict["target_scope"],
            "content": patch_dict["after_content"],
        }

    store.save_sim_session(
        req.conversationId,
        {"transcript": transcript, "instruction_files": files_map, "step": step_num},
    )
    result["virtualFiles"] = files_map
    return result


ALLOWED_PLUGIN_FILES = {"plugin.json", "hooks.json", "run-hook.sh", "hook.py", "worker.py", "idle_watcher.py"}


@app.get("/plugin-files/{filename}")
async def plugin_file(filename: str):
    if filename not in ALLOWED_PLUGIN_FILES:
        raise HTTPException(status_code=404, detail="Unknown plugin file")
    path = PLUGIN_DIR / filename
    if not path.exists():
        raise HTTPException(status_code=404, detail="Plugin file missing")
    return FileResponse(path)


@app.get("/install.sh", response_class=PlainTextResponse)
async def install_script(request: Request):
    base_url = str(request.base_url).rstrip("/")
    # Cloud Run terminates TLS at the load balancer
    if request.headers.get("x-forwarded-proto") == "https" and base_url.startswith("http://"):
        base_url = "https://" + base_url[len("http://"):]

    script = f"""#!/usr/bin/env bash
set -euo pipefail

PLUGIN_DIR="$HOME/.gemini/config/plugins/hindsight"
mkdir -p "$PLUGIN_DIR"

echo "Installing Hindsight Antigravity plugin into $PLUGIN_DIR ..."
for f in plugin.json hooks.json run-hook.sh hook.py worker.py idle_watcher.py; do
  curl -fsSL "{base_url}/plugin-files/$f" -o "$PLUGIN_DIR/$f"
done
chmod +x "$PLUGIN_DIR/run-hook.sh" "$PLUGIN_DIR/hook.py" "$PLUGIN_DIR/worker.py" "$PLUGIN_DIR/idle_watcher.py"

cat > "$PLUGIN_DIR/config.json" <<'EOF'
{{
  "serverUrl": "{base_url}",
  "autoApply": true,
  "monitorCheckInterval": 5,
  "idleTimeoutSeconds": 600,
  "minIdleTurns": 3,
  "investigatorModel": "Gemini 4 Neon (Medium)"
}}
EOF

echo ""
echo "Installed Hindsight plugin!"
echo "  Plugin dir : $PLUGIN_DIR"
echo "  Backend URL: {base_url}"
echo "  Dashboard  : {base_url}"
echo ""
echo "Restart or open a new agy / Antigravity session — Hindsight hooks are now active."
"""
    return script
