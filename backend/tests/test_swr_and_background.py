"""P2 tests — stale-while-revalidate cache semantics, the background-task
helper, and the live provider's SWR refresh path."""

import asyncio
import time
import uuid
from datetime import date
from unittest.mock import AsyncMock

import pytest

from app.services import background_tasks
from app.services.flight_cache import TTL_FLIGHT_HARD, _unwrap, _wrap


# ---------------------------------------------------------------------------
# SWR wrapper semantics
# ---------------------------------------------------------------------------


def test_wrap_unwrap_fresh():
    wrapped = _wrap([{"price": 1}], soft_ttl=900)
    data, is_stale = _unwrap(wrapped)
    assert data == [{"price": 1}]
    assert is_stale is False


def test_unwrap_detects_stale():
    wrapped = _wrap([{"price": 1}], soft_ttl=900)
    wrapped["cached_at"] = time.time() - 1000  # older than soft_ttl
    data, is_stale = _unwrap(wrapped)
    assert data == [{"price": 1}]
    assert is_stale is True


def test_unwrap_legacy_raw_value_is_fresh():
    # Pre-SWR entries were stored as bare lists; must still be readable.
    data, is_stale = _unwrap([{"price": 5}])
    assert data == [{"price": 5}]
    assert is_stale is False


def test_hard_ttl_exceeds_soft():
    # A stale entry must survive long enough to be served while refreshing.
    from app.services.cache_service import TTL_FLIGHT_PRICES
    assert TTL_FLIGHT_HARD > TTL_FLIGHT_PRICES


# ---------------------------------------------------------------------------
# Background task helper
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_spawn_runs_coroutine():
    ran = asyncio.Event()

    async def work():
        ran.set()

    task = background_tasks.spawn(work(), name="t1")
    assert task is not None
    await asyncio.wait_for(ran.wait(), timeout=1)
    await task
    await asyncio.sleep(0)  # let the done-callback run (discards the task)
    assert background_tasks.pending_count() == 0


@pytest.mark.asyncio
async def test_spawn_swallows_and_logs_exception():
    async def boom():
        raise ValueError("nope")

    task = background_tasks.spawn(boom(), name="t2")
    # Must not propagate to the scheduler; just completes with the exception set.
    await asyncio.sleep(0.01)
    assert task.done()
    assert isinstance(task.exception(), ValueError)
    assert background_tasks.pending_count() == 0


# ---------------------------------------------------------------------------
# Provider SWR behaviour
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_provider_serves_stale_and_schedules_refresh(monkeypatch):
    """A stale cache hit returns immediately and fires a background refresh
    without calling upstream inline."""
    from app.services.providers.flightapi import provider as provider_module

    stale = [{"price": 100, "source": "flightapi"}]

    cache_mock = AsyncMock()
    cache_mock.get_flights_entry.return_value = (stale, True)  # stale hit
    cache_mock.flight_key.return_value = "k"
    monkeypatch.setattr(provider_module, "flight_cache", cache_mock)

    # Upstream client must NOT be called inline on a stale hit.
    client_mock = AsyncMock()
    monkeypatch.setattr(provider_module, "flight_api_client", client_mock)

    spawned = {}

    def fake_spawn(coro, *, name=None):
        spawned["name"] = name
        coro.close()  # don't actually run the refresh in this unit test
        return None

    monkeypatch.setattr(provider_module.background_tasks, "spawn", fake_spawn)

    provider = provider_module.FlightAPIProvider()
    result = await provider.search_flights(
        "JFK", "LAX", date(2026, 5, 1), company_id=uuid.uuid4(),
    )

    assert result == stale
    client_mock.search_one_way.assert_not_called()
    assert "swr-refresh" in spawned["name"]


@pytest.mark.asyncio
async def test_provider_fresh_hit_no_refresh(monkeypatch):
    from app.services.providers.flightapi import provider as provider_module

    fresh = [{"price": 50}]
    cache_mock = AsyncMock()
    cache_mock.get_flights_entry.return_value = (fresh, False)
    monkeypatch.setattr(provider_module, "flight_cache", cache_mock)

    spawn_mock = AsyncMock()
    monkeypatch.setattr(provider_module.background_tasks, "spawn", spawn_mock)

    provider = provider_module.FlightAPIProvider()
    result = await provider.search_flights("JFK", "LAX", date(2026, 5, 1), company_id=uuid.uuid4())

    assert result == fresh
    spawn_mock.assert_not_called()
