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


class TransferPayload(BaseModel):
    passenger: PersonName
    pickup: str = Field(min_length=1)
    dropoff: str = Field(min_length=1)
    time: datetime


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
