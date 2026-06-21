"""Tenant-aware flight cache — the single namespace for flight + month-calendar
cache entries, used by both the search orchestrator and the live providers.

Key format:
    flights:v3:{company_id}:{origin}:{dest}:{date}:{cabin}:{pax}:{currency}
    monthcal:v3:{company_id}:{origin}:{dest}:{YYYY}:{MM}:{cabin}:{pax}:{currency}

Cache entries are scoped per-tenant so one company's search results never
leak into another's. Passengers and currency are part of the key because live
providers price per passenger and in a requested currency — omitting them would
serve a 1-passenger USD fare for a 4-passenger EUR request. The v3 suffix lets
us cut over without colliding with pre-tenancy v2 entries still in Redis.

Stale-while-revalidate (SWR): flight entries are stored wrapped with a
`cached_at` timestamp and a `soft_ttl`. The Redis key lives for the longer hard
TTL. A read past the soft TTL is returned immediately (stale) so the caller can
serve it without blocking, while scheduling a background refresh. Legacy raw
(unwrapped) entries are still read transparently.
"""

from __future__ import annotations

import time
import uuid
from typing import Any

from app.services.cache_service import (
    TTL_FLIGHT_PRICES,
    TTL_MONTH_CALENDAR,
    cache_service,
)

_CACHE_VERSION = "v3"

# Hard TTL (Redis expiry) for SWR flight entries — must exceed the soft TTL so a
# stale-but-usable copy survives long enough to be served while refreshing.
TTL_FLIGHT_HARD = 60 * 60  # 1 hour
_SWR_MARKER = "__swr__"


def _wrap(data: Any, soft_ttl: int) -> dict:
    return {_SWR_MARKER: 1, "data": data, "cached_at": time.time(), "soft_ttl": soft_ttl}


def _unwrap(raw: Any) -> tuple[Any, bool]:
    """Return (data, is_stale). Legacy raw entries are treated as fresh."""
    if isinstance(raw, dict) and raw.get(_SWR_MARKER):
        age = time.time() - raw.get("cached_at", 0)
        return raw.get("data"), age > raw.get("soft_ttl", TTL_FLIGHT_PRICES)
    return raw, False


def _normalize(company_id: uuid.UUID | None) -> str:
    # None is reserved for background/system searches with no tenant context.
    return company_id.hex if company_id is not None else "system"


