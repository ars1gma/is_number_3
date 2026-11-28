FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    SIMULATOR_APP=simulators.airline:app SIMULATOR_PORT=8101
WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

RUN useradd --system --user-group simulator
COPY orchestrator/ ./orchestrator/
COPY simulators/ ./simulators/

USER simulator
CMD ["sh", "-c", "python -m alembic -c simulators/alembic.ini upgrade head && exec python -m uvicorn \"$SIMULATOR_APP\" --host 0.0.0.0 --port \"$SIMULATOR_PORT\""]
