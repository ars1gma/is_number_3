# План тестирования

Документ описывает уровни тестов, что именно проверяется и чем это запускается.
Источники правды: [`contracts/supplier.md`](../contracts/supplier.md),
[`contracts/statuses.md`](../contracts/statuses.md),
[`contracts/data-model.md`](../contracts/data-model.md),
[`docs/storage.md`](storage.md), [`contracts/retry-policy.md`](../contracts/retry-policy.md).

## 1. Уровни тестов

| Уровень | Что проверяет | Где лежит | Требования |
|---|---|---|---|
| Юнит домена | статусы, переходы, `decide()` | `tests/domain/` | нет (чистый Python) |
| Хранилище | модели, миграции, ограничения, аренда | `tests/storage/` | PostgreSQL, миграции |
| Контрактные (имитаторы) | поведение имитаторов по контракту поставщика | `tests/contract/` | PostgreSQL + поднятые имитаторы |
| Интеграционные (оркестратор) | сквозные сценарии Saga с четырьмя поставщиками | `tests/integration/` | весь стек в `docker compose` |
| Мобильное приложение | модели, репозитории, экраны | `client/test/` | Flutter SDK |

Маркеры pytest:

| Маркер | Смысл | Когда запускается |
|---|---|---|
| `storage` | нужен PostgreSQL | обычный прогон (job `tests`, сервис в CI) |
| `contract` | нужны имитаторы по HTTP | CI-job `contract`: `docker compose up` + `pytest -m contract` |
| `contract_restart` | нужен перезапуск контейнера имитатора | CI-job `contract`: `pytest -m contract_restart` |
| `integration` | нужен весь стек | CI-job `integration`: `docker compose up` + `pytest -m integration` |
| `e2e_restart` | перезапуск оркестратора/имитатора в сценарии | CI-job `integration`: `pytest -m e2e_restart` |

Job'ы `contract` и `integration` пропускают прогон, пока тестов с этими маркерами
нет (ORCH-21, ORCH-22), и начинают работать сразу после их появления. Маркеры
объявлены в `pytest.ini`, прогон идёт со `--strict-markers`: опечатка в маркере —
ошибка, а не молчаливый пропуск тестов.

В обычном прогоне `pytest` тесты, которым нужен стек, должны **скипаться** с
понятной причиной (`имитаторы не запущены: задайте адреса SUPPLIER_*_URL`), а не
падать.

## 2. Контрактные тесты имитаторов (ORCH-21)

Параметризуются по четырём поставщикам: базовые URL берутся из окружения
(`SUPPLIER_AIRLINE_URL`, `SUPPLIER_HOTEL_URL`, `SUPPLIER_INSURANCE_URL`,
`SUPPLIER_TRANSFER_URL`).
Перед каждым тестом — `POST /admin/reset`, чтобы прогон был воспроизводимым.

| № | Проверка | Пункт контракта | Как проверяем | Тип |
|---|---|---|---|---|
| 1 | `reserve` → `RESERVED`, затем `getStatus` возвращает то же | §3.1, §3.4 | HTTP + `GET /admin/reservations` | in-process |
| 2 | Все переходы «состояние × операция» | §5 | таблица кейсов: `NOT_FOUND`/`RESERVED`/`CONFIRMED`/`CANCELLED`/`REJECTED` × `reserve`/`confirm`/`cancel` | in-process |
| 3 | Повтор `reserve`/`confirm`/`cancel` с тем же ключом | §5.1–5.3 | в `GET /admin/reservations` ровно одна запись на ключ, `reservationId` тот же | in-process |
| 4 | Тот же ключ, другое тело | §2.1 | `422 IDEMPOTENCY_KEY_REUSED`, состояние не изменилось | in-process |
| 5 | `cancel` до `reserve` | §3.3 | создаётся «надгробие» `CANCELLED` | in-process |
| 6 | Запоздавший `reserve` после `cancel` | §5 | возвращает `CANCELLED`, новой брони нет | in-process |
| 7 | Режимы сбоев | §8 | `REJECT`, `DELAY`, `ERROR`, `DUPLICATE`, `TIMEOUT_AFTER_SUCCESS` (клиент обрывает соединение), `CRASH` | in-process + `contract_restart` для `CRASH` |
| 8 | Состояние в PostgreSQL | §8, `contracts/data-model.md` §3 | прямой `SELECT` из `simulators.reservations`/`behavior` после вызовов API | in-process |
| 9 | Перезапуск имитатора | §8 | `docker compose restart <service>` → брони, «надгробия» и `times_left` на месте | `contract_restart` |
| 10 | Изоляция поставщиков | §2.2 | один и тот же ключ у двух поставщиков → две независимые записи; сбой одного не влияет на другого | in-process |

