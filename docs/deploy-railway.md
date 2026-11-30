# Хостинг бэкенда на Railway и подключение фронтенда

Как развернуть оркестратор, воркер, имитаторов и PostgreSQL на Railway и
подключить к ним приложение. Локальный запуск — в [README](../README.md),
контракт API — [`contracts/api.md`](../contracts/api.md).

## 1. Что разворачиваем

| Сервис | Роль | Публичный домен |
|---|---|---|
| `Postgres` | база: схемы `public` (оркестратор) и `simulators` (имитаторы) | нет |
| `api` | FastAPI: `POST /orders`, статусы, журнал, `/health`, `/ready` | **да** (для фронтенда) |
| `worker` | фоновый обработчик Saga (тот же образ, другая команда) | нет |
| `airline`, `hotel`, `insurance`, `transfer` | имитаторы поставщиков (общий образ `simulators/Dockerfile`) | нет |

Связи: фронтенд → `api` (публичный HTTPS), `api`/`worker` → Postgres и → имитаторы
по приватной сети Railway (`http://airline.railway.internal:8101` и т. д.).

Вместо четырёх сервисов имитаторов можно держать один — см. §5, это заметно
дешевле.

## 2. Настройки сервисов

| Сервис | Dockerfile | Команда запуска | Healthcheck |
|---|---|---|---|
| `api` | `Dockerfile` | по умолчанию (`/entrypoint.sh`: миграции + API) | `/health` (или `/ready` — тогда трафик пойдёт только после миграций) |
| `worker` | `Dockerfile` | переменная `ORCHESTRATOR_COMMAND=python -m orchestrator.worker` | не нужен: HTTP-порта нет |
| `airline` | `simulators/Dockerfile` | по умолчанию | `/health` (порт `SIMULATOR_PORT`) |
| `hotel` | `simulators/Dockerfile` | по умолчанию | `/health` |
| `insurance` | `simulators/Dockerfile` | по умолчанию | `/health` |
| `transfer` | `simulators/Dockerfile` | по умолчанию | `/health` |

Важно про порт: Railway сам назначает порт и передаёт его в переменной `PORT`,
ожидая, что сервис слушает именно его. Поэтому API читает `PORT` (если задан) и
только иначе — `API_PORT`, а имитаторы — `PORT` и только иначе `SIMULATOR_PORT`.
Локально и в Compose `PORT` не задан, поведение прежнее.

Если у сервиса в Railway есть отдельное поле «Custom Start Command», оно
переопределяет команду образа. Наш образ оркестратора использует `ENTRYPOINT`,
поэтому роль процесса задаётся не командой, а переменной
`ORCHESTRATOR_COMMAND` — так воркер гарантированно запускается вместо API.

## 3. Переменные окружения

Для `api` и `worker` (одинаковые):

```
POSTGRES_HOST=${{Postgres.PGHOST}}
POSTGRES_PORT=${{Postgres.PGPORT}}
POSTGRES_USER=${{Postgres.PGUSER}}
POSTGRES_PASSWORD=${{Postgres.PGPASSWORD}}
POSTGRES_DB=${{Postgres.PGDATABASE}}
SUPPLIER_AIRLINE_URL=http://airline.railway.internal:8101
SUPPLIER_HOTEL_URL=http://hotel.railway.internal:8102
SUPPLIER_INSURANCE_URL=http://insurance.railway.internal:8103
SUPPLIER_TRANSFER_URL=http://transfer.railway.internal:8104
```

Имена переменных Postgres посмотри в разделе Variables сервиса `Postgres` —
шаблон Railway отдаёт `PGHOST`/`PGPORT`/`PGUSER`/`PGPASSWORD`/`PGDATABASE`
(и `DATABASE_URL`). `${{Postgres.PGHOST}}` — ссылка на переменную другого
сервиса, значения не дублируются.

Для каждого имитатора:

```
SIMULATOR_APP=simulators.airline:app      # hotel: simulators.hotel:app
                                          # insurance: simulators.insurance.app:app
                                          # transfer: simulators.transfer:app
SIMULATOR_PORT=8101                       # 8102 / 8103 / 8104
POSTGRES_* — те же ссылки на Postgres, что и у api
SIMULATOR_ADMIN_ENABLED=0                 # админка /admin/* без авторизации — не публикуем
```

Полезно для ускорения показа (значения из [`.env.demo`](../.env.demo)):
`WORKER_LEASE_SECONDS=5`, `UNKNOWN_DEADLINE_MS=15000`, `CALL_MAX_ATTEMPTS=2`,
`CANCEL_MAX_ATTEMPTS=3` — тогда сценарии восстановления идут быстрее.

## 4. Порядок первого деплоя

1. Добавь **Postgres** (Add → Database → PostgreSQL).
2. Разверни **имитаторов**. Они сами накатывают свои миграции и создают схему
   `simulators` (`CREATE SCHEMA IF NOT EXISTS` в `simulators/migrations/env.py`),
   поэтому initdb-скрипты из Compose на Railway не нужны.
3. Разверни **api**: `/entrypoint.sh` накатывает миграции `public` и запускает
   uvicorn. Выдай публичный домен (Settings → Networking → Generate Domain).
4. Разверни **worker** с `ORCHESTRATOR_COMMAND=python -m orchestrator.worker`.

Проверка после деплоя:

```bash
curl -s https://<api-домен>/health   # {"status":"ok"} — процесс жив
curl -s https://<api-домен>/ready    # {"status":"ready","migration":"..."} — БД и миграции
```

