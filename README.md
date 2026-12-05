# Hindsight

**Self-healing, evidence-backed agent memory for Antigravity (`agy` CLI & App), powered by Vertex AI Gemini 4 on Cloud Run.**

Antigravity has no automatic cross-session memory—it relies on `AGENTS.md` / `.agents/rules/*.md` and a manual `/learn` command. In practice, when an agent makes a frustrating mistake, developers rarely stop mid-debugging to write a rule, so the exact same mistake repeats in the next session.

**Hindsight** closes that loop automatically: it catches user frustration, calm corrections, mid-run cancellations, strong praise, idle sessions, and compactions—monitoring unresolved issues until they're actually fixed—and curates rich, evidence-backed Markdown directly into the right memory file without ever dirtying your git repository.

- **Live Cloud Run Dashboard & Interactive Simulator:** https://hindsight-483346454324.asia-southeast1.run.app
- **1-Line Plugin Install (Antigravity CLI & App):**
  ```bash
  curl -fsSL https://hindsight-483346454324.asia-southeast1.run.app/install.sh | bash
  ```

---

## How It Works

```text
Antigravity CLI / App (hooks.json, <30ms stdlib Python)
  ├── PreInvocation / Stop / PostToolUse / Idle Watcher (10 min) / Compaction (/compact & CHECKPOINT)
  ▼
Cloud Run Coordinator (Vertex AI · gemini-4-hydrogen)
  ├── Classifies frustration, calm corrections, strong praise (filters out casual profanity)
  ├── Manages MONITORING state (buffers turns, checks in every 5 turns or on idle timeout)
  ├── Streams live timelines & unified diffs to the WebUI over SSE
  ▼
Local Constrained Investigator (unmodified `agy -p` · Gemini 4 Neon)
  ├── Reads full `transcript.jsonl` + repo files with native Antigravity tools
  ├── Hard-locked by `PreToolUse` guard: reads allowed, writes ONLY to memory files, shell/source DENIED
  └── Reports unified diffs & summary back to Cloud Run
```

### Triggers & State Machine
1. **Reactive Friction, Calm Corrections & Praise (`PreInvocation` + `Stop`):**
   - `gemini-4-hydrogen` on Vertex AI classifies new user prompts—catching explicit anger, calm direct corrections (zero profanity required), and specific praise, while ignoring casual profanity (`"holy shit my wifi came back"`).
   - `Stop` hooks catch mid-run aborts (`USER_CANCELED`) and execution errors.
   - `PostToolUse` tracks consecutive tool errors in a 0ms local ring buffer.
2. **Every-5-Turns Monitoring & Per-Conversation Idle Timer (`plugin/idle_watcher.py`):**
   - If the user is upset or cancels mid-run **without** stating a fix yet, Hindsight enters `MONITORING` rather than hallucinating a premature rule.
   - Intermediate turns buffer silently (zero Vertex AI calls) and check in every **5 turns** (configurable via `monitorCheckInterval`).
   - If the conversation goes idle for **>10 minutes** (`idleTimeoutSeconds: 600`, overridable via `HINDSIGHT_IDLE_SECONDS`):
     - **With an open incident:** checks whether a fix appeared in later turns; if still unresolved, logs the dislike honestly under `## Unresolved User Frustrations` / `## Open Questions About User` so future sessions avoid repeating it without fabricating an unconfirmed alternative.
     - **Without an open incident** (after `>= 3` turns): runs a quiet preference profiling pass to infer user/project habits and consolidate open questions.
3. **Compaction 3/2/1 Reflection (`/compact` & `"type": "CHECKPOINT"`):**
   - Detects both automatic compaction checkpoints in `transcript.jsonl` and explicit `/compact` commands.
   - Evaluates the compacted stretch with a **3/2/1 reflection** (*3 things Antigravity did well, 2 things that didn't go as expected, 1 concrete thing to improve moving forward*) and persists **only that 1 improvement** into memory (plus graduates any answered open questions).

---

## Memory Segmentation (Zero Git Pollution)

Hindsight splits memory cleanly across two files, each with a staging area at the top and confirmed hierarchical knowledge below:

| Scope | Path | Git Behavior | Sections |
| :--- | :--- | :--- | :--- |
| **Per-Project** | `<git_root>/.agents/rules/hindsight.md` (`trigger: always_on`) | Auto-added to `.git/info/exclude` (`git status` stays clean; committed `AGENTS.md` is read-only) | `## Unresolved User Frustrations` → graduates to `## Project Learnings` |
| **Global User Profile** | `~/.gemini/config/AGENTS.md` | Always loaded across all repos | `## Open Questions About User` → graduates to `## User Profile` |

### Safety Guard (`PreToolUse`)
The child `agy -p` investigator runs with `HINDSIGHT_DISABLED=1` (prevents hook recursion) and `HINDSIGHT_WRITE_GUARD=1`:
- **Auto-approved:** read-only tools (`read_file`, `grep`, `list_dir`, etc.) and edits strictly to `<git_root>/.agents/rules/*.md` and `~/.gemini/config/(AGENTS.md|GEMINI.md|rules/*.md)`.
- **Hard-denied** (even under `--dangerously-skip-permissions`): `run_command`, arbitrary source files, committed repo `AGENTS.md`, and `~/.gemini/config/config.json`.

---

## Local Development & Deployment

### Run Backend Locally (against Vertex AI)
```bash
uv sync
GOOGLE_CLOUD_PROJECT=<your-gcp-project> GOOGLE_CLOUD_LOCATION=global \
  uv run uvicorn app.main:app --reload --port 8080
```

### Deploy to Cloud Run
```bash
gcloud run deploy hindsight \
  --source . \
  --region asia-southeast1 \
  --allow-unauthenticated \
  --max-instances 1 \
  --set-env-vars GOOGLE_CLOUD_PROJECT=<your-gcp-project>,GOOGLE_CLOUD_LOCATION=global
```

### Reproducible Conda-Only Demo Sandbox
To test the conda → `uv` closed-loop scenario locally without modifying your system Python or losing your existing `~/.gemini/config/AGENTS.md`:
```bash
./demo/setup.sh     # backs up ~/.gemini/config/AGENTS.md and creates isolated conda-only repos in /tmp/hindsight-demo
./demo/cleanup.sh   # restores ~/.gemini/config/AGENTS.md and removes /tmp/hindsight-demo
```

## License
MIT — see [LICENSE](./LICENSE).
