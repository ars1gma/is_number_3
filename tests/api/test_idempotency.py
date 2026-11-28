"""Тесты нормализации тела для идемпотентности."""

from __future__ import annotations

import pytest

from orchestrator.api.idempotency import payload_hash

pytestmark = pytest.mark.storage


def test_key_order_and_spaces_do_not_change_hash():
    assert payload_hash({"a": 1, "b": 2}) == payload_hash({"b": 2, "a": 1})


def test_nested_structures_are_normalized():
    first = {"trip": {"from": "Kazan", "to": "Moscow"}, "travelers": [1, 2]}
    second = {"travelers": [1, 2], "trip": {"to": "Moscow", "from": "Kazan"}}

    assert payload_hash(first) == payload_hash(second)


def test_different_values_give_different_hash():
    assert payload_hash({"a": 1}) != payload_hash({"a": 2})


def test_cyrillic_is_stable():
    assert payload_hash({"city": "Казань"}) == payload_hash({"city": "Казань"})
