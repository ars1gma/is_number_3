from datetime import date
from typing import Literal

from pydantic import BaseModel, Field, model_validator


class Insured(BaseModel):
    firstName: str = Field(..., min_length=1, max_length=100, description="Имя")
    lastName: str = Field(..., min_length=1, max_length=100, description="Фамилия")


class InsurancePayload(BaseModel):
    """
    Модель данных для запроса на страхование (вложенная структура).
    """

    insured: Insured = Field(..., description="Данные застрахованного")
    plan: Literal["BASIC", "EXTENDED"] = Field(..., description="Тип плана")
    from_: date = Field(..., alias="from", description="Дата начала")
    to: date = Field(..., description="Дата окончания")

    class Config:
        populate_by_name = True

    @model_validator(mode="after")
    def check_dates(self) -> "InsurancePayload":
        """Проверяет, что дата окончания позже даты начала."""
        if self.to <= self.from_:
            raise ValueError("Дата 'to' должна быть позже даты 'from'")
        return self
