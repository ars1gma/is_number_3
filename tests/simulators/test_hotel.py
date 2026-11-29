"""Тесты имитатора гостиницы (ORCH-8): payload по контракту и режим DUPLICATE.

Каркас проверяется отдельно (`test_contract.py` на авиакомпании); здесь важны
схема `payload` гостиницы и поведение «подмены идемпотентности» на второй
сущности.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncEngine

from orchestrator.database import create_session_factory
from orchestrator.domain.statuses import Supplier
from simulators.app import create_app
from simulators.schemas import HotelPayload

pytestmark = pytest.mark.storage


@pytest.fixture
def hotel_app(sim_engine: AsyncEngine) -> FastAPI:
    """Приложение гостиницы с тестовой базой."""
    app = create_app(Supplier.HOTEL, HotelPayload)
    app.state.session_factory = create_session_factory(sim_engine)
    return app


@pytest.fixture
async def hotel(hotel_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    """HTTP-клиент гостиницы поверх ASGI."""
    transport = httpx.ASGITransport(app=hotel_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://hotel") as client:
        yield client


def booking(order_id: str) -> dict[str, Any]:
    """Тело резервирования по контракту: guest, city, checkIn, checkOut."""
    return {
        "orderId": order_id,
        "idempotencyKey": f"{order_id}_HOTEL",
        "payload": {
            "guest": {"firstName": "Иван", "lastName": "Иванов"},
            "city": "Москва",
            "checkIn": "2027-01-15",
            "checkOut": "2027-01-17",
        },
    }


async def test_incomplete_payload_is_rejected_before_creating_reservation(
    hotel: httpx.AsyncClient,
):
    body = booking("invalid")
    del body["payload"]["guest"]

    response = await hotel.post("/v1/reservations", json=body)

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_REQUEST"
    # Бронь не появилась: проверка тела идёт до операции.
    status = await hotel.get(f"/v1/reservations/{body['idempotencyKey']}")
    assert status.status_code == 404


async def test_checkout_must_be_after_checkin(hotel: httpx.AsyncClient):
    body = booking("dates")
    body["payload"]["checkOut"] = body["payload"]["checkIn"]

    response = await hotel.post("/v1/reservations", json=body)

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_REQUEST"


async def test_reserve_and_confirm_use_hotel_payload(hotel: httpx.AsyncClient):
    body = booking("stay")
    key = body["idempotencyKey"]

    reserved = (await hotel.post("/v1/reservations", json=body)).raise_for_status().json()
    assert reserved["status"] == "RESERVED"
    assert reserved["reservationId"]

    confirmed = (await hotel.post(f"/v1/reservations/{key}/confirm")).raise_for_status().json()
    assert confirmed["status"] == "CONFIRMED"
    assert confirmed["reservationId"] == reserved["reservationId"]


async def test_duplicate_mode_returns_second_id_but_key_still_targets_original(
    hotel: httpx.AsyncClient,
):
    """Режим DUPLICATE: повтор выдаёт новую бронь, но состояние по ключу — исходное."""
    body = booking("duplicate")
    key = body["idempotencyKey"]
    reservation_path = f"/v1/reservations/{key}"

    original = (await hotel.post("/v1/reservations", json=body)).raise_for_status().json()
    repeat = (await hotel.post("/v1/reservations", json=body)).raise_for_status().json()
    assert repeat == original
    original_id = original["reservationId"]
    assert original_id

    rule = {"operation": "reserve", "mode": "DUPLICATE", "times": 1}
    (await hotel.put("/admin/behavior", json=rule)).raise_for_status()
    duplicate = (await hotel.post("/v1/reservations", json=body)).raise_for_status().json()
    duplicate_id = duplicate["reservationId"]
    assert duplicate_id and duplicate_id != original_id
    assert duplicate["idempotencyKey"] == key

    stored = (await hotel.get(reservation_path)).raise_for_status().json()
    assert stored == original
    repeat = (await hotel.post("/v1/reservations", json=body)).raise_for_status().json()
    assert repeat == original

    cancelled = (await hotel.post(f"{reservation_path}/cancel")).raise_for_status().json()
    assert cancelled["reservationId"] == original_id
    assert cancelled["status"] == "CANCELLED"

    entries = (await hotel.get("/admin/reservations")).raise_for_status().json()
    matching = [entry for entry in entries if entry["idempotencyKey"] == key]
    assert len(matching) == 2
    assert {entry["reservationId"]: entry["status"] for entry in matching} == {
        original_id: "CANCELLED",
        duplicate_id: "RESERVED",
    }
