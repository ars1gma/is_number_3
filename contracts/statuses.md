# Статусы и переходы

**Версия:** 0.1 (черновик). Источник правды для оркестратора, хранилища, клиента и тестов.
Любое изменение: pull request + согласие всей команды.

В проекте два уровня статусов:

- **Заказ** (`orders.status`): единый статус, который видит клиент.
- **Шаг** (`steps.status`): состояние работы с одним поставщиком. У заказа ровно 4 шага: `AIRLINE`, `HOTEL`, `INSURANCE`, `TRANSFER`.

Статус заказа **вычисляется из статусов шагов** по правилам ниже. Эти правила оформляются в коде как чистая функция без обращений к сети и БД, чтобы их можно было покрыть юнит-тестами.

---

## 1. Статусы заказа

| Статус | Смысл | Финальный |
|---|---|---|
| `PENDING` | Заказ принят, идёт резервирование и подтверждение | нет |
| `CONFIRMED` | Все 4 компонента подтверждены | да |
| `COMPENSATING` | Один из компонентов сорвался, идёт отмена уже сделанного | нет |
| `CANCELLED` | Всё отменено, у поставщиков ничего не осталось | да |
| `MANUAL_INTERVENTION` | Отмену не удалось довести до конца автоматически, нужен человек | да (для автоматики) |

```mermaid
stateDiagram-v2
    [*] --> PENDING
    PENDING --> CONFIRMED: все 4 шага CONFIRMED
    PENDING --> COMPENSATING: шаг отказан / подтверждение сорвалось / UNKNOWN не разрешился в срок
    COMPENSATING --> CANCELLED: все шаги CANCELLED или REJECTED
    COMPENSATING --> MANUAL_INTERVENTION: хотя бы один шаг CANCEL_FAILED
    CONFIRMED --> [*]
    CANCELLED --> [*]
    MANUAL_INTERVENTION --> [*]
```

### Переходы заказа

| Из | Условие | В |
|---|---|---|
| (создание) | принят `POST /orders` | `PENDING` |
| `PENDING` | все 4 шага в `CONFIRMED` | `CONFIRMED` |
| `PENDING` | любой шаг в `REJECTED`, при этом нет шагов в `RESERVING`, `CONFIRMING`, `UNKNOWN` (шаги в `PLANNED` не мешают: их переведём в `CANCELLED`, не вызывая поставщика) | `COMPENSATING` |
| `PENDING` | подтверждение сорвалось: поставщик ответил `409`/`404` на `confirm` либо сообщил `CANCELLED` | `COMPENSATING` |
| `PENDING` | шаг в `UNKNOWN` дольше `UNKNOWN_DEADLINE` | `COMPENSATING` |
| `COMPENSATING` | все шаги в `CANCELLED` или `REJECTED` | `CANCELLED` |
| `COMPENSATING` | отмена закончена, но есть шаг в `CANCEL_FAILED` | `MANUAL_INTERVENTION` |

Других переходов нет. Из финальных статусов выхода нет. Автоматического возврата из `MANUAL_INTERVENTION` нет (повторный запуск оператором можно добавить позже).

Вместе с причиной: `orders.failure_reason` заполняется при уходе в `COMPENSATING` (примеры: `HOTEL_REJECTED`, `AIRLINE_CONFIRM_FAILED`, `TRANSFER_UNRESOLVED`).

---

## 2. Статусы шага

| Статус | Смысл |
|---|---|
| `PLANNED` | Шаг создан, к поставщику ещё не обращались |
| `RESERVING` | Намерение зарезервировать записано в БД, запрос отправлен или отправляется |
| `RESERVED` | Поставщик зарезервировал |
| `CONFIRMING` | Намерение подтвердить записано, запрос отправляется |
| `CONFIRMED` | Поставщик подтвердил |
| `REJECTED` | Поставщик отказал в резерве (окончательно) |
| `UNKNOWN` | Ответ неоднозначен (таймаут / 5xx / обрыв), реальное состояние выясняем через `getStatus` |
| `CANCELLING` | Идёт отмена |
| `CANCELLED` | Отменено |
| `CANCEL_FAILED` | Отмена не удалась после всех попыток, нужен человек |

Для `UNKNOWN` в поле `pending_operation` хранится, какая операция осталась неясной: `RESERVE` или `CONFIRM`. Для `CANCEL` статус `UNKNOWN` не нужен: отмена идемпотентна, её просто повторяют (статус остаётся `CANCELLING`).

```mermaid
stateDiagram-v2
    [*] --> PLANNED
    PLANNED --> RESERVING: начало работы (намерение записано в БД)
    RESERVING --> RESERVED: 200 RESERVED
    RESERVING --> REJECTED: 200 REJECTED
    RESERVING --> CANCELLED: 200 CANCELLED (по ключу уже «надгробие»)
    RESERVING --> UNKNOWN: ретраи исчерпаны, ответ неясен
    RESERVED --> CONFIRMING: все 4 шага RESERVED
    CONFIRMING --> CONFIRMED: 200 CONFIRMED
    CONFIRMING --> UNKNOWN: ретраи исчерпаны, ответ неясен
    CONFIRMING --> CANCELLED: 409/404 (поставщик не подтвердил)
    UNKNOWN --> RESERVED: getStatus = RESERVED (операция RESERVE)
    UNKNOWN --> REJECTED: getStatus = REJECTED
    UNKNOWN --> RESERVING: getStatus = NOT_FOUND, повторить reserve с тем же ключом
    UNKNOWN --> CONFIRMED: getStatus = CONFIRMED (операция CONFIRM)
    UNKNOWN --> CONFIRMING: getStatus = RESERVED (операция CONFIRM), повторить confirm
    UNKNOWN --> CANCELLED: getStatus = CANCELLED
    RESERVED --> CANCELLING: заказ в COMPENSATING
    CONFIRMED --> CANCELLING: заказ в COMPENSATING
    UNKNOWN --> CANCELLING: дедлайн UNKNOWN истёк, отмена по ключу
    CANCELLING --> CANCELLED: 200 CANCELLED
    CANCELLING --> CANCEL_FAILED: ретраи отмены исчерпаны
    PLANNED --> CANCELLED: заказ в COMPENSATING до начала работы (поставщик не вызывался)
```

