import copy
from datetime import UTC, datetime, timedelta

import pytest

from orchestrator.domain.decision import Action, Decision, decide
from orchestrator.domain.models import InvalidStateError, OrderState, StepState
from orchestrator.domain.statuses import (
    OrderStatus,
    PendingOperation,
    StepStatus,
    Supplier,
)

ORDER = OrderStatus
S = StepStatus
A, H, INS, T = Supplier.AIRLINE, Supplier.HOTEL, Supplier.INSURANCE, Supplier.TRANSFER

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
DEADLINE = timedelta(seconds=60)


def make_order(order_status: OrderStatus, default: StepStatus, **overrides) -> OrderState:
    """Заказ, где все шаги в default, кроме указанных: make_order(..., HOTEL=S.REJECTED)."""
    steps = []
    for supplier in Supplier:
        status = overrides.get(supplier.value, default)
        if isinstance(status, StepState):
            steps.append(status)
        else:
            steps.append(StepState(supplier, status))
    return OrderState(order_status, tuple(steps))


def unknown(supplier: Supplier, since: datetime = NOW, op=PendingOperation.RESERVE) -> StepState:
    return StepState(supplier, S.UNKNOWN, pending_operation=op, unknown_since=since)


def run(order: OrderState, now: datetime = NOW) -> Decision:
    return decide(order, now=now, unknown_deadline=DEADLINE)


# ---------- Успешный сценарий ----------


def test_new_order_starts_reserve_for_all_suppliers():
    decision = run(make_order(ORDER.PENDING, S.PLANNED))

    assert decision == Decision(Action.RESERVE, suppliers=(A, H, INS, T))


def test_all_reserved_starts_confirm():
    decision = run(make_order(ORDER.PENDING, S.RESERVED))

    assert decision == Decision(Action.CONFIRM, suppliers=(A, H, INS, T))


def test_partially_confirmed_confirms_only_the_rest():
    # Например, процесс упал посреди фазы подтверждения.
    decision = run(make_order(ORDER.PENDING, S.CONFIRMED, HOTEL=S.RESERVED))

    assert decision == Decision(Action.CONFIRM, suppliers=(H,))


def test_all_confirmed_finishes_order_as_confirmed():
    decision = run(make_order(ORDER.PENDING, S.CONFIRMED))

    assert decision == Decision(Action.FINISH, order_status=ORDER.CONFIRMED)


def test_order_is_not_confirmed_until_all_four_steps_confirmed():
    decision = run(make_order(ORDER.PENDING, S.CONFIRMED, TRANSFER=S.RESERVED))

    assert decision.action is not Action.FINISH


@pytest.mark.parametrize("status", [ORDER.CONFIRMED, ORDER.CANCELLED, ORDER.MANUAL_INTERVENTION])
def test_terminal_order_needs_nothing(status):
    order = (
        make_order(status, S.CANCELLED)
        if status is not ORDER.CONFIRMED
        else make_order(status, S.CONFIRMED)
    )

    assert run(order) == Decision(Action.DONE)


# ---------- Отказы поставщиков ----------


def test_hotel_rejected_starts_compensation_with_reason():
    decision = run(make_order(ORDER.PENDING, S.RESERVED, HOTEL=S.REJECTED))

    assert decision == Decision(
        Action.START_COMPENSATION,
        order_status=ORDER.COMPENSATING,
        reason="HOTEL_REJECTED",
    )


def test_several_rejections_reason_is_first_supplier_in_order():
    decision = run(make_order(ORDER.PENDING, S.RESERVED, TRANSFER=S.REJECTED, HOTEL=S.REJECTED))

    assert decision.reason == "HOTEL_REJECTED"


def test_confirm_failed_starts_compensation():
    # Поставщик ответил 404/409 на confirm -> шаг CANCELLED.
    decision = run(make_order(ORDER.PENDING, S.CONFIRMED, AIRLINE=S.CANCELLED))

    assert decision == Decision(
        Action.START_COMPENSATION,
        order_status=ORDER.COMPENSATING,
        reason="AIRLINE_CONFIRM_FAILED",
    )


def test_barrier_rejection_waits_for_unknown_neighbour():
    # Отель отказал, но исход авиа неизвестен: компенсацию не начинаем.
    order = make_order(ORDER.PENDING, S.RESERVED, HOTEL=S.REJECTED, AIRLINE=unknown(A))

    assert run(order) == Decision(Action.RESOLVE_UNKNOWN, suppliers=(A,))


def test_rejection_does_not_start_new_reserves():
    # После падения: отель уже отказал, страховка ещё не начиналась.
    order = make_order(ORDER.PENDING, S.RESERVED, HOTEL=S.REJECTED, INSURANCE=S.PLANNED)

    assert run(order).action is Action.START_COMPENSATION


