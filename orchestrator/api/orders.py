"""HTTP API оркестратора: создание заказа и чтение его состояния.

API ничего не решает про переходы Saga: он создаёт заказ в `PENDING`, а
обработку подхватывает фоновый воркер (ORCH-15). Здесь только валидация,
идемпотентность по `Idempotency-Key` и чтение состояния и журнала.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.api.errors import ApiError
from orchestrator.api.idempotency import payload_hash
from orchestrator.api.schemas import (
    EventListResponse,
    EventResponse,
    OrderListResponse,
    OrderResponse,
)
from orchestrator.database import get_session
from orchestrator.domain import OrderRequest
from orchestrator.repositories import EventRepository, IdempotencyKeyReused, OrderRepository

router = APIRouter(prefix="/orders", tags=["orders"])

IDEMPOTENCY_HEADER = "Idempotency-Key"


@router.post(
    "",
    response_model=OrderResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Создать заказ",
)
async def create_order(
    request: Request,
    response: Response,
    body: OrderRequest,
    session: AsyncSession = Depends(get_session),
) -> OrderResponse:
    """Принимает заказ и ставит его в очередь на обработку.

    Заказ валидируется целиком (`OrderRequest`): незаполненные поля — `422`
    сразу, до Saga. Payload раскладывается по поставщикам (§7) и сохраняется в
    шагах. Повторный запрос с тем же ключом и телом возвращает тот же заказ
    (`Idempotent-Replayed: true`); с тем же ключом и другим телом — `422`.
    """
    idempotency_key = (request.headers.get(IDEMPOTENCY_HEADER) or "").strip()
    if not idempotency_key:
        raise ApiError(
            status.HTTP_400_BAD_REQUEST,
            "MISSING_IDEMPOTENCY_KEY",
            f"Заголовок {IDEMPOTENCY_HEADER} обязателен",
        )

    payload = body.client_payload()
    repository = OrderRepository(session)
    async with session.begin():
        try:
            order, created = await repository.create_order(
                idempotency_key=idempotency_key,
                request_hash=payload_hash(payload),
                payload=payload,
                step_payloads=body.supplier_payloads(),
            )
        except IdempotencyKeyReused as error:
            raise ApiError(
                status.HTTP_422_UNPROCESSABLE_CONTENT, "IDEMPOTENCY_KEY_REUSED", str(error)
            ) from error

    response.headers["Idempotent-Replayed"] = "false" if created else "true"
    return OrderResponse.from_order(order)


@router.get("", response_model=OrderListResponse, summary="Список заказов")
async def list_orders(
    limit: int = Query(20, ge=1, le=100, description="Сколько заказов вернуть"),
    offset: int = Query(0, ge=0, description="Сколько заказов пропустить"),
    session: AsyncSession = Depends(get_session),
) -> OrderListResponse:
    """История заказов для мобильного приложения: новые сверху."""
    orders, total = await OrderRepository(session).list_orders(limit=limit, offset=offset)
    return OrderListResponse(
        items=[OrderResponse.from_order(order) for order in orders],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/{order_id}", response_model=OrderResponse, summary="Заказ по идентификатору")
async def get_order(
    order_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
) -> OrderResponse:
    """Единый статус заказа и статусы всех четырёх шагов."""
    order = await OrderRepository(session).get_by_id(order_id)
    if order is None:
        raise ApiError(status.HTTP_404_NOT_FOUND, "ORDER_NOT_FOUND", f"Заказ {order_id} не найден")
    return OrderResponse.from_order(order)


@router.get(
    "/{order_id}/events",
    response_model=EventListResponse,
    summary="Журнал заказа",
)
async def get_order_events(
    order_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
) -> EventListResponse:
    """История шагов заказа в порядке появления (append-only журнал)."""
    order = await OrderRepository(session).get_by_id(order_id)
    if order is None:
        raise ApiError(status.HTTP_404_NOT_FOUND, "ORDER_NOT_FOUND", f"Заказ {order_id} не найден")
    events = await EventRepository(session).list_for_order(order_id)
    return EventListResponse(items=[EventResponse.from_event(event) for event in events])


__all__ = ["IDEMPOTENCY_HEADER", "router"]
