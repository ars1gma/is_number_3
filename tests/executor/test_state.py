"""Юнит-тесты правил «ответ поставщика → что записать в шаг»."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from orchestrator.domain.statuses import PendingOperation, StepStatus, Supplier
from orchestrator.executor.state import plan_after_call, plan_after_status, repeat_operation
from orchestrator.retry.outcome import CallCategory
from orchestrator.suppliers.models import (
    CallResult,
    SupplierOperation,
    SupplierResponse,
    SupplierState,
)
from tests.executor.fakes import ambiguous, not_found, ok, permanent, refused

OP = SupplierOperation
S = SupplierState
NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
KEY = "order_AIRLINE"


pytestmark = pytest.mark.storage


def test_reserve_success_stores_reservation_id():
    plan = plan_after_call(
        operation=OP.RESERVE,
        result=ok(Supplier.AIRLINE, OP.RESERVE, KEY, S.RESERVED, "res_1"),
        now=NOW,
    )

    assert plan is not None
    assert plan.status is StepStatus.RESERVED
    assert plan.event_type == "STEP_RESERVED"
    assert plan.reservation_id == "res_1"


def test_late_reserve_after_cancel_becomes_cancelled():
    plan = plan_after_call(
        operation=OP.RESERVE,
        result=ok(Supplier.AIRLINE, OP.RESERVE, KEY, S.CANCELLED),
        now=NOW,
    )

    assert plan is not None
    assert plan.status is StepStatus.CANCELLED
    assert plan.event_data["reason"] == "LATE_RESERVE_AFTER_CANCEL"


def test_reserve_refusal_becomes_rejected():
    plan = plan_after_call(
        operation=OP.RESERVE,
        result=refused(Supplier.AIRLINE, OP.RESERVE, "NO_AVAILABILITY"),
        now=NOW,
    )

    assert plan is not None
    assert plan.status is StepStatus.REJECTED
    assert plan.reject_reason == "NO_AVAILABILITY"


def test_reserve_permanent_error_becomes_rejected():
    plan = plan_after_call(
        operation=OP.RESERVE,
        result=permanent(Supplier.AIRLINE, OP.RESERVE, "INVALID_REQUEST"),
        now=NOW,
    )

    assert plan is not None
    assert plan.status is StepStatus.REJECTED
    assert plan.reject_reason == "INVALID_REQUEST"


def test_ambiguous_reserve_becomes_unknown_with_operation():
    plan = plan_after_call(
        operation=OP.RESERVE, result=ambiguous(Supplier.AIRLINE, OP.RESERVE), now=NOW
    )

    assert plan is not None
    assert plan.status is StepStatus.UNKNOWN
    assert plan.pending_operation == PendingOperation.RESERVE.value
    assert plan.unknown_since == NOW


def test_ambiguous_confirm_becomes_unknown_with_confirm():
    plan = plan_after_call(
        operation=OP.CONFIRM, result=ambiguous(Supplier.AIRLINE, OP.CONFIRM), now=NOW
    )

    assert plan is not None
    assert plan.pending_operation == PendingOperation.CONFIRM.value


@pytest.mark.parametrize(
    "result",
    [
        ambiguous(Supplier.AIRLINE, OP.CANCEL),
        permanent(Supplier.AIRLINE, OP.CANCEL, "CONFLICT"),
    ],
)
def test_problem_with_cancel_becomes_cancel_failed(result: CallResult):
    plan = plan_after_call(operation=OP.CANCEL, result=result, now=NOW)

    assert plan is not None
    assert plan.status is StepStatus.CANCEL_FAILED
    assert plan.event_type == "STEP_CANCEL_FAILED"


def test_cancel_success_confirms_cancellation():
    plan = plan_after_call(
        operation=OP.CANCEL, result=ok(Supplier.AIRLINE, OP.CANCEL, KEY, S.CANCELLED), now=NOW
    )

    assert plan is not None
    assert plan.status is StepStatus.CANCELLED


def test_cancel_while_supplier_still_holds_booking_keeps_status():
    """Поставщик считает бронь живой: статус не меняем, отменим ещё раз."""
    plan = plan_after_call(
        operation=OP.CANCEL, result=ok(Supplier.AIRLINE, OP.CANCEL, KEY, S.RESERVED), now=NOW
    )

    assert plan is None


def test_confirm_refusal_becomes_cancelled():
    plan = plan_after_call(
        operation=OP.CONFIRM, result=refused(Supplier.AIRLINE, OP.CONFIRM, "CONFLICT"), now=NOW
    )

    assert plan is not None
    assert plan.status is StepStatus.CANCELLED


@pytest.mark.parametrize(
    ("pending", "state", "expected"),
    [
        (PendingOperation.RESERVE, S.RESERVED, StepStatus.RESERVED),
        (PendingOperation.RESERVE, S.REJECTED, StepStatus.REJECTED),
        (PendingOperation.RESERVE, S.CANCELLED, StepStatus.CANCELLED),
        (PendingOperation.RESERVE, S.CONFIRMED, StepStatus.CONFIRMED),
        (PendingOperation.CONFIRM, S.CONFIRMED, StepStatus.CONFIRMED),
        (PendingOperation.CONFIRM, S.RESERVED, StepStatus.CONFIRMING),
        (PendingOperation.CONFIRM, S.CANCELLED, StepStatus.CANCELLED),
        (PendingOperation.CONFIRM, S.REJECTED, StepStatus.CANCELLED),
    ],
)
def test_get_status_resolves_unknown(
    pending: PendingOperation, state: SupplierState, expected: StepStatus
):
    plan = plan_after_status(
        pending_operation=pending, response=SupplierResponse(KEY, state, "res_1")
    )

    assert plan is not None
    assert plan.status is expected
    assert plan.event_type == "STEP_RESOLVED"
    assert plan.reservation_id == "res_1"


def test_get_status_404_is_not_an_error():
    result = not_found(Supplier.AIRLINE, OP.GET_STATUS, KEY)

    assert result.category is CallCategory.SUCCESS
    assert result.response is not None
    assert result.response.status is S.NOT_FOUND


def test_confirmed_after_reserve_is_resolved_as_unknown():
    """Поставщик подтвердил бронь на reserve: исход неясен, выясняем через getStatus."""
    plan = plan_after_call(
        operation=OP.RESERVE,
        result=ok(Supplier.AIRLINE, OP.RESERVE, KEY, S.CONFIRMED),
        now=NOW,
    )

    assert plan is not None
    assert plan.status is StepStatus.UNKNOWN
    assert plan.pending_operation == PendingOperation.CONFIRM.value
    assert plan.unknown_since == NOW


def test_reserved_after_confirm_is_resolved_as_unknown():
    plan = plan_after_call(
        operation=OP.CONFIRM,
        result=ok(Supplier.AIRLINE, OP.CONFIRM, KEY, S.RESERVED),
        now=NOW,
    )

    assert plan is not None
    assert plan.status is StepStatus.UNKNOWN
    assert plan.pending_operation == PendingOperation.CONFIRM.value


def test_zero_reservation_after_confirm_becomes_cancelled():
    plan = plan_after_call(
        operation=OP.CONFIRM,
        result=ok(Supplier.AIRLINE, OP.CONFIRM, KEY, S.REJECTED, reason="NO_AVAILABILITY"),
        now=NOW,
    )

    assert plan is not None
    assert plan.status is StepStatus.CANCELLED
    assert plan.reject_reason == "NO_AVAILABILITY"


def test_cancel_after_rejection_means_nothing_to_cancel():
    plan = plan_after_call(
        operation=OP.CANCEL,
        result=ok(Supplier.AIRLINE, OP.CANCEL, KEY, S.REJECTED),
        now=NOW,
    )

    assert plan is not None
    assert plan.status is StepStatus.CANCELLED


def test_unknown_without_operation_keeps_state():
    """Защитная ветка: у UNKNOWN без операции состояние не меняем."""
    assert (
        plan_after_status(pending_operation=None, response=SupplierResponse(KEY, S.RESERVED))
        is None
    )


@pytest.mark.parametrize(
    ("pending", "operation"),
    [
        (PendingOperation.RESERVE, OP.RESERVE),
        (PendingOperation.CONFIRM, OP.CONFIRM),
    ],
)
def test_not_found_means_repeat_operation(pending: PendingOperation, operation: SupplierOperation):
    """Записи у поставщика нет: статус не меняем, операцию повторяем."""
    assert (
        plan_after_status(pending_operation=pending, response=SupplierResponse(KEY, S.NOT_FOUND))
        is None
    )
    assert repeat_operation(pending) is operation


def test_repeat_operation_without_pending_is_none():
    assert repeat_operation(None) is None
