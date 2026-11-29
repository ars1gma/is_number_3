"""Тесты JSON-форматтера: обязательные поля, extra, исключения, редактирование."""

from __future__ import annotations

import logging
from datetime import datetime

from orchestrator.logging import REQUIRED_FIELDS, JsonFormatter, configure_logging

logger = logging.getLogger("orchestrator.tests.observability")


def test_line_is_json_with_required_fields(json_logs):
    logger.info(
        "order processing",
        extra={"order_id": "order-1", "operation": "reserve", "duration_ms": 12},
    )

    line = json_logs.lines[-1]
    assert set(REQUIRED_FIELDS) <= set(line)
    assert line["level"] == "INFO"
    assert line["service"] == "test-service"
    assert line["logger"] == "orchestrator.tests.observability"
    assert line["message"] == "order processing"
    assert line["order_id"] == "order-1"
    assert line["operation"] == "reserve"
    assert line["duration_ms"] == 12
    # ts — ISO-8601 UTC: строка разбирается обратно в дату.
    assert datetime.fromisoformat(line["ts"].replace("Z", "+00:00")).tzinfo is not None


def test_missing_required_fields_are_null(json_logs):
    logger.info("no order context")

    line = json_logs.lines[-1]
    for field in REQUIRED_FIELDS:
        assert line[field] is None, f"поле {field} должно быть null"


def test_newlines_in_message_do_not_break_json_lines(json_logs):
    logger.info("first\nsecond")

    assert len(json_logs.lines) == 1
    assert json_logs.lines[0]["message"] == "first\nsecond"


def test_exception_is_written_as_text(json_logs):
    try:
        raise ValueError("недопустимое состояние")
    except ValueError:
        logger.exception("order failed", extra={"order_id": "order-2"})

    line = json_logs.lines[-1]
    assert line["order_id"] == "order-2"
    assert "ValueError: недопустимое состояние" in line["exc_info"]
    assert "Traceback" in line["exc_info"]


def test_sensitive_extras_are_dropped(json_logs):
    logger.info(
        "reserve",
        extra={
            "order_id": "order-3",
            "operation": "reserve",
            "payload": {"guest": {"firstName": "Иван", "lastName": "Секретов"}},
            "passenger": {"phone": "+7-999-000-00-00"},
            "password": "hunter2",
        },
    )

    line = json_logs.lines[-1]
    assert line["order_id"] == "order-3"
    for key in ("payload", "passenger", "password"):
        assert key not in line
    text = json_logs.text
    for value in ("Иван", "Секретов", "+7-999-000-00-00", "hunter2"):
        assert value not in text


def test_configure_logging_keeps_single_json_handler():
    root = logging.getLogger()
    previous_level = root.level
    try:
        configure_logging("orchestrator-api")
        configure_logging("orchestrator-worker")

        handlers = [item for item in root.handlers if isinstance(item.formatter, JsonFormatter)]
        assert len(handlers) == 1, "повторная настройка не должна дублировать строки"
        formatter = handlers[0].formatter
        assert isinstance(formatter, JsonFormatter)
        assert formatter.service == "orchestrator-worker"
        assert root.level == logging.INFO
    finally:
        for handler in list(root.handlers):
            if isinstance(handler.formatter, JsonFormatter):
                root.removeHandler(handler)
                handler.close()
        root.setLevel(previous_level)
