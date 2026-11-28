"""HTTP API оркестратора (ORCH-16).

Публичный интерфейс: фабрика `create_app` и готовое приложение `app`.
Запуск: `python -m orchestrator.api`.
"""

from orchestrator.api.app import app, create_app

__all__ = ["app", "create_app"]
