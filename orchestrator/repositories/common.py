"""Общие значения и ошибки репозиториев."""

from typing import Any, Final


class IdempotencyKeyReused(ValueError):
    """Тот же `Idempotency-Key`, но другое тело запроса.

    Контракт (`contracts/data-model.md`) требует ответ `422`: повторять
    операцию с изменённым телом нельзя, иначе клиент получит чужой результат.
    """


class _Unset:
    """Маркер «значение не передано» — в отличие от явного `None`."""

    def __repr__(self) -> str:  # pragma: no cover - только для отладки
        return "UNSET"


#: Значение по умолчанию для необязательных полей обновления.
UNSET: Final[Any] = _Unset()


def is_unset(value: Any) -> bool:
    """`True`, если значение не передавали (см. `UNSET`)."""
    return isinstance(value, _Unset)
