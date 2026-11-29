import contextlib
import os
from collections.abc import AsyncGenerator

import httpx
import pytest

AIRLINE_URL = os.getenv("SUPPLIER_AIRLINE_URL", "http://127.0.0.1:8100")
HOTEL_URL = os.getenv("SUPPLIER_HOTEL_URL", "http://127.0.0.1:8102")
INSURANCE_URL = os.getenv("SUPPLIER_INSURANCE_URL", "http://127.0.0.1:8103")
TRANSFER_URL = os.getenv("SUPPLIER_TRANSFER_URL", "http://127.0.0.1:8104")

BASE_PAYLOAD = {
    "firstName": "Иван",
    "lastName": "Иванов",
    "plan": "BASIC",
    "from": "2026-01-01",
    "to": "2026-01-10"
}

INSURANCE_PAYLOAD = {
    "insured": {
        "firstName": "Иван",
        "lastName": "Иванов"
    },
    "plan": "BASIC",
    "from": "2026-01-01",
    "to": "2026-01-10"
}

SUPPLIERS = [
    pytest.param(AIRLINE_URL, BASE_PAYLOAD, id="airline"),
    pytest.param(HOTEL_URL, BASE_PAYLOAD, id="hotel"),
    pytest.param(INSURANCE_URL, INSURANCE_PAYLOAD, id="insurance"),
    pytest.param(TRANSFER_URL, BASE_PAYLOAD, id="transfer"),
]

@pytest.fixture
async def client() -> AsyncGenerator[httpx.AsyncClient, None]:
    async with httpx.AsyncClient() as client:
        yield client

@pytest.fixture(autouse=True)
async def check_simulator_availability(request, client):
    """
    Глобальная проверка: если имитатор не запущен, пропускаем ВСЕ тесты для него.
    """
    if "base_url" in request.node.callspec.params:
        url = request.node.callspec.params["base_url"]
        try:
            resp = await client.get(f"{url}/health", timeout=0.5)
            resp.raise_for_status()
        except (httpx.ConnectError, httpx.TimeoutException):
            pytest.skip(f"Имитатор {url} недоступен. Тесты пропущены.")
        
        with contextlib.suppress(httpx.ConnectError, httpx.TimeoutException):
            await client.post(f"{url}/admin/reset", timeout=1.0)

# --- Хелперы для работы с админ-API ---

async def set_behavior(
    client: httpx.AsyncClient, 
    url: str, 
    operation: str, 
    mode: str, 
    times: int = 1, 
    delay_ms: int = 0
):
    """Устанавливает режим сбоя для операции."""
    rule = {"operation": operation, "mode": mode, "times": times}
    if mode == "DELAY":
        rule["delayMs"] = delay_ms
    
    response = await client.put(f"{url}/admin/behavior", json=rule)
    assert response.status_code == 200, f"Ошибка установки режима: {response.text}"

async def get_reservations(client: httpx.AsyncClient, url: str) -> list:
    """Получает список всех броней из админки."""
    response = await client.get(f"{url}/admin/reservations")
    assert response.status_code == 200
    return response.json()