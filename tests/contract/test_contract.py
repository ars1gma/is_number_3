"""Контрактные тесты имитаторов (ORCH-21, маркер `contract`).

Проверяют `contracts/supplier.md`: операции §3, состояние × операцию §5,
идемпотентность §2.1, режимы сбоев §8 и фактическое состояние в PostgreSQL.
Каждый тест идёт по всем четырём поставщикам; адреса — из `SUPPLIER_*_URL`,
payload — из §7. Без поднятого стенда тесты скипаются (см. `conftest.py`).
"""

from __future__ import annotations

import copy
import json
import time
from typing import Any

import httpx
import pytest

from .conftest import (
    ROUND_TRIP_PARAMS,
    ROUND_TRIP_PAYLOADS,
    SIMULATOR_PARAMS,
    Simulator,
    SimulatorDb,
    cancel,
    clear_behavior,
    confirm,
    get_behavior,
    get_reservations,
    get_status,
    other_simulator,
    records_for_key,
    reserve,
    set_behavior,
)

pytestmark = pytest.mark.contract


def changed_payload(simulator: Simulator) -> dict[str, Any]:
    """Тот же payload, но с другим именем — тело запроса считается другим."""
    payload = copy.deepcopy(simulator.payload)
    payload[simulator.person_field]["firstName"] = "Пётр"
    return payload


def broken_payload(simulator: Simulator) -> dict[str, Any]:
    """Payload без обязательного блока — поставщик обязан ответить 400."""
    payload = copy.deepcopy(simulator.payload)
    payload.pop(simulator.person_field)
    return payload


# --- §3: операции -----------------------------------------------------------


