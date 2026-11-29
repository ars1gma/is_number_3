"""Перезапуск контейнера эталонного имитатора (маркер `contract_restart`).

Тест ходит по HTTP к имитатору из `docker compose` и перезапускает его контейнер:
брони, «надгробия», правила сбоев и `times_left` должны пережить перезапуск,
потому что источник правды — PostgreSQL, а не память процесса.

Обычный прогон `pytest` эти тесты не гоняет: в CI их запускает job `contract`
после `docker compose up` (см. `.github/workflows/ci.yml`). Локально нужен
поднятый стенд: `docker compose up -d --build --wait airline`.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from orchestrator.config import Settings
from orchestrator.database import create_engine

pytestmark = pytest.mark.contract_restart

ROOT = Path(__file__).resolve().parents[2]
URL = os.getenv("SUPPLIER_AIRLINE_URL", "http://localhost:8101")
SERVICE = "airline"
PAYLOAD: dict[str, Any] = {
    "passenger": {"firstName": "Тест", "lastName": "Тестов"},
    "from": "Казань",
    "to": "Москва",
    "date": "2026-12-20",
}


async def wait_until_healthy(timeout: float = 120) -> None:
    """Ждёт, пока контейнер после перезапуска снова ответит на `/health`."""
    deadline = time.monotonic() + timeout
    async with httpx.AsyncClient(base_url=URL, timeout=2) as client:
        while time.monotonic() < deadline:
            try:
                if (await client.get("/health")).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(1)
    pytest.fail(f"имитатор {URL} не ответил на /health после перезапуска")


@pytest.fixture
async def sim_client() -> AsyncIterator[httpx.AsyncClient]:
    """Клиент к поднятому имитатору; без стенда тест скипается с подсказкой."""
    async with httpx.AsyncClient(base_url=URL, timeout=10) as client:
        try:
            health = await client.get("/health")
        except httpx.HTTPError:
            pytest.skip(f"имитатор {SERVICE} не запущен ({URL}): docker compose up -d airline")
        assert health.status_code == 200, health.text
        assert (await client.post("/admin/reset")).status_code == 204
        yield client


async def test_state_survives_container_restart(
    sim_client: httpx.AsyncClient, settings: Settings
) -> None:
    """Брони, надгробия и правила остаются после `docker compose restart`."""
    reserved = await sim_client.post(
        "/v1/reservations",
        json={"idempotencyKey": "restart_AIRLINE", "orderId": "restart", "payload": PAYLOAD},
    )
    assert reserved.status_code == 200
    assert reserved.json()["status"] == "RESERVED"

    tombstone = await sim_client.post("/v1/reservations/tomb_AIRLINE/cancel")
    assert tombstone.json()["status"] == "CANCELLED"

    rule = await sim_client.put(
        "/admin/behavior", json={"operation": "reserve", "mode": "REJECT", "times": 2}
    )
    assert rule.status_code == 200

    try:
        restarted = subprocess.run(
            ["docker", "compose", "restart", SERVICE],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=180,
        )
    except FileNotFoundError:
        pytest.fail("docker не найден: перезапуск контейнера проверяется на стенде Compose")
    assert restarted.returncode == 0, (
        f"docker compose restart {SERVICE} упал: {restarted.stderr}\n"
        f"Локально: docker compose restart {SERVICE}"
    )
    await wait_until_healthy()

    status = await sim_client.get("/v1/reservations/restart_AIRLINE")
    assert status.status_code == 200
    assert status.json()["status"] == "RESERVED"
    assert status.json()["reservationId"] == reserved.json()["reservationId"]
    assert (await sim_client.get("/v1/reservations/tomb_AIRLINE")).json()["status"] == "CANCELLED"
    assert (await sim_client.get("/admin/behavior")).json() == [
        {"operation": "reserve", "mode": "REJECT", "delayMs": 0, "times": 2}
    ]

    # Источник правды — PostgreSQL: те же данные видны прямым SELECT.
    engine: AsyncEngine = create_engine(settings.database_url, search_path="simulators")
    try:
        async with engine.connect() as connection:
            reservations = (
                (
                    await connection.execute(
                        text("""
                            SELECT idempotency_key AS "key", status
                              FROM simulators.reservations
                             WHERE supplier = 'AIRLINE'
                             ORDER BY idempotency_key
                        """)
                    )
                )
                .mappings()
                .all()
            )
            times_left = await connection.scalar(
                text("""
                    SELECT times_left FROM simulators.behavior
                     WHERE supplier = 'AIRLINE' AND operation = 'reserve'
                """)
            )
    finally:
        await engine.dispose()

    assert [dict(row) for row in reservations] == [
        {"key": "restart_AIRLINE", "status": "RESERVED"},
        {"key": "tomb_AIRLINE", "status": "CANCELLED"},
    ]
    assert times_left == 2
