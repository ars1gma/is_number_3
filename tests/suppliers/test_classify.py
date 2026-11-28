import json
from datetime import UTC, datetime

import httpx
import pytest

from orchestrator.domain.statuses import Supplier
from orchestrator.retry.outcome import CallCategory
from orchestrator.suppliers.classify import classify_response, classify_transport_error
from orchestrator.suppliers.models import SupplierOperation, SupplierState

C = CallCategory
Op = SupplierOperation
KEY = "7c1f2d3e-4a5b-4c6d-8e9f-0a1b2c3d4e5f_HOTEL"


def body(status: str, key: str = KEY, **extra) -> bytes:
    data = {"idempotencyKey": key, "status": status, "reservationId": "res_1", **extra}
    return json.dumps(data).encode()


def error_body(code: str) -> bytes:
    return json.dumps({"error": {"code": code, "message": "..."}}).encode()


def classify(operation: Op, status_code: int, raw: bytes = b""):
    return classify_response(Supplier.HOTEL, operation, KEY, status_code, raw)


# ---------- 200 ----------


@pytest.mark.parametrize(
    "operation, status",
    [
        (Op.RESERVE, "RESERVED"),
        (Op.CONFIRM, "CONFIRMED"),
        (Op.CANCEL, "CANCELLED"),
        # Повтор reserve после confirm/cancel возвращает текущее состояние.
        (Op.RESERVE, "CONFIRMED"),
        (Op.RESERVE, "CANCELLED"),
    ],
)
def test_200_with_contract_status_is_success(operation, status):
    result = classify(operation, 200, body(status))

    assert result.category is C.SUCCESS
    assert result.response.status is SupplierState(status)
    assert result.response.reservation_id == "res_1"
    assert result.http_status == 200


def test_200_rejected_on_reserve_is_definitive_refusal():
    result = classify(Op.RESERVE, 200, body("REJECTED", reason="NO_AVAILABILITY"))

    assert result.category is C.DEFINITIVE_REFUSAL
    assert result.response.reason == "NO_AVAILABILITY"


@pytest.mark.parametrize("status", ["RESERVED", "CONFIRMED", "CANCELLED", "REJECTED"])
def test_get_status_answer_is_always_success(status):
    assert classify(Op.GET_STATUS, 200, body(status)).category is C.SUCCESS


def test_updated_at_is_parsed():
    result = classify(Op.RESERVE, 200, body("RESERVED", updatedAt="2026-11-27T15:00:00Z"))

    assert result.response.updated_at == datetime(2026, 11, 27, 15, 0, tzinfo=UTC)


def test_body_that_is_not_json_is_ambiguous():
    result = classify(Op.RESERVE, 200, b'{"idempotencyKey": "7c1f')  # оборванный ответ

    assert result.category is C.AMBIGUOUS
    assert result.error_code == "BAD_RESPONSE"


@pytest.mark.parametrize("status", ["NOT_FOUND", "OK", None])
def test_unknown_status_is_permanent_error(status):
    raw = json.dumps({"idempotencyKey": KEY, "status": status}).encode()

    result = classify(Op.RESERVE, 200, raw)

    assert result.category is C.PERMANENT_ERROR
    assert result.error_code == "UNEXPECTED_STATUS"


def test_foreign_key_in_response_is_permanent_error():
    result = classify(Op.RESERVE, 200, body("RESERVED", key="other_HOTEL"))

    assert result.category is C.PERMANENT_ERROR
    assert result.error_code == "KEY_MISMATCH"


# ---------- 4xx ----------


@pytest.mark.parametrize("operation", list(Op))
def test_400_is_permanent_error(operation):
    result = classify(operation, 400, error_body("INVALID_REQUEST"))

    assert result.category is C.PERMANENT_ERROR
    assert result.error_code == "INVALID_REQUEST"


def test_422_key_reused_is_permanent_error():
    result = classify(Op.RESERVE, 422, error_body("IDEMPOTENCY_KEY_REUSED"))

    assert result.category is C.PERMANENT_ERROR
    assert result.error_code == "IDEMPOTENCY_KEY_REUSED"


def test_404_on_get_status_means_not_found():
    result = classify(Op.GET_STATUS, 404, error_body("NOT_FOUND"))

    assert result.category is C.SUCCESS
    assert result.response.status is SupplierState.NOT_FOUND
    assert result.response.idempotency_key == KEY


@pytest.mark.parametrize("status_code, code", [(404, "NOT_FOUND"), (409, "CONFLICT")])
def test_404_and_409_on_confirm_are_definitive_refusal(status_code, code):
    result = classify(Op.CONFIRM, status_code, error_body(code))

    assert result.category is C.DEFINITIVE_REFUSAL
    assert result.error_code == code


@pytest.mark.parametrize("operation", [Op.RESERVE, Op.CANCEL])
@pytest.mark.parametrize("status_code", [404, 409])
def test_404_and_409_elsewhere_violate_contract(operation, status_code):
    assert classify(operation, status_code).category is C.PERMANENT_ERROR


# ---------- 5xx и неожиданные коды ----------


@pytest.mark.parametrize("status_code", [500, 502, 503, 504, 429, 418, 302])
def test_server_errors_and_unexpected_codes_are_ambiguous(status_code):
    result = classify(Op.RESERVE, status_code, b"<html>oops</html>")

    assert result.category is C.AMBIGUOUS
    assert result.error_code == f"HTTP_{status_code}"


def test_error_code_is_taken_from_body_when_present():
    assert classify(Op.CONFIRM, 500, error_body("INTERNAL")).error_code == "INTERNAL"


# ---------- Сбои транспорта ----------


REQUEST = httpx.Request("POST", "http://hotel:8102/v1/reservations")


@pytest.mark.parametrize(
    "error, category, code",
    [
        (httpx.ConnectError("refused", request=REQUEST), C.TEMPORARY_ERROR, "CONNECT_ERROR"),
        (httpx.ConnectTimeout("slow", request=REQUEST), C.TEMPORARY_ERROR, "CONNECT_TIMEOUT"),
        (httpx.PoolTimeout("pool", request=REQUEST), C.TEMPORARY_ERROR, "CONNECT_TIMEOUT"),
        (httpx.ReadTimeout("no answer", request=REQUEST), C.AMBIGUOUS, "TIMEOUT"),
        (httpx.WriteTimeout("stuck", request=REQUEST), C.AMBIGUOUS, "TIMEOUT"),
        (httpx.RemoteProtocolError("closed", request=REQUEST), C.AMBIGUOUS, "CONNECTION_LOST"),
        (httpx.ReadError("reset", request=REQUEST), C.AMBIGUOUS, "CONNECTION_LOST"),
    ],
)
def test_transport_errors(error, category, code):
    result = classify_transport_error(Supplier.HOTEL, Op.RESERVE, error)

    assert result.category is category
    assert result.error_code == code
    assert result.http_status is None
