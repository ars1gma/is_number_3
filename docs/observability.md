# Наблюдаемость: health, готовность и логи

Документ фиксирует соглашения проекта по проверкам состояния сервисов и формату
логов. Источники правды по коду: [`orchestrator/api/health.py`](../orchestrator/api/health.py),
[`simulators/app.py`](../simulators/app.py), [`orchestrator/logging.py`](../orchestrator/logging.py),
[`docker-compose.yml`](../docker-compose.yml).

Соглашения обязательны для сервисов, которые подключаются позже (имитаторы
поставщиков из ORCH-6, фоновая обработка): новый HTTP-сервис обязан отдавать
`/health` и `/ready`, а его логи должны идти в JSON-формате из раздела 2.

## 1. Health и readiness

Две проверки отвечают на разные вопросы и не подменяют друг друга:

| Endpoint | Смысл | Что проверяет | Коды |
|---|---|---|---|
| `GET /health` | liveness: процесс жив | ничего, кроме факта ответа; в БД не ходит | `200 {"status": "ok"}` |
| `GET /ready` | readiness: сервис готов работать | доступность БД и применённые миграции | `200 {"status": "ready", "migration": "<версия>"}`; `503` — не готов |

Коды ошибок `/ready` едины для всех сервисов:

| Код | Когда |
|---|---|
| `DATABASE_UNAVAILABLE` | `SELECT 1` не выполнился (нет связи, неверные параметры) |
| `MIGRATIONS_NOT_APPLIED` | таблица версий пуста: миграции не накатаны |

Ошибка отдаётся в общем формате API: `{"error": {"code": "...", "message": "..."}}`.
`/health` не должен зависеть от БД: иначе падение базы «убивает» живой процесс и
Compose перезапускает контейнеры по кругу.

Кто что реализует сейчас:

| Сервис | `/health` | `/ready` | Где код |
|---|---|---|---|
| Оркестратор (API) | да | да: `SELECT 1` + `public.alembic_version` | [`orchestrator/api/health.py`](../orchestrator/api/health.py) |
| Воркер оркестратора | HTTP нет: у процесса нет порта, живость проверяет Compose | — | [`orchestrator/worker/worker.py`](../orchestrator/worker/worker.py) |
| Имитаторы поставщиков | да | да: `SELECT 1` + `simulators.alembic_version` | [`simulators/app.py`](../simulators/app.py) |

Тесты: [`tests/api/test_health.py`](../tests/api/test_health.py) (оркестратор),
[`tests/simulators/test_ready.py`](../tests/simulators/test_ready.py) (имитаторы).

### Healthcheck в Docker Compose

Healthcheck повторяет проверки сервиса и настраивает зависимости (`depends_on:
condition: service_healthy`):

| Сервис | Команда | Что проверяет |
|---|---|---|
| `postgres` | `pg_isready -U ... -d ...` | база принимает подключения |
| `orchestrator` | `urlopen('http://localhost:8000/health')` | API отвечает |
| `worker` | `pgrep -f orchestrator.worker` | процесс воркера запущен (HTTP-порта нет) |
| `x-simulator` (якорь) | `urlopen('http://127.0.0.1:$SIMULATOR_PORT/health')` | имитатор отвечает |

У сервисов имитаторов healthcheck наследуется из якоря `x-simulator`, поэтому
новый сервис имитатора (ORCH-6) ничего не должен настраивать сам: достаточно
взять якорь. `pgrep` есть в образе оркестратора (`procps` в
[`Dockerfile`](../Dockerfile)).

Проверить состояние: `docker compose ps` (колонка `STATUS` — `healthy`).

## 2. Формат логов

Логи — **одна JSON-строка на запись** (JSON Lines). Форматтер —
[`orchestrator/logging.py`](../orchestrator/logging.py), класс `JsonFormatter`;
настройка — `configure_logging(service)`, вызывается в точках входа
[`orchestrator/api/__main__.py`](../orchestrator/api/__main__.py) и
[`orchestrator/worker/__main__.py`](../orchestrator/worker/__main__.py).
У uvicorn логи (в том числе access) идут через тот же корневой хендлер: в
`uvicorn.run` передаётся `log_config=None`.

Обязательные поля:

