"""Запись и чтение броней в схеме simulators."""

import json
from hashlib import sha256
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.domain.statuses import Supplier

from .behavior import Mode, clear_rules, consume_duplicate, consume_mode
from .schemas import ReservationResponse, ReserveRequest

_FIND = text("""
    SELECT idempotency_key AS "idempotencyKey", reservation_id AS "reservationId",
           status, updated_at AS "updatedAt", request_hash,
           CASE WHEN status = 'REJECTED' THEN 'NO_AVAILABILITY' END AS reason
      FROM simulators.reservations
     WHERE supplier = :supplier AND idempotency_key = :key
""")

_INSERT = text("""
    INSERT INTO simulators.reservations
        (supplier, idempotency_key, request_hash, reservation_id, status, payload)
    VALUES (:supplier, :key, :request_hash, :reservation_id, 'RESERVED', CAST(:payload AS jsonb))
    ON CONFLICT (supplier, idempotency_key) DO NOTHING
    RETURNING id
""")


_INSERT_DUPLICATE = text("""
    INSERT INTO simulators.duplicate_reservations
        (supplier, idempotency_key, request_hash, reservation_id, status, payload)
    VALUES (:supplier, :key, :request_hash, :reservation_id, 'RESERVED', CAST(:payload AS jsonb))
    RETURNING idempotency_key AS "idempotencyKey", reservation_id AS "reservationId",
              status, updated_at AS "updatedAt"
""")


_REJECT = text("""
    UPDATE simulators.reservations
       SET status = 'REJECTED', reservation_id = NULL, updated_at = now()
     WHERE supplier = :supplier AND idempotency_key = :key
""")

_CONFIRM = text("""
    UPDATE simulators.reservations
       SET status = 'CONFIRMED', updated_at = now()
     WHERE supplier = :supplier AND idempotency_key = :key AND status = 'RESERVED'
""")

_CANCEL_IF_ABSENT = text("""
    INSERT INTO simulators.reservations (supplier, idempotency_key, request_hash, status)
    VALUES (:supplier, :key, '', 'CANCELLED')
    ON CONFLICT (supplier, idempotency_key) DO NOTHING
""")

_CANCEL = text("""
    UPDATE simulators.reservations
       SET status = 'CANCELLED', updated_at = now()
     WHERE supplier = :supplier AND idempotency_key = :key
       AND status IN ('RESERVED', 'CONFIRMED')
""")


class IdempotencyKeyReusedError(ValueError):
    """Один и тот же ключ прислали с разными данными."""


async def reserve(
    session: AsyncSession, supplier: Supplier, request: ReserveRequest, *, delayed: bool = False
) -> tuple[ReservationResponse | None, Mode]:
    body = {"orderId": request.orderId, "payload": request.payload}
    canonical_body = json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    request_hash = sha256(canonical_body.encode()).hexdigest()
    identity = {"supplier": supplier.value, "key": request.idempotencyKey}

    values = {
        **identity,
        "request_hash": request_hash,
        "reservation_id": f"res_{uuid4().hex}",
        "payload": json.dumps(request.payload, ensure_ascii=False),
    }

    async with session.begin():
        inserted = await session.execute(_INSERT, values)
        mode: Mode = "OK"
        inserted_id = inserted.scalar_one_or_none()
        if inserted_id is not None and not delayed:
            mode = await consume_mode(session, supplier, "reserve")
            if mode == "ERROR":
                # Отменяем только вставку этой транзакции. Счётчик правила фиксируем.
                await session.execute(
                    text("DELETE FROM simulators.reservations WHERE id = :id"),
                    {"id": inserted_id},
                )
                return None, mode
            if mode == "REJECT":
                await session.execute(_REJECT, identity)
        result = await session.execute(_FIND, identity)
        row = result.mappings().one()
        # Отмена до первого reserve сохраняет пустой хеш: запроса ещё не было.
        if row["request_hash"] and row["request_hash"] != request_hash:
            raise IdempotencyKeyReusedError
        if (
            inserted_id is None
            and not delayed
            and row["status"] in ("RESERVED", "CONFIRMED")
            and await consume_duplicate(session, supplier)
        ):
            duplicate = await session.execute(_INSERT_DUPLICATE, values)
            return ReservationResponse.model_validate(dict(duplicate.mappings().one())), "DUPLICATE"
        reservation = ReservationResponse.model_validate(dict(row))
    return reservation, mode


async def find_reservation(
    session: AsyncSession, supplier: Supplier, key: str
) -> ReservationResponse | None:
    result = await session.execute(_FIND, {"supplier": supplier.value, "key": key})
    row = result.mappings().first()
    return ReservationResponse.model_validate(dict(row)) if row is not None else None


async def confirm_reservation(
    session: AsyncSession, supplier: Supplier, key: str, *, delayed: bool = False
) -> ReservationResponse | None:
    identity = {"supplier": supplier.value, "key": key}
    async with session.begin():
        current = await session.execute(text(_FIND.text + " FOR UPDATE"), identity)
        row = current.mappings().one_or_none()
        if row is None:
            return None
        if row["status"] == "RESERVED":
            rejects = not delayed and await consume_mode(session, supplier, "confirm") == "REJECT"
            await session.execute(_CANCEL if rejects else _CONFIRM, identity)
            return await find_reservation(session, supplier, key)
        return ReservationResponse.model_validate(dict(row))


async def cancel_reservation(
    session: AsyncSession, supplier: Supplier, key: str
) -> ReservationResponse:
    identity = {"supplier": supplier.value, "key": key}
    async with session.begin():
        await session.execute(_CANCEL_IF_ABSENT, identity)
        await session.execute(_CANCEL, identity)
        result = await session.execute(_FIND, identity)
        return ReservationResponse.model_validate(dict(result.mappings().one()))


async def list_reservations(session: AsyncSession, supplier: Supplier) -> list[ReservationResponse]:
    statement = text("""
        SELECT idempotency_key AS "idempotencyKey", reservation_id AS "reservationId",
               status, updated_at AS "updatedAt",
               CASE WHEN status = 'REJECTED' THEN 'NO_AVAILABILITY' END AS reason
          FROM (
              SELECT id, idempotency_key, reservation_id, status, updated_at
                FROM simulators.reservations WHERE supplier = :supplier
              UNION ALL
              SELECT id, idempotency_key, reservation_id, status, updated_at
                FROM simulators.duplicate_reservations WHERE supplier = :supplier
          ) AS entries
         ORDER BY id
    """)
    result = await session.execute(statement, {"supplier": supplier.value})
    return [ReservationResponse.model_validate(dict(row)) for row in result.mappings()]


async def reset_supplier(session: AsyncSession, supplier: Supplier) -> None:
    """Атомарно очищает брони и правила одного имитатора."""
    async with session.begin():
        await session.execute(
            text("DELETE FROM simulators.reservations WHERE supplier = :supplier"),
            {"supplier": supplier.value},
        )
        await session.execute(
            text("DELETE FROM simulators.duplicate_reservations WHERE supplier = :supplier"),
            {"supplier": supplier.value},
        )
        await clear_rules(session, supplier)
