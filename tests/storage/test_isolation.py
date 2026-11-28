"""Изоляция данных оркестратора от данных имитаторов."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from orchestrator.database import SEARCH_PATH
from orchestrator.models import Base

pytestmark = pytest.mark.storage

ROOT = Path(__file__).resolve().parents[2]
ORCHESTRATOR = ROOT / "orchestrator"


def test_models_do_not_declare_foreign_schema() -> None:
    """Все таблицы оркестратора — без схемы (значит, в схеме соединения)."""
    assert Base.metadata.tables, "модели не найдены"
    for key, table in Base.metadata.tables.items():
        assert table.schema is None, f"{key}: схема {table.schema} не должна задаваться"


def test_connection_is_limited_to_public_schema() -> None:
    """`search_path` сужен до public: неквалифицированное имя не уйдёт в simulators."""
    assert SEARCH_PATH == "public"


def test_orchestrator_does_not_import_simulators() -> None:
    """Модуль оркестратора не зависит от кода имитаторов."""
    for path in ORCHESTRATOR.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("simulators"), f"{path}: {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                assert not (node.module or "").startswith("simulators"), f"{path}: {node.module}"
