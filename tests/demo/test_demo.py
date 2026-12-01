"""Логика демо-скрипта без стека: проверки, вывод и прогон на фейковом сервере."""

import io
import json
from collections.abc import Sequence
from typing import Any

import httpx
import pytest

from scripts.demo import (
    SCENARIOS,
    SUPPLIERS,
    Demo,
    Printer,
    Report,
    ScenarioError,
    Stack,
    expect_one_reservation,
    expect_order,
    kill_and_start_with_compose,
    records_for,
    run_scenarios,
    select,
)

ORDER_ID = "11111111-2222-3333-4444-555555555555"
STACK = Stack(
    api_url="http://api",
    simulator_urls={supplier: f"http://{supplier.lower()}" for supplier in SUPPLIERS},
)


def make_order(status: str, step_status: str, **overrides: str) -> dict[str, Any]:
    return {
        "id": ORDER_ID,
        "status": status,
        "failureReason": overrides.pop("failureReason", None),
        "steps": [
            {
                "supplier": supplier,
                "status": overrides.get(supplier, step_status),
                "reservationId": f"res_{supplier.lower()}",
            }
            for supplier in SUPPLIERS
        ],
    }


def record(supplier: str, status: str, reservation_id: str | None = "res_1") -> dict[str, Any]:
    return {
        "idempotencyKey": f"{ORDER_ID}_{supplier}",
        "status": status,
        "reservationId": reservation_id,
    }


def report() -> tuple[Report, io.StringIO]:
    out = io.StringIO()
    return Report(Printer(out, color=False)), out


# ---------- проверки ----------


def test_expect_order_passes_and_prints_one_line_for_steps():
    rep, out = report()

    expect_order(
        rep,
        make_order("CONFIRMED", "CONFIRMED"),
        status="CONFIRMED",
        steps=dict.fromkeys(SUPPLIERS, "CONFIRMED"),
    )

    assert all(ok for ok, _ in rep.checks)
    assert "✓ шаги: AIRLINE=CONFIRMED HOTEL=CONFIRMED" in out.getvalue()


def test_expect_order_wrong_step_explains_which_one():
    rep, _ = report()
    order = make_order("CANCELLED", "CANCELLED", HOTEL="CANCELLED", failureReason="HOTEL_REJECTED")

    with pytest.raises(ScenarioError, match="шаг HOTEL в CANCELLED, ожидался REJECTED"):
        expect_order(
            rep,
            order,
            status="CANCELLED",
            steps={**dict.fromkeys(SUPPLIERS, "CANCELLED"), "HOTEL": "REJECTED"},
            failure_reason="HOTEL",
        )


def test_expect_order_wrong_status_shows_current_steps():
    rep, _ = report()

    with pytest.raises(ScenarioError, match="заказ в PENDING, ожидался CONFIRMED"):
        expect_order(rep, make_order("PENDING", "RESERVED"), status="CONFIRMED", steps={})


def test_records_for_filters_by_order_key():
    records = [
        record("HOTEL", "CONFIRMED"),
        {**record("HOTEL", "CONFIRMED"), "idempotencyKey": "x_HOTEL"},
    ]

    assert records_for(records, ORDER_ID, "HOTEL") == [records[0]]


def test_duplicate_reservation_is_reported():
    rep, _ = report()
    records = [record("HOTEL", "CONFIRMED"), record("HOTEL", "CONFIRMED", "res_2")]

    with pytest.raises(ScenarioError, match="2 броней по ключу заказа"):
        expect_one_reservation(rep, "HOTEL", records, ORDER_ID, status="CONFIRMED")


def test_tombstone_is_not_a_real_reservation():
    rep, _ = report()

    with pytest.raises(ScenarioError, match="нет reservationId"):
        expect_one_reservation(
            rep, "HOTEL", [record("HOTEL", "CANCELLED", None)], ORDER_ID, status="CANCELLED"
        )


# ---------- выбор сценариев ----------


def test_scenarios_in_demo_order():
    assert [item.slug for item in SCENARIOS] == [
        "success",
        "hotel-reject",
        "idempotency",
        "timeout-after-success",
        "restart",
        "manual-intervention",
        "circuit-breaker",
    ]


def test_select_by_name_and_unknown_name():
    assert [item.slug for item in select(["restart", "success"])] == ["restart", "success"]
    assert select([]) == SCENARIOS
    with pytest.raises(SystemExit):
        select(["no-such-scenario"])


# ---------- прогон на фейковом стенде ----------


