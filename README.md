# Hindsight

**Self-healing, evidence-backed `AGENTS.md` memory for Antigravity (`agy` CLI & App), powered by Vertex AI Gemini 4 on Cloud Run.**

Antigravity does not carry automatic cross-session memory—it relies on `AGENTS.md` / `GEMINI.md` / `.agents/rules/*.md` and a manual `/learn` command. When an agent makes a frustrating mistake, developers rarely stop mid-debugging to write a rule, so the same mistake repeats next session.

**Hindsight** closes that loop automatically:

1. **Detects friction & delight via native Antigravity hooks (`hooks.json`):**
   - `PreInvocation`: fast `gemini-4-hydrogen` pass catches user frustration, direct corrections, or strong praise—while ignoring casual profanity and normal chatter.
   - `Stop`: catches mid-run aborts (`USER_CANCELED`) and execution errors.
   - `PostToolUse`: tracks consecutive tool errors locally in a 0ms ring buffer.
2. **Monitors unresolved incidents until fixed:**
   - If the fix/rule is already stated (or the user praised a pattern), `gemini-4-neon` curates an update immediately.
   - If the user is frustrated or canceled mid-run with no working fix yet, Hindsight enters **`MONITORING`** mode and watches subsequent turns until the user confirms satisfaction or moves on cleanly, then autopsies the **full failure → debug → working fix arc**.
3. **Curates rich, evidence-backed Markdown directly in the right file:**
   - `AGENTS.md` (or existing `GEMINI.md`, `<subdir>/AGENTS.md`, `.agents/rules/<topic>.md`, or `~/.gemini/config/AGENTS.md` for global user preferences) is the single source of truth—preserving hand-written edits and merging into existing rules ordered by importance.
   - Each detail includes substantive context, concrete chat/behavior evidence, why to avoid or repeat the pattern, and concrete examples.

## Quickstart

### 1. Run Locally (against Vertex AI)
```bash
uv sync
GOOGLE_CLOUD_PROJECT=gdp-event-kyuq6v uv run uvicorn app.main:app --reload --port 8080
```

### 2. Deploy to Cloud Run
```bash
gcloud run deploy hindsight \
  --source . \
  --region asia-southeast1 \
  --allow-unauthenticated \
  --set-env-vars GOOGLE_CLOUD_PROJECT=gdp-event-kyuq6v,GOOGLE_CLOUD_LOCATION=global
```

### 3. Install into Antigravity CLI / App
```bash
curl -fsSL <YOUR_CLOUD_RUN_URL>/install.sh | bash
```

## License
MIT
