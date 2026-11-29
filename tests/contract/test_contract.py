import pytest
from .conftest import SUPPLIERS

@pytest.mark.contract
@pytest.mark.asyncio
@pytest.mark.parametrize("base_url", SUPPLIERS)
async def test_health_check(client, base_url):
    """
    Проверяет, что имитатор запущен и отвечает на /health.
    """
    response = await client.get(f"{base_url}/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}

@pytest.mark.contract
@pytest.mark.asyncio
@pytest.mark.parametrize("base_url", SUPPLIERS)
async def test_get_status_not_found(client, base_url):
    """
    Проверяет, что getStatus для несуществующего ключа возвращает 404.
    """
    response = await client.get(f"{base_url}/v1/reservations/non-existent-key")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"