"""Запуск API: `python -m orchestrator.api`.

Миграции накатываются перед стартом (в Docker это делает entrypoint), поэтому
процесс только поднимает uvicorn.
"""

from __future__ import annotations

import logging

import uvicorn

from orchestrator.config import get_settings


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = get_settings()
    uvicorn.run(
        "orchestrator.api.app:app",
        host=settings.api_host,
        port=settings.api_port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
