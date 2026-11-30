"""Заказ клиента и раскладка его payload по поставщикам.

Клиент присылает заказ целиком — поездку (схема зафиксирована в
[`contracts/api.md`](../../contracts/api.md) §3), а каждый поставщик ждёт свой
небольшой payload ([`contracts/supplier.md`](../../contracts/supplier.md) §7).
Модель заказа сразу проверяет обязательные поля и раскладывает данные по
четырём поставщикам: незаполненный блок — ошибка ввода на `POST /orders`
(`422 VALIDATION_ERROR`), а не отказ поставщика посреди Saga.

`orders.payload` хранит заказ клиента как есть (`client_payload`), а
`steps[].payload` — то, что уходит конкретному поставщику (`supplier_payloads`).

Поездка может быть в одну сторону или туда-обратно: необязательный блок
`return` (`ReturnTrip`) добавляет дату возврата и обратный трансфер.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from orchestrator.domain.statuses import Supplier


class Traveler(BaseModel):
    """Путешественник: у каждого имитатора одна персона на бронь."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    first_name: str = Field(alias="firstName", min_length=1, max_length=100)
    last_name: str = Field(alias="lastName", min_length=1, max_length=100)


class HotelRequest(BaseModel):
    """Проживание: город и период."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    city: str = Field(min_length=1, max_length=200)
    check_in: date = Field(alias="checkIn")
    check_out: date = Field(alias="checkOut")

    @model_validator(mode="after")
    def validate_stay(self) -> Self:
        if self.check_out <= self.check_in:
            raise ValueError("checkOut должен быть позже checkIn")
        return self


class InsuranceRequest(BaseModel):
    """Страхование: план обязателен, период можно задать явно.

    Если `from`/`to` не указаны, период берётся по поездке: дата вылета — выезд
    из отеля (`OrderRequest.insurance_period`).
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    plan: Literal["BASIC", "EXTENDED"]
    valid_from: date | None = Field(default=None, alias="from")
    valid_to: date | None = Field(default=None, alias="to")

    @model_validator(mode="after")
    def validate_period(self) -> Self:
        if (self.valid_from is None) != (self.valid_to is None):
            raise ValueError("from и to указываются только вместе")
        if (
            self.valid_from is not None
            and self.valid_to is not None
            and self.valid_to <= self.valid_from
        ):
            raise ValueError("to должен быть позже from")
        return self


class TransferRequest(BaseModel):
    """Трансфер: откуда, куда и когда подать машину."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    pickup: str = Field(min_length=1, max_length=200)
    dropoff: str = Field(min_length=1, max_length=200)
    time: datetime


class ReturnTrip(BaseModel):
    """Обратный путь: дата возврата и трансфер из отеля в аэропорт.

    Города не дублируются: обратный рейс — это `to` → `from` заказа, поэтому в
    блоке только дата и обратный трансфер.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    date: date
    transfer: TransferRequest


class OrderRequest(BaseModel):
    """Заказ поездки: все четыре поставщика обязательны.

    Блок `return` необязателен: без него заказ остаётся поездкой в одну
    сторону, как раньше.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    origin: str = Field(alias="from", min_length=1, max_length=200)
    destination: str = Field(alias="to", min_length=1, max_length=200)
    date: date
    travelers: list[Traveler] = Field(min_length=1)
    hotel: HotelRequest
    insurance: InsuranceRequest
    transfer: TransferRequest
    return_trip: ReturnTrip | None = Field(default=None, alias="return")

    @model_validator(mode="after")
    def validate_dates(self) -> Self:
        if self.hotel.check_out <= self.date:
            raise ValueError("checkOut должен быть позже даты поездки")
        if self.return_trip is None:
            return self
        if self.return_trip.date <= self.date:
            raise ValueError("дата возврата должна быть позже даты поездки")
        if self.return_trip.date > self.hotel.check_out:
            raise ValueError("дата возврата не может быть позже checkOut отеля")
        if self.return_trip.transfer.time <= self.transfer.time:
            raise ValueError("обратный трансфер должен быть позже прямого")
        if self.return_trip.transfer.time.date() < self.return_trip.date:
            raise ValueError("обратный трансфер не может быть раньше даты возврата")
        return self

    @property
    def passenger(self) -> Traveler:
        """Основной путешественник: имитаторы принимают одного человека на бронь."""
        return self.travelers[0]

    def insurance_period(self) -> tuple[date, date]:
        """Период страховки: явный или по поездке (дата — выезд из отеля).

        Возврат не позже `checkOut` (проверяет `validate_dates`), поэтому
        период `date`…`checkOut` покрывает и обратный путь.
        """
        if self.insurance.valid_from is not None and self.insurance.valid_to is not None:
            return self.insurance.valid_from, self.insurance.valid_to
        return self.date, self.hotel.check_out

    def client_payload(self) -> dict[str, Any]:
        """Заказ клиента как есть: camelCase и даты ISO — для `orders.payload`.

        Пустые необязательные поля (`insurance.from`/`to`, блок `return`) не
        дописываются, чтобы в `orders.payload` лежало ровно то, что прислал клиент.
        """
        return self.model_dump(mode="json", by_alias=True, exclude_none=True)

    def supplier_payloads(self) -> dict[str, dict[str, Any]]:
        """Payload для каждого поставщика по `contracts/supplier.md` §7.

        Обратный путь попадает только туда, где он что-то меняет: авиакомпании —
        `returnDate` (обратный рейс `to` → `from`), трансферу — блок `return` со
        вторым адресом и временем. Отель и страховка уже покрывают период поездки.
        """
        passenger = self.passenger.model_dump(mode="json", by_alias=True)
        valid_from, valid_to = self.insurance_period()
        airline = {
            "passenger": passenger,
            "from": self.origin,
            "to": self.destination,
            "date": self.date.isoformat(),
        }
        transfer = {
            "passenger": passenger,
            "pickup": self.transfer.pickup,
            "dropoff": self.transfer.dropoff,
            "time": self.transfer.time.isoformat(),
        }
        if self.return_trip is not None:
            airline["returnDate"] = self.return_trip.date.isoformat()
            transfer["return"] = self.return_trip.transfer.model_dump(mode="json")
        return {
            Supplier.AIRLINE.value: airline,
            Supplier.HOTEL.value: {
                "guest": passenger,
                "city": self.hotel.city,
                "checkIn": self.hotel.check_in.isoformat(),
                "checkOut": self.hotel.check_out.isoformat(),
            },
            Supplier.INSURANCE.value: {
                "insured": passenger,
                "plan": self.insurance.plan,
                "from": valid_from.isoformat(),
                "to": valid_to.isoformat(),
            },
            Supplier.TRANSFER.value: transfer,
        }


__all__ = [
    "HotelRequest",
    "InsuranceRequest",
    "OrderRequest",
    "ReturnTrip",
    "TransferRequest",
    "Traveler",
]
