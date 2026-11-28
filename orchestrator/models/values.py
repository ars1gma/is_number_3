"""Значения статусов, поставщиков и операций для ограничений БД.

Строки продублированы здесь намеренно: модуль хранилища не должен зависеть
от домена (ORCH-4 делается независимо от ORCH-3). Тест
`tests/storage/test_contract_alignment.py` сверяет эти значения с
`contracts/statuses.md` и с доменными перечислениями, когда они появляются,
чтобы расхождение ловилось сразу.
"""

ORDER_STATUSES: tuple[str, ...] = (
    "PENDING",
    "CONFIRMED",
    "COMPENSATING",
    "CANCELLED",
    "MANUAL_INTERVENTION",
)

STEP_STATUSES: tuple[str, ...] = (
    "PLANNED",
    "RESERVING",
    "RESERVED",
    "CONFIRMING",
    "CONFIRMED",
    "REJECTED",
    "UNKNOWN",
    "CANCELLING",
    "CANCELLED",
    "CANCEL_FAILED",
)

SUPPLIERS: tuple[str, ...] = (
    "AIRLINE",
    "HOTEL",
    "INSURANCE",
    "TRANSFER",
)

PENDING_OPERATIONS: tuple[str, ...] = ("RESERVE", "CONFIRM")

# Статусы заказа, которые воркер восстановления забирает в работу.
RECOVERABLE_ORDER_STATUSES: tuple[str, ...] = ("PENDING", "COMPENSATING")


def sql_in(values: tuple[str, ...]) -> str:
    """Список значений как SQL-литералы для CHECK-ограничения."""
    return ", ".join(f"'{value}'" for value in values)
