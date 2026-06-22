"""FlightAPIProvider — FlightDataProvider implementation for FlightAPI.io.

Pipeline layering for search_flights:

    cache.get ──hit──> return
        │ miss
        ▼
    coalescer.run(key, factory)
        │
        ▼  (factory body)
    concurrency_gate.slot()        # cap 5 concurrent upstream calls
        │
        ▼
    credit_budget_gate.reserve()   # raises CreditBudgetExceeded
        │
        ▼
    flight_api_client.search_one_way()
        │    │
        │    └──fail──> credit_budget_gate.refund() + re-raise
        ▼
    cache.set(result)
        │
        ▼
    return result

Only `search_flights` is implemented end-to-end in this foundation PR. The
other protocol methods return empty/None scaffolding; real implementations
arrive in follow-up PRs (round-trip, month calendar, price context).
"""

from __future__ import annotations

import logging
import uuid
from datetime import date

from app.config import settings
from app.services import background_tasks
from app.services.cache_service import TTL_FLIGHT_PRICES
from app.services.flight_cache import TTL_FLIGHT_HARD, flight_cache
from app.services.flight_coalescer import flight_coalescer
from app.services.flight_data_protocol import (
    FlightDict,
    MonthMatrixEntry,
    MonthPriceDict,
    PriceContextDict,
)

from .client import flight_api_client
from .concurrency_gate import concurrency_gate
from .credit_gate import CreditBudgetExceeded, credit_budget_gate

logger = logging.getLogger(__name__)