## 5. Экономия: все имитаторы в одном сервисе

Вместо четырёх сервисов — один с командой запуска `sh /start-all.sh`
(скрипт уже в образе `simulators/Dockerfile`): он накатывает миграции и поднимает
четыре процесса на портах 8101–8104. Адреса для `api`/`worker` не меняются —
просто указывают на этот сервис:

```
SUPPLIER_AIRLINE_URL=http://simulators.railway.internal:8101
SUPPLIER_HOTEL_URL=http://simulators.railway.internal:8102
SUPPLIER_INSURANCE_URL=http://simulators.railway.internal:8103
SUPPLIER_TRANSFER_URL=http://simulators.railway.internal:8104
```

Публичный домен и healthcheck этому сервису не нужны. Итого 3 сервиса + база
вместо 6 + база.

## 6. Фронтенд

- **Базовый URL**: публичный домен сервиса `api`, например
  `https://is-number-3-api.up.railway.app`. Мобильное приложение (Flutter)
  получает его при сборке:
  `flutter run --dart-define=API_BASE_URL=https://<api-домен>`.
- **CORS** нужен только web-фронтенду. Задай на сервисе `api` переменную
  `CORS_ALLOW_ORIGINS` — список источников через запятую, например
  `https://app.example.com` (можно `*`, но лучше явные). Пусто — CORS выключен,
  мобильному приложению он не нужен.
- **Схема для генерации клиента**: `https://<api-домен>/openapi.json`
  (Swagger UI — `/docs`). Из неё можно сгенерировать типизированный клиент, чтобы
  не писать модели руками.
- **Сценарий работы с API**: `POST /orders` с уникальным `Idempotency-Key`
  (UUID на попытку — повторный запрос вернёт тот же заказ, а не создаст второй) →
  опрос `GET /orders/{id}` до терминального статуса → при необходимости
  `GET /orders/{id}/events` (журнал) и `GET /orders?limit&offset` (история).
  Терминальные статусы: `CONFIRMED`, `CANCELLED`, `MANUAL_INTERVENTION`.
  Полный контракт с кодами ошибок — [`contracts/api.md`](../contracts/api.md).

Пример на Dart (пакет `http`):

```dart
final base = String.fromEnvironment('API_BASE_URL');
final key = const Uuid().v4(); // любой уникальный идентификатор попытки

final created = await http.post(
  Uri.parse('$base/orders'),
  headers: {'Content-Type': 'application/json', 'Idempotency-Key': key},
  body: jsonEncode(order),
);
if (created.statusCode != 202) throw Exception(created.body);

final id = jsonDecode(created.body)['id'] as String;
const terminal = {'CONFIRMED', 'CANCELLED', 'MANUAL_INTERVENTION'};
var status = 'PENDING';
while (!terminal.contains(status)) {
  await Future<void>.delayed(const Duration(seconds: 1));
  final current = await http.get(Uri.parse('$base/orders/$id'));
  status = jsonDecode(current.body)['status'] as String;
}
```

## 7. Чеклист после деплоя

- [ ] `GET /health` и `GET /ready` отвечают `200`, в `/ready` есть версия миграции.
- [ ] `POST /orders` создаёт заказ (`202`), воркер доводит его до терминального статуса.
- [ ] `GET /orders/{id}/events` показывает `LEASE_ACQUIRED` и события шагов.
- [ ] Обратный запрос с тем же `Idempotency-Key` возвращает тот же заказ.
- [ ] С домена фронтенда нет ошибок CORS (если фронтенд web).
- [ ] Логи сервисов видно в Railway: JSON-строки с `order_id` и `operation`.

## 8. Если что-то не работает

| Симптом | Причина и что делать |
|---|---|
| Домен отдаёт 502/504, сервис «running» | Сервис слушает не тот порт. Он обязан слушать `PORT` — в коде это уже учтено; проверь, что не задан вручную `API_PORT`, конфликтующий с `PORT` |
| `/ready` отвечает `503 DATABASE_UNAVAILABLE` | Неверные `POSTGRES_*` (проверь ссылки на переменные Postgres) или база ещё стартует |
| `/ready` отвечает `503 MIGRATIONS_NOT_APPLIED` | Миграции не накатились: посмотри логи сервиса `api` (там `alembic upgrade head`) |
| Воркер в цикле перезапускается | Чаще всего нет `POSTGRES_*` или схема ещё не готова: дождись деплоя `api`, затем redeploy воркера |
| Заказ навсегда `PENDING` | Воркер не запущен, либо `SUPPLIER_*_URL` указывают не туда: проверь, что имитаторы отвечают по приватной сети (`http://airline.railway.internal:8101/health`) |
| Имитаторы падают на старте после первого деплоя | Четыре сервиса одновременно накатывают одну схему — alembic не конкурентно-безопасен. Один упадёт, Railway перезапустит; либо объедини имитаторов в один сервис (§5) |
| Ошибки CORS в браузере | Задай `CORS_ALLOW_ORIGINS` на сервисе `api` и перезапусти его |

## 9. Безопасность

Сейчас у API нет аутентификации — любой, кто знает домен, может создавать
заказы; админ-API имитаторов (`/admin/*`) тоже без пароля. Для показа этого
достаточно, если не публиковать имитаторов наружу (в этой схеме у них нет
публичных доменов). Перед реальным использованием стоит добавить ключ или
ограничение по источнику на `api`. Секреты не храни в репозитории: пароль
Postgres и прочие значения — только в переменных Railway (`.env` в git не
попадает, см. `.gitignore`).
