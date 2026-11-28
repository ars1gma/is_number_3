"""Идемпотентность запросов клиента: хеш тела заказа.

Правило то же, что и в контракте (`contracts/data-model.md`): повторный запрос
с тем же `Idempotency-Key` и тем же телом возвращает первый заказ, а с другим
телом — ошибку `422 IDEMPOTENCY_KEY_REUSED`. Поэтому тело перед сравнением
нормализуется: порядок ключей и пробелы не должны менять результат.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any


def payload_hash(payload: dict[str, Any]) -> str:
    """SHA-256 нормализованного JSON: ключи отсортированы, разделители без пробелов."""
    normalized = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    )
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


__all__ = ["payload_hash"]
