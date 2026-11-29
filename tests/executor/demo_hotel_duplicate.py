"""Проверка реакции оркестратора на DUPLICATE от гостиницы в Docker."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
from sqlalchemy import select

from orchestrator.config import get_settings
from orchestrator.database import create_engine, create_session_factory
from orchestrator.domain.statuses import OrderStatus, Supplier
from orchestrator.executor import SagaExecutor
from orchestrator.executor.state import steps_view
from orchestrator.executor.steps import StepExecutor
from orchestrator.models.event import Event
from orchestrator.repositories import OrderRepository
from orchestrator.suppliers.http import HttpSupplierClient
from orchestrator.suppliers.models import SupplierOperation, SupplierState
from tests.executor.demo_hotel_rejection import PAYLOADS
from tests.executor.fakes import FakeSimulator


async def main() -> None:
    settings = get_settings()
    url = settings.supplier_urls()[Supplier.HOTEL].rstrip("/")
    retry = settings.retry_settings()
    engine = create_engine(settings.database_url)
    sessions = create_session_factory(engine)
    worker = f"demo-duplicate-{uuid4().hex}"
    payload = PAYLOADS[Supplier.HOTEL]

    try:
        async with (
            httpx.AsyncClient(base_url=url) as http,
            HttpSupplierClient(
                Supplier.HOTEL,
                url,
                connect_timeout=retry.connect_timeout,
                read_timeout=retry.read_timeout,
            ) as hotel,
        ):
            (await http.get("/health")).raise_for_status()
            (await http.get("/admin/behavior")).raise_for_status()
            clients = {supplier: FakeSimulator(supplier) for supplier in Supplier}
            clients[Supplier.HOTEL] = hotel
            executor = StepExecutor(
                session_factory=sessions,
                clients=clients,
                settings=retry,
                now=lambda: datetime.now(UTC),
            )
            saga = SagaExecutor.from_settings(
                session_factory=sessions,
                settings=settings,
                clients=clients,
                step_executor=executor,
            )

            async with sessions() as session, session.begin():
                order, _ = await OrderRepository(session).create_order(
                    idempotency_key=worker,
                    request_hash=worker,
                )
                order_id = order.id
                order.lease_owner = worker
                order.lease_until = datetime.now(UTC) + timedelta(minutes=2)
                hotel_step = next(step for step in order.steps if step.supplier == Supplier.HOTEL)
                hotel_step.payload = payload
                key = hotel_step.idempotency_key
            print(f"Тестовый заказ: {order_id}", flush=True)

            try:
                baseline = await hotel.reserve(key, str(order_id), payload)
                assert baseline.response is not None, baseline
                assert baseline.response.status == SupplierState.RESERVED, baseline
                original_id = baseline.response.reservation_id
                assert original_id, baseline

                # Воспроизводим повтор шага, где первый номер уже известен оркестратору.
                async with sessions() as session, session.begin():
                    order = await OrderRepository(session).get_by_id(order_id)
                    assert order is not None
                    hotel_step = next(s for s in order.steps if s.supplier == Supplier.HOTEL)
                    hotel_step.reservation_id = original_id
                    step = steps_view(order)[Supplier.HOTEL]

                (
                    await http.put(
                        "/admin/behavior",
                        json={
                            "operation": "reserve",
                            "mode": "DUPLICATE",
                            "times": 1,
                        },
                    )
                ).raise_for_status()

                assert await executor.run(
                    order_id=order_id,
                    step=step,
                    operation=SupplierOperation.RESERVE,
                    worker_id=worker,
                    order_payload={},
                )

                async with sessions() as session:
                    order = await OrderRepository(session).get_by_id(order_id)
                    assert order is not None
                    saved_id = steps_view(order)[Supplier.HOTEL].reservation_id
                    event = await session.scalar(
                        select(Event).where(
                            Event.order_id == order_id,
                            Event.step_id == step.id,
                            Event.type == "ANOMALY_DUPLICATE_RESERVATION",
                        )
                    )
                    assert event is not None, "В журнале нет события о дубликате"
                    assert saved_id == event.data["expected"] == original_id
                    duplicate_id = event.data["got"]
                    assert duplicate_id and duplicate_id != original_id

                response = await http.get("/admin/reservations")
                response.raise_for_status()
                hotel_ids = {
                    row["reservationId"] for row in response.json() if row["idempotencyKey"] == key
                }
                assert {original_id, duplicate_id} <= hotel_ids

                result = await saga.run_order(order_id, worker_id=worker)
                assert result.finished and result.status == OrderStatus.CONFIRMED, result

                print(f"Первый номер: {original_id}")
                print(f"Дубликат от гостиницы: {duplicate_id}")
                print(f"Оркестратор сохранил: {saved_id}")
                print("Журнал: ANOMALY_DUPLICATE_RESERVATION")
                print(f"Итог заказа: {result.status.value}")
            finally:
                async with sessions() as session, session.begin():
                    await OrderRepository(session).release_lease(order_id, worker_id=worker)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
