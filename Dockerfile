# syntax=docker/dockerfile:1
# Unified container image for BOTH:
#   1) Google Cloud Run Service (FastAPI + single-file HTML dashboard on $PORT)
#   2) Google Cloud Run Jobs    (override args: python -m backend.cloud_job --task daily|monthly-cluster|auto-archive)

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8080 \
    APP_HOST=0.0.0.0 \
    STORAGE_BACKEND=gdrive \
    GDRIVE_TRANSPORT=sdk \
    GDRIVE_ROOT_FOLDER_NAME=orange-intel-hub-data

WORKDIR /app

# Minimal OS libs required by scientific wheels (numpy / scipy / umap / hdbscan / pyarrow / lxml)
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential \
        gcc \
        g++ \
        libgomp1 \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --upgrade pip && pip install --no-cache-dir -r requirements.txt

# Copy application source (zero local data/ or .env baked into image)
COPY backend/ ./backend/
COPY frontend/ ./frontend/
COPY config/ ./config/
COPY run.py ./

# Create non-root user for Cloud Run best practices
RUN useradd --create-home --shell /bin/bash appuser \
    && mkdir -p /app/data \
    && chown -R appuser:appuser /app

USER appuser

EXPOSE 8080

# Default entrypoint: Cloud Run Service (Uvicorn listening on 0.0.0.0:$PORT)
# Cloud Run Jobs override this via --command="python" --args="-m,backend.cloud_job,--task,daily"
CMD ["sh", "-c", "exec uvicorn backend.app:app --host 0.0.0.0 --port ${PORT:-8080} --proxy-headers --forwarded-allow-ips='*'"]
