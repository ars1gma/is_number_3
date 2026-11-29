"""Фикстуры интеграционных тестов оркестратора (ORCH-22).

Сценарии идут через живой стек: API оркестратора → PostgreSQL → воркер →
четыре имитатора. Адрес API — `ORCHESTRATOR_URL` (по умолчанию
`http://localhost:8000`), адреса имитаторов — `SUPPLIER_*_URL`. Без поднятого
стека тесты скипаются с понятной причиной.

Маппинг payload заказа клиента в payload поставщиков
([`contracts/supplier.md`](../contracts/supplier.md) §7) в оркестраторе пока не
реализован — это отдельная задача. Чтобы проверять сам цикл Saga и работу с
поставщиками, тесты подставляют payload шагам прямо в PostgreSQL до того, как
заказ заберёт воркер (так же устроены демо-скрипты
`tests/executor/demo_hotel_*.py`).
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from orchestrator.config import Settings
from orchestrator.database import create_engine
from tests.contract.conftest import SIMULATORS, Simulator, get_reservations

ORCHESTRATOR_URL = os.getenv("ORCHESTRATOR_URL", "http://localhost:8000")

#: Тело заказа клиента: свободная форма по `contracts/api.md` §3.
ORDER_BODY: dict[str, Any] = {
    "from": "Казань",
    "to": "Москва",
    "date": "2027-01-15",
    "travelers": 2,
    "hotel": {"stars": 4, "nights": 2},
}

#: payload шага на каждого поставщика (§7) — подставляется в БД перед прогоном.
STEP_PAYLOADS: dict[str, dict[str, Any]] = {
    simulator.supplier: simulator.payload for simulator in SIMULATORS
}

TERMINAL_STATUSES = {"CONFIRMED", "CANCELLED", "MANUAL_INTERVENTION"}

STACK_SKIP_REASON = "стек не запущен: docker compose up -d --build --wait"


@pytest.fixture
async def api() -> AsyncIterator[httpx.AsyncClient]:
    """Клиент API оркестратора; без стека тест скипается."""
    async with httpx.AsyncClient(base_url=ORCHESTRATOR_URL, timeout=30) as client:
        try:
            health = await client.get("/health")
        except httpx.HTTPError as error:
            pytest.skip(f"{STACK_SKIP_REASON} ({ORCHESTRATOR_URL}: {error})")
        assert health.status_code == 200, health.text
        yield client


@pytest.fixture(autouse=True)
async def clean_simulators() -> AsyncIterator[None]:
    """Сбрасывает брони и правила всех четырёх имитаторов перед сценарием."""
    async with httpx.AsyncClient(timeout=10) as client:
        for simulator in SIMULATORS:
            try:
                health = await client.get(f"{simulator.url}/health", timeout=2)
            except httpx.HTTPError as error:
                pytest.skip(f"{STACK_SKIP_REASON} ({simulator.supplier}: {error})")
            assert health.status_code == 200, f"{simulator.supplier}: {health.status_code}"
            reset = await client.post(f"{simulator.url}/admin/reset")
            assert reset.status_code == 204, reset.text
    yield


class OrchestratorDb:
    """Прямые запросы к PostgreSQL: и оркестратор, и имитаторы."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def fetch(self, query: str, **params: Any) -> list[dict[str, Any]]:
        async with self._engine.connect() as connection:
            result = await connection.execute(text(query), params)
            return [dict(row) for row in result.mappings().all()]

    async def scalar(self, query: str, **params: Any) -> Any:
        async with self._engine.connect() as connection:
            return await connection.scalar(text(query), params)

    async def lease_owner(self, order_id: str) -> str | None:
        return await self.scalar(
            "SELECT lease_owner FROM public.orders WHERE id = CAST(:order_id AS uuid)",
            order_id=order_id,
        )

    async def order_status(self, order_id: str) -> str | None:
        return await self.scalar(
            "SELECT status FROM public.orders WHERE id = CAST(:order_id AS uuid)",
            order_id=order_id,
        )

    async def steps(self, order_id: str) -> list[dict[str, Any]]:
        return await self.fetch(
            """
            SELECT id, supplier, status, reservation_id, attempts, pending_operation, payload
              FROM public.steps
             WHERE order_id = CAST(:order_id AS uuid)
             ORDER BY supplier
            """,
            order_id=order_id,
        )

    async def orders_with_key(self, idempotency_key: str) -> int:
        return int(
            await self.scalar(
                "SELECT count(*) FROM public.orders WHERE idempotency_key = :key",
                key=idempotency_key,
            )
            or 0
        )

    async def set_step_payloads(self, order_id: str) -> None:
        """Подставляет payload шагам (§7) — обход отсутствующего маппинга в оркестраторе."""
        async with self._engine.begin() as connection:
            for supplier, payload in STEP_PAYLOADS.items():
                await connection.execute(
                    text(
                        """
                        UPDATE public.steps
                           SET payload = CAST(:payload AS jsonb)
                         WHERE order_id = CAST(:order_id AS uuid) AND supplier = :supplier
                        """
                    ),
                    {
                        "order_id": order_id,
                        "supplier": supplier,
                        "payload": json.dumps(payload, ensure_ascii=False),
                    },
                )

    async def simulator_reservations(self, supplier: str) -> list[dict[str, Any]]:
        return await self.fetch(
            """
            SELECT idempotency_key, reservation_id, status
              FROM simulators.reservations
             WHERE supplier = :supplier
             ORDER BY id
            """,
            supplier=supplier,
        )

    async def simulator_duplicates(self, supplier: str) -> int:
        return int(
            await self.scalar(
                """
                SELECT count(*) FROM simulators.duplicate_reservations
                 WHERE supplier = :supplier
                """,
                supplier=supplier,
            )
            or 0
        )


