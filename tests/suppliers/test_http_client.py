import asyncio
import json
import logging
import socket

import httpx
import pytest

from orchestrator.domain.statuses import Supplier
from orchestrator.retry import CallCategory, RetryPolicy, call_with_retries
from orchestrator.suppliers.http import HttpSupplierClient
from orchestrator.suppliers.models import SupplierOperation, SupplierState

C = CallCategory
ORDER_ID = "7c1f2d3e-4a5b-4c6d-8e9f-0a1b2c3d4e5f"
KEY = f"{ORDER_ID}_HOTEL"
PAYLOAD = {"guest": {"firstName": "Иван", "lastName": "Секретов"}, "city": "Almaty"}


def ok(status: str, key: str = KEY) -> httpx.Response:
    return httpx.Response(
        200, json={"idempotencyKey": key, "status": status, "reservationId": "res_1"}
    )


class FakeHotel:
    """Mock HTTP-сервер: отвечает по сценарию и запоминает запросы."""

    def __init__(self, *responses) -> None:
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def make_client(server: FakeHotel, **kwargs) -> HttpSupplierClient:
    return HttpSupplierClient(
        Supplier.HOTEL,
        "http://hotel:8102/",
        connect_timeout=1.0,
        read_timeout=5.0,
        transport=httpx.MockTransport(server),
        **kwargs,
    )


# ---------- Формат запросов по контракту ----------


async def test_reserve_sends_contract_body():
    server = FakeHotel(ok("RESERVED"))

    async with make_client(server) as client:
        result = await client.reserve(KEY, ORDER_ID, PAYLOAD)

    request = server.requests[0]
    assert (request.method, request.url.path) == ("POST", "/v1/reservations")
    assert str(request.url).startswith("http://hotel:8102/")
    assert json.loads(request.content) == {
        "idempotencyKey": KEY,
        "orderId": ORDER_ID,
        "payload": PAYLOAD,
    }
    assert request.headers["content-type"] == "application/json"
    assert result.category is C.SUCCESS
    assert result.response.reservation_id == "res_1"
    assert result.operation is SupplierOperation.RESERVE


@pytest.mark.parametrize(
    "method_name, http_method, path, status",
    [
        ("confirm", "POST", f"/v1/reservations/{KEY}/confirm", "CONFIRMED"),
        ("cancel", "POST", f"/v1/reservations/{KEY}/cancel", "CANCELLED"),
        ("get_status", "GET", f"/v1/reservations/{KEY}", "RESERVED"),
    ],
)
async def test_operations_by_key_use_contract_paths(method_name, http_method, path, status):
    server = FakeHotel(ok(status))

    async with make_client(server) as client:
        result = await getattr(client, method_name)(KEY)

    request = server.requests[0]
    assert (request.method, request.url.path) == (http_method, path)
    assert request.content == b""  # у confirm/cancel/getStatus нет тела
    assert result.response.status is SupplierState(status)


async def test_key_for_another_supplier_is_rejected_before_sending():
    server = FakeHotel()

    async with make_client(server) as client:
        with pytest.raises(ValueError):
            await client.confirm(f"{ORDER_ID}_AIRLINE")

    assert server.requests == []


# ---------- Ошибки ----------


async def test_get_status_404_means_not_found():
    server = FakeHotel(httpx.Response(404, json={"error": {"code": "NOT_FOUND"}}))

    async with make_client(server) as client:
        result = await client.get_status(KEY)

    assert result.category is C.SUCCESS
    assert result.response.status is SupplierState.NOT_FOUND


async def test_confirm_409_is_definitive_refusal():
    server = FakeHotel(httpx.Response(409, json={"error": {"code": "CONFLICT"}}))

    async with make_client(server) as client:
        result = await client.confirm(KEY)

    assert (result.category, result.error_code) == (C.DEFINITIVE_REFUSAL, "CONFLICT")


