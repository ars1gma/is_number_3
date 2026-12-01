"""Демонстрационные сценарии оркестратора (ORCH-23).

Скрипт для показа заказчику: каждый сценарий сам готовит стенд (сброс
имитаторов, режимы сбоев), создаёт заказ через API, следит за статусами,
проверяет итог и печатает OK/FAIL с понятной причиной.

Работает только через публичные HTTP API: оркестратор (`/orders`) и
админ-API имитаторов (`/admin/*`). Нужен поднятый стек:

    docker compose up -d --build --wait
    python -m scripts.demo                  # все сценарии
    python -m scripts.demo hotel-reject     # один или несколько по имени
    python -m scripts.demo --list           # список сценариев

Адреса берутся из окружения: `ORCHESTRATOR_URL` (по умолчанию
http://localhost:8000) и `SUPPLIER_*_URL` (порты 8101–8104).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import subprocess
import sys
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

import httpx

ROOT = Path(__file__).resolve().parents[1]

SUPPLIERS = ("AIRLINE", "HOTEL", "INSURANCE", "TRANSFER")
TERMINAL_STATUSES = frozenset({"CONFIRMED", "CANCELLED", "MANUAL_INTERVENTION"})
#: Задержка резервирования в сценарии перезапуска: держит заказ «в работе»,
#: пока идёт жёсткий перезапуск. Заметно дольше, чем `kill` + `up -d`, поэтому
#: старый воркер гарантированно не успевает доделать заказ.
RESERVE_DELAY_MS = 8000

#: Поездка для показа: заказ клиента по схеме contracts/api.md §3.
ORDER_BODY: dict[str, Any] = {
    "from": "Казань",
    "to": "Москва",
    "date": "2027-02-10",
    "travelers": [{"firstName": "Иван", "lastName": "Иванов"}],
    "hotel": {"city": "Москва", "checkIn": "2027-02-10", "checkOut": "2027-02-13"},
    "insurance": {"plan": "BASIC"},
    "transfer": {"pickup": "Аэропорт Внуково", "dropoff": "Отель", "time": "2027-02-10T12:30:00"},
}


class ScenarioError(Exception):
    """Сценарий не выполнен: в тексте — понятная причина для зрителя."""


# --------------------------------------------------------------------------- стенд


@dataclass(frozen=True)
class Stack:
    """Адреса сервисов стенда."""

    api_url: str
    simulator_urls: dict[str, str]

    @classmethod
    def from_env(cls, api_url: str | None = None) -> Stack:
        return cls(
            api_url=api_url or os.getenv("ORCHESTRATOR_URL", "http://localhost:8000"),
            simulator_urls={
                supplier: os.getenv(f"SUPPLIER_{supplier}_URL", f"http://localhost:{port}")
                for supplier, port in zip(SUPPLIERS, (8101, 8102, 8103, 8104), strict=True)
            },
        )


# --------------------------------------------------------------------------- вывод


class Printer:
    """Печать хода показа: шаги, проверки, итоги. Цвет — только в терминале."""

    def __init__(self, out: TextIO = sys.stdout, *, color: bool | None = None) -> None:
        self.out = out
        self.color = out.isatty() if color is None else color

    def _paint(self, text: str, code: str) -> str:
        return f"\033[{code}m{text}\033[0m" if self.color else text

    def line(self, text: str = "") -> None:
        print(text, file=self.out, flush=True)

    def title(self, text: str) -> None:
        self.line(self._paint(text, "1"))

    def info(self, text: str) -> None:
        self.line(self._paint(f"  · {text}", "2"))

    def check(self, ok: bool, text: str) -> None:
        mark = self._paint("✓", "32") if ok else self._paint("✗", "31")
        self.line(f"  {mark} {text}")

    def verdict(self, ok: bool, seconds: float, reason: str | None = None) -> None:
        if ok:
            self.line(self._paint(f"  OK  ({seconds:.1f} с)", "1;32"))
        else:
            self.line(self._paint(f"  FAIL  ({seconds:.1f} с): {reason}", "1;31"))


@dataclass
class Report:
    """Проверки одного сценария. Первая неудачная проверка останавливает сценарий."""

    printer: Printer
    checks: list[tuple[bool, str]] = field(default_factory=list)

    def check(self, ok: bool, text: str, *, why: str | None = None) -> None:
        """Записать проверку; при неудаче — ScenarioError с причиной."""
        self.checks.append((ok, text))
        self.printer.check(ok, text)
        if not ok:
            raise ScenarioError(why or text)


# --------------------------------------------------------------------------- разбор ответов


def step_statuses(order: dict[str, Any]) -> dict[str, str]:
    """Статусы шагов заказа: {"AIRLINE": "CONFIRMED", ...}."""
    return {step["supplier"]: step["status"] for step in order.get("steps", [])}


def describe_steps(order: dict[str, Any]) -> str:
    statuses = step_statuses(order)
    return " ".join(f"{supplier}={statuses.get(supplier, '?')}" for supplier in SUPPLIERS)


def records_for(
    records: list[dict[str, Any]], order_id: str, supplier: str
) -> list[dict[str, Any]]:
    """Брони имитатора по ключу заказа `{orderId}_{SUPPLIER}`."""
    key = f"{order_id}_{supplier}"
    return [record for record in records if record.get("idempotencyKey") == key]


def expect_order(
    report: Report,
    order: dict[str, Any],
    *,
    status: str,
    steps: dict[str, str],
    failure_reason: str | None = None,
) -> None:
    """Сверить итог заказа: общий статус, статусы шагов и причину отмены."""
    report.check(
        order.get("status") == status,
        f"заказ в статусе {status}",
        why=f"заказ в {order.get('status')}, ожидался {status} ({describe_steps(order)})",
    )
    actual = step_statuses(order)
    wrong = [
        f"шаг {supplier} в {actual.get(supplier)}, ожидался {expected}"
        for supplier, expected in steps.items()
        if actual.get(supplier) != expected
    ]
    report.check(
        not wrong,
        "шаги: " + " ".join(f"{supplier}={expected}" for supplier, expected in steps.items()),
        why="; ".join(wrong),
    )
    reason = order.get("failureReason")
    if failure_reason is None:
        report.check(reason is None, "причины отмены нет", why=f"failureReason={reason!r}")
    else:
        report.check(
            failure_reason in (reason or ""),
            f"причина отмены: {reason}",
            why=f"failureReason={reason!r}, ожидалось {failure_reason}",
        )


def expect_one_reservation(
    report: Report,
    supplier: str,
    records: list[dict[str, Any]],
    order_id: str,
    *,
    status: str,
    needs_id: bool = True,
) -> dict[str, Any]:
    """У поставщика ровно одна бронь по ключу заказа, в ожидаемом статусе."""
    own = records_for(records, order_id, supplier)
    if len(own) != 1:
        report.check(
            False,
            f"у {supplier} ровно одна бронь по ключу заказа",
            why=f"у {supplier} {len(own)} броней по ключу заказа — дубль или потеря",
        )
    record = own[0]
    problems = []
    if record.get("status") != status:
        problems.append(
            f"бронь {supplier} у поставщика в {record.get('status')}, ожидался {status}"
        )
    if needs_id and not record.get("reservationId"):
        problems.append(f"у брони {supplier} нет reservationId — это не настоящая бронь")
    detail = f" ({record.get('reservationId')})" if record.get("reservationId") else ""
    report.check(
        not problems,
        f"{supplier}: у поставщика одна бронь, {status}{detail}",
        why="; ".join(problems),
    )
    return record


# --------------------------------------------------------------------------- клиент стенда


class Demo:
    """Действия со стендом, из которых собираются сценарии."""

    def __init__(
        self,
        stack: Stack,
        client: httpx.AsyncClient,
        printer: Printer,
        *,
        restart: Callable[[Sequence[str]], Awaitable[None]] | None = None,
        poll_interval: float = 0.5,
    ) -> None:
        self.stack = stack
        self.http = client
        self.printer = printer
        self._restart = restart or kill_and_start_with_compose
        self.poll_interval = poll_interval

    # --- подготовка ---

    async def check_stack(self) -> None:
        """Убедиться, что API и все имитаторы отвечают; иначе — подсказка, как поднять."""
        targets = {"оркестратор": self.stack.api_url, **self.stack.simulator_urls}
        for name, url in targets.items():
            try:
                response = await self.http.get(f"{url}/health", timeout=3)
            except httpx.HTTPError as error:
                raise ScenarioError(
                    f"{name} ({url}) не отвечает: {type(error).__name__}. "
                    "Поднимите стек: docker compose up -d --build --wait"
                ) from error
            if response.status_code != 200:
                raise ScenarioError(f"{name} ({url}) /health → {response.status_code}")

    async def reset(self) -> None:
        """Сбросить брони и режимы сбоев у всех имитаторов (POST /admin/reset)."""
        for supplier, url in self.stack.simulator_urls.items():
            response = await self.http.post(f"{url}/admin/reset")
            if response.status_code != 204:
                raise ScenarioError(f"{supplier}: /admin/reset → {response.status_code}")

    async def set_behavior(
        self,
        supplier: str,
        operation: str,
        mode: str,
        *,
        times: int | None = 1,
        delay_ms: int | None = None,
    ) -> None:
        """Включить режим сбоя у имитатора (PUT /admin/behavior)."""
        rule: dict[str, Any] = {"operation": operation, "mode": mode}
        if times is not None:
            rule["times"] = times
        if delay_ms is not None:
            rule["delayMs"] = delay_ms
        url = self.stack.simulator_urls[supplier]
        response = await self.http.put(f"{url}/admin/behavior", json=rule)
        if response.status_code != 200:
            raise ScenarioError(f"{supplier}: режим {mode} не принят — {response.text}")
        count = "до сброса" if times is None else f"{times} раз"
        extra = f", задержка {delay_ms} мс" if delay_ms else ""
        self.printer.info(f"режим {supplier}: {operation} → {mode} ({count}{extra})")

    # --- заказ ---

    async def create_order(
        self, *, key: str | None = None, body: dict[str, Any] | None = None
    ) -> httpx.Response:
        return await self.http.post(
            f"{self.stack.api_url}/orders",
            json=body or ORDER_BODY,
            headers={"Idempotency-Key": key or f"demo-{uuid.uuid4()}"},
        )

    async def place_order(self, *, key: str | None = None) -> dict[str, Any]:
        """Создать заказ и вернуть его состояние (ответ 202)."""
        response = await self.create_order(key=key)
        if response.status_code != 202:
            raise ScenarioError(f"POST /orders → {response.status_code}: {response.text}")
        order = response.json()
        self.printer.info(f"заказ создан: {order['id']}")
        return order

    async def order(self, order_id: str) -> dict[str, Any]:
        response = await self.http.get(f"{self.stack.api_url}/orders/{order_id}")
        if response.status_code != 200:
            raise ScenarioError(f"GET /orders/{order_id} → {response.status_code}")
        return response.json()

    async def events(self, order_id: str) -> list[dict[str, Any]]:
        response = await self.http.get(f"{self.stack.api_url}/orders/{order_id}/events")
        if response.status_code != 200:
            raise ScenarioError(f"GET /orders/{order_id}/events → {response.status_code}")
        return response.json()["items"]

    async def reservations(self, supplier: str) -> list[dict[str, Any]]:
        url = self.stack.simulator_urls[supplier]
        response = await self.http.get(f"{url}/admin/reservations")
        if response.status_code != 200:
            raise ScenarioError(f"{supplier}: /admin/reservations → {response.status_code}")
        return response.json()

    async def wait_for(
        self,
        order_id: str,
        done: Callable[[dict[str, Any]], bool],
        *,
        timeout: float,
        what: str,
    ) -> dict[str, Any]:
        """Опрашивать заказ, печатая каждое изменение статусов, пока не выполнится `done`."""
        started = time.monotonic()
        last: tuple[str, str] | None = None
        order: dict[str, Any] = {}
        while time.monotonic() - started < timeout:
            try:
                order = await self.order(order_id)
            except (httpx.HTTPError, ScenarioError):
                # API может перезапускаться (сценарий с рестартом) — ждём дальше.
                await asyncio.sleep(self.poll_interval)
                continue
            snapshot = (order["status"], describe_steps(order))
            if snapshot != last:
                elapsed = time.monotonic() - started
                self.printer.info(f"{elapsed:5.1f} с  {snapshot[0]:<20} {snapshot[1]}")
                last = snapshot
            if done(order):
                return order
            await asyncio.sleep(self.poll_interval)
        raise ScenarioError(
            f"за {timeout:.0f} с не дождались: {what}; сейчас {order.get('status')} "
            f"({describe_steps(order)})"
        )

    async def wait_terminal(self, order_id: str, *, timeout: float) -> dict[str, Any]:
        return await self.wait_for(
            order_id,
            lambda order: order["status"] in TERMINAL_STATUSES,
            timeout=timeout,
            what="финальный статус заказа",
        )

    # --- перезапуск ---

    async def restart(self, *services: str) -> None:
        self.printer.info(f"сбой и перезапуск: docker compose kill && up -d {' '.join(services)}")
        await self._restart(services)

    async def wait_api(self, *, timeout: float = 120) -> None:
        started = time.monotonic()
        while time.monotonic() - started < timeout:
            try:
                response = await self.http.get(f"{self.stack.api_url}/health", timeout=2)
                if response.status_code == 200:
                    self.printer.info(
                        f"API снова отвечает через {time.monotonic() - started:.1f} с"
                    )
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(1)
        raise ScenarioError(f"API не поднялся за {timeout:.0f} с после перезапуска")


async def compose(*args: str) -> None:
    """`docker compose <args>` из корня проекта (в отдельном потоке)."""

    def run() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["docker", "compose", *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=180,
        )

    try:
        result = await asyncio.to_thread(run)
    except FileNotFoundError as error:
        raise ScenarioError("docker не найден: сценарий работает на стенде Compose") from error
    if result.returncode != 0:
        raise ScenarioError(f"docker compose {' '.join(args)} упал: {result.stderr.strip()}")


async def kill_and_start_with_compose(services: Sequence[str]) -> None:
    """Жёсткий перезапуск сервисов: `kill` (SIGKILL), затем `up -d`.

    `docker compose restart` останавливает воркер мягко (SIGTERM и
    `stop_grace_period`, по умолчанию 10 с): заказ в обработке успевает
    завершиться в старом процессе, аренда отпускается, и новый воркер его не
    подхватывает — сценарий «перезапуск» превращается в гонку. Для показа нужен
    именно сбой процесса, поэтому контейнеры убиваем сигналом и поднимаем заново.
    """
    await compose("kill", *services)
    await compose("up", "-d", *services)


# --------------------------------------------------------------------------- сценарии


ScenarioFunc = Callable[[Demo, Report], Awaitable[None]]


@dataclass(frozen=True)
class Scenario:
    slug: str
    title: str
    story: str
    run: ScenarioFunc


SCENARIOS: list[Scenario] = []


def scenario(slug: str, title: str, story: str) -> Callable[[ScenarioFunc], ScenarioFunc]:
    """Зарегистрировать сценарий показа."""

    def register(func: ScenarioFunc) -> ScenarioFunc:
        SCENARIOS.append(Scenario(slug, title, story, func))
        return func

    return register


@scenario(
    "success",
    "Успешный заказ",
    "Все четыре поставщика работают нормально → заказ получает единый статус CONFIRMED.",
)
async def success(demo: Demo, report: Report) -> None:
    order = await demo.place_order()
    finished = await demo.wait_terminal(order["id"], timeout=60)
    expect_order(report, finished, status="CONFIRMED", steps=dict.fromkeys(SUPPLIERS, "CONFIRMED"))
    for supplier in SUPPLIERS:
        expect_one_reservation(
            report, supplier, await demo.reservations(supplier), order["id"], status="CONFIRMED"
        )


@scenario(
    "hotel-reject",
    "Отказ гостиницы → компенсация",
    "Гостиница отвечает «нет мест». Остальные брони уже сделаны — оркестратор их отменяет.",
)
async def hotel_reject(demo: Demo, report: Report) -> None:
    await demo.set_behavior("HOTEL", "reserve", "REJECT", times=1)
    order = await demo.place_order()
    finished = await demo.wait_terminal(order["id"], timeout=90)
    expect_order(
        report,
        finished,
        status="CANCELLED",
        steps={
            "AIRLINE": "CANCELLED",
            "HOTEL": "REJECTED",
            "INSURANCE": "CANCELLED",
            "TRANSFER": "CANCELLED",
        },
        failure_reason="HOTEL",
    )
    hotel = records_for(await demo.reservations("HOTEL"), order["id"], "HOTEL")
    report.check(
        [record.get("status") for record in hotel] == ["REJECTED"],
        "у гостиницы брони нет: только отказ REJECTED",
        why=f"у гостиницы записи по ключу: {[record.get('status') for record in hotel]}",
    )
    # Отменены настоящие брони (с reservationId), а не «надгробия» — компенсация.
    for supplier in ("AIRLINE", "INSURANCE", "TRANSFER"):
        expect_one_reservation(
            report, supplier, await demo.reservations(supplier), order["id"], status="CANCELLED"
        )


@scenario(
    "idempotency",
    "Повторный запрос → один заказ",
    "Клиент дважды отправляет заказ с одним Idempotency-Key — второго заказа нет.",
)
async def idempotency(demo: Demo, report: Report) -> None:
    key = f"demo-{uuid.uuid4()}"
    order = await demo.place_order(key=key)

    replay = await demo.create_order(key=key)
    report.check(
        replay.status_code == 202, "повтор принят (202)", why=f"повтор → {replay.status_code}"
    )
    report.check(
        replay.json().get("id") == order["id"],
        "повтор вернул тот же заказ, нового не создано",
        why=f"повтор вернул другой заказ: {replay.json().get('id')}",
    )
    report.check(
        replay.headers.get("Idempotent-Replayed") == "true",
        "ответ помечен как повтор (Idempotent-Replayed: true)",
        why=f"заголовок Idempotent-Replayed={replay.headers.get('Idempotent-Replayed')!r}",
    )

    conflict = await demo.create_order(key=key, body={**ORDER_BODY, "to": "Сочи"})
    code = conflict.json().get("error", {}).get("code") if conflict.status_code == 422 else None
    report.check(
        conflict.status_code == 422 and code == "IDEMPOTENCY_KEY_REUSED",
        "тот же ключ с другой поездкой отклонён (422 IDEMPOTENCY_KEY_REUSED)",
        why=f"другое тело с тем же ключом → {conflict.status_code} {conflict.text}",
    )

    finished = await demo.wait_terminal(order["id"], timeout=60)
    expect_order(report, finished, status="CONFIRMED", steps=dict.fromkeys(SUPPLIERS, "CONFIRMED"))
    for supplier in SUPPLIERS:
        expect_one_reservation(
            report, supplier, await demo.reservations(supplier), order["id"], status="CONFIRMED"
        )


@scenario(
    "timeout-after-success",
    "Таймаут после успеха → дубля нет",
    "Авиакомпания создаёт бронь, но ответ теряется. Оркестратор не считает это отказом: "
    "повторяет запрос с тем же ключом и получает ту же бронь.",
)
async def timeout_after_success(demo: Demo, report: Report) -> None:
    await demo.set_behavior("AIRLINE", "reserve", "TIMEOUT_AFTER_SUCCESS", times=1)
    order = await demo.place_order()
    finished = await demo.wait_terminal(order["id"], timeout=120)
    expect_order(report, finished, status="CONFIRMED", steps=dict.fromkeys(SUPPLIERS, "CONFIRMED"))

    failures = [
        event for event in await demo.events(order["id"]) if event["type"] == "STEP_CALL_FAILED"
    ]
    report.check(
        any(event.get("data", {}).get("error") == "TIMEOUT" for event in failures),
        "в журнале есть потерянный ответ: STEP_CALL_FAILED (TIMEOUT)",
        why="таймаута в журнале нет — сбой не воспроизвёлся",
    )
    record = expect_one_reservation(
        report, "AIRLINE", await demo.reservations("AIRLINE"), order["id"], status="CONFIRMED"
    )
    step = next(step for step in finished["steps"] if step["supplier"] == "AIRLINE")
    report.check(
        step.get("reservationId") == record.get("reservationId"),
        "оркестратор знает ту же бронь, что создал поставщик",
        why=f"reservationId в заказе {step.get('reservationId')} ≠ у поставщика "
        f"{record.get('reservationId')}",
    )


@scenario(
    "restart",
    "Перезапуск оркестратора посреди заказа",
    "Поставщики отвечают медленно; пока заказ в работе, процесс оркестратора падает "
    "(SIGKILL) и поднимается заново. Состояние лежит в PostgreSQL — новый воркер "
    "подхватывает заказ и доводит его до конца.",
)
async def restart(demo: Demo, report: Report) -> None:
    for supplier in SUPPLIERS:
        await demo.set_behavior(supplier, "reserve", "DELAY", times=1, delay_ms=RESERVE_DELAY_MS)
    order = await demo.place_order()
    await demo.wait_for(
        order["id"],
        lambda current: "RESERVING" in step_statuses(current).values(),
        timeout=30,
        what="воркер начнёт резервирование",
    )
    await demo.restart("orchestrator", "worker")
    await demo.wait_api()
    demo.printer.info("ждём, пока истечёт аренда старого воркера и заказ возьмёт новый")
    finished = await demo.wait_terminal(order["id"], timeout=180)
    expect_order(report, finished, status="CONFIRMED", steps=dict.fromkeys(SUPPLIERS, "CONFIRMED"))

    leases = [
        event for event in await demo.events(order["id"]) if event["type"] == "LEASE_ACQUIRED"
    ]
    workers = [str(event.get("data", {}).get("workerId") or "?") for event in leases]
    report.check(
        len(leases) >= 2 and len(set(workers)) >= 2,
        f"заказ взяли в работу {len(leases)} раза, воркеры: {', '.join(workers) or '—'}",
        why=(
            f"LEASE_ACQUIRED в журнале {len(leases)} раз (воркеры: {workers or '—'}) — заказ "
            "не переходил к новому воркеру. Похоже, старый воркер успел завершить заказ до "
            "перезапуска: увеличьте RESERVE_DELAY_MS или убивайте воркер сразу"
        ),
    )
    for supplier in SUPPLIERS:
        expect_one_reservation(
            report, supplier, await demo.reservations(supplier), order["id"], status="CONFIRMED"
        )


@scenario(
    "manual-intervention",
    "Ошибка компенсации → ручное вмешательство",
    "Гостиница отказывает, а авиакомпания не даёт отменить бронь (500 на каждую отмену). "
    "Исчерпав попытки, оркестратор честно помечает заказ MANUAL_INTERVENTION.",
)
async def manual_intervention(demo: Demo, report: Report) -> None:
    await demo.set_behavior("HOTEL", "reserve", "REJECT", times=1)
    await demo.set_behavior("AIRLINE", "cancel", "ERROR", times=None)
    order = await demo.place_order()
    demo.printer.info("отмену авиакомпании повторяют с паузами — это займёт около полуминуты")
    finished = await demo.wait_terminal(order["id"], timeout=240)
    expect_order(
        report,
        finished,
        status="MANUAL_INTERVENTION",
        steps={
            "AIRLINE": "CANCEL_FAILED",
            "HOTEL": "REJECTED",
            "INSURANCE": "CANCELLED",
            "TRANSFER": "CANCELLED",
        },
        failure_reason="HOTEL",
    )
    events = await demo.events(order["id"])
    report.check(
        any(event["type"] == "STEP_CANCEL_FAILED" for event in events),
        "в журнале зафиксирован сбой отмены (STEP_CANCEL_FAILED)",
        why="события STEP_CANCEL_FAILED в журнале нет",
    )
    expect_one_reservation(
        report, "AIRLINE", await demo.reservations("AIRLINE"), order["id"], status="RESERVED"
    )
    demo.printer.info(
        "бронь авиакомпании осталась живой — её отменяет оператор; автоматика заказ не трогает"
    )


@scenario(
    "circuit-breaker",
    "Поставщик упал → предохранитель (circuit breaker)",
    "Авиакомпания полностью не отвечает. Первый заказ честно проходит ретраи и выяснение; "
    "после этого предохранитель размыкается, и следующий заказ получает отказ за секунды, "
    "не звоня в авиакомпанию. Когда она поднимается, пробный вызов замыкает предохранитель.",
)
async def circuit_breaker(demo: Demo, report: Report) -> None:
    await demo.set_behavior("AIRLINE", "reserve", "ERROR", times=None)
    await demo.set_behavior("AIRLINE", "getStatus", "ERROR", times=None)

    demo.printer.info("заказ 1: предохранитель ещё замкнут — ретраи и выяснение")
    started = time.monotonic()
    first = await demo.place_order()
    await demo.wait_for(
        first["id"],
        lambda order: step_statuses(order).get("AIRLINE") == "UNKNOWN",
        timeout=60,
        what="авиакомпания перестанет отвечать (шаг UNKNOWN)",
    )
    demo.printer.info("ещё пара неудачных getStatus — и предохранитель авиакомпании разомкнётся")
    await asyncio.sleep(10)

    demo.printer.info("заказ 2 оформляем, пока заказ 1 всё ещё выясняет результат")
    second_started = time.monotonic()
    second = await demo.place_order()
    second_done = await demo.wait_terminal(second["id"], timeout=60)
    second_seconds = time.monotonic() - second_started
    expect_order(
        report,
        second_done,
        status="CANCELLED",
        steps={
            "AIRLINE": "REJECTED",
            "HOTEL": "CANCELLED",
            "INSURANCE": "CANCELLED",
            "TRANSFER": "CANCELLED",
        },
        failure_reason="AIRLINE",
    )
    airline = next(step for step in second_done["steps"] if step["supplier"] == "AIRLINE")
    report.check(
        airline.get("rejectReason") == "SUPPLIER_UNAVAILABLE",
        "причина: авиакомпания временно недоступна (SUPPLIER_UNAVAILABLE)",
        why=f"rejectReason авиакомпании {airline.get('rejectReason')!r}",
    )
    failures = [e for e in await demo.events(second["id"]) if e["type"] == "STEP_CALL_FAILED"]
    report.check(
        bool(failures) and all(e["data"].get("error") == "CIRCUIT_OPEN" for e in failures),
        "в журнале заказа 2 только CIRCUIT_OPEN: запросы в авиакомпанию не отправлялись",
        why=f"ошибки вызовов заказа 2: {[e['data'].get('error') for e in failures]}",
    )
    report.check(
        not records_for(await demo.reservations("AIRLINE"), second["id"], "AIRLINE"),
        "у авиакомпании нет ни одной записи по заказу 2",
        why="у авиакомпании есть запись по заказу 2 — запрос всё-таки ушёл",
    )

    first_done = await demo.wait_terminal(first["id"], timeout=180)
    first_seconds = time.monotonic() - started
    report.check(
        first_done["status"] == "CANCELLED",
        f"заказ 1 отменён за {first_seconds:.0f} с (авиакомпания не ответила вовремя)",
        why=f"заказ 1 в {first_done['status']} ({describe_steps(first_done)})",
    )
    report.check(
        second_seconds < first_seconds / 3,
        f"заказ 2 отменён за {second_seconds:.0f} с, заказ 1 — за {first_seconds:.0f} с",
        why=f"заказ 2 шёл {second_seconds:.0f} с — предохранитель не сработал",
    )

    cooldown = int(os.getenv("CIRCUIT_RESET_TIMEOUT_MS", "30000")) / 1000 + 3
    await demo.reset()
    demo.printer.info(
        f"авиакомпания снова работает; ждём охлаждения предохранителя {cooldown:.0f} с"
    )
    await asyncio.sleep(cooldown)

    third = await demo.place_order()
    third_done = await demo.wait_terminal(third["id"], timeout=60)
    report.check(
        third_done["status"] == "CONFIRMED",
        "заказ 3 подтверждён: пробный вызов прошёл, предохранитель снова замкнут",
        why=f"заказ 3 в {third_done['status']} ({describe_steps(third_done)})",
    )


# --------------------------------------------------------------------------- запуск


@dataclass
class Outcome:
    scenario: Scenario
    ok: bool
    seconds: float
    reason: str | None = None


async def run_scenarios(demo: Demo, scenarios: Sequence[Scenario]) -> list[Outcome]:
    """Прогнать сценарии по очереди; каждый начинается с чистого стенда."""
    printer = demo.printer
    outcomes: list[Outcome] = []
    try:
        await demo.check_stack()
    except ScenarioError as error:
        printer.line(f"Стенд не готов: {error}")
        return [Outcome(item, False, 0.0, str(error)) for item in scenarios]

    for number, item in enumerate(scenarios, 1):
        printer.line()
        printer.title(f"[{number}/{len(scenarios)}] {item.title}")
        printer.line(f"  {item.story}")
        report = Report(printer)
        started = time.monotonic()
        try:
            await demo.reset()
            await item.run(demo, report)
        except ScenarioError as error:
            outcome = Outcome(item, False, time.monotonic() - started, str(error))
        except httpx.HTTPError as error:
            reason = f"сеть: {type(error).__name__} {error}"
            outcome = Outcome(item, False, time.monotonic() - started, reason)
        else:
            outcome = Outcome(item, True, time.monotonic() - started)
        printer.verdict(outcome.ok, outcome.seconds, outcome.reason)
        outcomes.append(outcome)

    # Не оставляем стенд в режиме сбоя после показа.
    with contextlib.suppress(ScenarioError, httpx.HTTPError):
        await demo.reset()
    return outcomes


def print_summary(printer: Printer, outcomes: Sequence[Outcome]) -> None:
    passed = sum(outcome.ok for outcome in outcomes)
    total_seconds = sum(outcome.seconds for outcome in outcomes)
    printer.line()
    printer.title(f"Итог: {passed} из {len(outcomes)} сценариев прошли за {total_seconds:.0f} с")
    for outcome in outcomes:
        mark = "OK  " if outcome.ok else "FAIL"
        printer.line(f"  {mark} {outcome.scenario.slug:<22} {outcome.scenario.title}")


def select(names: Sequence[str]) -> list[Scenario]:
    """Сценарии по именам (slug); пустой список — все по порядку."""
    if not names:
        return list(SCENARIOS)
    by_slug = {item.slug: item for item in SCENARIOS}
    unknown = [name for name in names if name not in by_slug]
    if unknown:
        raise SystemExit(f"неизвестные сценарии: {', '.join(unknown)}. Есть: {', '.join(by_slug)}")
    return [by_slug[name] for name in names]


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.demo",
        description="Демонстрационные сценарии оркестратора заказа поездки (ORCH-23).",
    )
    parser.add_argument("scenarios", nargs="*", help="имена сценариев; без имён — все")
    parser.add_argument("--list", action="store_true", help="показать сценарии и выйти")
    parser.add_argument("--api", help="адрес API оркестратора (иначе ORCHESTRATOR_URL)")
    parser.add_argument("--no-color", action="store_true", help="без цвета в выводе")
    return parser.parse_args(argv)


async def main_async(args: argparse.Namespace) -> int:
    printer = Printer(color=False if args.no_color else None)
    if args.list:
        for item in SCENARIOS:
            printer.line(f"{item.slug:<22} {item.title}")
        return 0
    scenarios = select(args.scenarios)
    async with httpx.AsyncClient(timeout=15) as client:
        demo = Demo(Stack.from_env(args.api), client, printer)
        outcomes = await run_scenarios(demo, scenarios)
    print_summary(printer, outcomes)
    return 0 if all(outcome.ok for outcome in outcomes) else 1


def main(argv: Sequence[str] | None = None) -> int:
    return asyncio.run(main_async(parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