class FakeStack:
    """Оркестратор и имитаторы в одном обработчике httpx.MockTransport."""

    def __init__(
        self,
        *,
        reservations_per_supplier: int = 1,
        healthy: bool = True,
        events: list[dict[str, Any]] | None = None,
    ) -> None:
        self.reservations_per_supplier = reservations_per_supplier
        self.healthy = healthy
        self.events = events or []
        self.polls = 0
        self.resets = 0
        self.restarts = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/health":
            if not self.healthy:
                raise httpx.ConnectError("refused", request=request)
            return httpx.Response(200, json={"status": "ok"})
        if path == "/admin/reset":
            self.resets += 1
            return httpx.Response(204)
        if path == "/admin/behavior" and request.method == "PUT":
            return httpx.Response(200, json=json.loads(request.content))
        if path == "/admin/reservations":
            supplier = request.url.host.upper()
            return httpx.Response(
                200,
                json=[
                    record(supplier, "CONFIRMED", f"res_{n}")
                    for n in range(self.reservations_per_supplier)
                ],
            )
        if path == "/orders" and request.method == "POST":
            return httpx.Response(202, json=make_order("PENDING", "PLANNED"))
        if path == f"/orders/{ORDER_ID}/events":
            return httpx.Response(200, json={"items": self.events})
        if path == f"/orders/{ORDER_ID}":
            self.polls += 1
            if self.polls < 3:
                return httpx.Response(200, json=make_order("PENDING", "RESERVING"))
            return httpx.Response(200, json=make_order("CONFIRMED", "CONFIRMED"))
        return httpx.Response(404)


async def run_success(stack: FakeStack) -> tuple[list, str]:
    out = io.StringIO()
    async with httpx.AsyncClient(transport=httpx.MockTransport(stack)) as client:
        demo = Demo(STACK, client, Printer(out, color=False), poll_interval=0)
        outcomes = await run_scenarios(demo, select(["success"]))
    return outcomes, out.getvalue()


async def run_restart(stack: FakeStack) -> tuple[list, str, list[tuple[str, ...]]]:
    """Прогон сценария `restart` с подменённым перезапуском (без Docker)."""
    restarted: list[tuple[str, ...]] = []

    async def fake_restart(services: Sequence[str]) -> None:
        restarted.append(tuple(services))
        stack.restarts += 1

    out = io.StringIO()
    async with httpx.AsyncClient(transport=httpx.MockTransport(stack)) as client:
        demo = Demo(STACK, client, Printer(out, color=False), poll_interval=0, restart=fake_restart)
        outcomes = await run_scenarios(demo, select(["restart"]))
    return outcomes, out.getvalue(), restarted


async def test_success_scenario_on_fake_stack_is_ok():
    stack = FakeStack()

    outcomes, text = await run_success(stack)

    assert [outcome.ok for outcome in outcomes] == [True]
    assert "PENDING" in text and "CONFIRMED" in text  # печатались изменения статусов
    assert "OK" in text
    assert stack.resets == 2 * len(SUPPLIERS)  # сброс перед сценарием и после показа


async def test_duplicate_at_supplier_fails_with_reason():
    outcomes, text = await run_success(FakeStack(reservations_per_supplier=2))

    assert not outcomes[0].ok
    assert "дубль или потеря" in (outcomes[0].reason or "")
    assert "FAIL" in text


async def test_stack_not_running_gives_hint():
    outcomes, text = await run_success(FakeStack(healthy=False))

    assert not outcomes[0].ok
    assert "docker compose up" in text


# ---------- перезапуск: детерминированность ----------


async def test_kill_and_start_uses_kill_not_graceful_restart(monkeypatch):
    """Сценарий роняет процессы жёстко: `kill` (SIGKILL), а не мягкий `restart`."""
    calls: list[tuple[str, ...]] = []

    async def fake_compose(*args: str) -> None:
        calls.append(args)

    monkeypatch.setattr("scripts.demo.compose", fake_compose)
    await kill_and_start_with_compose(("orchestrator", "worker"))

    assert calls == [("kill", "orchestrator", "worker"), ("up", "-d", "orchestrator", "worker")]


async def test_restart_scenario_needs_second_worker():
    stack = FakeStack(
        events=[
            {"type": "LEASE_ACQUIRED", "data": {"workerId": "worker-1"}},
            {"type": "LEASE_ACQUIRED", "data": {"workerId": "worker-2"}},
        ]
    )

    outcomes, text, restarted = await run_restart(stack)

    assert [outcome.ok for outcome in outcomes] == [True]
    assert restarted == [("orchestrator", "worker")]
    assert "worker-1, worker-2" in text


async def test_restart_scenario_explains_old_worker_that_finished_the_order():
    """Второй аренды нет (старый воркер всё доделал) — сценарий падает с причиной."""
    stack = FakeStack(events=[{"type": "LEASE_ACQUIRED", "data": {"workerId": "worker-1"}}])

    outcomes, text, _ = await run_restart(stack)

    assert not outcomes[0].ok
    assert "старый воркер успел завершить заказ" in (outcomes[0].reason or "")
    assert "FAIL" in text


async def test_restart_scenario_needs_different_workers():
    """Две аренды одним и тем же воркером — заказ не переходил к новому."""
    stack = FakeStack(
        events=[
            {"type": "LEASE_ACQUIRED", "data": {"workerId": "worker-1"}},
            {"type": "LEASE_ACQUIRED", "data": {"workerId": "worker-1"}},
        ]
    )

    outcomes, _, _ = await run_restart(stack)

    assert not outcomes[0].ok
