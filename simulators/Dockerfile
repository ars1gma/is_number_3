FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

RUN useradd --system --user-group simulator
COPY orchestrator/ ./orchestrator/
COPY simulators/ ./simulators/
COPY infra/simulators/start-all.sh /start-all.sh

# Контейнер работает не от root: код должен быть доступен на чтение независимо
# от прав файлов в рабочей копии (иначе COPY сохранит режим 600 и старт упадёт).
RUN chmod -R a+rX /app && chmod +x /start-all.sh

USER simulator
# Один имитатор на контейнер. `PORT` (Railway и подобные хостинги) важнее
# `SIMULATOR_PORT`: платформа сама назначает публичный порт. Внутри Compose и по
# приватной сети порт остаётся `SIMULATOR_PORT` (8101…8104).
CMD ["sh", "-c", "python -m alembic -c simulators/alembic.ini upgrade head && exec python -m uvicorn \"$SIMULATOR_APP\" --host 0.0.0.0 --port \"${PORT:-$SIMULATOR_PORT}\""]
