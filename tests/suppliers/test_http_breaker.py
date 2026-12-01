"""Предохранитель внутри HTTP-клиента поставщика."""

import httpx
import pytest

from orchestrator.config import Settings
from orchestrator.domain.statuses import Supplier
from orchestrator.retry.outcome import CallCategory
from orchestrator.suppliers.breaker import BreakerState, CircuitBreaker
from orchestrator.suppliers.factory import build_supplier_clients
from orchestrator.suppliers.http import CIRCUIT_OPEN, HttpSupplierClient

C = CallCategory
ORDER_ID = "7c1f2d3e-4a5b-4c6d-8e9f-0a1b2c3d4e5f"
KEY = f"{ORDER_ID}_HOTEL"


def ok(status: str, key: str = KEY) -> httpx.Response:
    return httpx.Response(
        200, json={"idempotencyKey": key, "status": status, "reservationId": "r1"}
    )


class Server:
    """Отвечает по сценарию, запоминает, сколько запросов реально дошло."""

    def __init__(self, *responses: httpx.Response) -> None:
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.responses.pop(0)


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def client(server: Server, breaker: CircuitBreaker | None) -> HttpSupplierClient:
    return HttpSupplierClient(
        Supplier.HOTEL,
        "http://hotel:8102",
        connect_timeout=1,
        read_timeout=1,
        transport=httpx.MockTransport(server),
        breaker=breaker,
    )


async def test_open_breaker_short_circuits_without_sending_request():
    clock = Clock()
    breaker = CircuitBreaker(failure_threshold=2, reset_timeout=30, clock=clock)
    server = Server(httpx.Response(503), httpx.Response(503))

    async with client(server, breaker) as hotel:
        first = await hotel.reserve(KEY, ORDER_ID, {})
        second = await hotel.reserve(KEY, ORDER_ID, {})
        third = await hotel.reserve(KEY, ORDER_ID, {})

    assert [first.category, second.category] == [C.AMBIGUOUS, C.AMBIGUOUS]
    assert (third.category, third.error_code) == (C.TEMPORARY_ERROR, CIRCUIT_OPEN)
    assert third.http_status is None
    assert len(server.requests) == 2  # третий запрос не отправлялся
    assert breaker.state is BreakerState.OPEN


async def test_get_status_is_guarded_too():
    breaker = CircuitBreaker(failure_threshold=1, reset_timeout=30, clock=Clock())
    server = Server(httpx.Response(500))

    async with client(server, breaker) as hotel:
        await hotel.reserve(KEY, ORDER_ID, {})
        result = await hotel.get_status(KEY)

    assert result.error_code == CIRCUIT_OPEN
    assert len(server.requests) == 1


async def test_cancel_always_goes_through_and_is_not_counted():
    breaker = CircuitBreaker(failure_threshold=1, reset_timeout=30, clock=Clock())
    server = Server(httpx.Response(500), httpx.Response(500), ok("CANCELLED"))

    async with client(server, breaker) as hotel:
        await hotel.reserve(KEY, ORDER_ID, {})  # размыкает
        failed_cancel = await hotel.cancel(KEY)
        cancelled = await hotel.cancel(KEY)

    assert failed_cancel.category is C.AMBIGUOUS  # запрос ушёл, хотя разомкнут
    assert cancelled.category is C.SUCCESS
    assert len(server.requests) == 3
    # Отмена не учитывается: успешная отмена не замыкает предохранитель.
    assert breaker.state is BreakerState.OPEN


async def test_probe_after_cooldown_closes_breaker():
    clock = Clock()
    breaker = CircuitBreaker(failure_threshold=1, reset_timeout=30, clock=clock)
    server = Server(httpx.Response(503), ok("RESERVED"), ok("RESERVED"))

    async with client(server, breaker) as hotel:
        await hotel.reserve(KEY, ORDER_ID, {})
        blocked = await hotel.reserve(KEY, ORDER_ID, {})
        clock.now += 30
        probe = await hotel.reserve(KEY, ORDER_ID, {})
        after = await hotel.reserve(KEY, ORDER_ID, {})

    assert blocked.error_code == CIRCUIT_OPEN
    assert probe.category is C.SUCCESS
    assert after.category is C.SUCCESS
    assert breaker.state is BreakerState.CLOSED


async def test_rejection_is_an_answer_not_a_failure():
    breaker = CircuitBreaker(failure_threshold=1, reset_timeout=30, clock=Clock())
    server = Server(ok("REJECTED"), ok("REJECTED"))

    async with client(server, breaker) as hotel:
        await hotel.reserve(KEY, ORDER_ID, {})
        second = await hotel.reserve(KEY, ORDER_ID, {})

    assert second.category is C.DEFINITIVE_REFUSAL
    assert breaker.state is BreakerState.CLOSED


async def test_without_breaker_every_call_is_sent():
    server = Server(httpx.Response(503), httpx.Response(503), httpx.Response(503))

    async with client(server, None) as hotel:
        for _ in range(3):
            await hotel.reserve(KEY, ORDER_ID, {})

    assert len(server.requests) == 3


async def test_factory_gives_each_supplier_its_own_breaker():
    # Гостиница лежит, авиакомпания отвечает: разомкнуться должна только гостиница.
    def server(request: httpx.Request) -> httpx.Response:
        key = request.url.path.split("/")[3]
        if request.url.port == 8102:
            return httpx.Response(503)
        return httpx.Response(200, json={"idempotencyKey": key, "status": "RESERVED"})

    settings = Settings(_env_file=None, circuit_failure_threshold=2)
    clients = build_supplier_clients(settings, transport=httpx.MockTransport(server))
    try:
        hotel, airline = clients[Supplier.HOTEL], clients[Supplier.AIRLINE]
        for _ in range(3):
            await hotel.get_status(f"{ORDER_ID}_HOTEL")
        hotel_now = await hotel.get_status(f"{ORDER_ID}_HOTEL")
        airline_now = await airline.get_status(f"{ORDER_ID}_AIRLINE")
    finally:
        for c in clients.values():
            await c.aclose()

    assert hotel_now.error_code == CIRCUIT_OPEN
    assert airline_now.category is C.SUCCESS


@pytest.mark.parametrize("enabled", [True, False])
def test_breaker_can_be_switched_off(enabled):
    settings = Settings(_env_file=None, circuit_breaker_enabled=enabled)
    clients = build_supplier_clients(settings)

    assert all((c._breaker is not None) is enabled for c in clients.values())
