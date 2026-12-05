FROM python:3.12-slim

WORKDIR /srv

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

COPY pyproject.toml ./
RUN uv pip install --system --no-cache \
    "fastapi>=0.115.0" \
    "uvicorn[standard]>=0.32.0" \
    "google-genai>=1.0.0" \
    "pydantic>=2.9.0"

COPY app ./app
COPY plugin ./plugin

ENV PYTHONUNBUFFERED=1 \
    PORT=8080 \
    HINDSIGHT_DB_PATH=/tmp/hindsight.db

EXPOSE 8080

CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8080}"]
