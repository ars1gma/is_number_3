# Архитектура

## 1. Компоненты

```mermaid
flowchart LR
    C[Мобильное приложение<br/>Flutter (Android/iOS)] -->|POST /orders<br/>GET /orders/id| O[Оркестратор<br/>FastAPI :8000]
    O <--> DB[(PostgreSQL :5432<br/>orders, steps, events)]
    O -->|контракт поставщика| A[Авиакомпания :8101]
    O -->|контракт поставщика| H[Гостиница :8102]
    O -->|контракт поставщика| I[Страховка :8103]
    O -->|контракт поставщика| T[Трансфер :8104]
    C -.->|экран отладки<br/>/admin/behavior| A
    C -.-> H
    C -.-> I
    C -.-> T
```

| Компонент | Ответственность |
|---|---|
| **Мобильное приложение (Flutter)** | Форма заказа, показ единого статуса и истории шагов (опрос раз в секунду), экран отладки для управления режимами сбоев имитаторов |
| **Оркестратор** | Приём заказов, state machine, параллельные вызовы поставщиков, компенсации, восстановление после рестарта |
| **PostgreSQL** | Единственная СУБД проекта. Состояние оркестратора — схема `public` (заказы, шаги, журнал событий), состояние имитаторов — схема `simulators` |
| **Имитаторы (4 шт.)** | Реализуют контракт поставщика и умеют ломаться по команде. Хранят свои брони и режимы сбоев в PostgreSQL, схема `simulators` |

Все сервисы поднимаются через `docker compose up`. Оркестратор и имитаторы с `restart: always`, поэтому режим `CRASH` и ручной `docker compose kill` не требуют ручного запуска.

## 2. Устройство оркестратора

```
orchestrator/
├── api/            # HTTP-слой: роуты, валидация, коды ошибок
├── domain/         # ЧИСТАЯ логика без сети и БД: статусы, переходы, функция решения
├── executor/       # исполнение шага: запись намерения → вызов → запись результата
├── suppliers/      # HTTP-клиент контракта поставщика (reserve/confirm/cancel/getStatus)
├── models/         # SQLAlchemy-модели: orders, steps, events (схема public)
├── repositories/   # запросы и транзакции: заказы, шаги, журнал событий
├── runner/         # обработка одного заказа: параллельный запуск, барьер, компенсация, heartbeat
├── worker/         # фоновый цикл восстановления: поиск незавершённых заказов, lease
├── database.py     # движок, фабрика сессий, границы транзакций, search_path
└── config.py       # таймауты, ретраи, адреса поставщиков (из переменных окружения)

migrations/         # Alembic: миграции схемы public
```

Зависимости направлены внутрь: `api`, `runner`, `worker` → `executor` → `suppliers`,
`repositories`; `domain` не зависит ни от чего. Поэтому `domain` покрывается
быстрыми юнит-тестами.

Соглашения по схемам (`public` против `simulators`), миграциям, транзакциям,
идемпотентности и аренде зафиксированы в [`docs/storage.md`](storage.md).

### Ключевые идеи

**1. Чистая функция решения.** В `domain/` лежит функция вида:

```python
def decide(order, *, now, unknown_deadline) -> Decision
# Decision: что делать дальше (запустить шаги, подтвердить, начать компенсацию,
#           перевести заказ в финальный статус, подождать)
```

Она принимает снимок заказа и четырёх шагов и возвращает следующее действие. В ней вся логика из [`contracts/statuses.md`](../contracts/statuses.md). Сеть и БД её не касаются.

Состав `domain/` (ORCH-3): `statuses.py` — статусы заказа и шага, поставщики, операции; `models.py` — неизменяемые `OrderState` и `StepState`; `transitions.py` — допустимые переходы и `ensure_*`; `decision.py` — `decide()` и `Decision`.

Действия, которые возвращает `decide()`: `RESERVE`, `CONFIRM`, `MARK_UNKNOWN`, `RESOLVE_UNKNOWN`, `START_COMPENSATION`, `SKIP_PLANNED`, `CANCEL`, `FINISH`, `DONE` (плюс список поставщиков, к которым относится действие, статус для `FINISH` и причина для `START_COMPENSATION`). Функция чистая: время передаётся параметром, входные модели `frozen`, повторный вызов на том же снимке даёт то же решение.

Границы с исполнителем, чтобы логика не дублировалась:

