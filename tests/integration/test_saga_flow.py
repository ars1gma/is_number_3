"""Интеграционные сценарии оркестратора с четырьмя имитаторами (ORCH-22).

Полный цикл: `POST /orders` → PostgreSQL → воркер → Saga → имитаторы.
Проверяется фактическое состояние: статусы заказа и шагов из API, строки в
`public.orders`/`public.steps`, записи в `simulators.reservations` и журнал
событий. Сценарий с перезапуском воркера — в `test_worker_restart.py`.

Запуск (нужен поднятый стек):

    docker compose up -d --build --wait
    pytest -m integration
"""

from __future__ import annotations

import uuid

import httpx
import pytest

from tests.contract.conftest import SIMULATORS, get_reservations, set_behavior

from .conftest import (
    ORDER_BODY,
    OrchestratorDb,
    create_order,
    prepare_order,
    print_summary,
    simulator_records,
    wait_terminal,
)

pytestmark = pytest.mark.integration

#: Событие шага → статус, которым оно заканчивается (для сверки с API).
STEP_EVENT_STATUS = {
    "STEP_RESERVED": "RESERVED",
    "STEP_CONFIRMED": "CONFIRMED",
    "STEP_CANCELLED": "CANCELLED",
    "STEP_REJECTED": "REJECTED",
    "STEP_CANCEL_FAILED": "CANCEL_FAILED",
    "STEP_UNKNOWN": "UNKNOWN",
}


async def test_all_four_suppliers_are_confirmed(api: httpx.AsyncClient, db: OrchestratorDb) -> None:
    """Сценарий 1: успешное резервирование и подтверждение всех четырёх."""
    order, _ = await prepare_order(api, db)

    finished = await wait_terminal(api, order["id"])
    print_summary(finished)

    assert finished["status"] == "CONFIRMED"
    assert finished["failureReason"] is None
    assert {step["supplier"]: step["status"] for step in finished["steps"]} == {
        simulator.supplier: "CONFIRMED" for simulator in SIMULATORS
    }

    # Фактическое состояние в БД оркестратора.
    assert await db.order_status(order["id"]) == "CONFIRMED"
    assert {step["supplier"]: step["status"] for step in await db.steps(order["id"])} == {
        simulator.supplier: "CONFIRMED" for simulator in SIMULATORS
    }

    # У каждого поставщика — ровно одна подтверждённая бронь по ключу заказа.
    for simulator in SIMULATORS:
        records = await simulator_records(
            simulator, await get_reservations(api, simulator), order["id"]
        )
        assert [record["status"] for record in records] == ["CONFIRMED"], simulator.supplier
        assert records[0]["reservationId"], simulator.supplier


async def test_round_trip_order_confirms_both_legs(
    api: httpx.AsyncClient, db: OrchestratorDb
) -> None:
    """Поездка туда-обратно: обратный путь доходит до нужных поставщиков."""
    body = {
        **ORDER_BODY,
        "return": {
            "date": "2027-01-17",
            "transfer": {
                "pickup": "Отель",
                "dropoff": "Аэропорт Казань",
                "time": "2027-01-17T18:00:00",
            },
        },
    }
    created = await create_order(api, body=body)
    assert created.status_code == 202, created.text
    order = created.json()

    finished = await wait_terminal(api, order["id"])
    print_summary(finished)

    assert finished["status"] == "CONFIRMED"
    # Блок `return` сохранён в заказе как есть.
    assert finished["payload"]["return"] == body["return"]

    steps = {row["supplier"]: row for row in await db.steps(order["id"])}
    assert steps["AIRLINE"]["payload"]["returnDate"] == "2027-01-17"
    assert steps["TRANSFER"]["payload"]["return"] == body["return"]["transfer"]
    assert steps["HOTEL"]["payload"]["checkOut"] == "2027-01-17"
    assert "returnDate" not in steps["HOTEL"]["payload"]

    # Дублей нет: у авиакомпании одна бронь на маршрут туда и обратно.
    for simulator in SIMULATORS:
        records = await simulator_records(
            simulator, await get_reservations(api, simulator), order["id"]
        )
        assert len(records) == 1, simulator.supplier
        assert records[0]["status"] == "CONFIRMED", simulator.supplier


