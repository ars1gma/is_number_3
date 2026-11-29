"""Фикстуры тестов наблюдаемости: перехват JSON-логов в память."""

from __future__ import annotations

import io
import json
import logging
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest

from orchestrator.logging import JsonFormatter


@dataclass
class CapturedLogs:
    """Пойманные строки логов: ровно то, что уходит в stdout процесса."""

    stream: io.StringIO

    @property
    def text(self) -> str:
        """Весь вывод хендлера как одна строка (для проверок на утечки)."""
        return self.stream.getvalue()

    @property
    def lines(self) -> list[dict[str, Any]]:
        """Разобранные записи в порядке появления."""
        return [json.loads(line) for line in self.text.splitlines() if line]

    def with_order(self, order_id: object) -> list[dict[str, Any]]:
        """Записи одного заказа — в порядке появления в логе."""
        return [line for line in self.lines if line.get("order_id") == str(order_id)]

    @property
    def messages(self) -> list[str]:
        return [str(line.get("message")) for line in self.lines]


@pytest.fixture
def json_logs() -> Iterator[CapturedLogs]:
    """Вешает на корневой логгер JSON-хендлер в память — как в рабочем запуске."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter("test-service"))
    root = logging.getLogger()
    previous_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    try:
        yield CapturedLogs(stream)
    finally:
        root.removeHandler(handler)
        handler.close()
        root.setLevel(previous_level)
