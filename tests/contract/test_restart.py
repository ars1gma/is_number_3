"""Контрактные тесты с перезапуском имитатора (маркер `contract_restart`).

Источник правды — PostgreSQL, а не память процесса: после `docker compose
restart <service>` (и после имитированного падения по режиму `CRASH`) брони,
«надгробия», правила сбоев и `times_left` должны остаться на месте.

Обычный `pytest` их не гоняет (маркер), в CI — job `contract` после
`docker compose up -d --build --wait`. Локально нужен поднятый стенд:

    docker compose up -d --build --wait
    pytest -m contract_restart
"""

from __future__ import annotations

import asyncio
import subprocess
import time
from pathlib import Path

import httpx
import pytest

from .conftest import (
    SIMULATOR_PARAMS,
    Simulator,
    SimulatorDb,
    cancel,
    get_behavior,
    get_reservations,
    get_status,
    records_for_key,
    reserve,
    set_behavior,
)

pytestmark = pytest.mark.contract_restart

ROOT = Path(__file__).resolve().parents[2]


async def wait_until_healthy(url: str, timeout: float = 120) -> None:
    """Ждёт, пока имитатор после перезапуска снова ответит на `/health`."""
    deadline = time.monotonic() + timeout
    async with httpx.AsyncClient(timeout=2) as client:
        while time.monotonic() < deadline:
            try:
                if (await client.get(f"{url}/health")).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(1)
    pytest.fail(f"имитатор {url} не ответил на /health после перезапуска")


def restart_container(service: str) -> None:
    """`docker compose restart <service>`: перезапуск контейнера имитатора."""
    try:
        result = subprocess.run(
            ["docker", "compose", "restart", service],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=180,
        )
    except FileNotFoundError:
        pytest.fail("docker не найден: перезапуск проверяется на стенде Compose")
    assert result.returncode == 0, (
        f"docker compose restart {service} упал: {result.stderr}\n"
        f"Локально: docker compose restart {service}"
    )


async def times_left(db: SimulatorDb, simulator: Simulator) -> int | None:
    return await db.scalar(
        """
        SELECT times_left FROM simulators.behavior
         WHERE supplier = :supplier AND operation = 'reserve'
        """,
        supplier=simulator.supplier,
    )


@pytest.mark.parametrize("simulator", SIMULATOR_PARAMS)
async def test_state_survives_container_restart(
    client: httpx.AsyncClient, simulator: Simulator, db: SimulatorDb
) -> None:
    """Бронь, «надгробие» и правило с `times_left` переживают перезапуск."""
    key = simulator.key()
    reserved = (await reserve(client, simulator, key=key)).json()
    assert reserved["status"] == "RESERVED"

    tombstone_key = simulator.key()
    tombstone = await cancel(client, simulator, tombstone_key)
    assert tombstone.json()["status"] == "CANCELLED"

    await set_behavior(client, simulator, "reserve", "REJECT", times=2)

    restart_container(simulator.service)
    await wait_until_healthy(simulator.url)

    status = await get_status(client, simulator, key)
    assert status.status_code == 200
    assert status.json()["status"] == "RESERVED"
    assert status.json()["reservationId"] == reserved["reservationId"]
    assert (await get_status(client, simulator, tombstone_key)).json()["status"] == "CANCELLED"

    rules = await get_behavior(client, simulator)
    assert rules == [{"operation": "reserve", "mode": "REJECT", "delayMs": 0, "times": 2}]
    assert await times_left(db, simulator) == 2

    stored = await db.reservations(simulator.supplier)
    assert sorted((row["idempotency_key"], row["status"]) for row in stored) == sorted(
        [(key, "RESERVED"), (tombstone_key, "CANCELLED")]
    )


@pytest.mark.parametrize("simulator", SIMULATOR_PARAMS)
async def test_crash_consumes_rule_and_state_survives(
    client: httpx.AsyncClient, simulator: Simulator, db: SimulatorDb
) -> None:
    """`CRASH` обрывает соединение и завершает процесс; правило уже израсходовано."""
    kept_key = simulator.key()
    kept = (await reserve(client, simulator, key=kept_key)).json()
    crashed_key = simulator.key()
    await set_behavior(client, simulator, "reserve", "CRASH", times=1)

    crashed = False
    try:
        response = await client.post(
            f"{simulator.url}/v1/reservations",
            json=simulator.body(crashed_key),
            timeout=10,
        )
        crashed = response.status_code >= 500
    except httpx.HTTPError:
        # Процесс завершился, не отправив ответ: для клиента это обрыв соединения.
        crashed = True
    assert crashed, "режим CRASH не завершил процесс имитатора"

    # Контейнер поднимается сам (`restart: unless-stopped`).
    await wait_until_healthy(simulator.url)

    rules = await get_behavior(client, simulator)
    assert rules == [{"operation": "reserve", "mode": "CRASH", "delayMs": 0, "times": 0}]
    assert await times_left(db, simulator) == 0

    # Состояние до падения на месте, а упавший запрос брони не создал.
    assert (await get_status(client, simulator, kept_key)).json()["reservationId"] == (
        kept["reservationId"]
    )
    assert records_for_key(await get_reservations(client, simulator), crashed_key) == []
    assert sorted(row["idempotency_key"] for row in await db.reservations(simulator.supplier)) == [
        kept_key
    ]
