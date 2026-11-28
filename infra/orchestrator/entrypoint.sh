#!/bin/sh
# Точка входа контейнера оркестратора: применяем миграции и запускаем API.
# Воркер использует тот же образ со своей командой (см. docker-compose.yml).
set -e

alembic upgrade head
exec python -m orchestrator.api