@pytest.mark.parametrize("simulator", SIMULATOR_PARAMS)
async def test_health(client: httpx.AsyncClient, simulator: Simulator) -> None:
    response = await client.get(f"{simulator.url}/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@pytest.mark.parametrize("simulator", SIMULATOR_PARAMS)
async def test_reserve_creates_single_reservation(
    client: httpx.AsyncClient, simulator: Simulator, db: SimulatorDb
) -> None:
    key = simulator.key()

    created = await reserve(client, simulator, key=key)

    assert created.status_code == 200, created.text
    body = created.json()
    assert body["status"] == "RESERVED"
    assert body["reservationId"]

    status = await get_status(client, simulator, key)
    assert status.status_code == 200
    assert status.json()["reservationId"] == body["reservationId"]
    assert status.json()["status"] == "RESERVED"

    records = records_for_key(await get_reservations(client, simulator), key)
    assert len(records) == 1, "одна бронь на ключ"

    stored = await db.reservations(simulator.supplier)
    assert [(row["status"], row["reservation_id"]) for row in stored] == [
        ("RESERVED", body["reservationId"])
    ]


@pytest.mark.parametrize("simulator", SIMULATOR_PARAMS)
async def test_confirm_then_cancel(
    client: httpx.AsyncClient, simulator: Simulator, db: SimulatorDb
) -> None:
    key = simulator.key()
    reserved = (await reserve(client, simulator, key=key)).json()

    confirmed = await confirm(client, simulator, key)
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["status"] == "CONFIRMED"
    assert confirmed.json()["reservationId"] == reserved["reservationId"]
    assert (await get_status(client, simulator, key)).json()["status"] == "CONFIRMED"

    cancelled = await cancel(client, simulator, key)
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "CANCELLED"
    # `cancel` идемпотентен: повтор не меняет результат.
    repeated = await cancel(client, simulator, key)
    assert repeated.json()["status"] == "CANCELLED"
    assert (await get_status(client, simulator, key)).json()["status"] == "CANCELLED"

    stored = await db.reservations(simulator.supplier)
    assert [(row["status"], row["reservation_id"]) for row in stored] == [
        ("CANCELLED", reserved["reservationId"])
    ]


@pytest.mark.parametrize("simulator", SIMULATOR_PARAMS)
async def test_unknown_key_is_not_found(client: httpx.AsyncClient, simulator: Simulator) -> None:
    key = simulator.key()

    status = await get_status(client, simulator, key)
    assert status.status_code == 404
    assert status.json()["error"]["code"] == "NOT_FOUND"

    confirmation = await confirm(client, simulator, key)
    assert confirmation.status_code == 404
    assert confirmation.json()["error"]["code"] == "NOT_FOUND"


@pytest.mark.parametrize("simulator", SIMULATOR_PARAMS)
async def test_cancel_before_reserve_creates_tombstone(
    client: httpx.AsyncClient, simulator: Simulator, db: SimulatorDb
) -> None:
    key = simulator.key()

    tombstone = await cancel(client, simulator, key)
    assert tombstone.status_code == 200
    assert tombstone.json()["status"] == "CANCELLED"
    assert tombstone.json()["reservationId"] is None

    # Запоздавший reserve возвращает надгробие и брони не создаёт.
    late = await reserve(client, simulator, key=key)
    assert late.status_code == 200
    assert late.json()["status"] == "CANCELLED"
    assert late.json()["reservationId"] is None

    stored = await db.reservations(simulator.supplier)
    assert [(row["status"], row["reservation_id"]) for row in stored] == [("CANCELLED", None)]


# --- §5: состояние × операция ----------------------------------------------


@pytest.mark.parametrize("simulator", SIMULATOR_PARAMS)
async def test_matrix_confirmed(client: httpx.AsyncClient, simulator: Simulator) -> None:
    key = simulator.key()
    reserved = (await reserve(client, simulator, key=key)).json()
    (await confirm(client, simulator, key)).raise_for_status()

    repeated_reserve = await reserve(client, simulator, key=key)
    assert repeated_reserve.json()["status"] == "CONFIRMED"
    assert repeated_reserve.json()["reservationId"] == reserved["reservationId"]

    repeated_confirm = await confirm(client, simulator, key)
    assert repeated_confirm.json()["status"] == "CONFIRMED"

    assert (await cancel(client, simulator, key)).json()["status"] == "CANCELLED"


@pytest.mark.parametrize("simulator", SIMULATOR_PARAMS)
async def test_matrix_cancelled(
    client: httpx.AsyncClient, simulator: Simulator, db: SimulatorDb
) -> None:
    key = simulator.key()
    reserved = (await reserve(client, simulator, key=key)).json()
    (await cancel(client, simulator, key)).raise_for_status()

    repeated_reserve = await reserve(client, simulator, key=key)
    assert repeated_reserve.json()["status"] == "CANCELLED"
    assert len(await db.reservations(simulator.supplier)) == 1, "второй брони нет"

    conflict = await confirm(client, simulator, key)
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "CONFLICT"

    assert (await cancel(client, simulator, key)).json()["status"] == "CANCELLED"
    assert (await get_status(client, simulator, key)).json()["reservationId"] == (
        reserved["reservationId"]
    )


# --- §2.1 и §7: идемпотентность и payload ----------------------------------


@pytest.mark.parametrize("simulator", SIMULATOR_PARAMS)
async def test_repeat_reserve_is_idempotent(
    client: httpx.AsyncClient, simulator: Simulator, db: SimulatorDb
) -> None:
    key = simulator.key()

    first = (await reserve(client, simulator, key=key)).json()
    second = await reserve(client, simulator, key=key)

    assert second.status_code == 200
    assert second.json()["reservationId"] == first["reservationId"]
    assert len(await db.reservations(simulator.supplier)) == 1
    assert len(records_for_key(await get_reservations(client, simulator), key)) == 1


@pytest.mark.parametrize("simulator", SIMULATOR_PARAMS)
async def test_same_key_with_other_body_is_conflict(
    client: httpx.AsyncClient, simulator: Simulator, db: SimulatorDb
) -> None:
    key = simulator.key()
    first = (await reserve(client, simulator, key=key)).json()

    conflict = await reserve(client, simulator, key=key, payload=changed_payload(simulator))

    assert conflict.status_code == 422
    assert conflict.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    # Состояние не изменилось и второй брони не появилось.
    status = await get_status(client, simulator, key)
    assert status.json()["status"] == "RESERVED"
    assert status.json()["reservationId"] == first["reservationId"]
    assert len(await db.reservations(simulator.supplier)) == 1


@pytest.mark.parametrize("simulator", SIMULATOR_PARAMS)
async def test_invalid_payload_is_rejected(
    client: httpx.AsyncClient, simulator: Simulator, db: SimulatorDb
) -> None:
    key = simulator.key()

    response = await reserve(client, simulator, key=key, payload=broken_payload(simulator))

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_REQUEST"
    assert records_for_key(await get_reservations(client, simulator), key) == []
    assert await db.reservations(simulator.supplier) == []


@pytest.mark.parametrize("simulator", ROUND_TRIP_PARAMS)
async def test_return_trip_payload_is_accepted(
    client: httpx.AsyncClient, simulator: Simulator, db: SimulatorDb
) -> None:
    """Обратный путь (§7) принимается и сохраняется: одна бронь на обе стороны."""
    payload = ROUND_TRIP_PAYLOADS[simulator.supplier]
    key = simulator.key()

    created = await reserve(client, simulator, key=key, payload=payload)

    assert created.status_code == 200, created.text
    assert created.json()["status"] == "RESERVED"

    stored = await db.fetch(
        """
        SELECT payload FROM simulators.reservations
         WHERE supplier = :supplier AND idempotency_key = :key
        """,
        supplier=simulator.supplier,
        key=key,
    )
    assert len(stored) == 1, "одна бронь на маршрут туда и обратно"
    saved = stored[0]["payload"]
    saved = saved if isinstance(saved, dict) else json.loads(saved)
    for field, value in payload.items():
        assert saved[field] == value, field


@pytest.mark.parametrize("simulator", ROUND_TRIP_PARAMS)
async def test_invalid_return_leg_is_rejected(
    client: httpx.AsyncClient, simulator: Simulator
) -> None:
    """Обратный рейс/трансфер раньше прямого — ошибка запроса, а не бронь."""
    payload = copy.deepcopy(ROUND_TRIP_PAYLOADS[simulator.supplier])
    if simulator.supplier == "AIRLINE":
        payload["returnDate"] = payload["date"]
    else:
        payload["return"]["time"] = payload["time"]

    response = await reserve(client, simulator, payload=payload)

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_REQUEST"


# --- §8: режимы сбоев ------------------------------------------------------


@pytest.mark.parametrize("simulator", SIMULATOR_PARAMS)
async def test_reject_on_reserve(
    client: httpx.AsyncClient, simulator: Simulator, db: SimulatorDb
) -> None:
    await set_behavior(client, simulator, "reserve", "REJECT", times=1)
    key = simulator.key()

    rejected = await reserve(client, simulator, key=key)

    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["status"] == "REJECTED"
    assert rejected.json()["reason"] == "NO_AVAILABILITY"
    assert rejected.json()["reservationId"] is None

    stored = await db.reservations(simulator.supplier)
    assert [(row["status"], row["reservation_id"]) for row in stored] == [("REJECTED", None)]

    # Правило израсходовано: следующая бронь проходит.
    assert (await reserve(client, simulator)).json()["status"] == "RESERVED"
    assert (await get_behavior(client, simulator))[0]["times"] == 0


@pytest.mark.parametrize("simulator", SIMULATOR_PARAMS)
async def test_reject_on_confirm(
    client: httpx.AsyncClient, simulator: Simulator, db: SimulatorDb
) -> None:
    key = simulator.key()
    (await reserve(client, simulator, key=key)).raise_for_status()
    await set_behavior(client, simulator, "confirm", "REJECT", times=1)

    conflict = await confirm(client, simulator, key)

    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["error"]["code"] == "CONFLICT"
    assert (await get_status(client, simulator, key)).json()["status"] == "CANCELLED"
    assert [row["status"] for row in await db.reservations(simulator.supplier)] == ["CANCELLED"]


@pytest.mark.parametrize("simulator", SIMULATOR_PARAMS)
async def test_rejected_booking_matrix(
    client: httpx.AsyncClient, simulator: Simulator, db: SimulatorDb
) -> None:
    """Состояние `REJECTED`: reserve и cancel возвращают REJECTED, confirm — 409."""
    await set_behavior(client, simulator, "reserve", "REJECT", times=1)
    key = simulator.key()
    (await reserve(client, simulator, key=key)).raise_for_status()

    repeated = await reserve(client, simulator, key=key)
    assert repeated.json()["status"] == "REJECTED"

    conflict = await confirm(client, simulator, key)
    assert conflict.status_code == 409

    assert (await cancel(client, simulator, key)).json()["status"] == "REJECTED"
    assert len(await db.reservations(simulator.supplier)) == 1


@pytest.mark.parametrize("simulator", SIMULATOR_PARAMS)
async def test_error_mode_does_not_change_state(
    client: httpx.AsyncClient, simulator: Simulator, db: SimulatorDb
) -> None:
    # ERROR на reserve: 500 и брони нет.
    await set_behavior(client, simulator, "reserve", "ERROR", times=1)
    key = simulator.key()
    failed_reserve = await reserve(client, simulator, key=key)

    assert failed_reserve.status_code == 500
    assert failed_reserve.json()["error"]["code"] == "INTERNAL_ERROR"
    assert await db.reservations(simulator.supplier) == []

    # ERROR на cancel: 500, бронь остаётся RESERVED.
    await clear_behavior(client, simulator)
    (await reserve(client, simulator, key=key)).raise_for_status()
    await set_behavior(client, simulator, "cancel", "ERROR", times=1)
    failed_cancel = await cancel(client, simulator, key)

    assert failed_cancel.status_code == 500
    assert (await get_status(client, simulator, key)).json()["status"] == "RESERVED"
    assert [row["status"] for row in await db.reservations(simulator.supplier)] == ["RESERVED"]


@pytest.mark.parametrize("simulator", SIMULATOR_PARAMS)
async def test_delay_mode_delays_response(
    client: httpx.AsyncClient, simulator: Simulator, db: SimulatorDb
) -> None:
    await set_behavior(client, simulator, "reserve", "DELAY", times=1, delay_ms=300)

    started = time.monotonic()
    response = await reserve(client, simulator)
    elapsed = time.monotonic() - started

    assert response.status_code == 200
    assert response.json()["status"] == "RESERVED"
    assert elapsed >= 0.3, f"ответ пришёл за {elapsed:.2f} с, задержка не сработала"
    assert len(await db.reservations(simulator.supplier)) == 1


@pytest.mark.parametrize("simulator", SIMULATOR_PARAMS)
async def test_duplicate_mode_creates_second_booking(
    client: httpx.AsyncClient, simulator: Simulator, db: SimulatorDb
) -> None:
    key = simulator.key()
    original = (await reserve(client, simulator, key=key)).json()
    await set_behavior(client, simulator, "reserve", "DUPLICATE", times=1)

    duplicate = await reserve(client, simulator, key=key)

    assert duplicate.status_code == 200
    assert duplicate.json()["reservationId"] != original["reservationId"]
    # Состояние по ключу — по-прежнему основная бронь.
    assert (await get_status(client, simulator, key)).json()["reservationId"] == (
        original["reservationId"]
    )
    stored = await db.reservations(simulator.supplier)
    assert [row["reservation_id"] for row in stored] == [original["reservationId"]]
    assert await db.duplicates(simulator.supplier) == 1


@pytest.mark.parametrize("simulator", SIMULATOR_PARAMS)
async def test_timeout_after_success_applies_operation(
    client: httpx.AsyncClient, simulator: Simulator, db: SimulatorDb
) -> None:
    key = simulator.key()
    (await reserve(client, simulator, key=key)).raise_for_status()
    await set_behavior(client, simulator, "confirm", "TIMEOUT_AFTER_SUCCESS", times=1)

    started = time.monotonic()
    # Имитатор держит соединение дольше таймаута оркестратора, поэтому свой
    # таймаут клиента увеличиваем: ответ придёт, но позже.
    response = await client.post(f"{simulator.url}/v1/reservations/{key}/confirm", timeout=60)
    elapsed = time.monotonic() - started

    assert response.status_code == 200
    assert response.json()["status"] == "CONFIRMED"
    assert elapsed >= 1.0, f"ответ пришёл за {elapsed:.2f} с — режим не сработал"
    assert [row["status"] for row in await db.reservations(simulator.supplier)] == ["CONFIRMED"]


# --- изоляция поставщиков ---------------------------------------------------


@pytest.mark.parametrize("simulator", SIMULATOR_PARAMS)
async def test_suppliers_are_isolated(
    client: httpx.AsyncClient, simulator: Simulator, db: SimulatorDb
) -> None:
    neighbour = other_simulator(simulator)
    key = simulator.key()

    first = await reserve(client, simulator, key=key)
    second = await reserve(client, neighbour, key=key)

    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["reservationId"] != second.json()["reservationId"]
    # Один и тот же ключ живёт у каждого поставщика своей записью.
    for target in (simulator, neighbour):
        rows = await db.fetch(
            """
            SELECT status FROM simulators.reservations
             WHERE supplier = :supplier AND idempotency_key = :key
            """,
            supplier=target.supplier,
            key=key,
        )
        assert [row["status"] for row in rows] == ["RESERVED"], target.supplier

    # Сбой одного поставщика не мешает другому.
    await set_behavior(client, simulator, "reserve", "ERROR", times=1)
    assert (await reserve(client, simulator)).status_code == 500
    still_working = await reserve(client, neighbour)
    assert still_working.status_code == 200
    assert still_working.json()["status"] == "RESERVED"
