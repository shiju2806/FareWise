"""P1 tests — per-leg fan-out budget for live providers, and credit-exhaustion
surfacing/alerting."""

import uuid
from datetime import date, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.search_orchestrator import SearchOrchestrator
from app.services.flight_credit_monitor import FlightCreditMonitor


# ---------------------------------------------------------------------------
# Fan-out budget
# ---------------------------------------------------------------------------

PRIMARY = ("YYZ", "LHR")


def _pairs(n_pairs: int, dates_per_pair: int) -> dict:
    """Build n route pairs (primary + nearby) each with N dates."""
    base = date(2026, 5, 1)
    dates = [(base + timedelta(days=i), True, True) for i in range(dates_per_pair)]
    pairs = {PRIMARY: list(dates)}
    for i in range(n_pairs - 1):
        pairs[(f"A{i}", f"B{i}")] = list(dates)
    return pairs


def test_fanout_noop_for_historical_provider():
    pairs = _pairs(10, 15)  # 150 "calls" — well over any budget
    out, info = SearchOrchestrator._apply_fanout_budget(
        pairs, PRIMARY, max_calls=60, enabled=False
    )
    assert out == pairs
    assert info["trimmed"] is False
    assert info["live_calls_estimated"] == 0  # not counted for historical


def test_fanout_noop_when_within_budget():
    pairs = _pairs(2, 15)  # 30 calls <= 60
    out, info = SearchOrchestrator._apply_fanout_budget(
        pairs, PRIMARY, max_calls=60, enabled=True
    )
    assert out == pairs
    assert info["trimmed"] is False
    assert info["live_calls_estimated"] == 30


def test_fanout_prunes_nearby_pairs_when_over_budget():
    pairs = _pairs(10, 15)  # 150 calls, budget 60
    out, info = SearchOrchestrator._apply_fanout_budget(
        pairs, PRIMARY, max_calls=60, enabled=True
    )
    assert info["trimmed"] is True
    assert info["live_calls_unbudgeted"] == 150
    assert info["live_calls_estimated"] <= 60
    assert PRIMARY in out  # primary route is never dropped
    assert info["pairs_dropped"] > 0


def test_fanout_keeps_primary_even_if_it_exceeds_budget():
    pairs = _pairs(3, 100)  # primary alone = 100 > budget 60
    out, info = SearchOrchestrator._apply_fanout_budget(
        pairs, PRIMARY, max_calls=60, enabled=True
    )
    assert PRIMARY in out
    assert out[PRIMARY] == pairs[PRIMARY]  # primary retained in full
    # All nearby pairs dropped since the primary already blew the budget.
    assert info["pairs_dropped"] == 2


# ---------------------------------------------------------------------------
# Credit monitor
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_credit_monitor_noop_for_historical():
    monitor = FlightCreditMonitor()
    status = await monitor.assess(MagicMock(), uuid.uuid4(), is_live=False)
    assert status.applicable is False
    assert status.as_metadata() == {}


@pytest.mark.anyio
async def test_credit_monitor_noop_without_tenant():
    monitor = FlightCreditMonitor()
    status = await monitor.assess(MagicMock(), None, is_live=True)
    assert status.applicable is False


@pytest.mark.anyio
async def test_credit_monitor_flags_low(monkeypatch):
    monitor = FlightCreditMonitor()
    from app.services.providers.flightapi import credit_gate as cg
    monkeypatch.setattr(cg.credit_budget_gate, "remaining", AsyncMock(return_value=100))
    from app.config import settings
    monkeypatch.setattr(settings, "flightapi_low_credit_threshold", 500, raising=False)

    status = await monitor.assess(MagicMock(), uuid.uuid4(), is_live=True)
    assert status.applicable is True
    assert status.credits_low is True
    assert status.pricing_degraded is False
    assert status.as_metadata()["credits_remaining"] == 100


@pytest.mark.anyio
async def test_credit_monitor_flags_degraded_and_alerts(monkeypatch):
    monitor = FlightCreditMonitor()
    from app.services.providers.flightapi import credit_gate as cg
    monkeypatch.setattr(cg.credit_budget_gate, "remaining", AsyncMock(return_value=0))

    alerted = AsyncMock()
    monkeypatch.setattr(monitor, "_alert_admins_once", alerted)

    status = await monitor.assess(MagicMock(), uuid.uuid4(), is_live=True)
    assert status.pricing_degraded is True
    alerted.assert_awaited_once()


@pytest.mark.anyio
async def test_credit_alert_deduped_within_window(monkeypatch):
    """Second exhaustion within the dedupe window must not re-notify admins."""
    monitor = FlightCreditMonitor()
    company_id = uuid.uuid4()

    from app.services import cache_service as cs
    # First call: no flag yet -> proceeds; second call: flag present -> skips.
    flag = {"set": False}

    async def fake_get(key):
        return True if flag["set"] else None

    async def fake_set(key, value, ttl=None):
        flag["set"] = True
        return True

    monkeypatch.setattr(cs.cache_service, "get", fake_get)
    monkeypatch.setattr(cs.cache_service, "set", fake_set)

    db = MagicMock()
    db.execute = AsyncMock(return_value=MagicMock(scalars=lambda: MagicMock(all=lambda: [])))
    db.commit = AsyncMock()
    db.rollback = AsyncMock()

    await monitor._alert_admins_once(db, company_id)
    await monitor._alert_admins_once(db, company_id)

    # db.execute (admin lookup) only happened on the first, un-deduped call.
    assert db.execute.await_count == 1
