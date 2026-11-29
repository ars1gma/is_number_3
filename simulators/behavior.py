"""Управляемые сбои имитатора, сохранённые в PostgreSQL.

Режимы делятся на две группы:

* **до операции** (`DELAY`, `CRASH`, `ERROR`, `TIMEOUT_AFTER_SUCCESS`) — не зависят
  от состояния брони, поэтому потребляются отдельной транзакцией *перед* вызовом
  логики: счётчик фиксируется даже если процесс сейчас упадёт (`CRASH`), а
  задержка не держит открытую транзакцию;
* **в момент изменения брони** (`REJECT`) и **подмена идемпотентности**
  (`DUPLICATE`) — потребляются в той же транзакции, что и изменение состояния.
"""

from typing import Literal, Self

from pydantic import BaseModel, Field, model_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.domain.statuses import Supplier

SupplierOperation = Literal["reserve", "confirm", "cancel", "getStatus"]
Operation = SupplierOperation | Literal["*"]
Mode = Literal["OK", "REJECT", "TIMEOUT_AFTER_SUCCESS", "ERROR", "DELAY", "CRASH", "DUPLICATE"]

#: Режимы, которые потребляются до операции и не зависят от её результата.
PRE_OPERATION_MODES: tuple[Mode, ...] = ("DELAY", "CRASH", "ERROR", "TIMEOUT_AFTER_SUCCESS")


class BehaviorRule(BaseModel):
    """Правило сбоя: что делать с указанной операцией и сколько раз."""

    operation: Operation
    mode: Mode
    delayMs: int = Field(default=0, ge=0, le=2_147_483_647)
    times: int | None = Field(default=None, ge=0, le=2_147_483_647)

    @model_validator(mode="after")
    def validate_mode_operation(self) -> Self:
        """Проверяет, что режим применим к операции.

        `ERROR`, `TIMEOUT_AFTER_SUCCESS`, `DELAY` и `CRASH` работают с любой
        операцией (в том числе с `getStatus` и `cancel`), `REJECT` — с `reserve`
        и `confirm`, `DUPLICATE` — только с `reserve`.
        """
        if self.mode == "DUPLICATE" and self.operation != "reserve":
            raise ValueError("DUPLICATE поддерживается только для reserve")
        if self.mode == "REJECT" and self.operation not in ("reserve", "confirm"):
            raise ValueError("REJECT поддерживается для reserve и confirm")
        if (self.mode == "DELAY") != (self.delayMs > 0):
            raise ValueError("delayMs больше нуля нужен только для DELAY")
        return self


async def set_rule(session: AsyncSession, supplier: Supplier, rule: BehaviorRule) -> None:
    """Создаёт или заменяет правило операции (одно правило на операцию)."""
    async with session.begin():
        await session.execute(
            text("""
                INSERT INTO simulators.behavior
                    (supplier, operation, mode, delay_ms, times_left)
                VALUES (:supplier, :operation, :mode, :delayMs, :times)
                ON CONFLICT (supplier, operation) DO UPDATE
                   SET mode = EXCLUDED.mode, delay_ms = EXCLUDED.delay_ms,
                       times_left = EXCLUDED.times_left, updated_at = now()
            """),
            {"supplier": supplier.value, **rule.model_dump()},
        )


async def list_rules(session: AsyncSession, supplier: Supplier) -> list[BehaviorRule]:
    """Правила имитатора (включая исчерпанные — у них `times` = 0)."""
    result = await session.execute(
        text("""
            SELECT operation, mode, delay_ms AS "delayMs", times_left AS times
              FROM simulators.behavior
             WHERE supplier = :supplier
             ORDER BY operation
        """),
        {"supplier": supplier.value},
    )
    return [BehaviorRule.model_validate(dict(row)) for row in result.mappings()]


async def clear_rules(session: AsyncSession, supplier: Supplier) -> None:
    """Удаляет все правила имитатора (транзакция — на вызывающем)."""
    await session.execute(
        text("DELETE FROM simulators.behavior WHERE supplier = :supplier"),
        {"supplier": supplier.value},
    )


async def _consume_rule(
    session: AsyncSession,
    supplier: Supplier,
    operation: SupplierOperation,
    *,
    phase: Literal["before", "mutation", "duplicate"],
) -> tuple[Mode, int]:
    """Выбирает подходящее правило и уменьшает его счётчик за один запрос.

    Конкретное правило операции приоритетнее правила `*`. Правила с
    `times_left = 0` пропускаются, `NULL` означает «до сброса».
    """
    result = await session.execute(
        text("""
            WITH active AS (
                SELECT supplier, operation, mode
                  FROM simulators.behavior
                 WHERE supplier = :supplier AND operation IN (:operation, '*')
                   AND (times_left IS NULL OR times_left > 0)
                 ORDER BY (operation = :operation) DESC
                 LIMIT 1 FOR UPDATE
            )
            UPDATE simulators.behavior AS rule
               SET times_left = rule.times_left - 1,
                   updated_at = now()
              FROM active
             WHERE rule.supplier = active.supplier AND rule.operation = active.operation
               AND CASE CAST(:phase AS text)
                   WHEN 'before' THEN active.mode IN ('DELAY', 'CRASH', 'ERROR',
                                                       'TIMEOUT_AFTER_SUCCESS')
                   WHEN 'duplicate' THEN active.mode = 'DUPLICATE'
                   ELSE active.mode = 'REJECT'
               END
            RETURNING rule.mode, rule.delay_ms
        """),
        {"supplier": supplier.value, "operation": operation, "phase": phase},
    )
    row = result.one_or_none()
    return (row.mode, row.delay_ms) if row is not None else ("OK", 0)


async def consume_pre_operation_mode(
    session: AsyncSession, supplier: Supplier, operation: SupplierOperation
) -> tuple[Mode, int]:
    """Потребляет режим до операции: `DELAY`, `CRASH`, `ERROR`, `TIMEOUT_AFTER_SUCCESS`.

    Счётчик фиксируется до задержки и до завершения процесса — иначе `CRASH`
    не потратил бы попытку, а `DELAY` держал бы открытую транзакцию.
    """
    async with session.begin():
        return await _consume_rule(session, supplier, operation, phase="before")


async def consume_reject(
    session: AsyncSession, supplier: Supplier, operation: Literal["reserve", "confirm"]
) -> bool:
    """Применяет `REJECT` в транзакции изменения брони."""
    mode, _ = await _consume_rule(session, supplier, operation, phase="mutation")
    return mode == "REJECT"


async def consume_duplicate(session: AsyncSession, supplier: Supplier) -> bool:
    """Подменяет идемпотентность: выдаёт новую бронь на повторный `reserve`."""
    mode, _ = await _consume_rule(session, supplier, "reserve", phase="duplicate")
    return mode == "DUPLICATE"
