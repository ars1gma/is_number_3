import os
import pytest
import httpx
from typing import AsyncGenerator

# Получаем URL-ы имитаторов из переменных окружения (или используем дефолтные для локалки)
AIRLINE_URL = os.getenv("AIRLINE_BASE_URL", "http://127.0.0.1:8100")
HOTEL_URL = os.getenv("HOTEL_BASE_URL", "http://127.0.0.1:8101")
INSURANCE_URL = os.getenv("INSURANCE_BASE_URL", "http://127.0.0.1:8103")
TRANSFER_URL = os.getenv("TRANSFER_BASE_URL", "http://127.0.0.1:8104")

# Список всех поставщиков для параметризации тестов
SUPPLIERS = [
    pytest.param(AIRLINE_URL, id="airline"),
    pytest.param(HOTEL_URL, id="hotel"),
    pytest.param(INSURANCE_URL, id="insurance"),
    pytest.param(TRANSFER_URL, id="transfer"),
]

@pytest.fixture
async def client() -> AsyncGenerator[httpx.AsyncClient, None]:
    """Асинхронный клиент для отправки HTTP-запросов."""
    async with httpx.AsyncClient() as client:
        yield client

@pytest.fixture(autouse=True)
async def reset_simulators(client: httpx.AsyncClient):
    """
    Автоматически сбрасывает состояние имитаторов перед каждым тестом.
    Это гарантирует, что тесты не влияют друг на друга.
    """
    for url in [AIRLINE_URL, HOTEL_URL, INSURANCE_URL, TRANSFER_URL]:
        try:
            # Отправляем POST /admin/reset (он должен быть в каркасе имитаторов)
            await client.post(f"{url}/admin/reset")
        except httpx.ConnectError:
            # Если имитатор не поднят, просто пропускаем (тест сам упадет с понятной ошибкой)
            pass