async def test_refusal_compensates_confirmed_steps(
    api: httpx.AsyncClient, db: OrchestratorDb
) -> None:
    """Сценарий 2: отказ гостиницы — остальные брони отменяются."""
    hotel = next(simulator for simulator in SIMULATORS if simulator.supplier == "HOTEL")
    await set_behavior(api, hotel, "reserve", "REJECT", times=1)

    order, _ = await prepare_order(api, db)
    finished = await wait_terminal(api, order["id"])
    print_summary(finished)

    assert finished["status"] == "CANCELLED"
    statuses = {step["supplier"]: step["status"] for step in finished["steps"]}
    assert statuses["HOTEL"] == "REJECTED"
    assert [statuses[supplier] for supplier in ("AIRLINE", "INSURANCE", "TRANSFER")] == [
        "CANCELLED"
    ] * 3
    assert "HOTEL" in (finished["failureReason"] or "").upper()

    # Отменены именно реальные брони (есть reservationId), а не «надгробия».
    for simulator in SIMULATORS:
        records = await simulator_records(
            simulator, await get_reservations(api, simulator), order["id"]
        )
        if simulator.supplier == "HOTEL":
            assert [(record["status"], record["reservationId"]) for record in records] == [
                ("REJECTED", None)
            ]
        else:
            assert [record["status"] for record in records] == ["CANCELLED"]
            assert records[0]["reservationId"], simulator.supplier


async def test_timeout_after_success_continues_order(
    api: httpx.AsyncClient, db: OrchestratorDb
) -> None:
    """Сценарий 3: потерянный ответ на `reserve` — повтор и продолжение заказа."""
    airline = next(simulator for simulator in SIMULATORS if simulator.supplier == "AIRLINE")
    await set_behavior(api, airline, "reserve", "TIMEOUT_AFTER_SUCCESS", times=1)

    order, _ = await prepare_order(api, db)
    finished = await wait_terminal(api, order["id"])
    print_summary(finished)

    assert finished["status"] == "CONFIRMED"
    airline_step = next(step for step in finished["steps"] if step["supplier"] == "AIRLINE")
    assert airline_step["status"] == "CONFIRMED"

    # Ответ потерян, повтор разрешил шаг. Счётчик `attempts` сбрасывается при смене
    # операции (RESERVE → CONFIRM), поэтому повтор проверяем по журналу.
    step_id = next(
        str(row["id"]) for row in await db.steps(order["id"]) if row["supplier"] == "AIRLINE"
    )
    events = (await api.get(f"/orders/{order['id']}/events")).json()["items"]
    own_events = [event for event in events if str(event["stepId"]) == step_id]
    types = [event["type"] for event in own_events]
    assert "STEP_CALL_FAILED" in types, f"таймаута не было: {types}"
    failed = next(event for event in own_events if event["type"] == "STEP_CALL_FAILED")
    assert failed["data"]["error"] == "TIMEOUT"
    assert types.index("STEP_RESERVED") > types.index("STEP_CALL_FAILED"), (
        "шаг разрешился до потери ответа — сценарий не воспроизвёлся"
    )

    records = await simulator_records(airline, await get_reservations(api, airline), order["id"])
    assert [record["status"] for record in records] == ["CONFIRMED"]
    assert airline_step["reservationId"] == records[0]["reservationId"]


async def test_repeated_client_request_is_idempotent(
    api: httpx.AsyncClient, db: OrchestratorDb
) -> None:
    """Сценарий 4: тот же `Idempotency-Key` — один заказ, другое тело — `422`."""
    key = f"it-{uuid.uuid4()}"
    order, key = await prepare_order(api, db, key=key)

    replay = await create_order(api, key=key)
    assert replay.status_code == 202
    assert replay.headers["Idempotent-Replayed"] == "true"
    assert replay.json()["id"] == order["id"]
    assert await db.orders_with_key(key) == 1

    conflict = await create_order(api, key=key, body={**ORDER_BODY, "to": "Сочи"})
    assert conflict.status_code == 422
    assert conflict.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert await db.orders_with_key(key) == 1

    finished = await wait_terminal(api, order["id"])
    print_summary(finished)
    assert finished["status"] == "CONFIRMED"


