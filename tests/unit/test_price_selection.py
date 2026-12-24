"""Catalog selection uses measured values independently of insertion order."""

import sqlite3
from contextlib import closing
from itertools import permutations
from unittest.mock import Mock

import pytest

from app.config import settings
from app.monitoring import pricing


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    path = tmp_path / "catalog.db"
    monkeypatch.setattr(settings, "database_url", f"sqlite+aiosqlite:///{path}")
    fallback = Mock(return_value=(7.0, 9.0))
    monkeypatch.setattr(pricing.litellm, "cost_per_token", fallback)
    with closing(sqlite3.connect(path)) as db:
        db.execute(
            "CREATE TABLE model_pricing_catalog (model_key, input_cost_per_token, "
            "output_cost_per_token, max_output_tokens)"
        )

        def replace(rows):
            db.execute("DELETE FROM model_pricing_catalog")
            db.executemany("INSERT INTO model_pricing_catalog VALUES (?, ?, ?, ?)", rows)
            db.commit()
            pricing.invalidate_catalog_cache()
            fallback.reset_mock()
            return fallback

        try:
            yield replace
        finally:
            pricing.invalidate_catalog_cache()


@pytest.mark.parametrize("name", ["model", "vendor/model"])
@pytest.mark.parametrize("request_model", ["model", "vendor/model"])
@pytest.mark.parametrize("zero", [0, "0.0"])
def test_valid_zero_price_is_authoritative(catalog, name, request_model, zero):
    fallback = catalog([(name, zero, zero, 100)])
    assert pricing.estimate_cost_split(request_model, 5, 10) == (0.0, 0.0)
    assert pricing.estimate_cost(request_model, 5, 10) == 0.0
    assert pricing.max_output_tokens_for(request_model) == 100
    fallback.assert_not_called()


@pytest.mark.parametrize("invalid", [None, -1, "unknown", "Infinity", "NaN"])
def test_invalid_price_keeps_valid_limit(catalog, invalid):
    fallback = catalog([("model", 0, invalid, 100)])
    assert pricing.estimate_cost_split("model", 5, 10) == (7.0, 9.0)
    fallback.assert_called_once()
    assert pricing.max_output_tokens_for("model") == 100


@pytest.mark.parametrize("price_conflict", [False, True])
@pytest.mark.parametrize("limit_conflict", [False, True])
def test_alias_order_never_decides_price_or_limit(catalog, price_conflict, limit_conflict):
    rows = [
        ("alpha/model", 0.25, 0.5, 90),
        ("beta/model", 0.25, 0 if price_conflict else 0.5, 180 if limit_conflict else 90),
        ("region/vendor/model", 0.25, 0.5, 90),
    ]
    for order in permutations(rows):
        fallback = catalog(order)
        expected = (7.0, 9.0) if price_conflict else (1.0, 1.0)
        assert pricing.estimate_cost_split("model", 4, 2) == expected
        assert pricing.max_output_tokens_for("model") == (None if limit_conflict else 90)
        assert pricing.estimate_cost("alpha/model", 4, 2) == 2.0
        assert pricing.max_output_tokens_for("vendor/model") == 90
        assert fallback.call_count == int(price_conflict)


def test_exact_entry_overrides_conflicts_and_survives_refresh(catalog):
    aliases = [("alpha/model", 0.25, 0.5, 90), ("beta/model", 0.75, 0.25, 100)]
    for _ in range(2):
        catalog(aliases)
        assert pricing.estimate_cost("model", 4, 2) == 16.0
        assert pricing.max_output_tokens_for("model") is None
        fallback = catalog([*aliases, ("model", 0, 0, 0)])
        assert pricing.estimate_cost("model", 4, 2) == 0.0
        assert pricing.max_output_tokens_for("model") == 0
        fallback.assert_not_called()


def test_adding_and_removing_a_prefix_must_agree(catalog):
    for vendor_rate in (0.1, 0.5):
        catalog([("model", 0.5, 0, 50), ("region/vendor/model", vendor_rate, 0, 65)])
        assert pricing.estimate_cost("vendor/model", 4, 2) == (2.0 if vendor_rate == 0.5 else 16.0)
        assert pricing.max_output_tokens_for("vendor/model") is None
        assert pricing.max_output_tokens_for("model") == 50


def test_different_provider_does_not_match_qualified_name(catalog):
    fallback = catalog([("alpha/model", 0, 0, 30)])
    assert pricing.estimate_cost("beta/model", 1, 2) == 16.0
    assert pricing.max_output_tokens_for("beta/model") is None
    fallback.assert_called_once()
