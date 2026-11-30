"""Общие фикстуры и хелперы контрактных тестов имитаторов (ORCH-21).

Набор параметризуется по четырём поставщикам: адрес берётся из окружения
(`SUPPLIER_AIRLINE_URL`, `SUPPLIER_HOTEL_URL`, `SUPPLIER_INSURANCE_URL`,
`SUPPLIER_TRANSFER_URL`), payload — по `contracts/supplier.md` §7.

Если имитатор не поднят, тесты **скипаются** с понятной причиной: обычный
`pytest` не требует стенда, контрактный прогон идёт в CI-job `contract` после
`docker compose up -d --build --wait`.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from orchestrator.config import Settings
from orchestrator.database import create_engine

#: Причина скипа, одинаковая для всех контрактных тестов (см. docs/test-plan.md).
SKIP_REASON = "имитаторы не запущены: задайте адреса SUPPLIER_*_URL"

AIRLINE_PAYLOAD: dict[str, Any] = {
    "passenger": {"firstName": "Иван", "lastName": "Иванов"},
    "from": "Казань",
    "to": "Москва",
    "date": "2027-01-15",
}
HOTEL_PAYLOAD: dict[str, Any] = {
    "guest": {"firstName": "Иван", "lastName": "Иванов"},
    "city": "Москва",
    "checkIn": "2027-01-15",
    "checkOut": "2027-01-17",
}
INSURANCE_PAYLOAD: dict[str, Any] = {
    "insured": {"firstName": "Иван", "lastName": "Иванов"},
    "plan": "BASIC",
    "from": "2027-01-15",
    "to": "2027-01-25",
}
TRANSFER_PAYLOAD: dict[str, Any] = {
    "passenger": {"firstName": "Иван", "lastName": "Иванов"},
    "pickup": "Казань, Кремль",
    "dropoff": "Аэропорт Казань",
    "time": "2027-01-15T09:30:00",
}
#: Те же payload'ы, но с обратным путём (`contracts/supplier.md` §7): одна бронь
#: на маршрут туда и обратно; отель и страховка обратного пути не требуют.
AIRLINE_RETURN_PAYLOAD: dict[str, Any] = {
    **AIRLINE_PAYLOAD,
    "returnDate": "2027-01-22",
}
TRANSFER_RETURN_PAYLOAD: dict[str, Any] = {
    **TRANSFER_PAYLOAD,
    "return": {
        "pickup": "Отель",
        "dropoff": "Аэропорт Казань",
        "time": "2027-01-22T18:00:00",
    },
}
#: Поставщики, которых касается обратный путь: авиакомпания и трансфер.
ROUND_TRIP_PAYLOADS: dict[str, dict[str, Any]] = {
    "AIRLINE": AIRLINE_RETURN_PAYLOAD,
    "TRANSFER": TRANSFER_RETURN_PAYLOAD,
}


@dataclass(frozen=True)
class Simulator:
    """Имитатор: поставщик, сервис в Compose, адрес и payload по контракту."""

    supplier: str
    service: str
    url: str
    payload: dict[str, Any]
    #: Обязательный блок payload с именем пассажира (§7): passenger/guest/insured.
    person_field: str

    def key(self) -> str:
        """Ключ идемпотентности в формате контракта: `{orderId}_{SUPPLIER}`."""
        return f"{uuid.uuid4()}_{self.supplier}"

    def body(self, key: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """Тело `reserve` по контракту §3.1."""
        return {
            "idempotencyKey": key,
            "orderId": key.rsplit("_", 1)[0],
            "payload": self.payload if payload is None else payload,
        }


SIMULATORS: list[Simulator] = [
    Simulator(
        "AIRLINE",
        "airline",
        os.getenv("SUPPLIER_AIRLINE_URL", "http://localhost:8101"),
        AIRLINE_PAYLOAD,
        "passenger",
    ),
    Simulator(
        "HOTEL",
        "hotel",
        os.getenv("SUPPLIER_HOTEL_URL", "http://localhost:8102"),
        HOTEL_PAYLOAD,
        "guest",
    ),
    Simulator(
        "INSURANCE",
        "insurance-simulator",
        os.getenv("SUPPLIER_INSURANCE_URL", "http://localhost:8103"),
        INSURANCE_PAYLOAD,
        "insured",
    ),
    Simulator(
        "TRANSFER",
        "transfer",
        os.getenv("SUPPLIER_TRANSFER_URL", "http://localhost:8104"),
        TRANSFER_PAYLOAD,
        "passenger",
    ),
]

#: Параметризация: каждый тест гоняется по всем четырём поставщикам.
SIMULATOR_PARAMS = [
    pytest.param(simulator, id=simulator.supplier.lower()) for simulator in SIMULATORS
]

#: Параметризация только для поставщиков, которых касается обратный путь.
ROUND_TRIP_PARAMS = [
    pytest.param(simulator, id=simulator.supplier.lower())
    for simulator in SIMULATORS
    if simulator.supplier in ROUND_TRIP_PAYLOADS
]


def other_simulator(simulator: Simulator) -> Simulator:
    """Соседний имитатор — для проверки изоляции поставщиков."""
    index = SIMULATORS.index(simulator)
    return SIMULATORS[(index + 1) % len(SIMULATORS)]


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    """HTTP-клиент к имитаторам (адреса абсолютные)."""
    async with httpx.AsyncClient(timeout=10) as http_client:
        yield http_client


@pytest.fixture(autouse=True)
async def ready_simulator(request: pytest.FixtureRequest, client: httpx.AsyncClient) -> None:
    """Скипает тест, если имитатор не поднят, и сбрасывает его состояние.

    `POST /admin/reset` перед каждым тестом делает прогон воспроизводимым:
    правила сбоев и брони не переезжают из теста в тест.
    """
    callspec = getattr(request.node, "callspec", None)
    simulator: Simulator | None = callspec.params.get("simulator") if callspec else None
    if simulator is None:
        return
    try:
        health = await client.get(f"{simulator.url}/health", timeout=2)
    except httpx.HTTPError as error:
        pytest.skip(f"{SKIP_REASON} ({simulator.supplier}: {simulator.url} — {error})")
    assert health.status_code == 200, f"{simulator.supplier}: {health.status_code} {health.text}"
    reset = await client.post(f"{simulator.url}/admin/reset")
    assert reset.status_code == 204, f"POST /admin/reset: {reset.status_code} {reset.text}"


# --- вызовы контракта -------------------------------------------------------


async def reserve(
    client: httpx.AsyncClient,
    simulator: Simulator,
    *,
    key: str | None = None,
    payload: dict[str, Any] | None = None,
) -> httpx.Response:
    """`POST /v1/reservations` с ключом в формате контракта."""
    return await client.post(
        f"{simulator.url}/v1/reservations",
        json=simulator.body(key or simulator.key(), payload),
    )


async def get_status(client: httpx.AsyncClient, simulator: Simulator, key: str) -> httpx.Response:
    return await client.get(f"{simulator.url}/v1/reservations/{key}")


async def confirm(client: httpx.AsyncClient, simulator: Simulator, key: str) -> httpx.Response:
    return await client.post(f"{simulator.url}/v1/reservations/{key}/confirm")


async def cancel(client: httpx.AsyncClient, simulator: Simulator, key: str) -> httpx.Response:
    return await client.post(f"{simulator.url}/v1/reservations/{key}/cancel")


# --- административный API (§8) ---------------------------------------------


async def set_behavior(
    client: httpx.AsyncClient,
    simulator: Simulator,
    operation: str,
    mode: str,
    *,
    times: int | None = 1,
    delay_ms: int | None = None,
) -> None:
    """Ставит режим сбоя через общий админ-API."""
    rule: dict[str, Any] = {"operation": operation, "mode": mode}
    if times is not None:
        rule["times"] = times
    if delay_ms is not None:
        rule["delayMs"] = delay_ms
    response = await client.put(f"{simulator.url}/admin/behavior", json=rule)
    assert response.status_code == 200, f"{simulator.supplier}: режим не принят — {response.text}"


async def clear_behavior(client: httpx.AsyncClient, simulator: Simulator) -> None:
    response = await client.delete(f"{simulator.url}/admin/behavior")
    assert response.status_code == 204, response.text


async def get_behavior(client: httpx.AsyncClient, simulator: Simulator) -> list[dict[str, Any]]:
    response = await client.get(f"{simulator.url}/admin/behavior")
    assert response.status_code == 200, response.text
    return response.json()


async def get_reservations(client: httpx.AsyncClient, simulator: Simulator) -> list[dict[str, Any]]:
    """Все брони имитатора: обычные и созданные режимом `DUPLICATE`."""
    response = await client.get(f"{simulator.url}/admin/reservations")
    assert response.status_code == 200, response.text
    return response.json()


def records_for_key(records: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
    return [record for record in records if record["idempotencyKey"] == key]


# --- проверки прямо в PostgreSQL -------------------------------------------


class SimulatorDb:
    """Прямые `SELECT` из схемы `simulators`: источник правды — PostgreSQL."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def fetch(self, query: str, **params: Any) -> list[dict[str, Any]]:
        async with self._engine.connect() as connection:
            result = await connection.execute(text(query), params)
            return [dict(row) for row in result.mappings().all()]

    async def scalar(self, query: str, **params: Any) -> Any:
        async with self._engine.connect() as connection:
            return await connection.scalar(text(query), params)

    async def reservations(self, supplier: str) -> list[dict[str, Any]]:
        return await self.fetch(
            """
            SELECT idempotency_key, reservation_id, status, request_hash
              FROM simulators.reservations
             WHERE supplier = :supplier
             ORDER BY id
            """,
            supplier=supplier,
        )

    async def duplicates(self, supplier: str) -> int:
        return int(
            await self.scalar(
                "SELECT count(*) FROM simulators.duplicate_reservations WHERE supplier = :supplier",
                supplier=supplier,
            )
            or 0
        )


@pytest.fixture
async def db(settings: Settings) -> AsyncIterator[SimulatorDb]:
    engine = create_engine(settings.database_url, search_path="simulators")
    try:
        yield SimulatorDb(engine)
    finally:
        await engine.dispose()
