# Образ оркестратора: API и воркер запускаются из одного образа разными командами.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Сначала зависимости: слой кешируется, пока не менялся requirements.txt.
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# procps нужен healthcheck'у воркера в docker-compose.yml: он проверяет,
# что процесс `orchestrator.worker` жив (pgrep).
RUN apt-get update \
    && apt-get install -y --no-install-recommends procps \
    && rm -rf /var/lib/apt/lists/*

COPY orchestrator ./orchestrator
COPY migrations ./migrations
COPY alembic.ini ./
COPY infra/orchestrator/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

EXPOSE 8000
ENTRYPOINT ["/entrypoint.sh"]
