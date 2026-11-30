# Контракт API оркестратора

**Версия:** 0.1. Задача: ORCH-16.
**Кто использует:** мобильное приложение (Flutter). Источник правды для реализации —
`orchestrator/api/`. Статусы — [`statuses.md`](statuses.md), поставщики — [`supplier.md`](supplier.md).
**Правило:** любое изменение — через pull request с ревью владельцев оркестратора и клиента.

## 1. Общее

- База: `http://<host>:8000`, формат — JSON (`Content-Type: application/json`).
- Поля в JSON — `camelCase`; запросы принимают и `snake_case`.
- Документация запущенного сервиса: `/docs` (OpenAPI), `/openapi.json`.
- Ошибки всегда в одном формате:

```json
{ "error": { "code": "ORDER_NOT_FOUND", "message": "Заказ ... не найден" } }
```

| Код | `error.code` | Когда |
|---|---|---|
| `400` | `MISSING_IDEMPOTENCY_KEY` | не передан заголовок `Idempotency-Key` |
| `404` | `ORDER_NOT_FOUND` | заказа с таким идентификатором нет |
| `422` | `IDEMPOTENCY_KEY_REUSED` | тот же ключ, но другое тело запроса |
| `422` | `VALIDATION_ERROR` | тело или параметры запроса не прошли валидацию |
| `503` | `DATABASE_UNAVAILABLE`, `MIGRATIONS_NOT_APPLIED` | `/ready`: база недоступна или миграции не применены |

## 2. Идемпотентность

Заголовок `Idempotency-Key` обязателен для `POST /orders` — это ключ заказа со
стороны клиента (например, UUID, сгенерированный один раз на попытку).

- Тело нормализуется (порядок ключей и пробелы не важны) и сравнивается по SHA-256.
- **Тот же ключ и то же тело** → возвращается первый заказ, ответ `202` с заголовком
  `Idempotent-Replayed: true`.
- **Тот же ключ и другое тело** → `422 IDEMPOTENCY_KEY_REUSED`, новый заказ не создаётся.
- Новый ключ → новый заказ, `Idempotent-Replayed: false`.

Клиент не должен генерировать новый ключ при повторе запроса: при обрыве сети
повтор с тем же ключом безопасен.

## 3. Создание заказа

```
POST /orders
Idempotency-Key: 8f14e45f-ea0d-4d1f-9f1a-6a1f2b3c4d5e
```

Тело — заказ поездки целиком. Все поля, кроме `return`, обязательны: незаполненный
или некорректный блок — `422 VALIDATION_ERROR` сразу, до запуска Saga, а не отказ
поставщика в середине обработки. Лишние поля запрещены (опечатка в имени поля —
ошибка).

| Поле | Тип | Смысл |
|---|---|---|
| `from`, `to` | строка | города поездки (для авиакомпании) |
| `date` | дата `YYYY-MM-DD` | дата поездки туда |
| `travelers` | массив, минимум 1 | `{ "firstName", "lastName" }`; в бронь поставщика идёт первый путешественник |
| `hotel` | объект | `city`, `checkIn`, `checkOut` (`checkOut` позже `checkIn` и позже `date`) |
| `insurance` | объект | `plan` (`BASIC`/`EXTENDED`), необязательные `from`/`to` — период страховки; без них берётся `date`…`hotel.checkOut` |
| `transfer` | объект | `pickup`, `dropoff`, `time` (дата и время подачи) |
| `return` | объект, необязательно | обратный путь: `date` — дата возврата, `transfer` — вторая машина (`pickup`, `dropoff`, `time`) |

Правила блока `return` (без него заказ остаётся поездкой в одну сторону):

- `return.date` строго позже `date` и не позже `hotel.checkOut` (возврат внутри
  проживания);
- `return.transfer.time` позже `transfer.time` и не раньше `return.date`;
- обратный рейс — это `to` → `from`, города в блоке не дублируются;
- отель и страховка ничего не меняют: проживание и период `date`…`checkOut`
  уже покрывают обратный путь.

```json
{
  "from": "Казань",
  "to": "Москва",
  "date": "2026-12-20",
  "travelers": [{ "firstName": "Иван", "lastName": "Иванов" }],
  "hotel": { "city": "Москва", "checkIn": "2026-12-20", "checkOut": "2026-12-23" },
  "insurance": { "plan": "BASIC" },
  "transfer": { "pickup": "Аэропорт Казань", "dropoff": "Отель", "time": "2026-12-20T09:30:00" },
  "return": {
    "date": "2026-12-23",
    "transfer": { "pickup": "Отель", "dropoff": "Аэропорт Москва", "time": "2026-12-23T18:00:00" }
  }
}
```

Оркестратор сохраняет заказ как есть в `orders.payload` и тут же раскладывает его
в `payload` каждого шага по [`supplier.md`](supplier.md) §7 — поставщику уходит
только его часть, поэтому одна и та же поездка попадает в четыре разных формата
(например, `from`/`to` у авиакомпании — города, а у страховки — даты периода).

Ответ `202 Accepted` — заказ принят и поставлен в обработку (обработку ведёт
воркер, заказ может оставаться в `PENDING` до нескольких секунд):

