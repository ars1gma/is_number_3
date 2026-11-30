"""Схемы запроса и ответа поставщика."""

from datetime import date, datetime
from typing import Any, Self

from pydantic import BaseModel, Field, model_validator


class PersonName(BaseModel):
    firstName: str = Field(min_length=1)
    lastName: str = Field(min_length=1)


class AirlinePayload(BaseModel):
    passenger: PersonName
    origin: str = Field(alias="from", min_length=1)
    destination: str = Field(alias="to", min_length=1)
    flight_date: date = Field(alias="date")
    #: Обратный рейс (`to` → `from`); без него билет в одну сторону.
    return_date: date | None = Field(default=None, alias="returnDate")

    @model_validator(mode="after")
    def validate_return(self) -> Self:
        """Обратный рейс, если он есть, должен быть позже прямого."""
        if self.return_date is not None and self.return_date <= self.flight_date:
            raise ValueError("returnDate must be after date")
        return self


class HotelPayload(BaseModel):
    guest: PersonName
    city: str = Field(min_length=1)
    check_in: date = Field(alias="checkIn")
    check_out: date = Field(alias="checkOut")

    @model_validator(mode="after")
    def validate_stay(self) -> Self:
        if self.check_out <= self.check_in:
            raise ValueError("checkOut must be after checkIn")
        return self


class ReturnTransferPayload(BaseModel):
    """Обратный трансфер: из отеля в аэропорт."""

    pickup: str = Field(min_length=1)
    dropoff: str = Field(min_length=1)
    time: datetime


class TransferPayload(BaseModel):
    passenger: PersonName
    pickup: str = Field(min_length=1)
    dropoff: str = Field(min_length=1)
    time: datetime
    #: Вторая машина — на обратном пути; без неё трансфер в одну сторону.
    return_trip: ReturnTransferPayload | None = Field(default=None, alias="return")

    @model_validator(mode="after")
    def validate_return(self) -> Self:
        """Обратный трансфер, если он есть, должен быть позже прямого."""
        if self.return_trip is not None and self.return_trip.time <= self.time:
            raise ValueError("return transfer must be after the outbound one")
        return self


class ReserveRequest(BaseModel):
    idempotencyKey: str = Field(min_length=1)
    orderId: str = Field(min_length=1)
    payload: dict[str, Any]


class ReservationResponse(BaseModel):
    idempotencyKey: str
    reservationId: str | None
    status: str
    reason: str | None = None
    updatedAt: datetime