class FlightCache:
    """Tenant-scoped cache helpers for flight searches."""

    def flight_key(
        self,
        company_id: uuid.UUID | None,
        origin: str,
        dest: str,
        date_iso: str,
        cabin: str,
        *,
        passengers: int = 1,
        currency: str = "USD",
    ) -> str:
        return (
            f"flights:{_CACHE_VERSION}:{_normalize(company_id)}:"
            f"{origin}:{dest}:{date_iso}:{cabin}:{passengers}:{currency.upper()}"
        )

    def month_calendar_key(
        self,
        company_id: uuid.UUID | None,
        origin: str,
        dest: str,
        year: int,
        month: int,
        cabin: str,
        *,
        passengers: int = 1,
        currency: str = "USD",
    ) -> str:
        return (
            f"monthcal:{_CACHE_VERSION}:{_normalize(company_id)}:"
            f"{origin}:{dest}:{year}:{month:02d}:{cabin}:{passengers}:{currency.upper()}"
        )

    async def get_flights(
        self,
        company_id: uuid.UUID | None,
        origin: str,
        dest: str,
        date_iso: str,
        cabin: str,
        *,
        passengers: int = 1,
        currency: str = "USD",
    ) -> list[dict] | None:
        data, _is_stale = await self.get_flights_entry(
            company_id, origin, dest, date_iso, cabin,
            passengers=passengers, currency=currency,
        )
        return data

    async def get_flights_entry(
        self,
        company_id: uuid.UUID | None,
        origin: str,
        dest: str,
        date_iso: str,
        cabin: str,
        *,
        passengers: int = 1,
        currency: str = "USD",
    ) -> tuple[list[dict] | None, bool]:
        """SWR-aware read. Returns (flights, is_stale). On miss: (None, False)."""
        raw = await cache_service.get(
            self.flight_key(
                company_id, origin, dest, date_iso, cabin,
                passengers=passengers, currency=currency,
            )
        )
        if raw is None:
            return None, False
        return _unwrap(raw)

    async def set_flights(
        self,
        company_id: uuid.UUID | None,
        origin: str,
        dest: str,
        date_iso: str,
        cabin: str,
        data: list[dict],
        ttl: int = TTL_FLIGHT_PRICES,
        *,
        passengers: int = 1,
        currency: str = "USD",
        soft_ttl: int | None = None,
    ) -> None:
        """Store flights. When `soft_ttl` is given, the entry is SWR-wrapped:
        the Redis key lives for `ttl` (hard) but is considered stale after
        `soft_ttl`. Without `soft_ttl` the value is stored raw (no staleness)."""
        value: Any = data if soft_ttl is None else _wrap(data, soft_ttl)
        await cache_service.set(
            self.flight_key(
                company_id, origin, dest, date_iso, cabin,
                passengers=passengers, currency=currency,
            ),
            value,
            ttl,
        )

    async def get_month_calendar(
        self,
        company_id: uuid.UUID | None,
        origin: str,
        dest: str,
        year: int,
        month: int,
        cabin: str,
        *,
        passengers: int = 1,
        currency: str = "USD",
    ) -> dict | None:
        return await cache_service.get(
            self.month_calendar_key(
                company_id, origin, dest, year, month, cabin,
                passengers=passengers, currency=currency,
            )
        )

    async def set_month_calendar(
        self,
        company_id: uuid.UUID | None,
        origin: str,
        dest: str,
        year: int,
        month: int,
        cabin: str,
        data: dict,
        ttl: int = TTL_MONTH_CALENDAR,
        *,
        passengers: int = 1,
        currency: str = "USD",
    ) -> None:
        await cache_service.set(
            self.month_calendar_key(
                company_id, origin, dest, year, month, cabin,
                passengers=passengers, currency=currency,
            ),
            data,
            ttl,
        )

    # --- Month matrix (airline x date) ---

    def month_matrix_key(
        self, company_id: uuid.UUID | None, origin: str, dest: str,
        year: int, month: int, cabin: str, *, passengers: int = 1, currency: str = "USD",
    ) -> str:
        return (
            f"monthmatrix:{_CACHE_VERSION}:{_normalize(company_id)}:"
            f"{origin}:{dest}:{year}:{month:02d}:{cabin}:{passengers}:{currency.upper()}"
        )

    async def get_month_matrix(
        self, company_id: uuid.UUID | None, origin: str, dest: str,
        year: int, month: int, cabin: str, *, passengers: int = 1, currency: str = "USD",
    ) -> list[dict] | None:
        return await cache_service.get(
            self.month_matrix_key(company_id, origin, dest, year, month, cabin,
                                   passengers=passengers, currency=currency)
        )

    async def set_month_matrix(
        self, company_id: uuid.UUID | None, origin: str, dest: str,
        year: int, month: int, cabin: str, data: list[dict],
        ttl: int = TTL_MONTH_CALENDAR, *, passengers: int = 1, currency: str = "USD",
    ) -> None:
        await cache_service.set(
            self.month_matrix_key(company_id, origin, dest, year, month, cabin,
                                  passengers=passengers, currency=currency),
            data, ttl,
        )

    # --- Price context (historical quartiles for a route/date) ---

    def price_context_key(
        self, company_id: uuid.UUID | None, origin: str, dest: str,
        date_iso: str, cabin: str, *, currency: str = "USD",
    ) -> str:
        return (
            f"pricectx:{_CACHE_VERSION}:{_normalize(company_id)}:"
            f"{origin}:{dest}:{date_iso}:{cabin}:{currency.upper()}"
        )

    async def get_price_context(
        self, company_id: uuid.UUID | None, origin: str, dest: str,
        date_iso: str, cabin: str, *, currency: str = "USD",
    ) -> dict | None:
        return await cache_service.get(
            self.price_context_key(company_id, origin, dest, date_iso, cabin, currency=currency)
        )

    async def set_price_context(
        self, company_id: uuid.UUID | None, origin: str, dest: str,
        date_iso: str, cabin: str, data: dict,
        ttl: int = TTL_MONTH_CALENDAR, *, currency: str = "USD",
    ) -> None:
        await cache_service.set(
            self.price_context_key(company_id, origin, dest, date_iso, cabin, currency=currency),
            data, ttl,
        )


flight_cache = FlightCache()