Дополнительно: `GET /health` отвечает `200`, а админ-API не меняет публичный
контракт (после `PUT /admin/behavior` уже сохранённые брони не портятся).

## 3. Интеграционные тесты оркестратора (ORCH-22)

Файлы: `tests/integration/test_saga_flow.py` (маркер `integration`) и
`tests/integration/test_worker_restart.py` (маркер `e2e_restart`). Идут через
живой стек: `POST /orders` → PostgreSQL → воркер → Saga → четыре имитатора.
Проверяется фактическое состояние, а не только коды ответов: строки
`public.orders`/`public.steps`, записи `simulators.reservations` и журнал
`GET /orders/{id}/events`. Каждый сценарий печатает итоговые статусы заказа и шагов.

| № | Сценарий | Что проверяем | Итог |
|---|---|---|---|
| 1 | Успешный заказ | все четыре шага `CONFIRMED`, у каждого поставщика одна подтверждённая бронь | `CONFIRMED` |
| 2 | Отказ гостиницы | остальные брони отменены по-настоящему (есть `reservationId`), причина отказа в `failureReason` | `CANCELLED` |
| 3 | Потерянный ответ на `reserve` | в журнале `STEP_CALL_FAILED` с `error: TIMEOUT`, затем повтор и `STEP_RESERVED`; дубля нет | `CONFIRMED` |
| 4 | Повторный `POST /orders` | тот же ключ — тот же заказ (`Idempotent-Replayed: true`), другое тело — `422`, заказ один | `CONFIRMED` |
| 5 | Перезапуск оркестратора и воркера посреди заказа (`e2e_restart`) | заказ продолжен новым воркером после истечения аренды, дублей нет | `CONFIRMED` |
| 6 | Ошибка отмены у авиакомпании | шаг `CANCEL_FAILED`, бронь осталась `RESERVED`, заказ ждёт человека | `MANUAL_INTERVENTION` |
| 7 | Неоднозначный ответ | по каждому поставщику ровно одна бронь, `duplicate_reservations` пуст | `CONFIRMED` |
| 8 | Журнал событий | первое событие `ORDER_CREATED` с ключом, есть `LEASE_ACQUIRED`, у каждого шага `RESERVE/CONFIRM`-события, последнее событие шага совпадает с его итоговым статусом | `CONFIRMED` |

Изоляция сценариев: уникальные `Idempotency-Key`, `POST /admin/reset` перед
сценарием; состояние оркестратора — своя БД Compose (`docker compose down -v` для
чистого прогона).

Запуск и лимит времени (замер на стенде из 7 сервисов, машина разработчика):

```bash
docker compose up -d --build --wait
pytest -m integration                 # ~45 с
pytest -m e2e_restart                 # ~35 с (аренда воркера 30 с по умолчанию)
```

Итого ~1,5 минуты; в CI это job `integration` с лимитом 30 минут.

Маппинг `payload` заказа клиента в `payload` поставщиков (§7
[`contracts/supplier.md`](../contracts/supplier.md)) в оркестраторе пока не
реализован — это отдельная задача. Пока тесты подставляют `payload` шагам прямо в
PostgreSQL до того, как заказ заберёт воркер (так же устроены демо-скрипты
`tests/executor/demo_hotel_*.py`); остальной путь — настоящий.

## 4. Демонстрационные сценарии (ORCH-23)

