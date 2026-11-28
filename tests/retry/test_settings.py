from datetime import timedelta
from pathlib import Path

import pytest

from orchestrator.config import Settings

ROOT = Path(__file__).resolve().parents[2]


def test_defaults_match_retry_policy_document():
    retry = Settings(_env_file=None).retry_settings()

    assert retry.connect_timeout == 1.0
    assert retry.read_timeout == 5.0
    assert (retry.call.max_attempts, retry.call.base_delay, retry.call.max_delay) == (3, 0.5, 4.0)
    assert retry.unknown_poll.max_attempts is None
    assert (retry.unknown_poll.base_delay, retry.unknown_poll.max_delay) == (2.0, 10.0)
    assert retry.unknown_deadline == timedelta(seconds=60)
    assert (retry.cancel.max_attempts, retry.cancel.base_delay, retry.cancel.max_delay) == (
        6,
        1.0,
        10.0,
    )
    assert retry.call.jitter == retry.cancel.jitter == 0.2


def test_values_are_read_from_environment(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SUPPLIER_READ_TIMEOUT_MS", "3000")
    monkeypatch.setenv("UNKNOWN_DEADLINE_MS", "30000")

    retry = Settings(_env_file=None).retry_settings()

    assert retry.read_timeout == 3.0
    assert retry.unknown_deadline == timedelta(seconds=30)


def test_demo_profile_is_shorter_than_defaults():
    demo = Settings(_env_file=ROOT / ".env.demo").retry_settings()
    default = Settings(_env_file=None).retry_settings()

    assert demo.read_timeout < default.read_timeout
    assert demo.unknown_deadline == timedelta(seconds=15)
    assert demo.call.max_attempts < default.call.max_attempts
    assert demo.cancel.max_attempts < default.cancel.max_attempts


def test_example_env_matches_defaults():
    example = Settings(_env_file=ROOT / ".env.example").retry_settings()

    assert example == Settings(_env_file=None).retry_settings()
