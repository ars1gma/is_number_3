#!/bin/sh
# Точка входа контейнера оркестратора: применяем миграции и запускаем процесс.
#
# По умолчанию — API. Воркер использует тот же образ и ту же точку входа,
# переопределяя только команду:
#
#     ORCHESTRATOR_COMMAND="python -m orchestrator.worker"
#
# Так один образ работает и как API, и как воркер на любом хостинге (Railway,
# Fly и т. п.), где можно задать только команду запуска, а не ENTRYPOINT.
set -e

alembic upgrade head
exec ${ORCHESTRATOR_COMMAND:-python -m orchestrator.api}
