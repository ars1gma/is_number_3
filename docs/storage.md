# Хранилище: схемы, миграции, транзакции и аренда

Источник правды по таблицам и полям — [`contracts/data-model.md`](../contracts/data-model.md).
Здесь зафиксированы правила, по которым устроен код хранилища. Их нужно соблюдать
в новых задачах: иначе снова появятся чужие схемы в миграциях, неатомарные записи
и аренда «в прошлом».

## 1. Схемы: `public` и `simulators`

- Одна база PostgreSQL, две схемы: **`public`** — данные оркестратора,
  **`simulators`** — состояние имитаторов. SQLite не используется.
- Оркестратор **не создаёт, не читает, не изменяет и не удаляет** объекты схемы
  `simulators`.
- Соединение оркестратора ограничено `search_path=public`
  ([`orchestrator/database.py`](../orchestrator/database.py), константа `SEARCH_PATH`),
  поэтому неквалифицированное имя таблицы физически не может попасть в чужую схему.
- Модели схемы не квалифицируют: таблицы создаются в схеме соединения.
- У имитаторов своя история миграций: их таблица версий живёт в `simulators`
  (`simulators.alembic_version`), а не в `public.alembic_version`.

Проверяется тестами:
[`tests/storage/test_isolation.py`](../tests/storage/test_isolation.py) (модели без
чужой схемы, `search_path`, запрет импортов `simulators` в `orchestrator/`) и
[`tests/storage/test_migrations.py`](../tests/storage/test_migrations.py) (миграции
оркестратора не трогают `simulators`).

### Подключение сервисов к PostgreSQL

Один экземпляр PostgreSQL поднимается через `docker compose` (сервис `postgres`,
том `postgres-data`, сеть `backend`); отдельные базы на каждый имитатор не
создаются.

| Откуда подключаемся | Хост | Порт | Переменные |
|---|---|---|---|
| Сервисы в сети Compose (оркестратор, имитаторы) | `postgres` | `5432` | `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` |
| Приложение, тесты и `psql` на хосте | `localhost` | `${POSTGRES_PORT}` (по умолчанию `5432`) | те же |
| `psql` внутри контейнера | `localhost` | `5432` | те же |

Правила:

- настройки подключения не хардкодятся: значения берутся из `.env`
  (шаблон — [`.env.example`](../.env.example)), Compose читает тот же файл;
- схема `simulators` создаётся при первой инициализации тома
  ([`infra/postgres/initdb/01-schemas.sql`](../infra/postgres/initdb/01-schemas.sql));
  таблицы в обеих схемах создаются только миграциями сервисов;
- оркестратор подключается с `search_path=public`, имитаторы — с
  `search_path=simulators`; права ролей — §6 ниже;
- тестовые базы (`POSTGRES_DB_TEST`, `POSTGRES_DB_MIGRATIONS`) создаёт и удаляет
  сам pytest, в контейнере их заводить не нужно.

## 2. Миграции (Alembic)

- [`migrations/env.py`](../migrations/env.py) настраивает
  `include_schemas=True` + `include_name`/`include_object`, которые пропускают
  только `public`; `version_table_schema="public"` — версия оркестратора лежит в
  `public.alembic_version`.
- Миграция оркестратора **не создаёт и не удаляет** таблицы `simulators`.
  Тест накатывает `upgrade head` и `downgrade base` при уже существующей
  `simulators.behavior` и проверяет, что она на месте.
- Миграции генерируются автогенерацией из моделей и сверяются командой
  `alembic check` (в CI): расхождение моделей и миграции ловится сразу, а не в
  рантайме.
- Имена ограничений и индексов задаются явно: `uq_*`, `ck_*`, `idx_*`, `trg_*`.
  Партиальный индекс воркера — `idx_orders_recovery (status, lease_until)
  WHERE status IN ('PENDING', 'COMPENSATING')`.
- Одна ревизия — одно изменение. Уже влитую ревизию переписывать нельзя: у тех,
  кто её накатил, `upgrade` сломается. Первая ревизия — `0001_initial`.
- Если локальная база успела накатить раннюю ревизию `0d2d65f84b2c` (была в
  ветке до этого коммита), её нужно пересоздать:
  `dropdb orchestrator && createdb orchestrator && alembic upgrade head`
  (в тестах база пересоздаётся сама).
- **Как добавить таблицу имитатора:** в схеме `simulators`, своими миграциями
  (свой Alembic env и своя таблица версий). В `migrations/` оркестратора такие
  таблицы не добавляются. Схема `simulators` описана в
  [`contracts/data-model.md`](../contracts/data-model.md) §3.

