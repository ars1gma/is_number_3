"""Тесты редактирования: payload и персональные данные в логи не попадают.

Сценарий прогоняется через настоящий `HttpSupplierClient` с подменённым
HTTP-транспортом: в заказе есть персональные данные, и ни одно значение не
должно оказаться в JSON-строках логов. Существующий тест
`tests/suppliers/test_http_client.py` проверяет то же на уровне записи
`LogRecord`; здесь — на уровне итоговой строки лога.
"""

from __future__ import annotations

import httpx

from orchestrator.domain.statuses import Supplier
from orchestrator.suppliers.http import HttpSupplierClient

ORDER_ID = "7c1f2d3e-4a5b-4c6d-8e9f-0a1b2c3d4e5f"
KEY = f"{ORDER_ID}_HOTEL"
PII = {
    "guest": {"firstName": "Иван", "lastName": "Секретов", "phone": "+7-999-000-00-00"},
    "email": "ivan@example.com",
}
SECRETS = ("Секретов", "Иван", "+7-999-000-00-00", "ivan@example.com")


def make_client(handler) -> HttpSupplierClient:
    return HttpSupplierClient(
        Supplier.HOTEL,
        "http://hotel:8102",
        connect_timeout=1.0,
        read_timeout=5.0,
        transport=httpx.MockTransport(handler),
    )


async def test_payload_and_pii_are_absent_from_logs(json_logs):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"idempotencyKey": KEY, "status": "RESERVED", "reservationId": "res_1"},
        )

    async with make_client(handler) as client:
        result = await client.reserve(KEY, ORDER_ID, PII)

    assert result.error_code is None
    text = json_logs.text
    for value in SECRETS:
        assert value not in text, f"в лог попало значение {value!r}"

    line = json_logs.lines[-1]
    assert line["order_id"] == ORDER_ID
    assert line["supplier"] == "HOTEL"
    assert line["operation"] == "reserve"
    assert line["result"] == "SUCCESS"
    assert isinstance(line["duration_ms"], int)
    assert line["duration_ms"] >= 0


async def test_supplier_error_message_with_pii_is_not_logged(json_logs):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422,
            json={
                "error": {
                    "code": "IDEMPOTENCY_KEY_REUSED",
                    "message": "Ключ занят: Иван Секретов, ivan@example.com",
                }
            },
        )

    async with make_client(handler) as client:
        result = await client.reserve(KEY, ORDER_ID, PII)

    assert result.error_code == "IDEMPOTENCY_KEY_REUSED"
    text = json_logs.text
    for value in SECRETS:
        assert value not in text, f"в лог попало значение {value!r}"

    line = json_logs.lines[-1]
    assert line["level"] == "WARNING"
    assert line["result"] == "IDEMPOTENCY_KEY_REUSED"
    assert line["order_id"] == ORDER_ID
