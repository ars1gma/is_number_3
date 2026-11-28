"""Чистая функция decide(): по снимку заказа говорит, что делать дальше.

decide() ничего не выполняет сама: не ходит в БД и к поставщикам и не
узнаёт текущее время (его передают параметром). Поэтому её легко
тестировать, а после рестарта runner просто вызывает её заново по
статусам из БД.

Порядок проверок для PENDING:
  1. Шаги RESERVING/CONFIRMING. Runner вызывает decide() только после
     того, как все запущенные вызовы завершились (барьер). Значит, такие
     шаги остались после падения процесса: их исход неизвестен.
  2. UNKNOWN дольше дедлайна -> компенсация.
  3. PLANNED и отказов нет -> запустить резервирование.
  4. Остальные UNKNOWN -> выяснить через getStatus.
  5. Барьер пройден. Есть отказ -> компенсация.
  6. Все CONFIRMED -> заказ подтверждён.
  7. Все RESERVED (или часть уже CONFIRMED) -> подтверждать.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from orchestrator.domain.models import InvalidStateError, OrderState, StepState
from orchestrator.domain.statuses import (
    TERMINAL_ORDER_STATUSES,
    OrderStatus,
    StepStatus,
    Supplier,
)


class Action(StrEnum):
    """Что runner должен сделать дальше."""

    RESERVE = "RESERVE"  # вызвать reserve у шагов из suppliers
    CONFIRM = "CONFIRM"  # вызвать confirm у шагов из suppliers
    MARK_UNKNOWN = "MARK_UNKNOWN"  # перевести брошенные RESERVING/CONFIRMING в UNKNOWN
    RESOLVE_UNKNOWN = "RESOLVE_UNKNOWN"  # спросить getStatus у шагов из suppliers
    START_COMPENSATION = "START_COMPENSATION"  # заказ -> COMPENSATING, причина в reason
    SKIP_PLANNED = "SKIP_PLANNED"  # PLANNED -> CANCELLED без вызова поставщика
    CANCEL = "CANCEL"  # вызвать cancel (по ключу) у шагов из suppliers
    FINISH = "FINISH"  # перевести заказ в финальный статус order_status
    DONE = "DONE"  # заказ уже в финальном статусе, делать нечего


@dataclass(frozen=True)
class Decision:
    """Решение decide(). Поля, не нужные для действия, остаются пустыми."""

    action: Action
    suppliers: tuple[Supplier, ...] = ()
    order_status: OrderStatus | None = None
    reason: str | None = None


# Шаги, вызов которых был начат, но результат не записан.
_IN_FLIGHT = frozenset({StepStatus.RESERVING, StepStatus.CONFIRMING})

# В компенсации отменяем всё, что могло что-то создать у поставщика.
# UNKNOWN тоже: отмена по ключу не даст «запоздавшему» reserve создать бронь.
# CANCELLING повторяем: отмена идемпотентна.
_TO_CANCEL = frozenset(
    {
        StepStatus.RESERVED,
        StepStatus.CONFIRMED,
        StepStatus.UNKNOWN,
        StepStatus.CANCELLING,
    }
)

# В PENDING таких статусов быть не может: отмена идёт только в компенсации.
_NOT_ALLOWED_IN_PENDING = frozenset(
    {StepStatus.CANCELLING, StepStatus.CANCEL_FAILED}
)


def decide(
    order: OrderState,
    *,
    now: datetime,
    unknown_deadline: timedelta,
) -> Decision:
    """Следующее действие для заказа.

    Args:
        order: снимок заказа и четырёх шагов.
        now: текущее время (передаётся извне, чтобы функция была чистой).
        unknown_deadline: сколько шаг может быть в UNKNOWN, прежде чем
            заказ уйдёт в компенсацию (UNKNOWN_DEADLINE).
    """
    if order.status in TERMINAL_ORDER_STATUSES:
        return Decision(Action.DONE)
    if order.status is OrderStatus.PENDING:
        return _decide_pending(order, now, unknown_deadline)
    return _decide_compensating(order)


def _decide_pending(
    order: OrderState, now: datetime, unknown_deadline: timedelta
) -> Decision:
    steps = _ordered(order)

    bad = [s for s in steps if s.status in _NOT_ALLOWED_IN_PENDING]
    if bad:
        raise InvalidStateError(
            f"Заказ PENDING, но шаг {bad[0].supplier} в {bad[0].status}"
        )

    # 1. Брошенные после падения вызовы: исход неизвестен.
    in_flight = _with_status(steps, _IN_FLIGHT)
    if in_flight:
        return Decision(Action.MARK_UNKNOWN, suppliers=in_flight)

    # 2. UNKNOWN не разрешился в срок: не гадаем, а отменяем всё.
    unknown = [s for s in steps if s.status is StepStatus.UNKNOWN]
    for step in unknown:
        assert step.unknown_since is not None  # гарантирует StepState
        if now - step.unknown_since >= unknown_deadline:
            return Decision(
                Action.START_COMPENSATION,
                order_status=OrderStatus.COMPENSATING,
                reason=f"{step.supplier}_UNRESOLVED",
            )

    failure_reason = _failure_reason(steps)

    # 3. Новые шаги запускаем, только пока ничего не сорвалось.
    planned = _with_status(steps, {StepStatus.PLANNED})
    if planned and failure_reason is None:
        return Decision(Action.RESERVE, suppliers=planned)

    # 4. UNKNOWN нельзя считать ни успехом, ни отказом: выясняем.
    if unknown:
        return Decision(
            Action.RESOLVE_UNKNOWN, suppliers=tuple(s.supplier for s in unknown)
        )

    # 5. Барьер пройден: все шаги в известном состоянии.
    if failure_reason is not None:
        return Decision(
            Action.START_COMPENSATION,
            order_status=OrderStatus.COMPENSATING,
            reason=failure_reason,
        )

    # 6. Заказ подтверждается, только когда подтверждены все четыре шага.
    if all(s.status is StepStatus.CONFIRMED for s in steps):
        return Decision(Action.FINISH, order_status=OrderStatus.CONFIRMED)

    # 7. confirm отправляем, только когда все зарезервированы.
    if all(s.status in (StepStatus.RESERVED, StepStatus.CONFIRMED) for s in steps):
        return Decision(
            Action.CONFIRM, suppliers=_with_status(steps, {StepStatus.RESERVED})
        )

    raise InvalidStateError(  # pragma: no cover — защитная ветка
        f"Непредусмотренное состояние: {[(s.supplier, s.status) for s in steps]}"
    )


def _decide_compensating(order: OrderState) -> Decision:
    steps = _ordered(order)

    # Брошенные после падения вызовы: сначала выясняем, потом отменяем.
    in_flight = _with_status(steps, _IN_FLIGHT)
    if in_flight:
        return Decision(Action.MARK_UNKNOWN, suppliers=in_flight)

    # К этим поставщикам не обращались: отменять у них нечего.
    planned = _with_status(steps, {StepStatus.PLANNED})
    if planned:
        return Decision(Action.SKIP_PLANNED, suppliers=planned)

    to_cancel = _with_status(steps, _TO_CANCEL)
    if to_cancel:
        return Decision(Action.CANCEL, suppliers=to_cancel)

    # Остались только REJECTED, CANCELLED и CANCEL_FAILED: отмена закончена.
    if any(s.status is StepStatus.CANCEL_FAILED for s in steps):
        return Decision(Action.FINISH, order_status=OrderStatus.MANUAL_INTERVENTION)
    return Decision(Action.FINISH, order_status=OrderStatus.CANCELLED)


def _failure_reason(steps: list[StepState]) -> str | None:
    """Причина компенсации по первому сорвавшемуся шагу или None."""
    for step in steps:
        if step.status is StepStatus.REJECTED:
            return f"{step.supplier}_REJECTED"
        # CANCELLED в PENDING: поставщик не подтвердил (404/409) или сам отменил.
        if step.status is StepStatus.CANCELLED:
            return f"{step.supplier}_CONFIRM_FAILED"
    return None


def _ordered(order: OrderState) -> list[StepState]:
    """Шаги в фиксированном порядке поставщиков, чтобы решения были стабильны."""
    return [order.step(supplier) for supplier in Supplier]


def _with_status(
    steps: list[StepState], statuses: frozenset[StepStatus] | set[StepStatus]
) -> tuple[Supplier, ...]:
    return tuple(s.supplier for s in steps if s.status in statuses)
