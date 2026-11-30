"""Тесты API оркестратора: заказы, идемпотентность, журнал и проверки."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.models.order import Order
from orchestrator.models.step import Step

pytestmark = pytest.mark.storage

HEADERS = {"Idempotency-Key": "key-1"}
BODY = {
    "from": "Казань",
    "to": "Москва",
    "date": "2027-01-15",
    "travelers": [{"firstName": "Иван", "lastName": "Иванов"}],
    "hotel": {"city": "Москва", "checkIn": "2027-01-15", "checkOut": "2027-01-17"},
    "insurance": {"plan": "BASIC"},
    "transfer": {"pickup": "Аэропорт Казань", "dropoff": "Отель", "time": "2027-01-15T09:30:00"},
}
#: Другое (но валидное) тело — для проверки «тот же ключ, другое тело».
OTHER_BODY = {**BODY, "to": "Сочи"}
#: Поездка туда-обратно: необязательный блок `return` (contracts/api.md §3).
RETURN_BODY = {
    **BODY,
    "return": {
        "date": "2027-01-17",
        "transfer": {
            "pickup": "Отель",
            "dropoff": "Аэропорт Казань",
            "time": "2027-01-17T18:00:00",
        },
    },
}


async def create_order(
    client: httpx.AsyncClient, *, key: str = "key-1", body: dict | None = None
) -> httpx.Response:
    return await client.post(
        "/orders", json=body if body is not None else BODY, headers={"Idempotency-Key": key}
    )


async def count_orders(session_factory: async_sessionmaker[AsyncSession]) -> int:
    async with session_factory() as session:
        return int(await session.scalar(select(func.count()).select_from(Order)) or 0)


async def test_create_order_returns_accepted_order(
    client: httpx.AsyncClient, session_factory: async_sessionmaker[AsyncSession]
):
    response = await create_order(client)

    assert response.status_code == 202
    assert response.headers["Idempotent-Replayed"] == "false"
    body = response.json()
    assert body["status"] == "PENDING"
    assert body["payload"] == BODY
    assert len(body["steps"]) == 4
    assert {step["supplier"] for step in body["steps"]} == {
        "AIRLINE",
        "HOTEL",
        "INSURANCE",
        "TRANSFER",
    }
    assert {step["status"] for step in body["steps"]} == {"PLANNED"}
    assert await count_orders(session_factory) == 1

    async with session_factory() as session:
        steps = await session.scalar(
            select(func.count()).select_from(Step).where(Step.order_id == uuid.UUID(body["id"]))
        )
    assert steps == 4


async def test_missing_idempotency_key_is_rejected(client: httpx.AsyncClient):
    response = await client.post("/orders", json=BODY)

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "MISSING_IDEMPOTENCY_KEY"


async def test_round_trip_order_keeps_return_in_payload_and_steps(
    client: httpx.AsyncClient, session_factory: async_sessionmaker[AsyncSession]
):
    """Блок `return` сохраняется как есть и уходит авиакомпании и трансферу."""
    response = await create_order(client, key="key-round", body=RETURN_BODY)

    assert response.status_code == 202, response.text
    body = response.json()
    assert body["payload"] == RETURN_BODY

    async with session_factory() as session:
        rows = (
            await session.execute(
                select(Step.supplier, Step.payload).where(Step.order_id == uuid.UUID(body["id"]))
            )
        ).all()
    payloads = dict(rows)
    assert payloads["AIRLINE"]["returnDate"] == "2027-01-17"
    assert payloads["AIRLINE"]["date"] == BODY["date"]
    assert payloads["TRANSFER"]["return"] == RETURN_BODY["return"]["transfer"]
    # Отель и страховка обратного пути не требуют: их payload не меняется.
    assert "returnDate" not in payloads["HOTEL"]
    assert "return" not in payloads["INSURANCE"]


@pytest.mark.parametrize(
    "return_block",
    [
        pytest.param(
            {
                "date": "2027-01-15",
                "transfer": {
                    "pickup": "Отель",
                    "dropoff": "Аэропорт Казань",
                    "time": "2027-01-15T18:00:00",
                },
            },
            id="return-on-outbound-date",
        ),
        pytest.param(
            {
                "date": "2027-01-18",
                "transfer": {
                    "pickup": "Отель",
                    "dropoff": "Аэропорт Казань",
                    "time": "2027-01-18T18:00:00",
                },
            },
            id="return-after-checkout",
        ),
        pytest.param(
            {
                "date": "2027-01-17",
                "transfer": {
                    "pickup": "Отель",
                    "dropoff": "Аэропорт Казань",
                    "time": "2027-01-15T09:00:00",
                },
            },
            id="return-transfer-before-outbound",
        ),
        pytest.param(
            {
                "date": "2027-01-17",
                "transfer": {
                    "pickup": "Отель",
                    "dropoff": "Аэропорт Казань",
                    "time": "2027-01-16T18:00:00",
                },
            },
            id="return-transfer-before-return-date",
        ),
    ],
)
async def test_invalid_return_block_is_rejected(client: httpx.AsyncClient, return_block: dict):
    body = {**BODY, "return": return_block}
    response = await create_order(client, key="key-bad-return", body=body)

    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_blank_idempotency_key_is_rejected(client: httpx.AsyncClient):
    response = await client.post("/orders", json=BODY, headers={"Idempotency-Key": "   "})

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "MISSING_IDEMPOTENCY_KEY"


async def test_repeat_request_returns_same_order(
    client: httpx.AsyncClient, session_factory: async_sessionmaker[AsyncSession]
):
    first = await create_order(client, key="key-repeat")
    second = await create_order(client, key="key-repeat")

    assert first.status_code == 202
    assert second.status_code == 202
    assert second.headers["Idempotent-Replayed"] == "true"
    assert second.json()["id"] == first.json()["id"]
    assert await count_orders(session_factory) == 1


async def test_same_key_with_other_body_is_conflict(
    client: httpx.AsyncClient, session_factory: async_sessionmaker[AsyncSession]
):
    await create_order(client, key="key-conflict")

    response = await create_order(client, key="key-conflict", body=OTHER_BODY)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert await count_orders(session_factory) == 1


async def test_key_order_in_body_does_not_matter(client: httpx.AsyncClient):
    """Тело нормализуется: порядок ключей не делает запрос другим."""
    first = await create_order(client, key="key-order")
    second = await create_order(client, key="key-order", body=dict(reversed(list(BODY.items()))))

    assert second.status_code == 202
    assert second.headers["Idempotent-Replayed"] == "true"
    assert second.json()["id"] == first.json()["id"]


async def test_validation_error_has_unified_format(client: httpx.AsyncClient):
    response = await client.post(
        "/orders", json=["not", "an", "object"], headers={"Idempotency-Key": "key-bad"}
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_get_order_returns_steps(client: httpx.AsyncClient):
    created = await create_order(client, key="key-get")

    response = await client.get(f"/orders/{created.json()['id']}")

    assert response.status_code == 200
    assert response.json()["id"] == created.json()["id"]
    assert len(response.json()["steps"]) == 4


async def test_unknown_order_returns_404(client: httpx.AsyncClient):
    response = await client.get(f"/orders/{uuid.uuid4()}")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "ORDER_NOT_FOUND"


async def test_list_orders_is_paginated(
    client: httpx.AsyncClient, session_factory: async_sessionmaker[AsyncSession]
):
    base = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    created = []
    for index in range(3):
        response = await create_order(client, key=f"key-list-{index}")
        created.append(uuid.UUID(response.json()["id"]))
    # Разные моменты создания, чтобы порядок был детерминированным.
    async with session_factory() as session, session.begin():
        for index, order_id in enumerate(created):
            await session.execute(
                update(Order)
                .where(Order.id == order_id)
                .values(created_at=base + timedelta(minutes=index))
            )

    first_page = await client.get("/orders", params={"limit": 2})
    second_page = await client.get("/orders", params={"limit": 2, "offset": 2})

    assert first_page.status_code == 200
    body = first_page.json()
    assert body["total"] == 3
    assert body["limit"] == 2
    assert body["offset"] == 0
    # Новые сверху: последний созданный — первым.
    assert [item["id"] for item in body["items"]] == [str(created[2]), str(created[1])]
    assert [item["id"] for item in second_page.json()["items"]] == [str(created[0])]


async def test_list_orders_limit_is_validated(client: httpx.AsyncClient):
    response = await client.get("/orders", params={"limit": 0})

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_events_are_returned_in_order(client: httpx.AsyncClient):
    created = await create_order(client, key="key-events")

    response = await client.get(f"/orders/{created.json()['id']}/events")

    assert response.status_code == 200
    items = response.json()["items"]
    assert [item["type"] for item in items] == ["ORDER_CREATED"]
    assert items[0]["data"]["idempotencyKey"] == "key-events"


async def test_events_of_unknown_order_return_404(client: httpx.AsyncClient):
    response = await client.get(f"/orders/{uuid.uuid4()}/events")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "ORDER_NOT_FOUND"


async def test_health_and_ready(client: httpx.AsyncClient):
    health = await client.get("/health")
    ready = await client.get("/ready")

    assert health.status_code == 200
    assert health.json() == {"status": "ok", "migration": None}
    assert ready.status_code == 200
    assert ready.json()["status"] == "ready"
    assert ready.json()["migration"] == "0001_initial"
