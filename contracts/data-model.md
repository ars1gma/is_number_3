# Модель данных

**Версия:** 0.1 (черновик). СУБД: PostgreSQL. Схемы: `public` (оркестратор) и `simulators` (имитаторы). Миграции: Alembic. Статусы: см. [`contracts/statuses.md`](../contracts/statuses.md).

## 1. Таблицы и связи

```mermaid
erDiagram
    orders ||--|{ steps : "содержит 4"
    orders ||--o{ events : "журнал"
    steps  ||--o{ events : "журнал"

    orders {
        uuid id PK
        text idempotency_key UK
        text request_hash
        text status
        jsonb payload
        text failure_reason
        text lease_owner
        timestamptz lease_until
        timestamptz created_at
        timestamptz updated_at
    }
    steps {
        uuid id PK
        uuid order_id FK
        text supplier
        text idempotency_key UK
        text status
        text pending_operation
        text reservation_id
        jsonb payload
        int attempts
        timestamptz unknown_since
        timestamptz next_attempt_at
        text last_error
        text reject_reason
    }
    events {
        bigint id PK
        uuid order_id FK
        uuid step_id FK
        text type
        jsonb data
        timestamptz created_at
    }
```

## 2. Схема `public` (DDL, ориентир для миграции)

Таблицы оркестратора создаются в схеме `public`: соединение оркестратора
ограничено `search_path=public`, поэтому имена таблиц в DDL не квалифицируются.
Схема `simulators` здесь не создаётся (см. §3). Соглашения по миграциям —
[`docs/storage.md`](../docs/storage.md).

```sql
CREATE TABLE orders (
    id              UUID PRIMARY KEY,
    idempotency_key TEXT        NOT NULL UNIQUE,
    request_hash    TEXT        NOT NULL,
    status          TEXT        NOT NULL DEFAULT 'PENDING'
        CHECK (status IN ('PENDING','CONFIRMED','COMPENSATING','CANCELLED','MANUAL_INTERVENTION')),
    payload         JSONB       NOT NULL DEFAULT '{}'::jsonb,
    failure_reason  TEXT,
    lease_owner     TEXT,
    lease_until     TIMESTAMPTZ,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Быстрый поиск незавершённых заказов для воркера восстановления
CREATE INDEX idx_orders_recovery
    ON orders (status, lease_until)
    WHERE status IN ('PENDING', 'COMPENSATING');

CREATE TABLE steps (
    id                UUID PRIMARY KEY,
    order_id          UUID        NOT NULL REFERENCES orders(id),
    supplier          TEXT        NOT NULL
        CHECK (supplier IN ('AIRLINE','HOTEL','INSURANCE','TRANSFER')),
    idempotency_key   TEXT        NOT NULL UNIQUE,   -- {order_id}_{SUPPLIER}
    status            TEXT        NOT NULL DEFAULT 'PLANNED'
        CHECK (status IN ('PLANNED','RESERVING','RESERVED','CONFIRMING','CONFIRMED',
                          'REJECTED','UNKNOWN','CANCELLING','CANCELLED','CANCEL_FAILED')),
    pending_operation TEXT
        CHECK (pending_operation IN ('RESERVE','CONFIRM')),
    reservation_id    TEXT,
    payload           JSONB       NOT NULL DEFAULT '{}'::jsonb,
    attempts          INT         NOT NULL DEFAULT 0,
    unknown_since     TIMESTAMPTZ,
    next_attempt_at   TIMESTAMPTZ,
    last_error        TEXT,
    reject_reason     TEXT,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (order_id, supplier)
);

CREATE TABLE events (
    id         BIGSERIAL   PRIMARY KEY,
    order_id   UUID        NOT NULL REFERENCES orders(id),
    step_id    UUID        REFERENCES steps(id),
    type       TEXT        NOT NULL,
    data       JSONB       NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX idx_events_order ON events (order_id, id);

-- Журнал только на добавление: правки и удаления запрещены
CREATE FUNCTION events_immutable() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'events is append-only';
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER trg_events_immutable
    BEFORE UPDATE OR DELETE ON events
    FOR EACH ROW EXECUTE FUNCTION events_immutable();
```

Имена ограничений в миграции: `uq_orders_idempotency_key`,
`uq_steps_idempotency_key`, `uq_steps_order_id_supplier`, `ck_orders_status`,
`ck_steps_status`, `ck_steps_supplier`, `ck_steps_pending_operation`.
Миграция оркестратора не должна ни создавать, ни удалять объекты схемы
`simulators`: это закреплено фильтрами в `migrations/env.py` и тестом
`tests/storage/test_migrations.py`.

## 3. Схема `simulators` (имитаторы)

Состояние имитаторов лежит в той же PostgreSQL, но в отдельной схеме `simulators`, чтобы имитаторы не могли задеть данные оркестратора. SQLite не используется. Состояние обязано переживать перезапуск процесса, иначе режим `CRASH` ничего не проверяет.

```mermaid
erDiagram
    reservations {
        text idempotency_key PK
        text supplier
        text reservation_id
        text status
        jsonb payload
        timestamptz created_at
        timestamptz updated_at
    }
    behavior {
        text supplier PK
        text operation PK
        text mode
        int delay_ms
        int times_left
    }
```