### Переходы шага (таблица)

| Из | Событие | В | Побочное действие |
|---|---|---|---|
| `PLANNED` | оркестратор взял шаг в работу | `RESERVING` | записать намерение в БД **до** вызова |
| `PLANNED` | заказ ушёл в компенсацию | `CANCELLED` | поставщика не вызываем |
| `RESERVING` | `200 RESERVED` | `RESERVED` | сохранить `reservation_id` |
| `RESERVING` | `200 REJECTED` | `REJECTED` | сохранить причину |
| `RESERVING` | `200 CANCELLED` (по ключу уже стоит «надгробие») | `CANCELLED` | брони нет, отменять нечего; запоздавший `reserve` не оживляет отменённую бронь |
| `RESERVING` | ретраи исчерпаны | `UNKNOWN` | `pending_operation = RESERVE`, `unknown_since = now()` |
| `RESERVED` | все 4 шага `RESERVED` | `CONFIRMING` | записать намерение в БД |
| `RESERVED` | заказ ушёл в компенсацию | `CANCELLING` | |
| `CONFIRMING` | `200 CONFIRMED` | `CONFIRMED` | |
| `CONFIRMING` | `404` / `409` | `CANCELLED` | заказ уходит в компенсацию |
| `CONFIRMING` | ретраи исчерпаны | `UNKNOWN` | `pending_operation = CONFIRM` |
| `UNKNOWN` | `getStatus = RESERVED`, операция `RESERVE` | `RESERVED` | |
| `UNKNOWN` | `getStatus = REJECTED` | `REJECTED` | |
| `UNKNOWN` | `getStatus = NOT_FOUND`, операция `RESERVE` | `RESERVING` | повтор `reserve` (ключ тот же, дубля не будет) |
| `UNKNOWN` | `getStatus = CONFIRMED`, операция `CONFIRM` | `CONFIRMED` | |
| `UNKNOWN` | `getStatus = RESERVED`, операция `CONFIRM` | `CONFIRMING` | повтор `confirm` |
| `UNKNOWN` | `getStatus = CANCELLED` | `CANCELLED` | заказ уходит в компенсацию |
| `UNKNOWN` | дедлайн `UNKNOWN_DEADLINE` истёк | `CANCELLING` | `cancel` по ключу (создаст «надгробие», если брони нет), заказ уходит в компенсацию |
| `CONFIRMED` | заказ ушёл в компенсацию | `CANCELLING` | |
| `CANCELLING` | `200 CANCELLED` | `CANCELLED` | |
| `CANCELLING` | ретраи исчерпаны | `CANCEL_FAILED` | событие для ручного разбора |
| `REJECTED` | (финальный) | | отмену не вызываем |

### Особые правила

1. **Барьер.** Начатые вызовы (`RESERVING`, `CONFIRMING`) не бросаем: дожидаемся их результата, а если ответ неясен — сначала выясняем его через `getStatus`. Итоговое решение по заказу (подтвердить или начать компенсацию) принимается только тогда, когда ни один шаг не в `RESERVING`, `CONFIRMING`, `UNKNOWN`: `UNKNOWN` должен быть либо разрешён, либо просрочен (`UNKNOWN_DEADLINE`). Шаги в `PLANNED` решению **не мешают**: их можно запустить (если отказов нет) или перевести в `CANCELLED` без вызова поставщика (если заказ уходит в компенсацию). Это же правило действует и в `COMPENSATING`: шаг в `PLANNED` отменяется без вызова, а шаг в `RESERVING`/`CONFIRMING` сначала переводится в `UNKNOWN` и отменяется по ключу.
2. **Отказ не прерывает соседей.** Если гостиница отказала, остальные шаги дорабатывают текущий запрос, после чего отменяются.
3. **Подтверждение только после полного резерва.** `confirm` не отправляется никому, пока все 4 шага не в `RESERVED`.
4. **Отмена шагов, которые гарантированно ничего не создали.** `REJECTED` и `PLANNED` не отменяем у поставщика.
5. **Всё остальное при компенсации отменяем по ключу**, включая `UNKNOWN`: так «запоздавший» резерв не сможет создать бронь после отмены.

---

## 3. Что показывает клиент

| Статус заказа | Текст для пользователя | Цвет |
|---|---|---|
| `PENDING` | Заказ оформляется | жёлтый |
| `CONFIRMED` | Поездка подтверждена | зелёный |
| `COMPENSATING` | Отменяем уже подтверждённые части | оранжевый |
| `CANCELLED` | Заказ отменён (показываем `failureReason`) | серый |
| `MANUAL_INTERVENTION` | Требуется ручная обработка, мы свяжемся с вами | красный |

В истории шагов показываем статус каждого поставщика и последнюю ошибку.