from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # Database
    database_url: str = "postgresql+asyncpg://farewise:farewise@localhost:5432/farewise"

    # Redis
    redis_url: str = "redis://localhost:6379/0"

    # Auth
    secret_key: str = "change-me-in-production"
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 1440  # 24 hours

    # Amadeus
    amadeus_client_id: str = ""
    amadeus_client_secret: str = ""
    amadeus_base_url: str = "https://test.api.amadeus.com"

    # Anthropic
    anthropic_api_key: str = ""

    # OpenAI
    openai_api_key: str = ""

    # PredictHQ — Event Intelligence
    predicthq_access_token: str = ""
    predicthq_base_url: str = "https://api.predicthq.com/v1"
    event_cache_ttl_hours: int = 24
    event_min_rank: int = 40
    event_search_radius_km: int = 30

    # Price Watches
    price_watch_check_interval_hours: int = 6

    # Hotel Search
    hotel_search_cache_ttl: int = 1800

    # Analytics
    analytics_snapshot_enabled: bool = True
    leaderboard_min_trips: int = 1
    gamification_enabled: bool = True

    # Price Intelligence
    price_intelligence_enabled: bool = True

    # Flight Data Provider ("db1b" | "amadeus" | "composite" | "flightapi")
    flight_data_provider: str = "db1b"

    # FlightAPI.io — live fares (Lite plan: 30k credits/mo, 5 concurrent)
    flightapi_api_key: str = ""
    flightapi_base_url: str = "https://api.flightapi.io"
    flightapi_concurrency_limit: int = 5
    flightapi_default_credit_budget: int = 30000
    flightapi_credits_per_search: int = 1
    # Month-calendar / price-history endpoints typically scan many dates and so
    # bill more credits than a single-date search.
    flightapi_credits_per_month_search: int = 5
    flightapi_request_timeout: int = 20
    # Per-leg fan-out cap for LIVE providers: the maximum number of upstream
    # price calls a single leg search may trigger across nearby airports x
    # dates. Prevents one broad search from draining the monthly budget.
    # Ignored for historical providers (DB1B = one SQL per route pair).
    search_max_live_calls_per_leg: int = 60
    # Warn (in response metadata) when a tenant's remaining monthly credits
    # fall at or below this level.
    flightapi_low_credit_threshold: int = 500

    # DB1B Historical Data (MVP primary flight data source)
    db1b_enabled: bool = True
    db1b_database_url: str = "postgresql://farewise:farewise@localhost:5432/farewise"
    db1b_pool_min: int = 2
    db1b_pool_max: int = 10
    db1b_pool_timeout: int = 30
    db1b_command_timeout: int = 15

    # Scheduler
    scheduler_enabled: bool = True

    # CORS
    cors_origins: str = "http://localhost:5173"

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",")]

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8", "extra": "ignore"}


settings = Settings()
