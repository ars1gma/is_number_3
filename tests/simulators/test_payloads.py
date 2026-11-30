"""Схемы payload'ов имитаторов: поездка в одну сторону и туда-обратно.

Проверяют `contracts/supplier.md` §7: обратный рейс и обратный трансфер
необязательны, но если есть — должны быть позже прямых.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from simulators.schemas import AirlinePayload, TransferPayload

AIRLINE: dict[str, object] = {
    "passenger": {"firstName": "Иван", "lastName": "Иванов"},
    "from": "Казань",
    "to": "Москва",
    "date": "2027-01-15",
}
TRANSFER: dict[str, object] = {
    "passenger": {"firstName": "Иван", "lastName": "Иванов"},
    "pickup": "Аэропорт Казань",
    "dropoff": "Отель",
    "time": "2027-01-15T09:30:00",
}


def test_airline_one_way_has_no_return_date() -> None:
    assert AirlinePayload.model_validate(AIRLINE).return_date is None


def test_airline_return_flight() -> None:
    payload = AirlinePayload.model_validate({**AIRLINE, "returnDate": "2027-01-22"})

    assert payload.return_date is not None
    assert payload.return_date.isoformat() == "2027-01-22"


@pytest.mark.parametrize("return_date", ["2027-01-15", "2027-01-14"])
def test_airline_return_must_be_after_outbound(return_date: str) -> None:
    with pytest.raises(ValidationError, match="returnDate"):
        AirlinePayload.model_validate({**AIRLINE, "returnDate": return_date})


def test_transfer_one_way_has_no_return_leg() -> None:
    assert TransferPayload.model_validate(TRANSFER).return_trip is None


def test_transfer_return_leg() -> None:
    payload = TransferPayload.model_validate(
        {
            **TRANSFER,
            "return": {
                "pickup": "Отель",
                "dropoff": "Аэропорт Казань",
                "time": "2027-01-22T18:00:00",
            },
        }
    )

    assert payload.return_trip is not None
    assert payload.return_trip.pickup == "Отель"
    assert payload.return_trip.time.isoformat() == "2027-01-22T18:00:00"


@pytest.mark.parametrize("time", ["2027-01-15T09:30:00", "2027-01-15T08:00:00"])
def test_transfer_return_must_be_later(time: str) -> None:
    with pytest.raises(ValidationError, match="return transfer"):
        TransferPayload.model_validate(
            {**TRANSFER, "return": {"pickup": "Отель", "dropoff": "Аэропорт", "time": time}}
        )
