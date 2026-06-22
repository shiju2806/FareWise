"""Provenance tests — the search layer must report which provider produced the
results and whether the prices are live/bookable or historical estimates, so
the UI and savings reports can be honest with managers."""

import pytest

from app.config import settings
from app.services.search_orchestrator import _provider_provenance


@pytest.mark.parametrize(
    "provider,expected_label,expected_live",
    [
        ("db1b", "db1b_historical", False),
        ("flightapi", "flightapi_live", True),
        ("amadeus", "amadeus", True),
        ("composite", "composite_db1b_amadeus", False),
    ],
)
def test_provider_provenance_labels(monkeypatch, provider, expected_label, expected_live):
    monkeypatch.setattr(settings, "flight_data_provider", provider, raising=False)
    label, is_live = _provider_provenance()
    assert label == expected_label
    assert is_live is expected_live


def test_unknown_provider_defaults_to_not_live(monkeypatch):
    monkeypatch.setattr(settings, "flight_data_provider", "mystery", raising=False)
    label, is_live = _provider_provenance()
    assert label == "mystery"
    assert is_live is False