class FlightAPIProvider:
    """Live-fare provider backed by FlightAPI.io.

    Composes the tenant-aware cache, in-process coalescer, global concurrency
    gate, per-tenant credit budget gate, and the HTTP client.
    """

    async def initialize(self) -> None:
        # The httpx client is lazily constructed on first use.
        return None

    async def shutdown(self) -> None:
        await flight_api_client.close()

    def is_available(self) -> bool:
        return flight_api_client.is_configured()

    async def search_flights(
        self,
        origin: str,
        destination: str,
        departure_date: date,
        cabin_class: str = "economy",
        *,
        passengers: int = 1,
        currency: str = "USD",
        company_id: uuid.UUID | None = None,
    ) -> list[FlightDict]:
        origin = origin.upper()
        destination = destination.upper()
        date_iso = departure_date.isoformat()
        cabin = cabin_class.lower()

        cached, is_stale = await flight_cache.get_flights_entry(
            company_id, origin, destination, date_iso, cabin,
            passengers=passengers, currency=currency,
        )
        if cached is not None and not is_stale:
            logger.debug(
                "flightapi cache hit company=%s %s->%s %s pax=%s %s",
                company_id, origin, destination, date_iso, passengers, currency,
            )
            return cached

        if cached is not None and is_stale:
            # Stale-while-revalidate: serve the stale copy immediately and
            # refresh in the background so the next search is fresh — without
            # making the user wait on (or this request re-pay for) the upstream.
            logger.debug(
                "flightapi stale hit, scheduling refresh %s->%s %s",
                origin, destination, date_iso,
            )
            background_tasks.spawn(
                self._refresh_flights(
                    origin, destination, departure_date, cabin_class, date_iso, cabin,
                    passengers=passengers, currency=currency, company_id=company_id,
                ),
                name=f"swr-refresh:{origin}-{destination}:{date_iso}",
            )
            return cached

        # Cache miss — fetch inline.
        try:
            return await self._refresh_flights(
                origin, destination, departure_date, cabin_class, date_iso, cabin,
                passengers=passengers, currency=currency, company_id=company_id,
            )
        except CreditBudgetExceeded:
            logger.warning(
                "flightapi credit budget exceeded company=%s", company_id
            )
            return []

    async def _refresh_flights(
        self,
        origin: str,
        destination: str,
        departure_date: date,
        cabin_class: str,
        date_iso: str,
        cabin: str,
        *,
        passengers: int,
        currency: str,
        company_id: uuid.UUID | None,
    ) -> list[FlightDict]:
        """Fetch from upstream (gated + coalesced) and write an SWR cache entry.

        Used both for the inline miss path and the background stale refresh; the
        coalescer folds a concurrent inline + background fetch into one call."""
        key = flight_cache.flight_key(
            company_id, origin, destination, date_iso, cabin,
            passengers=passengers, currency=currency,
        )

        async def _fetch() -> list[FlightDict]:
            async with concurrency_gate.slot():
                if company_id is None:
                    # System/background searches bypass the credit gate.
                    # Keep this path narrow — production traffic should always
                    # carry a tenant.
                    logger.warning(
                        "flightapi search without company_id — skipping credit gate"
                    )
                    results = await flight_api_client.search_one_way(
                        origin, destination, departure_date, cabin_class,
                        adults=passengers, currency=currency,
                    )
                else:
                    await credit_budget_gate.reserve(company_id)
                    try:
                        results = await flight_api_client.search_one_way(
                            origin, destination, departure_date, cabin_class,
                            adults=passengers, currency=currency,
                        )
                    except Exception:
                        await credit_budget_gate.refund(company_id)
                        raise

            await flight_cache.set_flights(
                company_id, origin, destination, date_iso, cabin, results,
                ttl=TTL_FLIGHT_HARD, passengers=passengers, currency=currency,
                soft_ttl=TTL_FLIGHT_PRICES,
            )
            return results

        return await flight_coalescer.run(key, _fetch)

    async def search_flights_date_range(
        self,
        origin: str,
        destination: str,
        start_date: date,
        end_date: date,
        cabin_class: str = "economy",
        *,
        passengers: int = 1,
        currency: str = "USD",
        company_id: uuid.UUID | None = None,
    ) -> dict[str, list[FlightDict]]:
        # Foundation scaffolding: delegate day-by-day. Cost-optimized batching
        # (and coalescing across the range) will land in a follow-up once we
        # validate single-date behavior in production.
        from datetime import timedelta

        results: dict[str, list[FlightDict]] = {}
        current = start_date
        while current <= end_date:
            results[current.isoformat()] = await self.search_flights(
                origin, destination, current, cabin_class,
                passengers=passengers, currency=currency, company_id=company_id,
            )
            current = current + timedelta(days=1)
        return results

    async def _gated_upstream(self, key: str, company_id: uuid.UUID | None, credits: int, upstream):
        """Run `upstream()` through the concurrency gate + credit budget gate,
        coalescing concurrent identical calls. Refunds credits on failure.

        Shared by the month/price-context endpoints so each gets the same cost
        controls as single-date search once its client call is wired in.
        """
        async def _fetch():
            async with concurrency_gate.slot():
                if company_id is None:
                    return await upstream()
                await credit_budget_gate.reserve(company_id, credits=credits)
                try:
                    return await upstream()
                except Exception:
                    await credit_budget_gate.refund(company_id, credits=credits)
                    raise

        return await flight_coalescer.run(key, _fetch)

    async def search_month_prices(
        self,
        origin: str,
        destination: str,
        year: int,
        month: int,
        cabin_class: str = "economy",
        *,
        passengers: int = 1,
        currency: str = "USD",
        company_id: uuid.UUID | None = None,
    ) -> MonthPriceDict:
        # Pipeline (cache -> coalesce -> gate -> client) is ready; the upstream
        # month endpoint is not wired yet, so short-circuit until it is.
        if not flight_api_client.supports_month_calendar():
            return {}

        origin, destination, cabin = origin.upper(), destination.upper(), cabin_class.lower()
        cached = await flight_cache.get_month_calendar(
            company_id, origin, destination, year, month, cabin,
            passengers=passengers, currency=currency,
        )
        if cached is not None:
            return cached

        key = flight_cache.month_calendar_key(
            company_id, origin, destination, year, month, cabin,
            passengers=passengers, currency=currency,
        )

        async def _upstream():
            return await flight_api_client.search_month_cheapest(
                origin, destination, year, month, cabin_class,
                adults=passengers, currency=currency,
            )

        try:
            result = await self._gated_upstream(
                key, company_id, settings.flightapi_credits_per_month_search, _upstream
            )
        except CreditBudgetExceeded:
            logger.warning("flightapi credit budget exceeded (month) company=%s", company_id)
            return {}

        await flight_cache.set_month_calendar(
            company_id, origin, destination, year, month, cabin, result,
            passengers=passengers, currency=currency,
        )
        return result

    async def search_month_matrix(
        self,
        origin: str,
        destination: str,
        year: int,
        month: int,
        cabin_class: str = "economy",
        *,
        passengers: int = 1,
        currency: str = "USD",
        company_id: uuid.UUID | None = None,
    ) -> list[MonthMatrixEntry]:
        if not flight_api_client.supports_month_calendar():
            return []

        origin, destination, cabin = origin.upper(), destination.upper(), cabin_class.lower()
        cached = await flight_cache.get_month_matrix(
            company_id, origin, destination, year, month, cabin,
            passengers=passengers, currency=currency,
        )
        if cached is not None:
            return cached

        key = flight_cache.month_matrix_key(
            company_id, origin, destination, year, month, cabin,
            passengers=passengers, currency=currency,
        )

        async def _upstream():
            return await flight_api_client.search_month_matrix(
                origin, destination, year, month, cabin_class,
                adults=passengers, currency=currency,
            )

        try:
            result = await self._gated_upstream(
                key, company_id, settings.flightapi_credits_per_month_search, _upstream
            )
        except CreditBudgetExceeded:
            logger.warning("flightapi credit budget exceeded (matrix) company=%s", company_id)
            return []

        await flight_cache.set_month_matrix(
            company_id, origin, destination, year, month, cabin, result,
            passengers=passengers, currency=currency,
        )
        return result

    async def get_price_context(
        self,
        origin: str,
        destination: str,
        departure_date: date,
        cabin_class: str = "economy",
        current_price: float | None = None,
        *,
        company_id: uuid.UUID | None = None,
    ) -> PriceContextDict | None:
        if not flight_api_client.supports_price_history():
            return None

        origin, destination, cabin = origin.upper(), destination.upper(), cabin_class.lower()
        date_iso = departure_date.isoformat()
        # Currency does not vary historical context shape here; key on a fixed
        # value so the cache is shared across request currencies.
        cached = await flight_cache.get_price_context(
            company_id, origin, destination, date_iso, cabin,
        )
        if cached is not None:
            return cached

        key = flight_cache.price_context_key(company_id, origin, destination, date_iso, cabin)

        async def _upstream():
            return await flight_api_client.get_price_history(
                origin, destination, departure_date, cabin_class,
            )

        try:
            result = await self._gated_upstream(
                key, company_id, settings.flightapi_credits_per_month_search, _upstream
            )
        except CreditBudgetExceeded:
            logger.warning("flightapi credit budget exceeded (ctx) company=%s", company_id)
            return None

        if result is not None:
            await flight_cache.set_price_context(
                company_id, origin, destination, date_iso, cabin, result,
            )
        return result


flight_api_provider = FlightAPIProvider()