Шесть сценариев из README запускаются скриптом показа поверх тех же проверок
(см. ORCH-23). Отличие от ORCH-22: pytest-тесты проверяют, скрипт — показывает
(человекочитаемый вывод, итоговый статус, OK/FAIL).

## 5. Definition of Done для тестовых задач

- Тесты запускаются одной командой из README и не требуют ручных шагов.
- Тесты изолированы: повторный прогон даёт тот же результат.
- Для сценариев со сбоями сначала настраивается состояние (режимы + reset).
- Тест проверяет факт в БД или у поставщика, а не только код ответа.
- Прогон зафиксирован в CI (обычный job или job с compose) — см. ORCH-24.

## Матрица контрактных проверок (ORCH-21)

Прогон: `pytest -m contract` (нужен поднятый стенд), перезапуски и `CRASH` —
`pytest -m contract_restart`. Каждая строка проверяется у всех четырёх
поставщиков, адреса берутся из `SUPPLIER_*_URL`, `payload` — по
[`contracts/supplier.md`](../contracts/supplier.md) §7.

| Проверка | Пункт контракта | Ожидаемый результат |
| :--- | :--- | :--- |
| `GET /health` | §3.5 | `200 {"status": "ok"}` |
| `reserve` создаёт бронь | §3.1 | `200`, `RESERVED`, непустой `reservationId`; в `simulators.reservations` ровно одна строка |
| Повторный `reserve` тем же телом | §2.1, правило 1 | `200`, тот же `reservationId`, второй брони нет |
| Тот же ключ, другое тело | §2.1 | `422 IDEMPOTENCY_KEY_REUSED`, состояние не изменилось |
| Невалидный `payload` | §7 | `400 INVALID_REQUEST`, бронь не создаётся |
| `getStatus` | §3.4, правило 3 | `200`, статус и `reservationId` совпадают с БД |
| `confirm` | §3.2, §5 | `200`, `CONFIRMED` (из `RESERVED`); повтор — снова `CONFIRMED` |
| `cancel` | §3.3, §5, правило 2 | `200`, `CANCELLED`; повтор идемпотентен |
| Неизвестный ключ | §5 (`NOT_FOUND`) | `404 NOT_FOUND` на `getStatus` и `confirm` |
| Отмена до `reserve` | §3.3 | «надгробие» `CANCELLED` с `reservationId: null` |
| Запоздавший `reserve` после отмены | §5 (`CANCELLED`) | `200 CANCELLED`, бронь не создаётся |
| Матрица «состояние × операция» | §5 | `CONFIRMED`: `reserve`/`confirm` → `CONFIRMED`, `cancel` → `CANCELLED`; `CANCELLED`: `confirm` → `409`, `reserve`/`cancel` → `CANCELLED`; `REJECTED`: `reserve`/`cancel` → `REJECTED`, `confirm` → `409` |
| Режим `REJECT` на `reserve` | §8 | `200` + `REJECTED`, `reason: NO_AVAILABILITY`, `reservationId: null`, счётчик `times` расходуется |
| Режим `REJECT` на `confirm` | §8 | `409 CONFLICT`, бронь переходит в `CANCELLED` |
| Режим `ERROR` | §8 | `500`, операция не выполнена: брони нет или состояние не изменилось |
| Режим `DELAY` | §8 | `200`, но ответ приходит не раньше `delayMs` |
| Режим `DUPLICATE` | §8 | повтор выдаёт новый `reservationId`, основная бронь не меняется, дубль виден в `simulators.duplicate_reservations` |
| Режим `TIMEOUT_AFTER_SUCCESS` | §8 | операция выполнена (в БД новый статус), ответ приходит позже таймаута оркестратора |
| Режим `CRASH` | §8 | соединение обрывается, процесс завершается, правило израсходовано, состояние до падения сохранено |
| Изоляция поставщиков | §2.2 | один ключ у двух поставщиков — две независимые записи; сбой одного не влияет на другого |
| Прямая сверка с БД | §2.1, правило 3 | `SELECT` из `simulators.reservations`/`behavior` совпадает с ответами API |
| Перезапуск контейнера | §2.2 | после `docker compose restart <service>` живы брони, «надгробия», правила и `times_left` |