async def test_cancel_failure_leads_to_manual_intervention(
    api: httpx.AsyncClient, db: OrchestratorDb
) -> None:
    """Сценарий 6: отказ гостиницы + ошибка отмены у авиакомпании → ручной разбор."""
    hotel = next(simulator for simulator in SIMULATORS if simulator.supplier == "HOTEL")
    airline = next(simulator for simulator in SIMULATORS if simulator.supplier == "AIRLINE")
    await set_behavior(api, hotel, "reserve", "REJECT", times=1)
    # `times=None` — ошибка отмены не кончается, все попытки компенсации падают.
    await set_behavior(api, airline, "cancel", "ERROR", times=None)

    order, _ = await prepare_order(api, db)
    finished = await wait_terminal(api, order["id"], timeout=240)
    print_summary(finished)

    assert finished["status"] == "MANUAL_INTERVENTION"
    statuses = {step["supplier"]: step["status"] for step in finished["steps"]}
    assert statuses["HOTEL"] == "REJECTED"
    assert statuses["AIRLINE"] == "CANCEL_FAILED"
    assert [statuses[supplier] for supplier in ("INSURANCE", "TRANSFER")] == ["CANCELLED"] * 2
    assert await db.order_status(order["id"]) == "MANUAL_INTERVENTION"

    # Бронь авиакомпании осталась живой: отменить её не удалось.
    records = await simulator_records(airline, await get_reservations(api, airline), order["id"])
    assert [record["status"] for record in records] == ["RESERVED"]


async def test_ambiguous_answer_creates_no_duplicates(
    api: httpx.AsyncClient, db: OrchestratorDb
) -> None:
    """Сценарий 7: после неоднозначного ответа дублей у поставщиков нет."""
    hotel = next(simulator for simulator in SIMULATORS if simulator.supplier == "HOTEL")
    await set_behavior(api, hotel, "reserve", "TIMEOUT_AFTER_SUCCESS", times=1)

    order, _ = await prepare_order(api, db)
    finished = await wait_terminal(api, order["id"])
    print_summary(finished)

    assert finished["status"] == "CONFIRMED"
    for simulator in SIMULATORS:
        records = await simulator_records(
            simulator, await get_reservations(api, simulator), order["id"]
        )
        assert len(records) == 1, f"{simulator.supplier}: {len(records)} броней по ключу"
        assert await db.simulator_duplicates(simulator.supplier) == 0

    hotel_step = next(step for step in finished["steps"] if step["supplier"] == "HOTEL")
    hotel_records = await simulator_records(hotel, await get_reservations(api, hotel), order["id"])
    assert hotel_step["reservationId"] == hotel_records[0]["reservationId"]


async def test_journal_matches_final_state(api: httpx.AsyncClient, db: OrchestratorDb) -> None:
    """Сценарий 8: журнал заказа согласован с итоговыми статусами."""
    order, key = await prepare_order(api, db)
    finished = await wait_terminal(api, order["id"])
    print_summary(finished)

    events = (await api.get(f"/orders/{order['id']}/events")).json()["items"]
    assert events, "журнал пуст"
    assert [event["id"] for event in events] == sorted(event["id"] for event in events)

    created = events[0]
    assert created["type"] == "ORDER_CREATED"
    assert created["data"]["idempotencyKey"] == key
    assert "LEASE_ACQUIRED" in {event["type"] for event in events}

    # Журнал ссылается на шаги по `stepId`; сопоставляем их через БД.
    suppliers_by_step = {str(row["id"]): row["supplier"] for row in await db.steps(order["id"])}
    api_statuses = {step["supplier"]: step["status"] for step in finished["steps"]}
    for simulator in SIMULATORS:
        types = {
            event["type"]
            for event in events
            if suppliers_by_step.get(str(event["stepId"])) == simulator.supplier
        }
        assert {
            "STEP_RESERVE_STARTED",
            "STEP_RESERVED",
            "STEP_CONFIRM_STARTED",
            "STEP_CONFIRMED",
        } <= types, f"{simulator.supplier}: не все события шага в журнале — {types}"

        # Последнее статусное событие шага соответствует его итоговому статусу.
        own_events = [
            event
            for event in events
            if event["type"] in STEP_EVENT_STATUS
            and suppliers_by_step.get(str(event["stepId"])) == simulator.supplier
        ]
        assert own_events, simulator.supplier
        assert STEP_EVENT_STATUS[own_events[-1]["type"]] == api_statuses[simulator.supplier]

    transitions = [event for event in events if event["type"] == "ORDER_STATUS_CHANGED"]
    assert transitions[-1]["data"]["to"] == "CONFIRMED"
    assert await db.order_status(order["id"]) == "CONFIRMED"
