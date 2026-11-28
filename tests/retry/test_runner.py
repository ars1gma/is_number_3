import asyncio
from dataclasses import dataclass

import pytest

from orchestrator.retry import CallCategory, RetryPolicy
from orchestrator.retry.runner import call_with_retries

C = CallCategory
CALL = RetryPolicy(max_attempts=3, base_delay=0.5, max_delay=4.0, jitter=0.2)


@dataclass(frozen=True)
class Outcome:
    category: CallCategory
    note: str = ""


class FakeSupplier:
    """Операция, которая по очереди возвращает заранее заданные результаты."""

    def __init__(self, *categories: CallCategory) -> None:
        self.script = list(categories)
        self.attempts_seen: list[int] = []

    async def __call__(self, attempt: int) -> Outcome:
        self.attempts_seen.append(attempt)
        return Outcome(self.script.pop(0))


class FakeSleep:
    """Записывает паузы вместо настоящего ожидания."""

    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.delays.append(seconds)


async def run(supplier: FakeSupplier, policy: RetryPolicy = CALL, **kwargs):
    sleep = FakeSleep()
    # rand=0.5 -> множитель jitter ровно 1, паузы предсказуемы
    result = await call_with_retries(supplier, policy, sleep=sleep, rand=lambda: 0.5, **kwargs)
    return result, sleep.delays


async def test_success_on_first_attempt_is_not_retried():
    result, delays = await run(FakeSupplier(C.SUCCESS))

    assert result.outcome.category is C.SUCCESS
    assert (result.attempts, result.exhausted) == (1, False)
    assert delays == []


async def test_timeout_is_retried_not_treated_as_failure():
    result, delays = await run(FakeSupplier(C.AMBIGUOUS, C.SUCCESS))

    assert result.outcome.category is C.SUCCESS
    assert result.attempts == 2
    assert delays == [0.5]


async def test_backoff_grows_between_attempts():
    result, delays = await run(FakeSupplier(C.TEMPORARY_ERROR, C.AMBIGUOUS, C.SUCCESS))

    assert result.attempts == 3
    assert delays == [0.5, 1.0]


async def test_attempts_exhausted_on_ambiguous_result():
    result, delays = await run(FakeSupplier(C.AMBIGUOUS, C.AMBIGUOUS, C.AMBIGUOUS))

    assert result.outcome.category is C.AMBIGUOUS
    assert (result.attempts, result.exhausted) == (3, True)
    assert delays == [0.5, 1.0]  # после последней попытки не ждём


async def test_attempts_exhausted_on_temporary_error():
    supplier = FakeSupplier(C.TEMPORARY_ERROR, C.TEMPORARY_ERROR, C.TEMPORARY_ERROR)

    result, _ = await run(supplier)

    assert result.exhausted


@pytest.mark.parametrize("final", [C.PERMANENT_ERROR, C.DEFINITIVE_REFUSAL])
async def test_permanent_error_and_refusal_are_never_retried(final):
    result, delays = await run(FakeSupplier(final))

    assert result.outcome.category is final
    assert (result.attempts, result.exhausted) == (1, False)
    assert delays == []


async def test_permanent_error_after_retry_stops_immediately():
    result, delays = await run(FakeSupplier(C.AMBIGUOUS, C.PERMANENT_ERROR))

    assert (result.attempts, result.exhausted) == (2, False)
    assert delays == [0.5]


async def test_operation_receives_attempt_numbers():
    # Номер нужен executor'у, чтобы записать attempts в БД до вызова.
    supplier = FakeSupplier(C.AMBIGUOUS, C.AMBIGUOUS, C.SUCCESS)

    await run(supplier)

    assert supplier.attempts_seen == [1, 2, 3]


async def test_on_retry_reports_next_attempt_delay_and_failed_outcome():
    calls = []

    async def on_retry(next_attempt, delay, outcome):
        calls.append((next_attempt, delay, outcome.category))

    await run(FakeSupplier(C.AMBIGUOUS, C.TEMPORARY_ERROR, C.SUCCESS), on_retry=on_retry)

    assert calls == [(2, 0.5, C.AMBIGUOUS), (3, 1.0, C.TEMPORARY_ERROR)]


async def test_single_attempt_policy_does_not_retry():
    policy = RetryPolicy(max_attempts=1, base_delay=0.5, max_delay=4.0)

    result, delays = await run(FakeSupplier(C.AMBIGUOUS), policy)

    assert (result.attempts, result.exhausted) == (1, True)
    assert delays == []


async def test_unlimited_policy_is_rejected():
    policy = RetryPolicy(max_attempts=None, base_delay=2.0, max_delay=10.0)

    with pytest.raises(ValueError):
        await run(FakeSupplier(C.SUCCESS), policy)


async def test_unexpected_exception_is_not_swallowed():
    async def broken(attempt: int) -> Outcome:
        raise RuntimeError("баг в операции")

    with pytest.raises(RuntimeError):
        await call_with_retries(broken, CALL, sleep=FakeSleep())


async def test_real_timeout_becomes_ambiguous_and_is_retried():
    # Как будет делать HTTP-клиент: таймаут ожидания -> AMBIGUOUS.
    responses = [0.2, 0.0]  # первый ответ «зависает» дольше таймаута

    async def slow_supplier(attempt: int) -> Outcome:
        try:
            await asyncio.wait_for(asyncio.sleep(responses[attempt - 1]), timeout=0.05)
        except TimeoutError:
            return Outcome(C.AMBIGUOUS, note="timeout")
        return Outcome(C.SUCCESS)

    result = await call_with_retries(slow_supplier, CALL, sleep=FakeSleep(), rand=lambda: 0.5)

    assert result.outcome.category is C.SUCCESS
    assert result.attempts == 2
