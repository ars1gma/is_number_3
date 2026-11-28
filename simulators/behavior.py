"""Управляемые сбои имитатора, сохранённые в PostgreSQL."""

from typing import Literal, Self

from pydantic import BaseModel, Field, model_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.domain.statuses import Supplier

SupplierOperation = Literal["reserve", "confirm", "cancel", "getStatus"]
Operation = SupplierOperation | Literal["*"]
Mode = Literal["OK", "REJECT", "TIMEOUT_AFTER_SUCCESS", "ERROR", "DELAY", "CRASH", "DUPLICATE"]


class BehaviorRule(BaseModel):
    operation: Operation
    mode: Mode
    delayMs: int = Field(default=0, ge=0, le=2_147_483_647)
    times: int | None = Field(default=None, ge=0, le=2_147_483_647)

    @model_validator(mode="after")
    def validate_mode_operation(self) -> Self:
        if (
            self.mode in ("TIMEOUT_AFTER_SUCCESS", "ERROR", "DUPLICATE")
            and self.operation != "reserve"
        ):
            raise ValueError(f"{self.mode} is supported for reserve")
        if self.mode == "REJECT" and self.operation in ("cancel", "getStatus"):
            raise ValueError("REJECT is supported for reserve and confirm")
        if (self.mode == "DELAY") != (self.delayMs > 0):
            raise ValueError("A positive delayMs is required for DELAY only")
        return self


async def set_rule(session: AsyncSession, supplier: Supplier, rule: BehaviorRule) -> None:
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
    """Выбирает правило и уменьшает его счётчик за один запрос к базе."""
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
                   WHEN 'before' THEN active.mode IN ('DELAY', 'CRASH')
                   WHEN 'duplicate' THEN active.mode = 'DUPLICATE'
                   ELSE active.mode NOT IN ('DELAY', 'CRASH')
               END
            RETURNING rule.mode, rule.delay_ms
        """),
        {"supplier": supplier.value, "operation": operation, "phase": phase},
    )
    row = result.one_or_none()
    return (row.mode, row.delay_ms) if row is not None else ("OK", 0)


async def consume_mode(
    session: AsyncSession, supplier: Supplier, operation: Literal["reserve", "confirm"]
) -> Mode:
    """Применяет сбой в транзакции изменения брони."""
    mode, _ = await _consume_rule(session, supplier, operation, phase="mutation")
    return mode


async def consume_pre_operation_mode(
    session: AsyncSession, supplier: Supplier, operation: SupplierOperation
) -> tuple[Mode, int]:
    """Фиксирует счётчик перед задержкой или завершением процесса."""
    async with session.begin():
        return await _consume_rule(session, supplier, operation, phase="before")


async def consume_duplicate(session: AsyncSession, supplier: Supplier) -> bool:
    mode, _ = await _consume_rule(session, supplier, "reserve", phase="duplicate")
    return mode == "DUPLICATE"