| Таблица | Назначение |
|---|---|
| `reservations` | Брони имитатора: ключ идемпотентности и выданный `reservationId`. Повторный `reserve` с тем же ключом возвращает ту же запись, второй брони не появляется |
| `behavior` | Действующие режимы сбоев (`OK`, `REJECT`, `DELAY`, `TIMEOUT_AFTER_SUCCESS`, `ERROR`, `DUPLICATE`, `CRASH`), заданные через `/admin/behavior`. Лежат в БД, поэтому не сбрасываются при перезапуске |

Отменённые брони не удаляются, а помечаются (надгробия): по ним видно, что операция уже была и её отмена выполнена.

> Черновик: точный DDL, типы, индексы и имена таблиц фиксируют владельцы зон «Имитаторы» и «Хранилище».

## 4. Назначение полей

### `orders`

| Поле | Назначение |
|---|---|
| `idempotency_key` | Значение заголовка `Idempotency-Key`. `UNIQUE` гарантирует, что второй такой же запрос не создаст второй заказ, даже при одновременной отправке |
| `request_hash` | Хеш (SHA-256) нормализованного тела запроса. Если ключ тот же, а хеш другой, возвращаем ошибку `422 IDEMPOTENCY_KEY_REUSED` |
| `status` | Единый статус заказа |
| `failure_reason` | Причина отмены (`HOTEL_REJECTED` и т. п.), заполняется при переходе в `COMPENSATING` |
| `lease_owner`, `lease_until` | Аренда заказа процессом. Пока `lease_until` в будущем, другие воркеры заказ не берут |

### `steps`

| Поле | Назначение |
|---|---|
| `idempotency_key` | Ключ для поставщика: `{order_id}_{SUPPLIER}`. `UNIQUE`, детерминированный |
| `status`, `pending_operation` | Состояние шага и (для `UNKNOWN`) какая операция осталась неясной |
| `reservation_id` | Идентификатор брони у поставщика. Если он вдруг меняется в ответах, это аномалия (событие `ANOMALY_DUPLICATE_RESERVATION`) |
| `attempts` | Число попыток текущей операции (сбрасывается при смене операции) |
| `unknown_since` | Когда шаг стал `UNKNOWN`. От этого момента считается `UNKNOWN_DEADLINE` |
| `next_attempt_at` | Когда можно делать следующую попытку (для backoff) |
| `last_error`, `reject_reason` | Диагностика, показывается в клиенте |

### `events` (журнал)

Только добавление, без изменений и удалений. Запрет закрепляется триггером:

```sql
CREATE FUNCTION events_immutable() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'events is append-only';
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER trg_events_immutable
    BEFORE UPDATE OR DELETE ON events
    FOR EACH ROW EXECUTE FUNCTION events_immutable();
```

## 5. Типы событий

| Тип | Когда пишется |
|---|---|
| `ORDER_CREATED` | Принят новый заказ |
| `ORDER_STATUS_CHANGED` | Изменился статус заказа (`data`: `from`, `to`, `reason`) |
| `STEP_RESERVE_STARTED` / `STEP_CONFIRM_STARTED` / `STEP_CANCEL_STARTED` | Намерение записано, вызов поставщика начинается (`data`: `attempt`) |
| `STEP_RESERVED` / `STEP_CONFIRMED` / `STEP_CANCELLED` | Поставщик подтвердил операцию |
| `STEP_REJECTED` | Поставщик отказал (`data`: `reason`) |
| `STEP_CALL_FAILED` | Технический сбой вызова: таймаут, 5xx (`data`: `error`, `attempt`) |
| `STEP_UNKNOWN` | Шаг стал `UNKNOWN` |
| `STEP_RESOLVED` | Неясность разрешена через `getStatus` (`data`: ответ поставщика) |
| `STEP_CANCEL_FAILED` | Отмена не удалась, нужен человек |
| `LEASE_ACQUIRED` / `LEASE_LOST` | Воркер взял заказ / потерял аренду |
| `ANOMALY_*` | Нарушения контракта, например `ANOMALY_DUPLICATE_RESERVATION` |

## 6. Правила работы с данными

1. **Запись намерения и результата в разных транзакциях.** Вызов поставщика выполняется между ними и никогда не внутри открытой транзакции.
2. **Изменение статуса только с проверкой ожидаемого значения.** Например: `UPDATE steps SET status = 'RESERVED' WHERE id = :id AND status = 'RESERVING'`. Если затронуто 0 строк, значит кто-то уже изменил шаг, и результат игнорируется.
3. **Изменение заказа только владельцем аренды:** `WHERE id = :id AND lease_owner = :me`.
4. **Каждое изменение статуса сопровождается событием** в той же транзакции.
5. **Создание заказа атомарно:** заказ, 4 шага и событие `ORDER_CREATED` в одной транзакции. Для идемпотентности: `INSERT ... ON CONFLICT (idempotency_key) DO NOTHING`, затем `SELECT` существующей записи.