- ретраи, таймауты, `attempts` и `next_attempt_at` — зона executor'а; домен видит только статусы. Когда ретраи исчерпаны, именно executor переводит шаг в `UNKNOWN` и заполняет `pending_operation` (`RESERVE` или `CONFIRM`);
- `MARK_UNKNOWN` означает «исход вызова неизвестен»; какая операция неясна, раннер определяет по прежнему статусу шага: `RESERVING` → `RESERVE`, `CONFIRMING` → `CONFIRM`;
- `SKIP_PLANNED` — шаг переводится в `CANCELLED` без вызова поставщика;
- правило «барьера» из `contracts/statuses.md` §2: начатые вызовы не бросаем, окончательное решение принимается только при отсутствии шагов в `RESERVING`, `CONFIRMING` и неразрешённом `UNKNOWN`; шаги в `PLANNED` решению не мешают;
- если снимок противоречит контракту (например, заказ `PENDING`, а шаг в `CANCELLING`), домен бросает `InvalidStateError`: это ошибка данных, и раннер не должен молча её глотать.

**2. Запись намерения до вызова (write-ahead).** Перед любым обращением к поставщику оркестратор фиксирует в БД, что собирается сделать:

```
TX1: step.status = RESERVING; attempts += 1; INSERT event(STEP_RESERVE_STARTED)  → commit
     вызов поставщика (HTTP, таймаут)
TX2: step.status = по ответу;                INSERT event(STEP_RESERVED / ...)   → commit
```

Если процесс упал между TX1 и TX2, при восстановлении шаг будет найден в `RESERVING`. Поэтому результат неизвестен, и оркестратор спрашивает `getStatus` (или повторяет операцию с тем же ключом, это безопасно).

**3. Параллельность.** `runner` запускает по одной корутине на шаг (`asyncio.gather`). Каждая корутина самостоятельно проходит цикл TX1 → вызов → TX2. После завершения всех корутин `runner` вызывает `decide(...)` и переходит к следующей фазе: подтверждение, компенсация или финал (барьер).

**4. Идемпотентность на двух уровнях.**

| Уровень | Механизм |
|---|---|
| Клиент → оркестратор | Заголовок `Idempotency-Key`, `UNIQUE` индекс по `orders.idempotency_key`, сравнение хеша тела запроса |
| Оркестратор → поставщик | Ключ `{orderId}_{SUPPLIER}`, одинаковый для всех повторов и для восстановления |

**5. Восстановление и аренда (lease).** Фоновый воркер периодически находит заказы в статусах `PENDING` и `COMPENSATING`, у которых нет действующей аренды, и берёт их в работу:

```sql
UPDATE orders
SET lease_owner = :me, lease_until = now() + :ttl
WHERE id IN (
    SELECT id FROM orders
    WHERE status IN ('PENDING', 'COMPENSATING')
      AND (lease_until IS NULL OR lease_until < now())
    ORDER BY created_at
    LIMIT :batch
    FOR UPDATE SKIP LOCKED
)
RETURNING *;
```

- `SKIP LOCKED` позволяет двум воркерам не мешать друг другу.
- Пока заказ в работе, `runner` продлевает аренду (heartbeat).
- Все обновления заказа выполняются с условием `WHERE lease_owner = :me`. Если аренда потеряна (процесс завис и заказ взял другой), старый процесс перестаёт писать.

**6. Правила восстановления по статусу шага.**

| Шаг найден в статусе | Что делает оркестратор |
|---|---|
| `PLANNED` | Начинает работу заново |
| `RESERVING` / `CONFIRMING` | Исход неизвестен: переводит в `UNKNOWN`, спрашивает `getStatus` |
| `UNKNOWN` | Продолжает опрос `getStatus` (отсчёт `unknown_since` не сбрасывается) |
| `CANCELLING` | Повторяет `cancel` (идемпотентно) |
| `RESERVED` / `CONFIRMED` | Решает через `decide(...)` по статусу заказа |

## 3. Основные потоки

Запуск обработки. API не выполняет Saga: `POST /orders` только создаёт заказ в
статусе `PENDING` и отдаёт клиенту идентификатор. Дальше заказ забирает фоновый
`worker` (опрос + `claim_orders`, §2 идея 5) и передаёт его в `runner` →
`executor`. Поэтому падение или перезапуск API не влияет на обработку, а
восстановление после падения оркестратора — тот же механизм, что и обычная
работа: отдельного «дозапуска» не требуется.