async def test_server_error_is_ambiguous():
    server = FakeHotel(httpx.Response(500))

    async with make_client(server) as client:
        result = await client.reserve(KEY, ORDER_ID, PAYLOAD)

    assert (result.category, result.http_status) == (C.AMBIGUOUS, 500)


async def test_read_timeout_is_ambiguous_not_failure():
    server = FakeHotel(httpx.ReadTimeout("no answer"))

    async with make_client(server) as client:
        result = await client.reserve(KEY, ORDER_ID, PAYLOAD)

    assert (result.category, result.error_code) == (C.AMBIGUOUS, "TIMEOUT")
    assert result.http_status is None


async def test_connection_refused_is_temporary_error():
    server = FakeHotel(httpx.ConnectError("refused"))

    async with make_client(server) as client:
        result = await client.cancel(KEY)

    assert (result.category, result.error_code) == (C.TEMPORARY_ERROR, "CONNECT_ERROR")


# ---------- Повторы с тем же ключом ----------


async def test_retry_after_timeout_reuses_original_key():
    # Таймаут после успеха: первый ответ потерялся, повтор вернул ту же бронь.
    server = FakeHotel(httpx.ReadTimeout("lost"), ok("RESERVED"))
    policy = RetryPolicy(max_attempts=3, base_delay=0.5, max_delay=4.0)

    async def no_sleep(_: float) -> None:
        return None

    async with make_client(server) as client:
        result = await call_with_retries(
            lambda attempt: client.reserve(KEY, ORDER_ID, PAYLOAD), policy, sleep=no_sleep
        )

    assert result.outcome.category is C.SUCCESS
    assert result.attempts == 2
    bodies = [json.loads(r.content) for r in server.requests]
    assert bodies[0] == bodies[1]  # тот же ключ и то же тело — дубля не будет
    assert bodies[0]["idempotencyKey"] == KEY


# ---------- Логирование ----------


async def test_log_has_service_fields_but_no_personal_data(caplog):
    server = FakeHotel(ok("RESERVED"))

    with caplog.at_level(logging.INFO, logger="orchestrator.suppliers"):
        async with make_client(server) as client:
            await client.reserve(KEY, ORDER_ID, PAYLOAD)

    record = caplog.records[-1]
    assert record.supplier == "HOTEL"
    assert record.operation == "reserve"
    assert record.idempotency_key == KEY
    assert record.category == "SUCCESS"
    assert record.http_status == 200
    assert "Секретов" not in caplog.text
    assert "Иван" not in caplog.text


async def test_failed_call_is_logged_as_warning(caplog):
    server = FakeHotel(httpx.Response(503))

    with caplog.at_level(logging.INFO, logger="orchestrator.suppliers"):
        async with make_client(server) as client:
            await client.confirm(KEY)

    assert caplog.records[-1].levelno == logging.WARNING


# ---------- Настоящая сеть: таймауты httpx ----------


async def test_real_read_timeout_on_silent_server():
    # Сервер принимает соединение и молчит — как TIMEOUT_AFTER_SUCCESS.
    async def silent(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await asyncio.sleep(5)
        writer.close()

    server = await asyncio.start_server(silent, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        client = HttpSupplierClient(
            Supplier.HOTEL, f"http://127.0.0.1:{port}", connect_timeout=1.0, read_timeout=0.2
        )
        async with client:
            result = await client.reserve(KEY, ORDER_ID, PAYLOAD)
    finally:
        server.close()

    assert (result.category, result.error_code) == (C.AMBIGUOUS, "TIMEOUT")


async def test_real_connection_refused_on_closed_port():
    with socket.socket() as sock:  # берём свободный порт и сразу закрываем
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    client = HttpSupplierClient(
        Supplier.HOTEL, f"http://127.0.0.1:{port}", connect_timeout=1.0, read_timeout=1.0
    )
    async with client:
        result = await client.get_status(KEY)

    assert result.category is C.TEMPORARY_ERROR