@pytest.fixture
async def db(settings: Settings) -> AsyncIterator[OrchestratorDb]:
    engine = create_engine(settings.database_url, search_path="public")
    try:
        yield OrchestratorDb(engine)
    finally:
        await engine.dispose()


# --- шаги сценария ----------------------------------------------------------


async def create_order(
    api: httpx.AsyncClient,
    *,
    body: dict[str, Any] | None = None,
    key: str | None = None,
) -> httpx.Response:
    """`POST /orders` с уникальным `Idempotency-Key`."""
    return await api.post(
        "/orders",
        json=body or ORDER_BODY,
        headers={"Idempotency-Key": key or f"it-{uuid.uuid4()}"},
    )


async def wait_terminal(
    api: httpx.AsyncClient, order_id: str, *, timeout: float = 180
) -> dict[str, Any]:
    """Ждёт терминального статуса заказа и возвращает его состояние."""
    deadline = time.monotonic() + timeout
    order: dict[str, Any] = {}
    while time.monotonic() < deadline:
        try:
            response = await api.get(f"/orders/{order_id}")
        except httpx.HTTPError:
            # API может перезапускаться (сценарий e2e_restart) — просто ждём дальше.
            await asyncio.sleep(0.5)
            continue
        assert response.status_code == 200, response.text
        order = response.json()
        if order["status"] in TERMINAL_STATUSES:
            return order
        await asyncio.sleep(0.5)
    pytest.fail(
        f"заказ {order_id} не дошёл до терминального статуса за {timeout:.0f} с: "
        f"{order.get('status')} (шаги: "
        f"{[(step['supplier'], step['status']) for step in order.get('steps', [])]})"
    )


async def prepare_order(
    api: httpx.AsyncClient, db: OrchestratorDb, *, key: str | None = None, attempts: int = 3
) -> tuple[dict[str, Any], str]:
    """Создаёт заказ и подставляет payload шагам, пока воркер его не забрал.

    Возвращает состояние заказа и использованный `Idempotency-Key`.
    """
    for _ in range(attempts):
        idempotency_key = key or f"it-{uuid.uuid4()}"
        created = await create_order(api, key=idempotency_key)
        assert created.status_code == 202, created.text
        order_id = created.json()["id"]
        await db.set_step_payloads(order_id)
        steps = await db.steps(order_id)
        if await db.lease_owner(order_id) is None and all(
            step["status"] == "PLANNED" for step in steps
        ):
            return created.json(), idempotency_key
    pytest.fail("воркер забрал заказ раньше, чем тест подставил payload шагов")


def print_summary(order: dict[str, Any]) -> None:
    """Печатает итоговые статусы заказа и шагов (критерий приёмки ORCH-22)."""
    print(f"\nЗаказ {order['id']}: {order['status']}", flush=True)
    for step in sorted(order["steps"], key=lambda item: item["supplier"]):
        print(
            f"  {step['supplier']:<9} {step['status']:<12}"
            f" reservationId={step['reservationId']} attempts={step['attempts']}",
            flush=True,
        )
    if order.get("failureReason"):
        print(f"  failureReason: {order['failureReason']}", flush=True)


async def simulator_records(
    simulator: Simulator, records: list[dict[str, Any]], order_id: str
) -> list[dict[str, Any]]:
    """Записи имитатора по ключу заказа: `{orderId}_{SUPPLIER}` (§2)."""
    key = f"{order_id}_{simulator.supplier}"
    return [record for record in records if record["idempotencyKey"] == key]


__all__ = [
    "ORCHESTRATOR_URL",
    "ORDER_BODY",
    "SIMULATORS",
    "TERMINAL_STATUSES",
    "OrchestratorDb",
    "create_order",
    "get_reservations",
    "prepare_order",
    "print_summary",
    "simulator_records",
    "wait_terminal",
]
