"""Репозиторий заказов: создание, чтение, аренда и смена статуса.

Все методы работают в транзакции вызывающего кода и ничего не коммитят сами:
границу транзакции задаёт вызывающий (`orchestrator.database.transaction`),
чтобы запись намерения, вызов поставщика и запись результата не смешивались.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import timedelta
from typing import Any

from sqlalchemy import Float, Integer, bindparam, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from orchestrator.models.event import Event
from orchestrator.models.order import Order
from orchestrator.models.step import Step
from orchestrator.models.values import RECOVERABLE_ORDER_STATUSES, SUPPLIERS, sql_in
from orchestrator.repositories.common import UNSET, IdempotencyKeyReused, is_unset

# Захват пачки заказов для воркера: одна транзакция БД, без гонок между воркерами.
# clock_timestamp() вместо now(): now() — это время начала транзакции, из-за
# чего аренда в долгой транзакции выдавалась бы «в прошлом».
_CLAIM_SQL = text(
    f"""
    UPDATE public.orders
    SET lease_owner = :worker_id,
        lease_until = clock_timestamp() + make_interval(secs => :lease_seconds),
        updated_at = clock_timestamp()
    WHERE id IN (
        SELECT id
        FROM public.orders
        WHERE status IN ({sql_in(RECOVERABLE_ORDER_STATUSES)})
          AND (lease_until IS NULL OR lease_until < clock_timestamp())
        ORDER BY created_at
        LIMIT :batch
        FOR UPDATE SKIP LOCKED
    )
    RETURNING id
    """
).bindparams(
    bindparam("worker_id"),
    bindparam("lease_seconds", type_=Float),
    bindparam("batch", type_=Integer),
)


class OrderRepository:
    """Заказы: создание, чтение, аренда и смена статуса."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create_order(
        self,
        *,
        idempotency_key: str,
        request_hash: str,
        payload: dict[str, Any] | None = None,
        step_payloads: Mapping[str, Mapping[str, Any]] | None = None,
        suppliers: Sequence[str] = SUPPLIERS,
    ) -> tuple[Order, bool]:
        """Создаёт заказ с шагами или возвращает уже созданный.

        `payload` — заказ клиента, `step_payloads` — готовый payload для
        каждого поставщика (`OrderRequest.supplier_payloads()`); если он задан,
        шаги создаются сразу со своим payload'ом.

        Возвращает пару `(заказ, создан_ли)`. Заказ, его шаги и событие
        `ORDER_CREATED` пишутся в одной транзакции вызывающего. Повторный
        запрос с тем же ключом и тем же телом отдаёт первый заказ; тот же ключ
        с другим телом — `IdempotencyKeyReused`.
        """
        if tuple(suppliers) != SUPPLIERS:
            raise ValueError(
                f"У заказа должно быть ровно 4 шага: {SUPPLIERS}, получено {tuple(suppliers)}"
            )
        stmt = (
            pg_insert(Order)
            .values(
                idempotency_key=idempotency_key,
                request_hash=request_hash,
                status="PENDING",
                payload=payload or {},
            )
            # Конкурентные запросы не мешают друг другу: второй ничего не вставит.
            .on_conflict_do_nothing(index_elements=["idempotency_key"])
            .returning(Order.id)
        )
        order_id = (await self.session.execute(stmt)).scalar_one_or_none()
        if order_id is None:
            return await self._get_existing(idempotency_key, request_hash)

        order = await self.session.get_one(Order, order_id)
        # Через связь, а не по order_id: тогда order.steps сразу заполнен.
        prepared = step_payloads or {}
        order.steps = [
            Step(
                supplier=supplier,
                idempotency_key=f"{order_id}_{supplier}",
                status="PLANNED",
                payload=dict(prepared.get(supplier, {})),
            )
            for supplier in suppliers
        ]
        self.session.add(
            Event(
                order_id=order_id,
                type="ORDER_CREATED",
                data={
                    "idempotencyKey": idempotency_key,
                    "suppliers": list(suppliers),
                },
            )
        )
        await self.session.flush()
        return order, True

    async def _get_existing(self, idempotency_key: str, request_hash: str) -> tuple[Order, bool]:
        order = await self.get_by_idempotency_key(idempotency_key)
        if order is None:  # pragma: no cover - защитная ветка
            raise RuntimeError(f"Заказ с ключом {idempotency_key} исчез после INSERT")
        if order.request_hash != request_hash:
            raise IdempotencyKeyReused(
                f"Ключ {idempotency_key} уже использован с другим телом запроса"
            )
        return order, False

    async def get_by_id(self, order_id: uuid.UUID) -> Order | None:
        """Заказ вместе с шагами."""
        result = await self.session.execute(
            select(Order).where(Order.id == order_id).options(selectinload(Order.steps))
        )
        return result.scalar_one_or_none()

    async def list_orders(self, *, limit: int = 20, offset: int = 0) -> tuple[list[Order], int]:
        """Страница заказов (новые сверху) и их общее количество."""
        total = await self.session.scalar(select(func.count()).select_from(Order))
        result = await self.session.execute(
            select(Order)
            .order_by(Order.created_at.desc(), Order.id)
            .offset(offset)
            .limit(limit)
            .options(selectinload(Order.steps))
        )
        return list(result.scalars().all()), int(total or 0)

    async def get_by_idempotency_key(self, idempotency_key: str) -> Order | None:
        """Заказ вместе с шагами по ключу идемпотентности."""
        result = await self.session.execute(
            select(Order)
            .where(Order.idempotency_key == idempotency_key)
            .options(selectinload(Order.steps))
        )
        return result.scalar_one_or_none()

    async def claim_orders(
        self, *, worker_id: str, limit: int = 1, lease_seconds: int = 30
    ) -> list[uuid.UUID]:
        """Атомарно забирает до `limit` незавершённых заказов и ставит аренду.

        `FOR UPDATE SKIP LOCKED` — два воркера никогда не получат один заказ.
        """
        result = await self.session.execute(
            _CLAIM_SQL,
            {
                "worker_id": worker_id,
                "lease_seconds": float(lease_seconds),
                "batch": limit,
            },
        )
        order_ids = list(result.scalars().all())
        if order_ids:
            # Журнал: аренда взята (contracts/data-model.md §5), в той же транзакции.
            self.session.add_all(
                Event(
                    order_id=order_id,
                    type="LEASE_ACQUIRED",
                    data={"workerId": worker_id},
                )
                for order_id in order_ids
            )
            await self.session.flush()
        return order_ids

    async def renew_lease(
        self, order_id: uuid.UUID, *, worker_id: str, lease_seconds: int = 30
    ) -> bool:
        """Продлевает аренду. `False`, если заказ уже не принадлежит воркеру."""
        stmt = (
            update(Order)
            .where(
                Order.id == order_id,
                Order.lease_owner == worker_id,
                Order.lease_until > func.clock_timestamp(),
            )
            .values(
                lease_until=func.clock_timestamp() + timedelta(seconds=lease_seconds),
                updated_at=func.clock_timestamp(),
            )
            .returning(Order.id)
        )
        return (await self.session.execute(stmt)).scalar_one_or_none() is not None

    async def release_lease(self, order_id: uuid.UUID, *, worker_id: str) -> bool:
        """Снимает аренду, если она принадлежит этому воркеру."""
        stmt = (
            update(Order)
            .where(Order.id == order_id, Order.lease_owner == worker_id)
            .values(lease_owner=None, lease_until=None, updated_at=func.clock_timestamp())
            .returning(Order.id)
        )
        return (await self.session.execute(stmt)).scalar_one_or_none() is not None

    async def set_status(
        self,
        order_id: uuid.UUID,
        *,
        worker_id: str,
        status: str,
        failure_reason: Any = UNSET,
        event_type: str = "ORDER_STATUS_CHANGED",
        event_data: dict[str, Any] | None = None,
    ) -> bool:
        """Меняет статус заказа и пишет событие в одной транзакции.

        Обновляет только владелец действующей аренды; иначе возвращает `False`
        и ничего не пишет. Событие содержит переход `from` -> `to`, поэтому
        история заказа восстанавливается из журнала.
        """
        guard = (
            Order.id == order_id,
            Order.lease_owner == worker_id,
            Order.lease_until > func.clock_timestamp(),
        )
        current = (
            await self.session.execute(select(Order.status).where(*guard).with_for_update())
        ).scalar_one_or_none()
        if current is None:
            return False

        values: dict[str, Any] = {
            "status": status,
            "updated_at": func.clock_timestamp(),
        }
        if not is_unset(failure_reason):
            values["failure_reason"] = failure_reason

        updated = (
            await self.session.execute(
                update(Order).where(*guard).values(**values).returning(Order.id)
            )
        ).scalar_one_or_none()
        if updated is None:  # pragma: no cover - защитная ветка: аренда потеряна
            return False

        if current != status:
            self.session.add(
                Event(
                    order_id=order_id,
                    type=event_type,
                    data={"from": current, "to": status, **(event_data or {})},
                )
            )
        await self.session.flush()
        return True
