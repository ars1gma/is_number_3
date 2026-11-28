"""Категории результата вызова поставщика (retry-policy.md, раздел 2).

HTTP-клиент (ORCH-13) переводит ответ поставщика в одну из категорий,
а механизм повторов и executor действуют только по категории.
"""

from enum import StrEnum


class CallCategory(StrEnum):
    """Во что превратился ответ поставщика."""

    SUCCESS = "SUCCESS"  # операция выполнена, итог известен
    DEFINITIVE_REFUSAL = "DEFINITIVE_REFUSAL"  # окончательное «нет»: REJECTED, 404/409 на confirm
    PERMANENT_ERROR = "PERMANENT_ERROR"  # ошибка нашего запроса (400), повтор даст то же
    TEMPORARY_ERROR = "TEMPORARY_ERROR"  # запрос гарантированно не дошёл (нет соединения)
    AMBIGUOUS = "AMBIGUOUS"  # мог выполниться: таймаут ответа, обрыв, 5xx, мусор в ответе


# Только эти категории имеет смысл повторять: повтор с тем же ключом безопасен.
RETRYABLE: frozenset[CallCategory] = frozenset(
    {CallCategory.TEMPORARY_ERROR, CallCategory.AMBIGUOUS}
)
