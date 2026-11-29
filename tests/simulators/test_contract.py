"""Контрактные тесты каркаса имитаторов (ORCH-6).

Проверяют то, что обещано контрактом: идемпотентность, «надгробия», переходы
состояний, режимы сбоев и сохранение состояния в PostgreSQL (в том числе
«после перезапуска» — состояние читается новым подключением).
"""

from __future__ import annotations

import time
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from orchestrator.database import create_session_factory
from orchestrator.domain.statuses import Supplier
from simulators.app import create_app
from simulators.schemas import AirlinePayload

pytestmark = pytest.mark.storage

PAYLOAD: dict[str, Any] = {
    "passenger": {"firstName": "Тест", "lastName": "Тестов"},
    "from": "Казань",
    "to": "Москва",
    "date": "2026-12-20",
}


def reserve_body(key: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """Тело запроса резервирования по контракту."""
    return {"idempotencyKey": key, "orderId": key.split("_")[0], "payload": payload or PAYLOAD}


async def reserve(
    client: httpx.AsyncClient, key: str, payload: dict[str, Any] | None = None
) -> httpx.Response:
    return await client.post("/v1/reservations", json=reserve_body(key, payload))


async def set_rule(client: httpx.AsyncClient, **rule: Any) -> httpx.Response:
    return await client.put("/admin/behavior", json=rule)


# ---------- идемпотентность ----------


async def test_reserve_is_idempotent(client: httpx.AsyncClient):
    first = await reserve(client, "o1_AIRLINE")
    second = await reserve(client, "o1_AIRLINE")

    assert first.status_code == 200
    assert first.json()["status"] == "RESERVED"
    assert first.json()["reservationId"]
    assert second.json()["reservationId"] == first.json()["reservationId"]
    assert second.json()["updatedAt"] == first.json()["updatedAt"]
    records = (await client.get("/admin/reservations")).json()
    assert len(records) == 1


async def test_same_key_with_other_data_is_conflict(client: httpx.AsyncClient):
    await reserve(client, "o2_AIRLINE")

    response = await reserve(client, "o2_AIRLINE", {**PAYLOAD, "to": "Сочи"})

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert len((await client.get("/admin/reservations")).json()) == 1


async def test_invalid_payload_is_rejected(client: httpx.AsyncClient):
    response = await reserve(client, "o3_AIRLINE", {"passenger": {"firstName": "А"}})

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_REQUEST"


# ---------- состояния и «надгробия» ----------


async def test_get_status_of_unknown_key_is_not_found(client: httpx.AsyncClient):
    response = await client.get("/v1/reservations/unknown_AIRLINE")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"


async def test_confirm_and_cancel_state_machine(client: httpx.AsyncClient):
    key = "o4_AIRLINE"
    await reserve(client, key)

    confirmed = await client.post(f"/v1/reservations/{key}/confirm")
    assert confirmed.status_code == 200
    assert confirmed.json()["status"] == "CONFIRMED"

    cancelled = await client.post(f"/v1/reservations/{key}/cancel")
    assert cancelled.json()["status"] == "CANCELLED"
    # Отмена идемпотентна.
    assert (await client.post(f"/v1/reservations/{key}/cancel")).json()["status"] == "CANCELLED"
    # Подтвердить отменённую бронь нельзя.
    conflict = await client.post(f"/v1/reservations/{key}/confirm")
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "CONFLICT"


async def test_confirm_of_unknown_key_is_not_found(client: httpx.AsyncClient):
    response = await client.post("/v1/reservations/unknown_AIRLINE/confirm")

    assert response.status_code == 404


async def test_cancel_before_reserve_creates_tombstone(client: httpx.AsyncClient):
    """Отмена до брони оставляет надгробие, запоздавший reserve его не оживляет."""
    tombstone = await client.post("/v1/reservations/late_AIRLINE/cancel")

    assert tombstone.json()["status"] == "CANCELLED"
    assert tombstone.json()["reservationId"] is None

    late = await reserve(client, "late_AIRLINE")

    assert late.json()["status"] == "CANCELLED"
    assert late.json()["reservationId"] is None
    assert len((await client.get("/admin/reservations")).json()) == 1


async def test_confirmed_state_is_stable(client: httpx.AsyncClient):
    """§5: в `CONFIRMED` и `reserve`, и `confirm` возвращают `CONFIRMED`."""
    key = "confirmed_AIRLINE"
    first = await reserve(client, key)
    assert (await client.post(f"/v1/reservations/{key}/confirm")).json()["status"] == "CONFIRMED"

    again = await reserve(client, key)

    assert again.status_code == 200
    assert again.json()["status"] == "CONFIRMED"
    assert again.json()["reservationId"] == first.json()["reservationId"]

    confirmed = await client.post(f"/v1/reservations/{key}/confirm")
    assert confirmed.status_code == 200
    assert confirmed.json()["status"] == "CONFIRMED"
    assert len((await client.get("/admin/reservations")).json()) == 1


async def test_rejected_state_is_stable(client: httpx.AsyncClient):
    """§5: в `REJECTED` повторный `reserve` возвращает `REJECTED`, `confirm` — `409`."""
    key = "rejected_AIRLINE"
    await set_rule(client, operation="reserve", mode="REJECT", times=1)
    rejected = await reserve(client, key)
    assert rejected.json()["status"] == "REJECTED"

    assert (await reserve(client, key)).json()["status"] == "REJECTED"

    conflict = await client.post(f"/v1/reservations/{key}/confirm")
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "CONFLICT"
    # Отмена отказавшую бронь не оживляет.
    assert (await client.post(f"/v1/reservations/{key}/cancel")).json()["status"] == "REJECTED"
    assert len((await client.get("/admin/reservations")).json()) == 1


async def test_state_is_written_to_postgres(
    client: httpx.AsyncClient, sim_engine: AsyncEngine
) -> None:
    """Состояние операции видно и в API, и прямым `SELECT` (ORCH-6)."""
    await set_rule(client, operation="reserve", mode="DELAY", delayMs=1, times=2)
    reserved = await reserve(client, "db_AIRLINE")
    await client.post("/v1/reservations/db_AIRLINE/confirm")

    async with sim_engine.connect() as connection:
        row = (
            (
                await connection.execute(
                    text("""
                        SELECT supplier, status, reservation_id AS "reservationId",
                               request_hash AS "requestHash", payload ->> 'to' AS "toCity"
                          FROM simulators.reservations
                         WHERE supplier = 'AIRLINE' AND idempotency_key = 'db_AIRLINE'
                    """)
                )
            )
            .mappings()
            .one()
        )
        rules = (
            (
                await connection.execute(
                    text("""
                        SELECT operation, mode, times_left AS "timesLeft"
                          FROM simulators.behavior
                         WHERE supplier = 'AIRLINE'
                    """)
                )
            )
            .mappings()
            .all()
        )

    assert row["supplier"] == "AIRLINE"
    assert row["status"] == "CONFIRMED"
    assert row["reservationId"] == reserved.json()["reservationId"]
    assert len(row["requestHash"]) == 64  # SHA-256 нормализованного тела reserve
    assert row["toCity"] == PAYLOAD["to"]

    # `DELAY` на reserve потратил одну попытку из двух, но пережил confirm.
    assert [dict(rule) for rule in rules] == [
        {"operation": "reserve", "mode": "DELAY", "timesLeft": 1}
    ]
    # В API те же данные.
    [entry] = (await client.get("/admin/reservations")).json()
    assert entry["idempotencyKey"] == "db_AIRLINE"
    assert entry["reservationId"] == row["reservationId"]
    assert entry["status"] == row["status"]


# ---------- режимы сбоев ----------


async def test_reject_mode_applies_times_then_returns_to_ok(client: httpx.AsyncClient):
    await set_rule(client, operation="reserve", mode="REJECT", times=2)

    first = await reserve(client, "r1_AIRLINE")
    second = await reserve(client, "r2_AIRLINE")
    third = await reserve(client, "r3_AIRLINE")

    assert first.json()["status"] == "REJECTED"
    assert first.json()["reason"] == "NO_AVAILABILITY"
    assert second.json()["status"] == "REJECTED"
    assert third.json()["status"] == "RESERVED"
    rules = (await client.get("/admin/behavior")).json()
    assert rules == [{"operation": "reserve", "mode": "REJECT", "delayMs": 0, "times": 0}]


async def test_reject_mode_without_times_does_not_expire(client: httpx.AsyncClient):
    await set_rule(client, operation="reserve", mode="REJECT")

    assert (await reserve(client, "r4_AIRLINE")).json()["status"] == "REJECTED"
    assert (await reserve(client, "r5_AIRLINE")).json()["status"] == "REJECTED"
    assert len((await client.get("/admin/reservations")).json()) == 2


async def test_error_mode_returns_500_and_does_not_book(client: httpx.AsyncClient):
    await set_rule(client, operation="reserve", mode="ERROR", times=1)

    response = await reserve(client, "e1_AIRLINE")

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "INTERNAL_ERROR"
    assert (await client.get("/admin/reservations")).json() == []


async def test_error_mode_works_for_cancel_and_get_status(client: httpx.AsyncClient):
    """Раньше ERROR нельзя было выставить на cancel — без этого не показать сбой компенсации."""
    key = "e2_AIRLINE"
    await reserve(client, key)

    assert (await set_rule(client, operation="cancel", mode="ERROR", times=1)).status_code == 200
    failed_cancel = await client.post(f"/v1/reservations/{key}/cancel")

    assert failed_cancel.status_code == 500
    # Операция не выполнена: бронь осталась как была.
    assert (await client.get(f"/v1/reservations/{key}")).json()["status"] == "RESERVED"

    await set_rule(client, operation="getStatus", mode="ERROR", times=1)
    assert (await client.get(f"/v1/reservations/{key}")).status_code == 500


async def test_duplicate_mode_creates_second_booking(client: httpx.AsyncClient):
    """DUPLICATE ломает идемпотентность: на повтор выдаётся новая бронь."""
    await set_rule(client, operation="reserve", mode="DUPLICATE", times=1)

    first = await reserve(client, "d1_AIRLINE")
    duplicate = await reserve(client, "d1_AIRLINE")
    third = await reserve(client, "d1_AIRLINE")

    assert duplicate.json()["reservationId"] != first.json()["reservationId"]
    # Правило израсходовано: дальше снова идемпотентно.
    assert third.json()["reservationId"] == first.json()["reservationId"]

    records = (await client.get("/admin/reservations")).json()
    assert len(records) == 2, "обычная бронь и запись режима DUPLICATE"
    # Состояние по ключу берётся из основной записи.
    assert (await client.get("/v1/reservations/d1_AIRLINE")).json()["reservationId"] == (
        first.json()["reservationId"]
    )


async def test_duplicate_mode_does_not_stick_after_exhaustion(client: httpx.AsyncClient):
    """`times=1` даёт ровно один дубль — правило не тратится на первую бронь."""
    await set_rule(client, operation="reserve", mode="DUPLICATE", times=1)

    first = await reserve(client, "d2_AIRLINE")
    duplicate = await reserve(client, "d2_AIRLINE")
    assert duplicate.json()["reservationId"] != first.json()["reservationId"]

    assert (await client.get("/admin/reservations")).json().__len__() == 2, (
        "вторая запись — только от режима DUPLICATE"
    )


async def test_delay_mode_delays_response(client: httpx.AsyncClient):
    await set_rule(client, operation="reserve", mode="DELAY", delayMs=200, times=1)

    started = time.monotonic()
    response = await reserve(client, "del_AIRLINE")
    elapsed = time.monotonic() - started

    assert response.json()["status"] == "RESERVED"
    assert elapsed >= 0.2


async def test_timeout_after_success_confirms_but_answers_late(client: httpx.AsyncClient):
    key = "t1_AIRLINE"
    await reserve(client, key)
    await set_rule(client, operation="confirm", mode="TIMEOUT_AFTER_SUCCESS", times=1)

    started = time.monotonic()
    response = await client.post(f"/v1/reservations/{key}/confirm")
    elapsed = time.monotonic() - started

    # Операция выполнена, но ответ приходит позже таймаута оркестратора.
    assert response.json()["status"] == "CONFIRMED"
    assert elapsed >= 1.0
    assert (await client.get(f"/v1/reservations/{key}")).json()["status"] == "CONFIRMED"


async def test_crash_mode_consumes_rule_before_exit(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """CRASH завершает процесс, но правило уже израсходовано (иначе демо зациклится)."""

    class SimulatedCrash(Exception):
        pass

    def fake_exit(code: int) -> None:
        raise SimulatedCrash(code)

    await set_rule(client, operation="reserve", mode="CRASH", times=1)
    monkeypatch.setattr("simulators.app.os._exit", fake_exit)

    with pytest.raises(SimulatedCrash):
        await reserve(client, "c1_AIRLINE")

    rules = (await client.get("/admin/behavior")).json()
    assert rules[0]["times"] == 0


# ---------- админ-API ----------


async def test_admin_rejects_unknown_combination(client: httpx.AsyncClient):
    response = await set_rule(client, operation="confirm", mode="DUPLICATE")

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "INVALID_BEHAVIOR_RULE"
    assert "reserve" in response.json()["error"]["message"]


async def test_admin_can_be_disabled(monkeypatch: pytest.MonkeyPatch, sim_engine):
    monkeypatch.setenv("SIMULATOR_ADMIN_ENABLED", "0")
    app: FastAPI = create_app(Supplier.AIRLINE, AirlinePayload)
    app.state.session_factory = create_session_factory(sim_engine)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://sim") as client:
        assert (await client.get("/admin/behavior")).status_code == 404
        assert (await client.get("/v1/reservations/unknown_AIRLINE")).status_code == 404


async def test_admin_reset_clears_state_and_rules(client: httpx.AsyncClient):
    await reserve(client, "reset_AIRLINE")
    await set_rule(client, operation="reserve", mode="REJECT")

    assert (await client.post("/admin/reset")).status_code == 204

    assert (await client.get("/admin/reservations")).json() == []
    assert (await client.get("/admin/behavior")).json() == []
    assert (await client.get("/v1/reservations/reset_AIRLINE")).status_code == 404


# ---------- сохранение состояния ----------


async def test_state_survives_restart(client: httpx.AsyncClient, sim_engine):
    """Состояние живёт в PostgreSQL: новый процесс видит те же брони и правила."""
    await reserve(client, "srv_AIRLINE")
    await set_rule(client, operation="reserve", mode="REJECT", times=3)

    restarted: FastAPI = create_app(Supplier.AIRLINE, AirlinePayload)
    restarted.state.session_factory = create_session_factory(sim_engine)
    transport = httpx.ASGITransport(app=restarted)
    async with httpx.AsyncClient(transport=transport, base_url="http://sim") as new_client:
        booking = await new_client.get("/v1/reservations/srv_AIRLINE")
        rules = await new_client.get("/admin/behavior")

    assert booking.json()["status"] == "RESERVED"
    assert rules.json()[0]["mode"] == "REJECT"
    assert rules.json()[0]["times"] == 3
