from collections.abc import AsyncIterator

import httpx
import pytest

from orchestrator.config import Settings
from orchestrator.domain.statuses import Supplier
from simulators.app import create_app
from simulators.schemas import HotelPayload
from tests.conftest import run_alembic


@pytest.fixture(scope="session")
def simulator_migrations(settings: Settings, migrated_database: None) -> None:
    result = run_alembic(
        "-c", "simulators/alembic.ini", "upgrade", "head", database=settings.postgres_db_test
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.fixture
async def hotel(
    settings: Settings, simulator_migrations: None, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[httpx.AsyncClient]:
    test_settings = settings.model_copy(update={"postgres_db": settings.postgres_db_test})
    monkeypatch.setattr("simulators.app.get_settings", lambda: test_settings)
    monkeypatch.setenv("SIMULATOR_ADMIN_ENABLED", "1")
    app = create_app(Supplier.HOTEL, HotelPayload)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://hotel"
        ) as client,
    ):
        yield client


def booking(order_id: str) -> dict:
    return {
        "orderId": order_id,
        "idempotencyKey": f"{order_id}_HOTEL",
        "payload": {
            "guest": {"firstName": "Ivan", "lastName": "Ivanov"},
            "city": "Moscow",
            "checkIn": "2027-01-15",
            "checkOut": "2027-01-17",
        },
    }


async def test_incomplete_request_is_rejected_before_creating_reservation(hotel: httpx.AsyncClient):
    body = booking("invalid")
    del body["payload"]["guest"]

    response = await hotel.post("/v1/reservations", json=body)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_REQUEST"
    status = await hotel.get(f"/v1/reservations/{body['idempotencyKey']}")
    assert status.status_code == 404


async def test_duplicate_mode_returns_second_id_but_key_still_targets_original(
    hotel: httpx.AsyncClient,
):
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