## 3. Транзакции и запись

- Репозитории **не коммитят**: границу транзакции задаёт вызывающий код
  (`orchestrator.database.transaction()`), иначе намерение, вызов поставщика и
  результат смешаются.
- Write-ahead (см. [`docs/architecture.md`](architecture.md) §2): сначала
  фиксируем намерение, потом вызываем поставщика **вне** транзакции, потом
  фиксируем результат.
- Смена статуса и событие журнала пишутся **в одной транзакции**:
  `OrderRepository.set_status(...)`, `StepRepository.set_status(..., event_type=...)`.
  Отдельный `EventRepository.log` — для событий, не связанных с переходом.
- Журнал append-only: триггер `trg_events_immutable` запрещает `UPDATE` и `DELETE`
  в `events`.
- Тесты репозиториев идут в транзакции с откатом, а сохранность данных проверяется
  отдельными тестами на коммит и откат.

## 4. Идемпотентность (два уровня)

| Уровень | Механизм |
|---|---|
| Клиент → оркестратор | `Idempotency-Key` + `request_hash`. Вставка через `INSERT ... ON CONFLICT (idempotency_key) DO NOTHING`: тот же ключ и тело возвращают первый заказ, тот же ключ с другим телом — `IdempotencyKeyReused` (API отдаёт `422`) |
| Оркестратор → поставщик | `steps.idempotency_key = {order_id}_{SUPPLIER}`, `UNIQUE`; повторный вызов с тем же ключом не создаёт вторую бронь |

## 5. Аренда и атомарный захват заказов

- Воркер забирает заказы одним запросом
  ([`orchestrator/repositories/order_repository.py`](../orchestrator/repositories/order_repository.py),
  `claim_orders`):

  ```sql
  UPDATE orders SET lease_owner = :worker, lease_until = clock_timestamp() + :ttl
  WHERE id IN (
      SELECT id FROM orders
      WHERE status IN ('PENDING', 'COMPENSATING')
        AND (lease_until IS NULL OR lease_until < clock_timestamp())
      ORDER BY created_at
      LIMIT :batch
      FOR UPDATE SKIP LOCKED
  )
  RETURNING id;
  ```

  `SKIP LOCKED` гарантирует, что два воркера не получат один заказ; индекс
  `idx_orders_recovery` делает выборку дешёвой.
- Время берём `clock_timestamp()`, а не `now()`: `now()` — это момент начала
  транзакции, из-за него в долгой транзакции аренда выдавалась «в прошлом» и
  воркер сразу её терял (регрессионный тест —
  [`tests/storage/test_lease.py`](../tests/storage/test_lease.py)).
- Продление и снятие аренды — `renew_lease`, `release_lease`; менять заказ и шаги
  может только владелец действующей аренды (`worker_id` в `set_status` и
  `StepRepository.set_status`).
- Взятие аренды пишется в журнал событием `LEASE_ACQUIRED` (в той же транзакции,
  что и захват), потеря — `LEASE_LOST`. Воркер отпускает аренду, когда закончил
  работу по заказу на этом цикле, чтобы заказ мог взять другой процесс.

## 6. Права в PostgreSQL (для стенда и прода)

Изоляция схемами работает только вместе с правами. На стенде роли создаются так
(в docker-compose это появится вместе с задачей про запуск):

```sql
CREATE ROLE orchestrator_app LOGIN PASSWORD '...';
CREATE ROLE simulator_app    LOGIN PASSWORD '...';

-- оркестратор видит только свою схему
REVOKE ALL ON SCHEMA simulators FROM orchestrator_app;
GRANT USAGE, CREATE ON SCHEMA public TO orchestrator_app;
ALTER ROLE orchestrator_app SET search_path = public;

-- имитаторы видят только свою схему
REVOKE ALL ON SCHEMA public FROM simulator_app;
GRANT USAGE, CREATE ON SCHEMA simulators TO simulator_app;
ALTER ROLE simulator_app SET search_path = simulators;
```

## 7. Тесты хранилища

- Тесты идут **только на PostgreSQL**: `FOR UPDATE SKIP LOCKED`, `JSONB`,
  `CHECK`-ограничения, триггеры и схемы на SQLite не проверяются.
- Схема тестовой базы накатывается миграциями (а не `create_all`), поэтому
  сломанная миграция валит тесты. В CI дополнительно выполняется `alembic check`.
- Локальный запуск:

  ```bash
  cp .env.example .env          # адрес PostgreSQL и имена баз
  createdb orchestrator && createdb orchestrator_test
  pip install -r requirements-dev.txt
  alembic upgrade head
  pytest -q
  ```
