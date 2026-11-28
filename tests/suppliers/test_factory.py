import httpx
import pytest

from orchestrator.config import Settings
from orchestrator.domain.statuses import Supplier
from orchestrator.suppliers.factory import build_supplier_clients

ORDER_ID = "7c1f2d3e-4a5b-4c6d-8e9f-0a1b2c3d4e5f"


def test_default_urls_match_architecture_ports():
    urls = Settings(_env_file=None).supplier_urls()

    assert urls == {
        Supplier.AIRLINE: "http://localhost:8101",
        Supplier.HOTEL: "http://localhost:8102",
        Supplier.INSURANCE: "http://localhost:8103",
        Supplier.TRANSFER: "http://localhost:8104",
    }


def test_urls_are_read_from_environment(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SUPPLIER_HOTEL_URL", "http://hotel:8102")

    assert Settings(_env_file=None).supplier_urls()[Supplier.HOTEL] == "http://hotel:8102"


async def test_one_client_per_supplier_with_its_own_address():
    seen: list[str] = []

    def server(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.url.host}:{request.url.port}")
        key = request.url.path.split("/")[3]
        return httpx.Response(200, json={"idempotencyKey": key, "status": "RESERVED"})

    clients = build_supplier_clients(
        Settings(_env_file=None), transport=httpx.MockTransport(server)
    )
    try:
        assert set(clients) == set(Supplier)
        for supplier, client in clients.items():
            assert client.supplier is supplier
            await client.get_status(f"{ORDER_ID}_{supplier}")
    finally:
        for client in clients.values():
            await client.aclose()

    assert seen == [
        "localhost:8101",
        "localhost:8102",
        "localhost:8103",
        "localhost:8104",
    ]
