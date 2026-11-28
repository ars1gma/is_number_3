import pytest

from orchestrator.retry import RETRYABLE, CallCategory, RetryPolicy

CALL = RetryPolicy(max_attempts=3, base_delay=0.5, max_delay=4.0, jitter=0.2)
NO_JITTER = RetryPolicy(max_attempts=10, base_delay=0.5, max_delay=4.0, jitter=0.0)


def test_only_temporary_and_ambiguous_are_retryable():
    assert {CallCategory.TEMPORARY_ERROR, CallCategory.AMBIGUOUS} == RETRYABLE


@pytest.mark.parametrize(
    "attempt, expected",
    [(2, 0.5), (3, 1.0), (4, 2.0), (5, 4.0), (6, 4.0), (9, 4.0)],
)
def test_delay_doubles_and_is_capped(attempt, expected):
    assert NO_JITTER.delay_before(attempt, rand=0.0) == pytest.approx(expected)


@pytest.mark.parametrize(
    "rand, expected",
    [(0.0, 0.4), (0.5, 0.5), (0.999999, 0.6)],
)
def test_jitter_spreads_delay_by_twenty_percent(rand, expected):
    assert CALL.delay_before(2, rand=rand) == pytest.approx(expected, abs=1e-5)


def test_no_delay_before_first_attempt():
    with pytest.raises(ValueError):
        CALL.delay_before(1, rand=0.5)


def test_attempts_are_limited():
    assert CALL.has_attempt(3)
    assert not CALL.has_attempt(4)


def test_unlimited_policy_for_get_status_polling():
    poll = RetryPolicy(max_attempts=None, base_delay=2.0, max_delay=10.0)

    assert poll.has_attempt(1_000)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_attempts": 0, "base_delay": 1, "max_delay": 2},
        {"max_attempts": 3, "base_delay": 5, "max_delay": 2},
        {"max_attempts": 3, "base_delay": -1, "max_delay": 2},
        {"max_attempts": 3, "base_delay": 1, "max_delay": 2, "jitter": 1.0},
    ],
)
def test_invalid_policy_is_rejected(kwargs):
    with pytest.raises(ValueError):
        RetryPolicy(**kwargs)
