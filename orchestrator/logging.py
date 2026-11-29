"""Структурированное логирование: одна JSON-строка на запись (ORCH-25).

Формат и правила редактирования описаны в `docs/observability.md`. Коротко:

* в каждой строке есть ``ts`` (ISO-8601 UTC), ``level``, ``service``,
  ``logger``, ``message`` и обязательные поля заказа — отсутствующие
  записываются как ``null``;
* поля из ``extra`` попадают в JSON как есть, кроме ключей из
  :data:`SENSITIVE_FIELDS` (payload, персональные данные, секреты);
* исключение пишется текстом в поле ``exc_info``.

Секреты и персональные данные в лог не добавляются: ни форматтер, ни
вызывающий код не должны передавать тело запроса или ответа.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

#: Обязательные поля строки лога: без них невозможно связать событие с
#: заказом, шагом и операцией. Отсутствующие значения пишутся как ``null``.
REQUIRED_FIELDS: tuple[str, ...] = (
    "order_id",
    "step_id",
    "supplier",
    "operation",
    "result",
    "duration_ms",
)

#: Ключи, которые в лог не попадают никогда: payload целиком, персональные
#: данные и секреты. Проверка идёт по имени поля (регистр не важен).
SENSITIVE_FIELDS: frozenset[str] = frozenset(
    {
        "payload",
        "body",
        "request",
        "response",
        "data",
        "passenger",
        "passengers",
        "guest",
        "guests",
        "traveler",
        "travelers",
        "personal_data",
        "pii",
        "secret",
        "password",
        "token",
        "authorization",
        "api_key",
        "card",
        "passport",
        "phone",
        "email",
    }
)

#: Служебные атрибуты LogRecord: в JSON их не переносим.
#: ``service`` здесь тоже: имя сервиса задаёт configure_logging, а не extra.
_RESERVED: frozenset[str] = frozenset(
    logging.LogRecord("", logging.NOTSET, "", 0, "", (), None).__dict__
) | {"message", "asctime", "service"}

#: Признак хендлера, установленного configure_logging: по нему он заменяется
#: при повторной настройке, а чужие хендлеры (например, pytest) не трогаются.
_HANDLER_FLAG = "_orchestrator_json_handler"


def _timestamp(created: float) -> str:
    """Время записи в ISO-8601 UTC с миллисекундами: ``2026-11-29T12:00:00.123Z``."""
    moment = datetime.fromtimestamp(created, tz=UTC)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _extras(record: logging.LogRecord) -> dict[str, Any]:
    """Поля из ``extra``: без служебных атрибутов и без чувствительных ключей."""
    fields: dict[str, Any] = {}
    for key, value in record.__dict__.items():
        if key in _RESERVED or key.startswith("_"):
            continue
        if key.lower() in SENSITIVE_FIELDS:
            continue
        fields[key] = value
    return fields


class JsonFormatter(logging.Formatter):
    """Форматтер: одна запись — один JSON-объект в одну строку."""

    def __init__(self, service: str) -> None:
        """
        Args:
            service: имя процесса для поля ``service`` (например,
                ``orchestrator-api`` или ``orchestrator-worker``).
        """
        super().__init__()
        self._service = service

    @property
    def service(self) -> str:
        return self._service

    def format(self, record: logging.LogRecord) -> str:
        """Собирает JSON-объект; отсутствующие обязательные поля — ``null``."""
        payload: dict[str, Any] = {
            "ts": _timestamp(record.created),
            "level": record.levelname,
            "service": self._service,
            "logger": record.name,
            "message": record.getMessage(),
            **dict.fromkeys(REQUIRED_FIELDS),
        }
        payload.update(_extras(record))
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging(service: str, *, level: int = logging.INFO) -> logging.Logger:
    """Вешает на корневой логгер один StreamHandler с JSON-форматтером.

    Повторный вызов не дублирует строки: прежний JSON-хендлер заменяется.
    Остальные хендлеры (например, перехват логов в тестах) не трогаются.

    Args:
        service: имя процесса для поля ``service``.
        level: уровень корневого логгера.

    Returns:
        Корневой логгер — удобно для тестов и диагностики.
    """
    root = logging.getLogger()
    root.setLevel(level)
    for handler in list(root.handlers):
        if getattr(handler, _HANDLER_FLAG, False):
            root.removeHandler(handler)
            handler.close()
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter(service))
    setattr(handler, _HANDLER_FLAG, True)
    root.addHandler(handler)
    return root


__all__ = ["REQUIRED_FIELDS", "SENSITIVE_FIELDS", "JsonFormatter", "configure_logging"]