```json
{
  "id": "3f8c1f1e-6c2a-4e2f-9b7d-2f0c9a1b2c3d",
  "status": "PENDING",
  "failureReason": null,
  "payload": {
    "from": "Казань", "to": "Москва", "date": "2026-12-20",
    "travelers": [{ "firstName": "Иван", "lastName": "Иванов" }],
    "hotel": { "city": "Москва", "checkIn": "2026-12-20", "checkOut": "2026-12-23" },
    "insurance": { "plan": "BASIC" },
    "transfer": { "pickup": "Аэропорт Казань", "dropoff": "Отель", "time": "2026-12-20T09:30:00" },
    "return": {
      "date": "2026-12-23",
      "transfer": { "pickup": "Отель", "dropoff": "Аэропорт Москва", "time": "2026-12-23T18:00:00" }
    }
  },
  "createdAt": "2026-11-29T12:00:00Z",
  "updatedAt": "2026-11-29T12:00:00Z",
  "steps": [
    { "supplier": "AIRLINE", "status": "PLANNED", "attempts": 0, "reservationId": null,
      "pendingOperation": null, "lastError": null, "rejectReason": null,
      "updatedAt": "2026-11-29T12:00:00Z" },
    { "supplier": "HOTEL", "status": "PLANNED", "attempts": 0, "reservationId": null,
      "pendingOperation": null, "lastError": null, "rejectReason": null,
      "updatedAt": "2026-11-29T12:00:00Z" },
    { "supplier": "INSURANCE", "status": "PLANNED", "attempts": 0, "reservationId": null,
      "pendingOperation": null, "lastError": null, "rejectReason": null,
      "updatedAt": "2026-11-29T12:00:00Z" },
    { "supplier": "TRANSFER", "status": "PLANNED", "attempts": 0, "reservationId": null,
      "pendingOperation": null, "lastError": null, "rejectReason": null,
      "updatedAt": "2026-11-29T12:00:00Z" }
  ]
}
```

## 4. Список заказов

```
GET /orders?limit=20&offset=0
```

`limit` — от 1 до 100 (по умолчанию 20), `offset` — от 0. Заказы отсортированы по
`createdAt` (новые сверху) — это история для экрана приложения.

```json
{ "items": [ { "id": "...", "status": "CONFIRMED", "steps": [ ] } ],
  "total": 42, "limit": 20, "offset": 0 }
```

## 5. Заказ по идентификатору

```
GET /orders/{orderId}
```

Ответ `200` — тот же объект, что в §3. Статусы заказа: `PENDING`, `CONFIRMED`,
`COMPENSATING`, `CANCELLED`, `MANUAL_INTERVENTION`; статусы шага: `PLANNED`,
`RESERVING`, `RESERVED`, `CONFIRMING`, `CONFIRMED`, `REJECTED`, `UNKNOWN`,
`CANCELLING`, `CANCELLED`, `CANCEL_FAILED` (подробно — [`statuses.md`](statuses.md)).

Что важно показывать пользователю:

- `PENDING` — заказ оформляется; `COMPENSATING` — отменяем уже подтверждённое;
- `UNKNOWN` у шага — результат уточняется, дубля не будет;
- `CANCELLED` — заказ отменён, показываем `failureReason`;
- `MANUAL_INTERVENTION` — нужна ручная обработка, показываем отдельное состояние.

## 6. Журнал заказа

```
GET /orders/{orderId}/events
```

```json
{ "items": [
  { "id": 1, "type": "ORDER_CREATED", "stepId": null,
    "data": { "idempotencyKey": "..." }, "createdAt": "2026-11-29T12:00:00Z" },
  { "id": 2, "type": "STEP_RESERVE_STARTED", "stepId": "...",
    "data": { "attempt": 1 }, "createdAt": "2026-11-29T12:00:01Z" }
] }
```

Типы событий — [`data-model.md`](data-model.md) §5. Журнал append-only: события не
меняются и не удаляются, по нему восстанавливается история шагов.

## 7. Проверки сервиса

| Запрос | Ответ | Смысл |
|---|---|---|
| `GET /health` | `200 {"status": "ok"}` | процесс жив (liveness) |
| `GET /ready` | `200 {"status": "ready", "migration": "0001_initial"}` | база доступна, миграции применены (readiness) |

При недоступной базе `/ready` отвечает `503` с кодом `DATABASE_UNAVAILABLE` — этим
пользуется healthcheck в Docker Compose.

## 8. Пример

```bash
curl -s -X POST http://localhost:8000/orders \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: demo-1' \
  -d '{"from": "Казань", "to": "Москва", "date": "2026-12-20",
       "travelers": [{"firstName": "Иван", "lastName": "Иванов"}],
       "hotel": {"city": "Москва", "checkIn": "2026-12-20", "checkOut": "2026-12-23"},
       "insurance": {"plan": "BASIC"},
       "transfer": {"pickup": "Аэропорт Казань", "dropoff": "Отель", "time": "2026-12-20T09:30:00"}}'

curl -s http://localhost:8000/orders/<id>
curl -s http://localhost:8000/orders/<id>/events
```
