import os
from pathlib import Path

GCP_PROJECT = os.environ.get("GOOGLE_CLOUD_PROJECT", "gdp-event-kyuq6v")
GCP_LOCATION = os.environ.get("GOOGLE_CLOUD_LOCATION", "global")

FAST_MODEL = os.environ.get("HINDSIGHT_FAST_MODEL", "gemini-4-hydrogen")
DEEP_MODEL = os.environ.get("HINDSIGHT_DEEP_MODEL", "gemini-4-neon")

DB_PATH = Path(os.environ.get("HINDSIGHT_DB_PATH", "/tmp/hindsight.db"))
MAX_FILE_BYTES = 24_000  # Antigravity per-rule-file cap
DEFAULT_MONITOR_CHECK_INTERVAL = int(os.environ.get("HINDSIGHT_MONITOR_CHECK_INTERVAL", "5"))
