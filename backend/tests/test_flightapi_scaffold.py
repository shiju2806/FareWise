"""Scaffold tests for the not-yet-wired FlightAPI month/range/price-context
endpoints. While the capability flags are off, the methods must short-circuit
safely (no upstream call, no credits reserved). When a flag is flipped on, the
gated + cached pipeline must run."""

import uuid
from datetime import date
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.providers.flightapi import provider as provider_module


@pytest.mark.asyncio
async def test_month_prices_shortcircuits_when_unsupported(monkeypatch):
    client_mock = AsyncMock()
    client_mock.supports_month_calendar = MagicMock(return_value=False)
    monkeypatch.setattr(provider_module, "flight_api_client", client_mock)

    gate = AsyncMock()
    monkeypatch.setattr(provider_module, "credit_budget_gate", gate)

    provider = provider_module.FlightAPIProvider()
    result = await provider.search_month_prices("JFK", "LAX", 2026, 5, company_id=uuid.uuid4())

    assert result == {}
    client_mock.search_month_cheapest.assert_not_called()
    gate.reserve.assert_not_called()  # no credits spent on an unwired endpoint


@pytest.mark.asyncio
async def test_month_matrix_shortcircuits_when_unsupported(monkeypatch):
    client_mock = AsyncMock()
    client_mock.supports_month_calendar = MagicMock(return_value=False)
    monkeypatch.setattr(provider_module, "flight_api_client", client_mock)

    provider = provider_module.FlightAPIProvider()
    result = await provider.search_month_matrix("JFK", "LAX", 2026, 5, company_id=uuid.uuid4())
    assert result == []
    client_mock.search_month_matrix.assert_not_called()


@pytest.mark.asyncio
async def test_price_context_shortcircuits_when_unsupported(monkeypatch):
    client_mock = AsyncMock()
    client_mock.supports_price_history = MagicMock(return_value=False)
    monkeypatch.setattr(provider_module, "flight_api_client", client_mock)

    provider = provider_module.FlightAPIProvider()
    result = await provider.get_price_context("JFK", "LAX", date(2026, 5, 1), company_id=uuid.uuid4())
    assert result is None
    client_mock.get_price_history.assert_not_called()


@pytest.mark.asyncio
async def test_month_prices_runs_gated_pipeline_when_enabled(monkeypatch):
    """Flip the capability on: cache miss -> gated upstream -> cache set."""
    from app.services.providers.flightapi import credit_gate as cg

    company_id = uuid.uuid4()
    upstream_payload = {"2026-05-03": {"min_price": 199, "has_direct": True}}

    client_mock = AsyncMock()
    client_mock.supports_month_calendar = MagicMock(return_value=True)
    client_mock.search_month_cheapest.return_value = upstream_payload
    monkeypatch.setattr(provider_module, "flight_api_client", client_mock)

    cache_mock = AsyncMock()
    cache_mock.get_month_calendar.return_value = None  # miss
    cache_mock.month_calendar_key.return_value = "mk"
    monkeypatch.setattr(provider_module, "flight_cache", cache_mock)

    # Fresh coalescer + a credit gate that always has budget.
    from app.services.flight_coalescer import RequestCoalescer
    monkeypatch.setattr(provider_module, "flight_coalescer", RequestCoalescer())
    gate = AsyncMock()
    gate.reserve.return_value = 5
    monkeypatch.setattr(provider_module, "credit_budget_gate", gate)

    provider = provider_module.FlightAPIProvider()
    result = await provider.search_month_prices("JFK", "LAX", 2026, 5, company_id=company_id)

    assert result == upstream_payload
    client_mock.search_month_cheapest.assert_awaited_once()
    gate.reserve.assert_awaited_once()  # credits reserved for the real call
    cache_mock.set_month_calendar.assert_awaited_once()