| Поле | Тип | Откуда | Описание |
|---|---|---|---|
| `ts` | string | форматтер | время записи, ISO-8601 UTC с миллисекундами: `2026-11-29T12:00:00.123Z` |
| `level` | string | форматтер | `DEBUG`/`INFO`/`WARNING`/`ERROR`/`CRITICAL` |
| `service` | string | `configure_logging` | имя процесса: `orchestrator-api`, `orchestrator-worker` |
| `logger` | string | запись | имя логгера, например `orchestrator.executor` |
| `message` | string | запись | человекочитаемый текст события |
| `order_id` | string \| null | `extra` | UUID заказа |
| `step_id` | string \| null | `extra` | UUID шага (пары «заказ — поставщик») |
| `supplier` | string \| null | `extra` | `AIRLINE`, `HOTEL`, `INSURANCE`, `TRANSFER` |
| `operation` | string \| null | `extra` | `reserve`, `confirm`, `cancel`, `getStatus`, `claim_orders`, `release_lease`, `renew_lease`, `run_order` |
| `result` | string \| null | `extra` | итог: `SUCCESS` или код ошибки (`TIMEOUT`, `CONFLICT`, `CONNECT_ERROR`), исход аренды (`acquired`, `renewed`, `released`, `lease_lost`), статус заказа (`CONFIRMED`, `CANCELLED`), `unknown`, `skipped`, `in_progress` |
| `duration_ms` | integer \| null | `extra` | длительность операции в миллисекундах |
| `exc_info` | string | форматтер | текст трассировки; появляется только при исключении |

Поля из `extra` переносятся в JSON как есть, служебные атрибуты `LogRecord`
(`created`, `lineno`, `process`, …) — нет. Отсутствующее обязательное поле
пишется как `null`, поэтому набор ключей в строке стабилен: его можно
фильтровать `jq` без проверок на существование поля.

Пример строки (провалившийся вызов поставщика на шаге заказа):

```json
{"ts":"2026-11-29T12:00:00.123Z","level":"WARNING","service":"orchestrator-worker","logger":"orchestrator.executor","message":"supplier operation failed","order_id":"7c1f2d3e-4a5b-4c6d-8e9f-0a1b2c3d4e5f","step_id":"1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d","supplier":"HOTEL","operation":"confirm","result":"CONFLICT","duration_ms":412,"category":"DEFINITIVE_REFUSAL","http_status":409,"attempts":1}
```

## 3. Что логируется

| Событие | Уровень | Кто пишет | Ключевые поля |
|---|---|---|---|
| Вызов поставщика (успех) | INFO | `orchestrator.suppliers` | `order_id` (из ключа идемпотентности), `supplier`, `operation`, `result`, `category`, `http_status`, `duration_ms` |
| Ошибка вызова поставщика | WARNING | `orchestrator.suppliers`, `orchestrator.executor` | те же поля + `error_code`, `step_id` |
| Повтор после ошибки | WARNING | `orchestrator.executor` | `order_id`, `step_id`, `operation`, `result`, `attempt`, `delay_ms` |
| Итог операции шага | INFO / WARNING | `orchestrator.executor` | `order_id`, `step_id`, `supplier`, `operation`, `result`, `duration_ms`, `attempts` |
| Начало компенсации | WARNING | `orchestrator.executor.saga` | `order_id`, `result` = причина (`HOTEL_REJECTED`, `INSURANCE_UNRESOLVED`, …) |
| Завершение компенсации | INFO | `orchestrator.executor.saga` | `order_id`, `result` = итоговый статус (`CANCELLED`, `MANUAL_INTERVENTION`) |
| Шаг пропущен в компенсации | INFO | `orchestrator.executor` | `order_id`, `step_id`, `supplier`, `result="skipped"` |
| Исход вызова неизвестен | WARNING | `orchestrator.executor` | `order_id`, `step_id`, `supplier`, `result="unknown"` |
| Получение аренды | INFO | `orchestrator.worker` | `order_id`, `worker_id`, `result="acquired"` |
| Продление аренды | INFO | `orchestrator.executor.saga` | `order_id`, `worker_id`, `result="renewed"`, `duration_ms` |
| Освобождение аренды | INFO | `orchestrator.worker` | `order_id`, `worker_id`, `result="released"` |
| Потеря аренды | WARNING | `orchestrator.executor.saga`, `orchestrator.worker` | `order_id`, `worker_id`, `result="lease_lost"` |
| Итог обработки заказа | INFO / WARNING | `orchestrator.worker` | `order_id`, `result` (`CONFIRMED`, `CANCELLED`, `in_progress`, `lease_lost`, `invalid_state`), `iterations` |

