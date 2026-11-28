"""Точка запуска имитатора гостиницы."""

from orchestrator.domain.statuses import Supplier

from .app import create_app
from .schemas import HotelPayload

app = create_app(Supplier.HOTEL, HotelPayload)
