from pydantic import BaseModel, Field
from datetime import date
from typing import Literal

class InsurancePayload(BaseModel):
    """
    Модель данных для запроса на страхование.
    """
    firstName: str = Field(..., min_length=1, max_length=100, description="Имя")
    lastName: str = Field(..., min_length=1, max_length=100, description="Фамилия")
    plan: Literal["BASIC", "EXTENDED"] = Field(..., description="Тип плана")
    from_: date = Field(..., alias="from", description="Дата начала")
    to: date = Field(..., description="Дата окончания")

    class Config:
        populate_by_name = True # Позволяет использовать "from" и "from_"