Уровни: INFO — нормальный ход обработки, WARNING — то, что требует внимания
(ошибка поставщика, компенсация, потеря аренды). В логи не пишутся пароли,
токены, строки подключения и содержимое заказа.

## 4. Редактирование секретов и персональных данных

Правила жёсткие: считается ошибкой, если в лог попало содержимое заказа.

- **payload целиком запрещён** — ни тело запроса заказа, ни тело запроса/ответа
  поставщика в лог не пишутся. В логах поставщика есть только служебные поля:
  ключ идемпотентности (UUID заказа + имя поставщика), HTTP-код, категория и код
  ошибки.
- **Персональные данные запрещены**: ФИО, телефон, e-mail, паспорт, данные карты,
  состав путешественников. Из ответа поставщика пишется только код ошибки, но не
  сообщение.
- **Секреты запрещены**: `POSTGRES_PASSWORD`, токены, заголовок `Authorization`,
  API-ключи.
- Форматтер удаляет из `extra` ключи из списка `SENSITIVE_FIELDS`
  ([`orchestrator/logging.py`](../orchestrator/logging.py)): `payload`, `body`,
  `request`, `response`, `data`, `passenger(s)`, `guest(s)`, `traveler(s)`,
  `personal_data`, `pii`, `secret`, `password`, `token`, `authorization`,
  `api_key`, `card`, `passport`, `phone`, `email`. Такие поля в JSON не попадают
  даже при явной передаче.
- Исключения пишутся текстом (`exc_info`); в текст исключения и в `message`
  запрещено подставлять payload.

Правило проверяется тестами:
[`tests/suppliers/test_http_client.py::test_log_has_service_fields_but_no_personal_data`](../tests/suppliers/test_http_client.py)
и [`tests/observability/test_pii_redaction.py`](../tests/observability/test_pii_redaction.py).

## 5. Как восстановить последовательность обработки заказа

Все события по заказу связаны полем `order_id` (в логах клиента поставщика он
собирается из ключа идемпотентности `{orderId}_{SUPPLIER}`). Порядок строк —
порядок обработки.

```bash
# все события одного заказа, от старых к новым
docker compose logs --no-log-prefix worker orchestrator \
  | jq -c 'select(.order_id == "7c1f2d3e-4a5b-4c6d-8e9f-0a1b2c3d4e5f")
           | {ts, level, logger, message, supplier, operation, result, duration_ms}'

# только ошибки поставщиков и компенсация
docker compose logs --no-log-prefix worker orchestrator \
  | jq -c 'select(.order_id != null and (.level == "WARNING" or .result == "lease_lost"))'
```

Важно: `docker compose logs` по умолчанию добавляет префикс `service |`, из-за
которого строка перестаёт быть валидным JSON; для `jq` нужен `--no-log-prefix`.
При локальном запуске (без Docker) stdout процесса — уже чистые JSON-строки.

Типичная последовательность для успешного заказа: `lease acquired` →
`reserve` по каждому поставщику → `lease renewed` → `confirm` по каждому
поставщику → `order finished` (`result="CONFIRMED"`) → `lease released`.
Для сорвавшегося: `supplier operation failed` → `compensation started` →
`cancel`/`skipped` → `compensation finished` (`result="CANCELLED"`).

## 6. Как воспроизвести локально

```bash
cp .env.example .env
docker compose up -d postgres orchestrator worker
docker compose ps                      # postgres/orchestrator/worker — healthy

curl -s http://localhost:8000/health   # {"status":"ok"}
curl -s http://localhost:8000/ready    # {"status":"ready","migration":"..."}

docker compose logs --no-log-prefix -f orchestrator worker
```

Без Docker (нужны `POSTGRES_*` в окружении, см. `.env.example`):

```bash
alembic upgrade head
python -m orchestrator.api             # JSON-логи в stdout
python -m orchestrator.worker          # во втором терминале
```

Имитаторы поднимаются отдельно (своя история миграций):

```bash
python -m alembic -c simulators/alembic.ini upgrade head
curl -s http://localhost:<SIMULATOR_PORT>/health
curl -s http://localhost:<SIMULATOR_PORT>/ready
```
