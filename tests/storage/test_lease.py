"""Тесты аренды и атомарного захвата заказов для воркера."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.models import Order
from orchestrator.repositories import OrderRepository

pytestmark = pytest.mark.storage


async def make_order(session: AsyncSession, key: str) -> Order:
    order, _ = await OrderRepository(session).create_order(
        idempotency_key=key, request_hash=f"hash-{key}"
    )
    return order


async def test_claim_sets_lease(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        order = await make_order(session, "lease-1")
        await session.commit()

    async with session_factory() as session:
        claimed = await OrderRepository(session).claim_orders(
            worker_id="worker-1", lease_seconds=30
        )
        await session.commit()

    assert claimed == [order.id]
    async with session_factory() as session:
        row = (
            await session.execute(
                select(Order.lease_owner, Order.lease_until, func.clock_timestamp()).where(
                    Order.id == order.id
                )
            )
        ).one()
    assert row.lease_owner == "worker-1"
    assert row.lease_until > row[2]


async def test_claim_uses_wall_clock_not_transaction_start(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Регрессия: now() — время начала транзакции, аренда выдавалась в прошлом.

    Транзакция «висит» дольше срока аренды; после коммита аренда обязана быть
    действующей, иначе воркер сразу теряет заказ.
    """
    async with session_factory() as session:
        order = await make_order(session, "lease-2")
        await session.commit()

    async with session_factory() as session:
        await session.execute(text("SELECT pg_sleep(2)"))
        claimed = await OrderRepository(session).claim_orders(worker_id="worker-1", lease_seconds=1)
        await session.commit()
    assert claimed == [order.id]

    async with session_factory() as session:
        alive = await session.scalar(
            select(Order.lease_until > func.clock_timestamp()).where(Order.id == order.id)
        )
    assert alive is True


async def test_claim_skips_finished_orders(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        order = await make_order(session, "lease-3")
        await session.execute(update(Order).where(Order.id == order.id).values(status="CONFIRMED"))
        await session.commit()

    async with session_factory() as session:
        claimed = await OrderRepository(session).claim_orders(worker_id="worker-1")
    assert claimed == []


async def test_two_workers_never_get_the_same_order(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """`FOR UPDATE SKIP LOCKED`: параллельные воркеры берут разные заказы."""
    async with session_factory() as session:
        first = await make_order(session, "lease-4")
        second = await make_order(session, "lease-5")
        await session.commit()

    async with session_factory() as one, session_factory() as two:
        repo_one, repo_two = OrderRepository(one), OrderRepository(two)
        claimed = await asyncio.gather(
            repo_one.claim_orders(worker_id="worker-1", limit=1),
            repo_two.claim_orders(worker_id="worker-2", limit=1),
        )
        await one.commit()
        await two.commit()

    got = [order_id for batch in claimed for order_id in batch]
    assert sorted(got) == sorted([first.id, second.id])
    assert len(set(got)) == 2


async def test_claim_honours_batch_limit(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        for index in range(3):
            await make_order(session, f"lease-batch-{index}")
        await session.commit()

    async with session_factory() as session:
        claimed = await OrderRepository(session).claim_orders(worker_id="worker-1", limit=2)
    assert len(claimed) == 2


async def test_expired_lease_can_be_claimed_again(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        order = await make_order(session, "lease-6")
        await session.commit()

    async with session_factory() as session:
        await OrderRepository(session).claim_orders(worker_id="worker-1")
        await session.execute(
            update(Order)
            .where(Order.id == order.id)
            .values(lease_until=func.clock_timestamp() - text("interval '1 second'"))
        )
        await session.commit()

    async with session_factory() as session:
        claimed = await OrderRepository(session).claim_orders(worker_id="worker-2")
        await session.commit()
    assert claimed == [order.id]

    async with session_factory() as session:
        assert await session.scalar(select(Order.lease_owner).where(Order.id == order.id)) == (
            "worker-2"
        )


async def test_lease_cannot_be_stolen_while_active(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        await make_order(session, "lease-7")
        await session.commit()

    async with session_factory() as session:
        await OrderRepository(session).claim_orders(worker_id="worker-1")
        await session.commit()

    async with session_factory() as session:
        claimed = await OrderRepository(session).claim_orders(worker_id="worker-2")
    assert claimed == []


async def test_renew_and_release_lease(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        order = await make_order(session, "lease-8")
        await session.commit()

    async with session_factory() as session:
        repo = OrderRepository(session)
        await repo.claim_orders(worker_id="worker-1", lease_seconds=5)
        before = await session.scalar(select(Order.lease_until).where(Order.id == order.id))

        assert await repo.renew_lease(order.id, worker_id="worker-1", lease_seconds=60)
        after = await session.scalar(select(Order.lease_until).where(Order.id == order.id))
        assert after > before

        assert await repo.renew_lease(order.id, worker_id="worker-2") is False
        assert await repo.release_lease(order.id, worker_id="worker-2") is False
        assert await repo.release_lease(order.id, worker_id="worker-1") is True
        assert await session.scalar(select(Order.lease_owner).where(Order.id == order.id)) is None
