"""Search orchestrator — coordinates full flight search for a trip leg."""

import asyncio
import logging
import time
import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.data.currency import get_currency_for_airport
from app.models.search_log import FlightOption, SearchLog
from app.models.trip import Trip, TripLeg
from app.services.airport_service import airport_service
from app.services.flight_cache import flight_cache
from app.services.flight_credit_monitor import credit_monitor
from app.services.scoring_engine import Weights, score_flights, slider_to_weights

logger = logging.getLogger(__name__)


# Provider provenance — surfaced so the UI and savings reports can be honest
# about whether prices are live/bookable or historical estimates. `is_live`
# flags providers that return real, currently-bookable fares.
_PROVIDER_PROVENANCE: dict[str, tuple[str, bool]] = {
    "db1b": ("db1b_historical", False),
    "amadeus": ("amadeus", True),
    "flightapi": ("flightapi_live", True),
    "composite": ("composite_db1b_amadeus", False),
}


def _provider_provenance() -> tuple[str, bool]:
    """Return (label, is_live) for the configured flight data provider."""
    from app.config import settings
    name = getattr(settings, "flight_data_provider", "db1b")
    return _PROVIDER_PROVENANCE.get(name, (name, False))


class SearchOrchestrator:
    """Coordinates search across dates, airports, and providers."""

    async def search_leg(
        self,
        db: AsyncSession,
        leg: TripLeg,
        weights: Weights | None = None,
        include_nearby: bool = True,
        user_preferences: dict | None = None,
        *,
        company_id: uuid.UUID | None = None,
    ) -> dict:
        """
        Execute full search for a trip leg.

        Returns dict with: search_id, price_calendar, recommendation,
        alternatives, all_options, metadata.
        """
        start_time = time.monotonic()

        if weights is None:
            weights = Weights()

        # 1. Resolve airport combos
        origin_airports = [leg.origin_airport]
        dest_airports = [leg.destination_airport]

        if include_nearby:
            nearby_origins = await airport_service.get_nearby_airports(db, leg.origin_airport)
            nearby_dests = await airport_service.get_nearby_airports(db, leg.destination_airport)
            origin_airports.extend(a["iata"] for a in nearby_origins)
            dest_airports.extend(a["iata"] for a in nearby_dests)

        # 2. Build date ranges
        # Primary pair always searches ±7 days (for matrix display)
        # Nearby pairs only search ±flexibility_days (to limit query volume)
        flex = min(leg.flexibility_days, 7)
        primary_dates = [
            leg.preferred_date + timedelta(days=d)
            for d in range(-7, 8)
        ]
        flex_dates = [
            leg.preferred_date + timedelta(days=d)
            for d in range(-flex, flex + 1)
        ]

        # 3. Group dates by route pair for batch queries
        all_flights: list[dict] = []

        primary_key = (leg.origin_airport, leg.destination_airport)
        route_pairs: dict[tuple[str, str], list[tuple[date, bool, bool]]] = {}
        for orig in origin_airports:
            for dest in dest_airports:
                if orig == dest:
                    continue
                is_primary_pair = (orig, dest) == primary_key
                search_dates = primary_dates if is_primary_pair else flex_dates
                route_pairs[(orig, dest)] = [
                    (d, not is_primary_pair, d != leg.preferred_date)
                    for d in search_dates
                ]

        # Provider provenance drives both the fan-out budget and the live/historical
        # labels surfaced to the UI.
        data_source, is_live_pricing = _provider_provenance()

        # Pre-flight credit health for live, tenant-scoped searches (alerts admins
        # on exhaustion; surfaces remaining/low/degraded into metadata).
        credit_status = await credit_monitor.assess(db, company_id, is_live=is_live_pricing)

        # Per-leg fan-out budget — cap how many live upstream calls one search can
        # trigger across nearby airports x dates. No-op for historical providers.
        route_pairs, fanout_info = self._apply_fanout_budget(
            route_pairs, primary_key,
            max_calls=settings.search_max_live_calls_per_leg,
            enabled=is_live_pricing,
        )

        # Derive search metadata from the (possibly pruned) plan.
        airports_searched: set[str] = set()
        search_tasks = []  # used for dates_searched metadata
        for (orig, dest), dates_info in route_pairs.items():
            airports_searched.add(orig)
            airports_searched.add(dest)
            for d, is_alt_ap, is_alt_dt in dates_info:
                search_tasks.append((orig, dest, d, leg.cabin_class, leg.passengers,
                                     is_alt_ap, is_alt_dt))

        # Request/cache currency is derived from the origin airport — consistent
        # with how policy + savings pick their display currency.
        request_currency = get_currency_for_airport(leg.origin_airport)

        # Execute batch queries per route pair (1 SQL query per pair instead of 1 per date)
        pair_coros = [
            self._batch_search_pair(
                orig, dest, dates_info, leg.cabin_class, leg.passengers,
                company_id=company_id, currency=request_currency,
                is_live=is_live_pricing,
            )
            for (orig, dest), dates_info in route_pairs.items()
        ]
        pair_results = await asyncio.gather(*pair_coros, return_exceptions=True)
        pair_keys = list(route_pairs.keys())
        warnings = []
        for idx, result in enumerate(pair_results):
            if isinstance(result, Exception):
                pair_key = pair_keys[idx]
                is_primary = (pair_key[0] == leg.origin_airport and pair_key[1] == leg.destination_airport)
                msg = f"{'Primary' if is_primary else 'Alternate'} pair {pair_key[0]}->{pair_key[1]} failed: {result}"
                if is_primary:
                    logger.error(msg)
                else:
                    logger.warning(msg)
                warnings.append(msg)
            else:
                all_flights.extend(result)

        # 4. Deduplicate flights (same flight_number + departure_time)
        seen = set()
        unique_flights = []
        for f in all_flights:
            key = (f.get("flight_numbers", ""), f.get("departure_time", ""))
            if key not in seen:
                seen.add(key)
                unique_flights.append(f)
        all_flights = unique_flights

        # 4b. Tag each flight with within_flexibility
        for f in all_flights:
            dep_str = f.get("departure_time", "")
            if dep_str:
                try:
                    dep_date = date.fromisoformat(dep_str.split("T")[0])
                    f["within_flexibility"] = abs((dep_date - leg.preferred_date).days) <= flex
                except (ValueError, TypeError):
                    f["within_flexibility"] = False
            else:
                f["within_flexibility"] = False

        # 5. Score all flights
        scored_flights = score_flights(all_flights, weights)

        # 5b. Tag layover quality on all flights
        from app.services.db1b_client import is_valid_layover
        for f in scored_flights:
            f["valid_layover"] = is_valid_layover(f)

        # 6. Apply user preference filters & boosts
        if user_preferences:
            max_stops = user_preferences.get("max_stops")
            max_layover = user_preferences.get("max_layover_minutes")
            prefer_nonstop = user_preferences.get("prefer_nonstop", False)

            if max_stops is not None or max_layover is not None:
                filtered = []
                for f in scored_flights:
                    if max_stops is not None and f.get("stops", 0) > max_stops:
                        continue
                    if max_layover is not None and f.get("layover_minutes", 0) > max_layover:
                        continue
                    filtered.append(f)
                # Only apply filter if it doesn't eliminate everything
                if filtered:
                    scored_flights = filtered

            if prefer_nonstop:
                for f in scored_flights:
                    if f.get("stops", 0) == 0:
                        f["score"] = f.get("score", 50) + 10
                scored_flights.sort(key=lambda x: x.get("score", 0), reverse=True)

            # Boost flights from preferred alliances
            preferred_alliances = user_preferences.get("preferred_alliances", [])
            if preferred_alliances:
                from app.data.airline_tiers import get_alliance
                for f in scored_flights:
                    airline_alliance = get_alliance(f.get("airline_code", ""))
                    if airline_alliance and airline_alliance in preferred_alliances:
                        f["score"] = f.get("score", 50) + 5
                scored_flights.sort(key=lambda x: x.get("score", 0), reverse=True)

        # 7. Build price calendar
        price_calendar = self._build_price_calendar(
            all_flights, leg.preferred_date
        )

        # 8. Group alternatives
        alternatives = self._group_alternatives(
            scored_flights, leg.origin_airport, leg.destination_airport, leg.preferred_date
        )

        # 9. Include ALL flights in response (no filtering by date/airport)
        # Need enough to cover all airline×date combos for the price matrix
        all_options = scored_flights[:500]

        recommendation = None
        if scored_flights:
            best = scored_flights[0]
            recommendation = {
                **best,
                "reason": self._generate_reason(best, scored_flights, leg),
            }

        # 9b. Select anchor flight (budget envelope) for business/first class searches
        anchor = None
        if leg.cabin_class in ("business", "first"):
            from app.services.anchor_selector import select_anchor_flight
            anchor = select_anchor_flight(scored_flights, cabin_class=leg.cabin_class)

        # Collect all unique flights for DB persistence
        response_flights: list[dict] = []
        seen_ids = set()
        for f in all_options:
            key = id(f)
            if key not in seen_ids:
                seen_ids.add(key)
                response_flights.append(f)
        if recommendation:
            key = id(recommendation)
            if key not in seen_ids:
                seen_ids.add(key)
                response_flights.append(recommendation)

        # 10. Save response flights to database (assigns real DB IDs)
        search_log = await self._save_search_log(
            db, leg, response_flights, start_time,
            total_results_count=len(all_flights),
        )

        # Ensure all flights have IDs (fallback if DB save failed)
        for f in response_flights:
            if not f.get("id"):
                f["id"] = str(uuid.uuid4())

        elapsed_ms = int((time.monotonic() - start_time) * 1000)

        # All dates that were actually searched
        all_searched_dates = sorted(set(
            d.isoformat() for _, _, d, *_ in search_tasks
        ))

        result = {
            "search_id": str(search_log.id) if search_log else str(uuid.uuid4()),
            "leg": {
                "origin": leg.origin_airport,
                "destination": leg.destination_airport,
                "preferred_date": leg.preferred_date.isoformat(),
            },
            "price_calendar": price_calendar,
            "recommendation": recommendation,
            "alternatives": alternatives,
            "all_options": all_options,
            "metadata": {
                "total_options_found": len(all_flights),
                "airports_searched": sorted(airports_searched),
                "dates_searched": all_searched_dates,
                "cached": False,
                "search_time_ms": elapsed_ms,
                "data_source": data_source,
                "is_live_pricing": is_live_pricing,
                "fanout": fanout_info,
                **credit_status.as_metadata(),
            },
        }
        if anchor:
            result["anchor"] = anchor
        return result

    async def rescore_leg(
        self,
        db: AsyncSession,
        leg: TripLeg,
        weights: Weights,
    ) -> dict:
        """Rescore existing search results with new weights."""
        # Get the most recent search log for this leg
        result = await db.execute(
            select(SearchLog)
            .where(SearchLog.trip_leg_id == leg.id)
            .order_by(SearchLog.searched_at.desc())
            .limit(1)
        )
        search_log = result.scalar_one_or_none()

        if not search_log:
            return {"recommendation": None, "rescored_options": []}

        # Fetch all flight options for this search
        result = await db.execute(
            select(FlightOption).where(FlightOption.search_log_id == search_log.id)
        )
        options = result.scalars().all()

        flights = [
            {
                "id": str(opt.id),
                "airline_code": opt.airline_code,
                "airline_name": opt.airline_name,
                "flight_numbers": opt.flight_numbers,
                "origin_airport": opt.origin_airport,
                "destination_airport": opt.destination_airport,
                "departure_time": opt.departure_time.isoformat() if opt.departure_time else "",
                "arrival_time": opt.arrival_time.isoformat() if opt.arrival_time else "",
                "duration_minutes": opt.duration_minutes,
                "stops": opt.stops,
                "stop_airports": opt.stop_airports,
                "price": float(opt.price),
                "currency": opt.currency,
                "cabin_class": opt.cabin_class,
                "seats_remaining": opt.seats_remaining,
                "is_alternate_airport": opt.is_alternate_airport,
                "is_alternate_date": opt.is_alternate_date,
            }
            for opt in options
        ]

        rescored = score_flights(flights, weights)

        recommendation = None
        if rescored:
            best = rescored[0]
            recommendation = {
                **best,
                "reason": self._generate_reason(best, rescored, leg),
            }

        return {
            "recommendation": recommendation,
            "rescored_options": rescored[:50],
        }

    async def get_options_for_date(
        self,
        db: AsyncSession,
        leg: TripLeg,
        target_date: date,
        sort_by: str = "price",
    ) -> list[dict]:
        """Get flight options for a specific date from the most recent search."""
        result = await db.execute(
            select(SearchLog)
            .where(SearchLog.trip_leg_id == leg.id)
            .order_by(SearchLog.searched_at.desc())
            .limit(1)
        )
        search_log = result.scalar_one_or_none()

        if not search_log:
            return []

        result = await db.execute(
            select(FlightOption).where(FlightOption.search_log_id == search_log.id)
        )
        options = result.scalars().all()

        # Filter to target date
        filtered = []
        for opt in options:
            if opt.departure_time and opt.departure_time.date() == target_date:
                filtered.append({
                    "id": str(opt.id),
                    "airline_code": opt.airline_code,
                    "airline_name": opt.airline_name,
                    "flight_numbers": opt.flight_numbers,
                    "origin_airport": opt.origin_airport,
                    "destination_airport": opt.destination_airport,
                    "departure_time": opt.departure_time.isoformat(),
                    "arrival_time": opt.arrival_time.isoformat() if opt.arrival_time else "",
                    "duration_minutes": opt.duration_minutes,
                    "stops": opt.stops,
                    "stop_airports": opt.stop_airports,
                    "price": float(opt.price),
                    "currency": opt.currency,
                    "cabin_class": opt.cabin_class,
                    "seats_remaining": opt.seats_remaining,
                    "is_alternate_airport": opt.is_alternate_airport,
                    "is_alternate_date": opt.is_alternate_date,
                })

        sort_key = {"price": "price", "duration": "duration_minutes", "departure": "departure_time"}
        key = sort_key.get(sort_by, "price")
        filtered.sort(key=lambda f: f.get(key, 0))

        return filtered

    # --- Private helpers ---

    @staticmethod
    def _apply_fanout_budget(
        route_pairs: dict[tuple[str, str], list],
        primary_key: tuple[str, str],
        *,
        max_calls: int,
        enabled: bool,
    ) -> tuple[dict[tuple[str, str], list], dict]:
        """Cap the number of live upstream calls a single leg search may trigger.

        For live providers (one upstream call per date per route pair), a broad
        nearby-airport x date search can balloon into hundreds of billed calls.
        This keeps the primary route pair in full and greedily retains nearby
        pairs until the budget is reached, dropping the rest. No-op when
        `enabled` is False (historical providers cost one SQL per pair).
        """
        estimated = sum(len(v) for v in route_pairs.values())

        if not enabled or estimated <= max_calls:
            return route_pairs, {
                "trimmed": False,
                "live_calls_estimated": estimated if enabled else 0,
            }

        pruned: dict[tuple[str, str], list] = {}
        running = 0
        if primary_key in route_pairs:
            pruned[primary_key] = route_pairs[primary_key]
            running = len(route_pairs[primary_key])

        dropped = 0
        for key, dates in route_pairs.items():
            if key == primary_key:
                continue
            if running + len(dates) <= max_calls:
                pruned[key] = dates
                running += len(dates)
            else:
                dropped += 1

        return pruned, {
            "trimmed": True,
            "live_calls_estimated": running,
            "live_calls_unbudgeted": estimated,
            "pairs_dropped": dropped,
            "max_calls_per_leg": max_calls,
        }

    @staticmethod
    def _parse_iso(s: str) -> datetime | None:
        """Parse ISO datetime string to datetime object."""
        if not s:
            return None
        try:
            return datetime.fromisoformat(s)
        except (ValueError, TypeError):
            return None

    async def _batch_search_pair(
        self,
        origin: str,
        destination: str,
        dates_info: list[tuple[date, bool, bool]],
        cabin_class: str,
        passengers: int,
        *,
        company_id: uuid.UUID | None = None,
        currency: str = "USD",
        is_live: bool = False,
    ) -> list[dict]:
        """Search all dates for a single route pair.

        Live providers own their own cache (with stale-while-revalidate), credit
        gate, and coalescing, so for them we delegate the whole date span and do
        no orchestrator-level caching — keeping a single cache layer. Historical
        providers (DB1B) have no provider cache, so the orchestrator caches each
        date in the tenant-aware flight_cache keyed by company + pax + currency.
        """
        if is_live:
            return await self._search_pair_live(
                origin, destination, dates_info, cabin_class,
                passengers=passengers, currency=currency, company_id=company_id,
            )

        # Historical path: orchestrator-managed cache (no SWR — DB1B is stable).
        cached_flights: list[dict] = []
        uncached_dates: list[tuple[date, bool, bool]] = []

        for d, is_alt_ap, is_alt_dt in dates_info:
            date_str = d.isoformat()
            cached = await flight_cache.get_flights(
                company_id, origin, destination, date_str, cabin_class,
                passengers=passengers, currency=currency,
            )
            if cached is not None:
                for f in cached:
                    f["is_alternate_airport"] = is_alt_ap
                    f["is_alternate_date"] = is_alt_dt
                cached_flights.extend(cached)
            else:
                uncached_dates.append((d, is_alt_ap, is_alt_dt))

        if not uncached_dates:
            return cached_flights

        # Batch query for all uncached dates (one SQL query for DB1B)
        batch_results: dict[str, list[dict]] = {}
        try:
            from app.services.flight_provider import flight_provider
            batch_results = await flight_provider.search_flights_date_range(
                origin, destination,
                min(d for d, _, _ in uncached_dates),
                max(d for d, _, _ in uncached_dates),
                cabin_class,
                passengers=passengers, currency=currency,
                company_id=company_id,
            )
        except Exception as e:
            logger.warning(f"Flight provider batch search failed for {origin}-{destination}: {e}")

        flights: list[dict] = list(cached_flights)

        # Process each uncached date from provider results
        for d, is_alt_ap, is_alt_dt in uncached_dates:
            date_str = d.isoformat()
            date_flights = batch_results.get(date_str, [])

            if date_flights:
                for f in date_flights:
                    f["is_alternate_airport"] = is_alt_ap
                    f["is_alternate_date"] = is_alt_dt
                flights.extend(date_flights)
                await flight_cache.set_flights(
                    company_id, origin, destination, date_str, cabin_class, date_flights,
                    passengers=passengers, currency=currency,
                )
            else:
                # No data for this date — negative-cache to avoid re-querying
                # (and, on live providers, re-paying for) a dead route/date.
                await flight_cache.set_flights(
                    company_id, origin, destination, date_str, cabin_class, [],
                    passengers=passengers, currency=currency,
                )

        return flights

    async def _search_pair_live(
        self,
        origin: str,
        destination: str,
        dates_info: list[tuple[date, bool, bool]],
        cabin_class: str,
        *,
        passengers: int,
        currency: str,
        company_id: uuid.UUID | None,
    ) -> list[dict]:
        """Delegate a route pair to a live provider (owns cache/SWR/gating)."""
        from app.services.flight_provider import flight_provider

        batch_results: dict[str, list[dict]] = {}
        try:
            batch_results = await flight_provider.search_flights_date_range(
                origin, destination,
                min(d for d, _, _ in dates_info),
                max(d for d, _, _ in dates_info),
                cabin_class,
                passengers=passengers, currency=currency,
                company_id=company_id,
            )
        except Exception as e:
            logger.warning(f"Live provider search failed for {origin}-{destination}: {e}")

        flights: list[dict] = []
        for d, is_alt_ap, is_alt_dt in dates_info:
            for f in batch_results.get(d.isoformat(), []):
                f["is_alternate_airport"] = is_alt_ap
                f["is_alternate_date"] = is_alt_dt
                flights.append(f)
        return flights

    @staticmethod
    def _build_price_calendar(flights: list[dict], preferred_date: date) -> dict:
        """Build price calendar from all search results."""
        by_date: dict[str, list[dict]] = defaultdict(list)

        for f in flights:
            dep_time = f.get("departure_time", "")
            if not dep_time:
                continue
            try:
                d = dep_time.split("T")[0] if "T" in dep_time else dep_time
                by_date[d].append(f)
            except (ValueError, KeyError):
                continue

        dates_data = {}
        cheapest_date = None
        cheapest_price = float("inf")

        for d, day_flights in sorted(by_date.items()):
            prices = [f["price"] for f in day_flights]
            min_p = min(prices)
            has_direct = any(f.get("stops", 1) == 0 for f in day_flights)
            dates_data[d] = {
                "min_price": round(min_p, 2),
                "max_price": round(max(prices), 2),
                "option_count": len(prices),
                "has_direct": has_direct,
            }
            if min_p < cheapest_price:
                cheapest_price = min_p
                cheapest_date = d

        # Compute preferred date rank and savings
        preferred_str = preferred_date.isoformat()
        preferred_price = dates_data.get(preferred_str, {}).get("min_price", 0)
        savings = round(preferred_price - cheapest_price, 2) if preferred_price and cheapest_price < float("inf") else 0

        # Rank preferred date
        sorted_prices = sorted(dates_data.items(), key=lambda x: x[1]["min_price"])
        rank = 1
        for i, (d, _) in enumerate(sorted_prices):
            if d == preferred_str:
                rank = i + 1
                break

        return {
            "dates": dates_data,
            "cheapest_date": cheapest_date,
            "preferred_date_rank": rank,
            "savings_if_flexible": savings,
        }

    async def fetch_month_prices(
        self,
        origin: str,
        destination: str,
        year: int,
        month: int,
        cabin_class: str,
        existing_dates: dict | None = None,
        *,
        passengers: int = 1,
        company_id: uuid.UUID | None = None,
    ) -> dict:
        """Fetch cheapest prices for every day in a month from the provider."""
        request_currency = get_currency_for_airport(origin)

        # Check month calendar cache (tenant-aware, keyed by pax + currency)
        cached = await flight_cache.get_month_calendar(
            company_id, origin, destination, year, month, cabin_class,
            passengers=passengers, currency=request_currency,
        )
        if cached:
            return cached

        # Start with existing search data (real data with stop info)
        dates_data: dict[str, dict] = {}
        if existing_dates:
            dates_data.update(existing_dates)

        # Historical month prices from configured provider
        provider_ok = False
        try:
            from app.services.flight_provider import flight_provider
            provider_data = await flight_provider.search_month_prices(
                origin=origin,
                destination=destination,
                year=year,
                month=month,
                cabin_class=cabin_class,
                passengers=passengers,
                currency=request_currency,
                company_id=company_id,
            )
            for d, entry in provider_data.items():
                # Never overwrite prices from the initial flight search —
                # those are authoritative (same flights user sees in listing)
                if d not in dates_data:
                    dates_data[d] = entry
            if provider_data:
                provider_ok = True
        except Exception as e:
            logger.warning(f"Month prices failed for {origin}-{destination}: {e}")

        # Compute month stats
        all_prices = [v["min_price"] for v in dates_data.values() if v.get("min_price", 0) > 0]
        month_stats = {
            "cheapest_price": min(all_prices) if all_prices else 0,
            "cheapest_date": min(dates_data, key=lambda d: dates_data[d].get("min_price", float("inf"))) if dates_data else None,
            "avg_price": round(sum(all_prices) / len(all_prices), 2) if all_prices else 0,
            "dates_with_flights": len([p for p in all_prices if p > 0]),
            "dates_with_direct": len([d for d, v in dates_data.items() if v.get("has_direct")]),
        }

        result = {"dates": dates_data, "month_stats": month_stats}

        # Cache the month calendar (tenant-aware, keyed by pax + currency)
        await flight_cache.set_month_calendar(
            company_id, origin, destination, year, month, cabin_class, result,
            passengers=passengers, currency=request_currency,
        )

        return result

    @staticmethod
    def _group_alternatives(
        scored_flights: list[dict],
        primary_origin: str,
        primary_dest: str,
        preferred_date: date,
    ) -> dict:
        """Group flights into cheaper_dates, same_airline_cheaper, alternate_airports, different_routing."""
        preferred_str = preferred_date.isoformat()

        cheaper_dates = []
        alternate_airports = []
        different_routing = []

        for f in scored_flights:
            dep_date = f.get("departure_time", "").split("T")[0] if f.get("departure_time") else ""
            is_alt_airport = f.get("is_alternate_airport", False)
            is_alt_date = f.get("is_alternate_date", False)
            has_stops = f.get("stops", 0) > 0

            if is_alt_date and not is_alt_airport and dep_date != preferred_str:
                cheaper_dates.append(f)
            elif is_alt_airport:
                alternate_airports.append(f)
            elif has_stops and not is_alt_airport and not is_alt_date:
                different_routing.append(f)

        # Same-airline cheaper date: for each airline, find flights on other
        # dates that are cheaper than that airline's preferred-date price.
        preferred_by_airline: dict[str, dict] = {}
        for f in scored_flights:
            dep_date = f.get("departure_time", "").split("T")[0] if f.get("departure_time") else ""
            if dep_date != preferred_str:
                continue
            if f.get("is_alternate_airport"):
                continue
            airline = f.get("airline_code", "")
            if airline not in preferred_by_airline or f["price"] < preferred_by_airline[airline]["price"]:
                preferred_by_airline[airline] = f

        same_airline_cheaper = []
        for f in scored_flights:
            dep_date = f.get("departure_time", "").split("T")[0] if f.get("departure_time") else ""
            if dep_date == preferred_str:
                continue
            if f.get("is_alternate_airport"):
                continue
            airline = f.get("airline_code", "")
            pref_flight = preferred_by_airline.get(airline)
            if not pref_flight:
                continue
            savings = round(pref_flight["price"] - f["price"], 2)
            if savings > 0:
                f["savings_vs_preferred"] = savings
                f["preferred_date_price"] = pref_flight["price"]
                same_airline_cheaper.append(f)

        same_airline_cheaper.sort(key=lambda x: x.get("savings_vs_preferred", 0), reverse=True)

        return {
            "same_airline_cheaper": same_airline_cheaper[:10],
            "cheaper_dates": cheaper_dates[:10],
            "alternate_airports": alternate_airports[:10],
            "different_routing": different_routing[:10],
        }

    @staticmethod
    def _generate_reason(best: dict, all_flights: list[dict], leg: TripLeg) -> str:
        """Generate a human-readable reason for the recommendation."""
        parts = []

        prices = [f["price"] for f in all_flights]
        if best["price"] <= min(prices) * 1.05:
            parts.append("lowest price available")
        elif best["price"] <= sorted(prices)[len(prices) // 4]:
            parts.append("in the bottom 25% by price")

        if best["stops"] == 0:
            parts.append("non-stop flight")
        elif best["stops"] == 1:
            parts.append("1 stop")

        durations = [f["duration_minutes"] for f in all_flights]
        if best["duration_minutes"] <= min(durations) * 1.1:
            parts.append("shortest travel time")

        if best.get("is_alternate_date"):
            parts.append("flexible date option")
        if best.get("is_alternate_airport"):
            parts.append(f"via {best['origin_airport']}→{best['destination_airport']}")

        if not parts:
            parts.append("best overall score for your preferences")

        return "Recommended: " + ", ".join(parts) + "."

    async def _save_search_log(
        self,
        db: AsyncSession,
        leg: TripLeg,
        flights: list[dict],
        start_time: float,
        total_results_count: int | None = None,
    ) -> SearchLog | None:
        """Persist search results to database."""
        option_flight_pairs = []
        try:
            elapsed_ms = int((time.monotonic() - start_time) * 1000)
            prices = [f["price"] for f in flights] if flights else [0]

            provider, _is_live = _provider_provenance()

            search_log = SearchLog(
                trip_leg_id=leg.id,
                api_provider=provider,
                search_params={
                    "origin": leg.origin_airport,
                    "destination": leg.destination_airport,
                    "date": leg.preferred_date.isoformat(),
                    "cabin": leg.cabin_class,
                    "flexibility": leg.flexibility_days,
                },
                results_count=total_results_count or len(flights),
                cheapest_price=Decimal(str(min(prices))) if prices else None,
                most_expensive_price=Decimal(str(max(prices))) if prices else None,
                cached=False,
                response_time_ms=elapsed_ms,
            )
            db.add(search_log)
            await db.flush()

            # Save flight options in bulk and map DB IDs back
            for f in flights:
                dep_time = self._parse_iso(f.get("departure_time", ""))
                arr_time = self._parse_iso(f.get("arrival_time", ""))

                if not dep_time or not arr_time:
                    continue

                option = FlightOption(
                    search_log_id=search_log.id,
                    airline_code=f.get("airline_code", ""),
                    airline_name=f.get("airline_name", ""),
                    flight_numbers=f.get("flight_numbers", ""),
                    origin_airport=f.get("origin_airport", ""),
                    destination_airport=f.get("destination_airport", ""),
                    departure_time=dep_time,
                    arrival_time=arr_time,
                    duration_minutes=f.get("duration_minutes", 0),
                    stops=f.get("stops", 0),
                    stop_airports=f.get("stop_airports"),
                    price=Decimal(str(f.get("price", 0))),
                    currency=f.get("currency", "CAD"),
                    cabin_class=f.get("cabin_class"),
                    seats_remaining=f.get("seats_remaining"),
                    is_alternate_airport=f.get("is_alternate_airport", False),
                    is_alternate_date=f.get("is_alternate_date", False),
                    raw_response=f.get("raw_response"),
                )
                db.add(option)
                option_flight_pairs.append((option, f))

            # Single flush for all options (instead of per-flight)
            await db.flush()

            # Map persisted DB IDs back to flight dicts
            for option, f in option_flight_pairs:
                f["id"] = str(option.id)

            await db.commit()
            return search_log
        except Exception as e:
            logger.error(f"Failed to save search log: {e}", exc_info=True)
            await db.rollback()
            # Clear IDs mapped during flush so UUID fallback in search_leg() kicks in
            for _option, f in option_flight_pairs:
                f.pop("id", None)
            return None


search_orchestrator = SearchOrchestrator()
