"""Запуск API: `python -m orchestrator.api`.

Миграции накатываются перед стартом (в Docker это делает entrypoint), поэтому
процесс только поднимает uvicorn.
"""

from __future__ import annotations

import uvicorn

from orchestrator.config import get_settings
from orchestrator.logging import configure_logging


def main() -> None:
    configure_logging("orchestrator-api")
    settings = get_settings()
    uvicorn.run(
        "orchestrator.api.app:app",
        host=settings.api_host,
        port=settings.listen_port(),
        log_level="info",
        # uvicorn не настраивает свои логгеры: их записи (в том числе access)
        # идут через корневой JSON-хендлер.
        log_config=None,
    )


if __name__ == "__main__":
    main()