# ---------- Неоднозначный результат (UNKNOWN) ----------


def test_unknown_is_resolved_not_treated_as_success():
    order = make_order(ORDER.PENDING, S.RESERVED, HOTEL=unknown(H))

    assert run(order) == Decision(Action.RESOLVE_UNKNOWN, suppliers=(H,))


def test_unknown_confirm_is_resolved_not_treated_as_success():
    order = make_order(ORDER.PENDING, S.CONFIRMED, HOTEL=unknown(H, op=PendingOperation.CONFIRM))

    assert run(order) == Decision(Action.RESOLVE_UNKNOWN, suppliers=(H,))


def test_unknown_within_deadline_keeps_resolving():
    order = make_order(ORDER.PENDING, S.RESERVED, HOTEL=unknown(H))

    decision = run(order, now=NOW + DEADLINE - timedelta(seconds=1))

    assert decision.action is Action.RESOLVE_UNKNOWN


def test_unknown_past_deadline_starts_compensation():
    order = make_order(ORDER.PENDING, S.RESERVED, TRANSFER=unknown(T))

    decision = run(order, now=NOW + DEADLINE)

    assert decision == Decision(
        Action.START_COMPENSATION,
        order_status=ORDER.COMPENSATING,
        reason="TRANSFER_UNRESOLVED",
    )


@pytest.mark.parametrize("in_flight", [S.RESERVING, S.CONFIRMING])
def test_step_left_in_flight_after_crash_becomes_unknown(in_flight):
    order = make_order(ORDER.PENDING, S.RESERVED, HOTEL=in_flight)

    assert run(order) == Decision(Action.MARK_UNKNOWN, suppliers=(H,))


def test_planned_steps_start_while_other_step_is_unknown():
    # После падения: часть шагов ещё не начата, исход одного неизвестен.
    order = make_order(ORDER.PENDING, S.PLANNED, HOTEL=unknown(H))

    assert run(order) == Decision(Action.RESERVE, suppliers=(A, INS, T))


# ---------- Компенсация ----------


def test_compensation_cancels_reserved_confirmed_and_unknown():
    order = make_order(
        ORDER.COMPENSATING,
        S.RESERVED,
        AIRLINE=S.CONFIRMED,
        HOTEL=S.REJECTED,
        TRANSFER=unknown(T),
    )

    assert run(order) == Decision(Action.CANCEL, suppliers=(A, INS, T))


def test_compensation_does_not_cancel_rejected_steps():
    order = make_order(ORDER.COMPENSATING, S.REJECTED, AIRLINE=S.RESERVED)

    assert run(order).suppliers == (A,)


def test_compensation_skips_planned_steps_without_calling_supplier():
    order = make_order(ORDER.COMPENSATING, S.PLANNED, HOTEL=S.REJECTED)

    assert run(order) == Decision(Action.SKIP_PLANNED, suppliers=(A, INS, T))


def test_compensation_retries_cancelling_steps():
    # После падения во время отмены: повторяем cancel, он идемпотентен.
    order = make_order(ORDER.COMPENSATING, S.CANCELLED, HOTEL=S.CANCELLING)

    assert run(order) == Decision(Action.CANCEL, suppliers=(H,))


def test_successful_compensation_finishes_as_cancelled():
    order = make_order(ORDER.COMPENSATING, S.CANCELLED, HOTEL=S.REJECTED)

    assert run(order) == Decision(Action.FINISH, order_status=ORDER.CANCELLED)


# ---------- Ошибка компенсации ----------


def test_cancel_failed_finishes_as_manual_intervention():
    order = make_order(ORDER.COMPENSATING, S.CANCELLED, HOTEL=S.REJECTED, AIRLINE=S.CANCEL_FAILED)

    assert run(order) == Decision(Action.FINISH, order_status=ORDER.MANUAL_INTERVENTION)


def test_manual_intervention_waits_until_other_cancels_finish():
    order = make_order(
        ORDER.COMPENSATING, S.CANCELLED, AIRLINE=S.CANCEL_FAILED, TRANSFER=S.CANCELLING
    )

    assert run(order) == Decision(Action.CANCEL, suppliers=(T,))


# ---------- Свойства функции ----------


def test_decide_does_not_modify_input():
    order = make_order(ORDER.PENDING, S.RESERVED, HOTEL=S.REJECTED, AIRLINE=unknown(A))
    before = copy.deepcopy(order)

    run(order)

    assert order == before


def test_pending_order_with_cancelling_step_is_invalid():
    # Согласованность проверяет сам OrderState, а не decide().
    with pytest.raises(InvalidStateError):
        make_order(ORDER.PENDING, S.RESERVED, HOTEL=S.CANCELLING)
