import pytest

from orchestrator.domain.statuses import (
    TERMINAL_ORDER_STATUSES,
    TERMINAL_STEP_STATUSES,
    OrderStatus,
    StepStatus,
)
from orchestrator.domain.transitions import (
    ORDER_TRANSITIONS,
    STEP_TRANSITIONS,
    InvalidTransitionError,
    can_transition_order,
    can_transition_step,
    ensure_order_transition,
    ensure_step_transition,
)

ORDER = OrderStatus
S = StepStatus


def test_tables_cover_every_status():
    assert set(ORDER_TRANSITIONS) == set(OrderStatus)
    assert set(STEP_TRANSITIONS) == set(StepStatus)


# ---------- Заказ ----------


@pytest.mark.parametrize(
    "current, new",
    [
        (ORDER.PENDING, ORDER.CONFIRMED),
        (ORDER.PENDING, ORDER.COMPENSATING),
        (ORDER.COMPENSATING, ORDER.CANCELLED),
        (ORDER.COMPENSATING, ORDER.MANUAL_INTERVENTION),
    ],
)
def test_allowed_order_transitions(current, new):
    assert can_transition_order(current, new)
    ensure_order_transition(current, new)  # не бросает


@pytest.mark.parametrize(
    "current, new",
    [
        (ORDER.PENDING, ORDER.CANCELLED),  # отмена только через компенсацию
        (ORDER.PENDING, ORDER.MANUAL_INTERVENTION),
        (ORDER.COMPENSATING, ORDER.CONFIRMED),
        (ORDER.COMPENSATING, ORDER.PENDING),
    ],
)
def test_forbidden_order_transitions(current, new):
    assert not can_transition_order(current, new)
    with pytest.raises(InvalidTransitionError):
        ensure_order_transition(current, new)


@pytest.mark.parametrize("terminal", sorted(TERMINAL_ORDER_STATUSES))
@pytest.mark.parametrize("new", list(OrderStatus))
def test_terminal_order_status_never_changes(terminal, new):
    assert not can_transition_order(terminal, new)


# ---------- Шаг ----------


@pytest.mark.parametrize(
    "current, new",
    [
        (S.PLANNED, S.RESERVING),
        (S.PLANNED, S.CANCELLED),
        (S.RESERVING, S.RESERVED),
        (S.RESERVING, S.REJECTED),
        (S.RESERVING, S.UNKNOWN),
        (S.RESERVING, S.CANCELLED),  # 200 CANCELLED: по ключу уже «надгробие»
        (S.RESERVED, S.CONFIRMING),
        (S.RESERVED, S.CANCELLING),
        (S.CONFIRMING, S.CONFIRMED),
        (S.CONFIRMING, S.CANCELLED),
        (S.CONFIRMING, S.UNKNOWN),
        (S.CONFIRMED, S.CANCELLING),
        (S.UNKNOWN, S.RESERVED),
        (S.UNKNOWN, S.REJECTED),
        (S.UNKNOWN, S.RESERVING),
        (S.UNKNOWN, S.CONFIRMED),
        (S.UNKNOWN, S.CONFIRMING),
        (S.UNKNOWN, S.CANCELLED),
        (S.UNKNOWN, S.CANCELLING),
        (S.CANCELLING, S.CANCELLED),
        (S.CANCELLING, S.CANCEL_FAILED),
    ],
)
def test_allowed_step_transitions(current, new):
    assert can_transition_step(current, new)
    ensure_step_transition(current, new)


@pytest.mark.parametrize(
    "current, new",
    [
        (S.PLANNED, S.CONFIRMED),  # нельзя подтвердить без резерва
        (S.PLANNED, S.CONFIRMING),
        (S.RESERVING, S.CONFIRMED),
        (S.RESERVED, S.CANCELLED),  # отмена идёт через CANCELLING
        (S.CONFIRMED, S.RESERVED),
        (S.CANCELLING, S.RESERVED),
        (S.CANCELLING, S.UNKNOWN),  # отмена идемпотентна, UNKNOWN не нужен
    ],
)
def test_forbidden_step_transitions(current, new):
    assert not can_transition_step(current, new)
    with pytest.raises(InvalidTransitionError):
        ensure_step_transition(current, new)


@pytest.mark.parametrize("terminal", sorted(TERMINAL_STEP_STATUSES))
@pytest.mark.parametrize("new", list(StepStatus))
def test_terminal_step_status_never_changes(terminal, new):
    assert not can_transition_step(terminal, new)
