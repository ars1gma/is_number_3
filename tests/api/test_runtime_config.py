"""Настройки запуска под хостинг: порт платформы и CORS.

Railway (и подобные платформы) сами назначают порт в переменной `PORT` и ждут,
что сервис слушает именно его; web-фронтенду нужен CORS. Локально и в Compose
ни то, ни другое не задано — поведение прежнее.
"""

from __future__ import annotations

import httpx
import pytest

from orchestrator.api.app import create_app
from orchestrator.config import Settings

CORS_ORIGIN = "https://app.example.com"


def test_platform_port_wins_over_api_port(monkeypatch: pytest.MonkeyPatch) -> None:
    """`PORT` платформы важнее локального `API_PORT`."""
    settings = Settings(api_port=8000)

    monkeypatch.delenv("PORT", raising=False)
    assert settings.listen_port() == 8000

    monkeypatch.setenv("PORT", "8080")
    assert settings.listen_port() == 8080


def test_cors_origins_are_parsed() -> None:
    settings = Settings(cors_allow_origins="https://a.example.com, https://b.example.com")

    assert settings.cors_origins() == ["https://a.example.com", "https://b.example.com"]
    assert Settings(cors_allow_origins="").cors_origins() == []


async def test_cors_disabled_without_origins() -> None:
    app = create_app(cors_origins=[])

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://api"
    ) as client:
        response = await client.get("/health", headers={"Origin": CORS_ORIGIN})

    assert "access-control-allow-origin" not in response.headers


async def test_cors_allows_configured_origin() -> None:
    app = create_app(cors_origins=[CORS_ORIGIN])

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://api"
    ) as client:
        preflight = await client.options(
            "/orders",
            headers={
                "Origin": CORS_ORIGIN,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "idempotency-key,content-type",
            },
        )
        simple = await client.get("/health", headers={"Origin": CORS_ORIGIN})

    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] == CORS_ORIGIN
    assert "POST" in preflight.headers["access-control-allow-methods"]
    assert simple.headers["access-control-allow-origin"] == CORS_ORIGIN
