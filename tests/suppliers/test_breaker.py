import pytest

from orchestrator.retry.outcome import CallCategory
from orchestrator.suppliers.breaker import BreakerState, CircuitBreaker

C = CallCategory


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make(threshold: int = 3, reset: float = 30.0) -> tuple[CircuitBreaker, Clock]:
    clock = Clock()
    return CircuitBreaker(failure_threshold=threshold, reset_timeout=reset, clock=clock), clock


def fail(breaker: CircuitBreaker, times: int, category: CallCategory = C.AMBIGUOUS) -> None:
    for _ in range(times):
        assert breaker.allow()
        breaker.record(category)


def test_new_breaker_is_closed_and_allows_calls():
    breaker, _ = make()

    assert breaker.state is BreakerState.CLOSED
    assert breaker.allow()


def test_opens_after_threshold_failures_in_a_row():
    breaker, _ = make(threshold=3)

    fail(breaker, 2)
    assert breaker.state is BreakerState.CLOSED
    fail(breaker, 1)

    assert breaker.state is BreakerState.OPEN
    assert not breaker.allow()


@pytest.mark.parametrize("category", [C.TEMPORARY_ERROR, C.AMBIGUOUS])
def test_both_unanswered_categories_count_as_failures(category):
    breaker, _ = make(threshold=2)

    fail(breaker, 2, category)

    assert breaker.state is BreakerState.OPEN


@pytest.mark.parametrize("category", [C.SUCCESS, C.DEFINITIVE_REFUSAL, C.PERMANENT_ERROR])
def test_any_meaningful_answer_resets_the_counter(category):
    # «Нет мест» или 400 — это ответ живого сервера, а не его падение.
    breaker, _ = make(threshold=3)

    fail(breaker, 2)
    assert breaker.allow()
    breaker.record(category)
    fail(breaker, 2)

    assert breaker.state is BreakerState.CLOSED
    assert breaker.failures == 2


def test_stays_open_during_cooldown():
    breaker, clock = make(threshold=1, reset=30)
    fail(breaker, 1)

    clock.now += 29.9

    assert breaker.state is BreakerState.OPEN
    assert not breaker.allow()


def test_after_cooldown_lets_exactly_one_probe_through():
    breaker, clock = make(threshold=1, reset=30)
    fail(breaker, 1)
    clock.now += 30

    assert breaker.state is BreakerState.HALF_OPEN
    assert breaker.allow()  # пробный вызов
    assert not breaker.allow()  # остальные ждут его итога


def test_successful_probe_closes_the_breaker():
    breaker, clock = make(threshold=1, reset=30)
    fail(breaker, 1)
    clock.now += 30
    assert breaker.allow()

    breaker.record(C.SUCCESS)

    assert breaker.state is BreakerState.CLOSED
    assert breaker.failures == 0
    assert breaker.allow() and breaker.allow()


def test_failed_probe_opens_again_with_new_cooldown():
    breaker, clock = make(threshold=5, reset=30)
    fail(breaker, 5)
    clock.now += 30
    assert breaker.allow()

    breaker.record(C.AMBIGUOUS)  # одной неудачи в HALF_OPEN достаточно

    assert breaker.state is BreakerState.OPEN
    clock.now += 29
    assert not breaker.allow()
    clock.now += 1
    assert breaker.allow()


@pytest.mark.parametrize("kwargs", [{"failure_threshold": 0}, {"reset_timeout": -1}])
def test_invalid_settings_are_rejected(kwargs):
    with pytest.raises(ValueError):
        CircuitBreaker(**kwargs)
