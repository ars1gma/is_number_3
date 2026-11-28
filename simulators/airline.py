"""Точка запуска имитатора авиакомпании."""

from orchestrator.domain.statuses import Supplier

from .app import create_app
from .schemas import AirlinePayload

app = create_app(Supplier.AIRLINE, AirlinePayload)
