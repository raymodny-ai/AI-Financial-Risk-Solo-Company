# Stage 1: Build Vanilla Vite frontend
FROM public.ecr.aws/docker/library/node:22-alpine AS frontend-builder
WORKDIR /build
COPY frontend/package*.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

# Stage 2: Slim Python 3.12 runtime (supports x86_64 & arm64 NAS)
FROM public.ecr.aws/docker/library/python:3.12-slim AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=America/New_York \
    DATABASE_URL=sqlite:////data/risk_desk.db \
    USER_FEEDS_DIR=/data/user_feeds \
    BACKUPS_DIR=/data/backups \
    LOGS_DIR=/data/logs \
    API_HOST=0.0.0.0 \
    API_PORT=8080

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements-nas.txt ./
RUN pip install --no-cache-dir -r requirements-nas.txt

COPY main.py ./
COPY app/ ./app/
COPY --from=frontend-builder /build/dist ./frontend/dist

RUN mkdir -p /data/user_feeds /data/backups /data/logs

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=8s --start-period=15s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8080/api/v1/health || exit 1

# Single-worker constraint is mandatory for APScheduler & in-memory LLM concurrency limiting
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1"]