Порядок обработки одного заказа реализован в `orchestrator/executor/saga.py`
(`SagaExecutor`): снимок состояния → `decide()` → выполнение действий
(параллельно по поставщикам) → барьер → повтор. Шаг операции выполняет
`orchestrator/executor/steps.py`: намерение (TX1) → вызов поставщика вне
транзакции → результат (TX2). Воркер (ORCH-15) — это цикл, который забирает
заказы через `claim_orders` и передаёт их в `SagaExecutor`. Параметры цикла —
`WORKER_POLL_INTERVAL_MS`, `WORKER_BATCH_SIZE`, `WORKER_CONCURRENCY`,
`WORKER_LEASE_SECONDS` (плюс `WORKER_ID`, по умолчанию hostname-pid); аренда
отпускается, когда работа по заказу на этом цикле закончена, поэтому заказ может
подхватить другой воркер. Взятие аренды пишется в журнал событием
`LEASE_ACQUIRED`, потеря — `LEASE_LOST`.

### 3.1. Успешный заказ

```mermaid
sequenceDiagram
    participant K as Клиент
    participant O as Оркестратор
    participant DB as PostgreSQL
    participant S as 4 поставщика

    K->>O: POST /orders (Idempotency-Key)
    O->>DB: заказ PENDING + 4 шага PLANNED
    O-->>K: 202 Accepted, id заказа
    par параллельно по каждому поставщику
        O->>DB: шаг RESERVING (намерение)
        O->>S: reserve
        S-->>O: RESERVED
        O->>DB: шаг RESERVED
    end
    Note over O: барьер: все 4 RESERVED
    par параллельно
        O->>DB: шаг CONFIRMING
        O->>S: confirm
        S-->>O: CONFIRMED
        O->>DB: шаг CONFIRMED
    end
    O->>DB: заказ CONFIRMED
    K->>O: GET /orders/id (опрос)
    O-->>K: CONFIRMED
```

### 3.2. Отказ гостиницы с компенсацией

```mermaid
sequenceDiagram
    participant O as Оркестратор
    participant A as Авиа
    participant H as Гостиница
    participant I as Страховка
    participant T as Трансфер

    par reserve параллельно
        O->>A: reserve
        A-->>O: RESERVED
        O->>H: reserve
        H-->>O: REJECTED (NO_AVAILABILITY)
        O->>I: reserve
        I-->>O: RESERVED
        O->>T: reserve
        T-->>O: RESERVED
    end
    Note over O: барьер пройден, есть REJECTED → заказ COMPENSATING
    par cancel параллельно
        O->>A: cancel
        O->>I: cancel
        O->>T: cancel
    end
    Note over O: все шаги CANCELLED/REJECTED → заказ CANCELLED
```

### 3.3. Таймаут после успеха

```mermaid
sequenceDiagram
    participant O as Оркестратор
    participant H as Гостиница (TIMEOUT_AFTER_SUCCESS)

    O->>H: reserve (key=..._HOTEL)
    Note over H: бронь создана, ответ не отправлен
    O--xH: таймаут 5 с
    O->>H: reserve (тот же key), попытка 2
    H-->>O: RESERVED (бронь та же, дубля нет)
```

Если все попытки не дали ответа, шаг переходит в `UNKNOWN`, оркестратор опрашивает `GET /v1/reservations/{key}`, получает `RESERVED` и продолжает.

## 4. Конфигурация и порты

| Сервис | Порт |
|---|---|
| Оркестратор | 8000 |
| Авиакомпания | 8101 |
| Гостиница | 8102 |
| Страховка | 8103 |
| Трансфер | 8104 |
| PostgreSQL | 5432 |

Мобильное приложение не поднимается в Docker Compose: оно собирается и запускается отдельно (`flutter run`) и обращается к API оркестратора по базовому адресу из конфигурации сборки (`API_BASE_URL`).

Адреса поставщиков, таймауты и ретраи задаются переменными окружения (список в [`contracts/retry-policy.md`](../contracts/retry-policy.md)). Для демо есть отдельный профиль с укороченными таймаутами (`.env.demo`).

## 5. Наблюдаемость

- Все логи оркестратора структурированные (JSON) и содержат `order_id`, `step`, `supplier`.
- Каждое значимое действие пишется в таблицу `events` (журнал только на добавление). По нему можно восстановить всю историю заказа и показать её в клиенте (`GET /orders/{id}/events`).
- `GET /health` у каждого сервиса.