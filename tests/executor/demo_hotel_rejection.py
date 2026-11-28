"""Ручной интеграционный прогон с настоящими контейнерами airline и hotel."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx

from orchestrator.config import get_settings
from orchestrator.database import create_engine, create_session_factory
from orchestrator.domain.statuses import OrderStatus, Supplier
from orchestrator.executor import SagaExecutor
from orchestrator.repositories import OrderRepository
from orchestrator.suppliers.factory import build_supplier_clients
from tests.executor.fakes import FakeSimulator

PAYLOADS = {
    Supplier.AIRLINE: {
        "passenger": {"firstName": "Ivan", "lastName": "Ivanov"},
        "from": "OMS",
        "to": "SVO",
        "date": "2027-01-15",
    },
    Supplier.HOTEL: {
        "guest": {"firstName": "Ivan", "lastName": "Ivanov"},
        "city": "Moscow",
        "checkIn": "2027-01-15",
        "checkOut": "2027-01-17",
    },
}


async def main() -> None:
    settings = get_settings()
    urls = settings.supplier_urls()
    engine = create_engine(settings.database_url)
    sessions = create_session_factory(engine)
    http_clients = build_supplier_clients(settings)
    clients = {
        **http_clients,
        Supplier.INSURANCE: FakeSimulator(Supplier.INSURANCE),
        Supplier.TRANSFER: FakeSimulator(Supplier.TRANSFER),
    }
    saga = SagaExecutor.from_settings(session_factory=sessions, settings=settings, clients=clients)
    worker_id = f"demo-{uuid4().hex}"

    try:
        async with httpx.AsyncClient() as http:
            for supplier in PAYLOADS:
                response = await http.get(f"{urls[supplier]}/health")
                response.raise_for_status()
            hotel_admin = f"{urls[Supplier.HOTEL]}/admin/behavior"
            response = await http.put(
                hotel_admin, json={"operation": "reserve", "mode": "REJECT", "times": 1}
            )
            response.raise_for_status()

            async with sessions() as session, session.begin():
                order, _ = await OrderRepository(session).create_order(
                    idempotency_key=worker_id, request_hash=worker_id
                )
                order_id = order.id
                order.lease_owner = worker_id
                order.lease_until = datetime.now(UTC) + timedelta(minutes=2)
                for step in order.steps:
                    step.payload = PAYLOADS.get(Supplier(step.supplier), {})

            print(f"Заказ для проверки: {order_id}", flush=True)
            try:
                result = await saga.run_order(order_id, worker_id=worker_id)
            finally:
                async with sessions() as session, session.begin():
                    await OrderRepository(session).release_lease(order_id, worker_id=worker_id)

            assert result.finished and result.status == OrderStatus.CANCELLED, result
            airline, hotel = await asyncio.gather(
                http.get(f"{urls[Supplier.AIRLINE]}/v1/reservations/{order_id}_AIRLINE"),
                http.get(f"{urls[Supplier.HOTEL]}/v1/reservations/{order_id}_HOTEL"),
            )
            airline.raise_for_status()
            hotel.raise_for_status()
            air_body, hotel_body = airline.json(), hotel.json()

            print(f"Гостиница: {hotel_body['status']} ({hotel_body['reason']})")
            print(f"Авиакомпания: {air_body['status']} ({air_body['reservationId']})")
            print(f"Оркестратор: {result.status.value}")

            assert hotel_body["status"] == "REJECTED", hotel_body
            assert hotel_body["reason"] == "NO_AVAILABILITY", hotel_body
            assert air_body["status"] == "CANCELLED", air_body
            # Номер доказывает, что был отменён реальный резерв, а не создано надгробие.
            assert air_body["reservationId"], air_body
    finally:
        await asyncio.gather(*(client.aclose() for client in http_clients.values()))
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
