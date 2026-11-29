"""Сценарий 5: перезапуск оркестратора во время выполнения заказа (ORCH-22).

Пока воркер ведёт заказ, перезапускаем `orchestrator` и `worker`. Заказ не
теряется: аренда и состояние шагов лежат в PostgreSQL, поэтому новый воркер
подхватывает заказ после истечения аренды, доводит его до `CONFIRMED` и не
создаёт дублей у поставщиков — неоднозначные вызовы разрешаются через
`getStatus`.

Маркер `e2e_restart`: обычный прогон эти тесты не гоняет.

Локально: `docker compose up -d --build --wait`, удобно с короткой арендой
(`WORKER_LEASE_SECONDS=5`); в CI аренда по умолчанию 30 с, поэтому тест идёт
дольше.
"""

from __future__ import annotations

import asyncio
import subprocess
import time
from pathlib import Path

import httpx
import pytest

from tests.contract.conftest import SIMULATORS, get_reservations, set_behavior

from .conftest import (
    ORCHESTRATOR_URL,
    OrchestratorDb,
    prepare_order,
    print_summary,
    simulator_records,
    wait_terminal,
)

pytestmark = pytest.mark.e2e_restart

ROOT = Path(__file__).resolve().parents[2]

#: Задержка резервирования: держит заказ «в работе», пока идёт перезапуск.
DELAY_MS = 5000


def restart_services(*services: str) -> None:
    """`docker compose restart <services>` из корня проекта."""
    try:
        result = subprocess.run(
            ["docker", "compose", "restart", *services],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=180,
        )
    except FileNotFoundError:
        pytest.fail("docker не найден: сценарий проверяется на стенде Compose")
    assert result.returncode == 0, (
        f"docker compose restart {' '.join(services)} упал: {result.stderr}"
    )


async def wait_orchestrator_health(timeout: float = 120) -> None:
    """Ждёт, пока API после перезапуска снова ответит на `/health`."""
    deadline = time.monotonic() + timeout
    async with httpx.AsyncClient(timeout=2) as client:
        while time.monotonic() < deadline:
            try:
                if (await client.get(f"{ORCHESTRATOR_URL}/health")).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(1)
    pytest.fail(f"оркестратор {ORCHESTRATOR_URL} не ответил на /health после перезапуска")


async def wait_worker_in_flight(db: OrchestratorDb, order_id: str, *, timeout: float = 60) -> None:
    """Ждёт, пока воркер возьмёт аренду и начнёт вызовы поставщиков."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        steps = await db.steps(order_id)
        if await db.lease_owner(order_id) and any(step["status"] == "RESERVING" for step in steps):
            return
        await asyncio.sleep(0.2)
    pytest.fail("воркер не успел начать обработку заказа до перезапуска")


async def test_worker_restart_continues_order(api: httpx.AsyncClient, db: OrchestratorDb) -> None:
    for simulator in SIMULATORS:
        await set_behavior(api, simulator, "reserve", "DELAY", times=1, delay_ms=DELAY_MS)

    order, _ = await prepare_order(api, db)
    await wait_worker_in_flight(db, order["id"])

    # Перезапускаем оркестратор и воркер: заказ остаётся в работе у нового воркера.
    restart_services("orchestrator", "worker")
    await wait_orchestrator_health()

    finished = await wait_terminal(api, order["id"], timeout=300)
    print_summary(finished)

    assert finished["status"] == "CONFIRMED"
    assert await db.order_status(order["id"]) == "CONFIRMED"
    assert {step["supplier"]: step["status"] for step in await db.steps(order["id"])} == {
        simulator.supplier: "CONFIRMED" for simulator in SIMULATORS
    }

    # Дублей нет: неоднозначные вызовы разрешены через getStatus, ключ тот же.
    for simulator in SIMULATORS:
        records = await simulator_records(
            simulator, await get_reservations(api, simulator), order["id"]
        )
        assert len(records) == 1, f"{simulator.supplier}: {len(records)} броней по ключу"
        assert records[0]["status"] == "CONFIRMED", simulator.supplier
        assert await db.simulator_duplicates(simulator.supplier) == 0
