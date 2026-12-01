"""Непрерывный цикл воркера: новые заказы не ждут, пока доработает долгий."""

from __future__ import annotations

import asyncio
import time

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.domain.statuses import Supplier
from orchestrator.models.order import Order
from tests.executor.fakes import ALL_SUPPLIERS, FakeSimulator, read_order
from tests.worker.test_worker import build_worker, make_order

pytestmark = pytest.mark.storage


async def wait_until(predicate, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("условие не выполнилось вовремя")


def slow_airline(simulators: list[FakeSimulator], gate: asyncio.Event, blocked: set[str]):
    """Авиакомпания «висит» на заказах из `blocked`, пока не откроют `gate`."""
    airline = next(s for s in simulators if s.supplier is Supplier.AIRLINE)

    async def probe(key: str) -> str:
        if key.rsplit("_", 1)[0] in blocked:
            await gate.wait()
        return "ok"

    airline.probe = probe
    return airline


async def lease_owner(factory: async_sessionmaker[AsyncSession], order_id) -> str | None:
    async with factory() as session:
        return await session.scalar(select(Order.lease_owner).where(Order.id == order_id))


async def test_new_order_is_processed_while_slow_one_is_still_running(
    session_factory: async_sessionmaker[AsyncSession],
):
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    gate = asyncio.Event()
    slow = await make_order(session_factory, key="slow")
    airline = slow_airline(simulators, gate, {str(slow)})
    worker = build_worker(session_factory, simulators, concurrency=2)
    stop = asyncio.Event()
    loop = asyncio.create_task(worker.run_forever(stop_event=stop))
    try:
        await wait_until(
            lambda: asyncio.sleep(0, result=any(str(slow) in k for _, k in airline.calls))
        )
        fast = await make_order(session_factory, key="fast")

        async def fast_confirmed() -> bool:
            return (await read_order(session_factory, fast)).status == "CONFIRMED"

        # Новый заказ доходит до конца, хотя первый всё ещё ждёт авиакомпанию.
        await wait_until(fast_confirmed)
        assert (await read_order(session_factory, slow)).status == "PENDING"
    finally:
        gate.set()
        stop.set()
        await asyncio.wait_for(loop, timeout=5)

    # При остановке начатый заказ доработан, а не брошен.
    assert (await read_order(session_factory, slow)).status == "CONFIRMED"


async def test_worker_does_not_claim_more_than_free_slots(
    session_factory: async_sessionmaker[AsyncSession],
):
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    gate = asyncio.Event()
    busy = await make_order(session_factory, key="busy")
    airline = slow_airline(simulators, gate, {str(busy)})
    worker = build_worker(session_factory, simulators, concurrency=1)
    stop = asyncio.Event()
    loop = asyncio.create_task(worker.run_forever(stop_event=stop))
    try:
        await wait_until(
            lambda: asyncio.sleep(0, result=any(str(busy) in k for _, k in airline.calls))
        )
        waiting = await make_order(session_factory, key="waiting")
        await asyncio.sleep(0.2)  # несколько циклов опроса

        # Свободных мест нет — второй заказ не захвачен: его может взять другой воркер.
        assert await lease_owner(session_factory, waiting) is None
        assert (await read_order(session_factory, waiting)).status == "PENDING"

        gate.set()

        async def waiting_confirmed() -> bool:
            return (await read_order(session_factory, waiting)).status == "CONFIRMED"

        await wait_until(waiting_confirmed)  # место освободилось — взяли
    finally:
        gate.set()
        stop.set()
        await asyncio.wait_for(loop, timeout=5)
