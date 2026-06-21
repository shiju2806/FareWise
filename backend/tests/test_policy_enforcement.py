"""Policy-enforcement regression tests.

Covers two P0 fixes:
  1. submit_trip must not let a blocking violation through unless that specific
     blocking policy has its own non-empty justification (no blanket bypass).
  2. The audit endpoint must scope the trip lookup by company_id so an admin
     from another company cannot read a trip's audit trail.
"""

import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.approval_service import approval_service
from app.services.policy_engine import PolicyCheckResult, PolicyEvaluation


def _block(policy_id: str, name: str = "Max Price") -> PolicyCheckResult:
    return PolicyCheckResult(
        policy_id=policy_id,
        policy_name=name,
        rule_type="max_price",
        status="block",
        action="block",
        details=f"{name}: over limit",
        severity=9,
    )


def _session_returning(selection, flight):
    """Mock session: 1st execute -> selections, 2nd -> flight options."""
    results = [
        _scalars_all([selection]),   # select(Selection)
        _scalars_all([flight]),      # select(FlightOption)
    ]
    calls = {"n": 0}

    async def execute(stmt, *a, **k):
        i = calls["n"]
        calls["n"] += 1
        return results[i] if i < len(results) else _scalars_all([])

    session = MagicMock(spec=AsyncSession)
    session.execute = AsyncMock(side_effect=execute)
    session.add = MagicMock()
    session.flush = AsyncMock()
    session.commit = AsyncMock()
    return session


def _scalars_all(items):
    r = MagicMock()
    r.scalars.return_value.all.return_value = items
    return r


def _trip_with_one_leg():
    leg = MagicMock()
    leg.id = uuid.uuid4()
    trip = MagicMock()
    trip.id = uuid.uuid4()
    trip.legs = [leg]
    return trip, leg


def _selection_for(leg, flight_id):
    sel = MagicMock()
    sel.trip_leg_id = leg.id
    sel.flight_option_id = flight_id
    return sel


@pytest.mark.anyio
async def test_blocking_violation_not_bypassed_by_unrelated_justification(monkeypatch):
    """An unrelated justification key must NOT clear a hard block."""
    trip, leg = _trip_with_one_leg()
    flight_id = uuid.uuid4()
    flight = MagicMock()
    flight.id = flight_id
    sel = _selection_for(leg, flight_id)

    block = _block(policy_id=str(uuid.uuid4()))
    evaluation = PolicyEvaluation(overall_status="violation", blocks=[block])
    monkeypatch.setattr(
        "app.services.policy_engine.policy_engine.evaluate_trip",
        AsyncMock(return_value=evaluation),
    )

    db = _session_returning(sel, flight)
    user = MagicMock(role="traveler")

    result = await approval_service.submit_trip(
        db, trip, user,
        violation_justifications={"some-unrelated-id": "I need this"},
    )

    assert result.get("error") == "blocking_violations"
    returned_ids = {b["policy_id"] for b in result["blocks"]}
    assert block.policy_id in returned_ids
    db.commit.assert_not_called()  # never proceeded to submission


@pytest.mark.anyio
async def test_blank_justification_does_not_clear_block(monkeypatch):
    """A justification present but empty/whitespace must NOT clear the block."""
    trip, leg = _trip_with_one_leg()
    flight_id = uuid.uuid4()
    flight = MagicMock(id=flight_id)
    sel = _selection_for(leg, flight_id)

    block = _block(policy_id=str(uuid.uuid4()))
    evaluation = PolicyEvaluation(overall_status="violation", blocks=[block])
    monkeypatch.setattr(
        "app.services.policy_engine.policy_engine.evaluate_trip",
        AsyncMock(return_value=evaluation),
    )

    db = _session_returning(sel, flight)
    user = MagicMock(role="traveler")

    result = await approval_service.submit_trip(
        db, trip, user,
        violation_justifications={block.policy_id: "   "},
    )

    assert result.get("error") == "blocking_violations"
    db.commit.assert_not_called()


@pytest.mark.anyio
async def test_audit_trip_lookup_is_company_scoped():
    """get_trip_audit must filter the trip lookup by the caller's company_id,
    so a cross-tenant admin gets a 404 rather than another company's trail."""
    from fastapi import HTTPException

    from app.routers.audit import get_trip_audit

    statements = []

    async def record(stmt, *a, **k):
        statements.append(stmt)
        r = MagicMock()
        r.scalar_one_or_none.return_value = None  # trip not found in this tenant
        return r

    db = MagicMock(spec=AsyncSession)
    db.execute = AsyncMock(side_effect=record)

    company_id = uuid.uuid4()
    user = MagicMock(id=uuid.uuid4(), company_id=company_id, role="admin")

    with pytest.raises(HTTPException) as exc:
        await get_trip_audit(uuid.uuid4(), db=db, user=user)
    assert exc.value.status_code == 404

    sql = str(statements[0].compile(compile_kwargs={"literal_binds": True}))
    assert (str(company_id) in sql) or (company_id.hex in sql), (
        "audit trip lookup is not scoped by company_id"
    )
