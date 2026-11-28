"""Tests for the week-ahead price forecast — pure Python, no HA mocking needed.

The behaviour that matters most here is not accuracy but *safety*: the module
ships to installs in markets where its weather model is known to be worthless
(hydro- and nuclear-set price formation), so the tests below pin the guard that
keeps it from making those installs worse, alongside the arithmetic.
"""
from __future__ import annotations

import random
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.sun_sale.contract.models import (
    PRICE_STAT_SOURCE_ACTUAL,
    PRICE_STAT_SOURCE_MODEL,
    DayClass,
    PriceCurveHistory,
    PriceDayRecord,
    PriceSeries,
    PriceSlot,
    WeatherDaily,
    WeatherForecastData,
)
from custom_components.sun_sale.pipeline import price_forecast as pf
from custom_components.sun_sale.pipeline.profitability import classify_day

_NOW = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
_TODAY = _NOW.date()
_RESOLUTION = timedelta(minutes=15)


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------


def _price_series(days: int = 2, peak: float = 0.25, base: float = 0.05) -> PriceSeries:
    """Build a settled series with an evening peak."""
    slots = []
    midnight = datetime.combine(_TODAY, datetime.min.time(), UTC)
    for i in range(days * 96):
        start = midnight + _RESOLUTION * i
        hour = start.hour
        spot = peak if 17 <= hour < 21 else base
        slots.append(PriceSlot(
            start=start, end=start + _RESOLUTION,
            buy_eur_kwh=spot + 0.1, sell_eur_kwh=spot - 0.025,
            spot_eur_kwh=spot, sources=("test",),
        ))
    return PriceSeries(slots=tuple(slots), resolution=_RESOLUTION, computed_at=_NOW)


def _curve_for(peak: float, trough: float) -> tuple[float, ...]:
    """Return a 24-hour curve with an evening peak and a midday trough."""
    return tuple(
        peak if 18 <= hour <= 20 else trough if 11 <= hour <= 14
        else (peak + trough) / 2
        for hour in range(24)
    )


def _history(n: int = 300, wind_effect: float = -0.004, seed: int = 7) -> PriceCurveHistory:
    """Build settled history in which wind genuinely depresses prices."""
    rng = random.Random(seed)
    records = []
    start = _TODAY - timedelta(days=n)
    for i in range(n):
        day = start + timedelta(days=i)
        wind = 10 + 20 * rng.random()
        cls = classify_day(day)
        base = 0.20 if cls is DayClass.WEEKDAY else 0.16
        peak3 = max(0.01, base + wind_effect * (wind - 20) + rng.gauss(0, 0.015))
        trough3 = max(0.0, 0.04 + wind_effect * 0.5 * (wind - 20) + rng.gauss(0, 0.006))
        records.append(PriceDayRecord(
            day=day,
            wind_speed_kmh=wind, temperature_c=15.0,
            curve=_curve_for(peak3, trough3),
            cloud_coverage_pct=40.0,
        ))
    history = PriceCurveHistory(records=tuple(records))
    return replace(history, shape_state=pf.train_shape_state(
        history, _LAT, _LON, UTC, None, None,
    ))


#: A site the solar geometry can be evaluated at.
_LAT, _LON = 54.9, 23.9


def _weather(wind: float = 20.0, days: int = 7) -> WeatherForecastData:
    """Build a flat daily weather forecast covering the horizon."""
    return WeatherForecastData(
        days=tuple(
            WeatherDaily(day=_TODAY + timedelta(days=n), wind_speed_kmh=wind, temperature_c=15.0)
            for n in range(days)
        ),
        source_entity="weather.test",
    )


# ---------------------------------------------------------------------------
# Day statistics
# ---------------------------------------------------------------------------


def test_day_price_stats_bands_and_ordering():
    """Peak/trough bands are means over the right slot counts, correctly ordered."""
    series = _price_series()
    day_slots = pf.slots_for_local_day(series.slots, _TODAY, UTC)
    stats = pf.day_price_stats(day_slots, 0.25)

    assert stats["peak_1h_eur_kwh"] == pytest.approx(0.25)
    assert stats["peak_4h_eur_kwh"] == pytest.approx(0.25)   # exactly 4 h at peak
    assert stats["trough_4h_eur_kwh"] == pytest.approx(0.05)
    assert stats["trough_1h_eur_kwh"] == pytest.approx(0.05)


def test_partial_day_is_not_recorded():
    """A day covered by only a few slots cannot define a daily statistic."""
    series = _price_series()
    partial = PriceSeries(slots=series.slots[:8], resolution=_RESOLUTION, computed_at=_NOW)
    assert pf.build_day_record(partial, None, _TODAY, UTC) is None


# ---------------------------------------------------------------------------
# Forecast assembly
# ---------------------------------------------------------------------------


def test_settled_days_are_reported_as_actual():
    """Days the auction already covers are passed through, not modelled."""
    forecast = pf.compute_price_forecast(
        _price_series(), _history(), _weather(),
        now=_NOW, local_tz=UTC,
    )
    by_day = forecast.by_day()
    assert by_day[_TODAY].source == PRICE_STAT_SOURCE_ACTUAL
    assert by_day[_TODAY].peak_4h_eur_kwh == pytest.approx(0.25)
    assert by_day[_TODAY].confidence == 1.0


def test_horizon_covers_a_full_week_with_decaying_confidence():
    """Seven days are published and confidence falls with horizon."""
    forecast = pf.compute_price_forecast(
        _price_series(), _history(), _weather(),
        now=_NOW, local_tz=UTC,
    )
    assert len(forecast.days) == 7
    assert [d.horizon_days for d in forecast.days] == list(range(7))
    confidences = [d.confidence for d in forecast.days[2:]]
    assert confidences == sorted(confidences, reverse=True)


def test_band_ordering_holds_on_modelled_days():
    """trough_1h ≤ trough_4h ≤ peak_4h ≤ peak_1h, even when targets are fitted apart."""
    forecast = pf.compute_price_forecast(
        _price_series(), _history(), _weather(),
        now=_NOW, local_tz=UTC,
    )
    for day in forecast.days:
        assert day.trough_1h_eur_kwh <= day.trough_4h_eur_kwh + 1e-9
        assert day.trough_4h_eur_kwh <= day.peak_4h_eur_kwh + 1e-9
        assert day.peak_4h_eur_kwh <= day.peak_1h_eur_kwh + 1e-9


def test_wind_moves_the_forecast_in_the_physical_direction():
    """More wind → a lower day, learned from history rather than assumed."""
    history = _history()
    calm = pf.compute_price_forecast(_price_series(), history, _weather(wind=12.0),
                                     now=_NOW, local_tz=UTC,
                                     latitude=_LAT, longitude=_LON)
    windy = pf.compute_price_forecast(_price_series(), history, _weather(wind=45.0),
                                      now=_NOW, local_tz=UTC,
                                      latitude=_LAT, longitude=_LON)
    target = _TODAY + timedelta(days=3)
    assert (windy.by_day()[target].peak_4h_eur_kwh
            < calm.by_day()[target].peak_4h_eur_kwh)


def test_weekend_is_cheaper_than_the_surrounding_weekdays():
    """The day-class baseline carries the weekday premium the history contains."""
    forecast = pf.compute_price_forecast(
        _price_series(), _history(), _weather(),
        now=_NOW, local_tz=UTC,
    )
    modelled = [d for d in forecast.days if d.source != PRICE_STAT_SOURCE_ACTUAL]
    weekend = [d.peak_4h_eur_kwh for d in modelled if d.day.weekday() >= 5]
    weekday = [d.peak_4h_eur_kwh for d in modelled if d.day.weekday() < 5]
    assert weekend and weekday
    assert max(weekend) < max(weekday)


# ---------------------------------------------------------------------------
# Degrading gracefully
# ---------------------------------------------------------------------------



def test_no_history_publishes_only_settled_days():
    """A fresh install degrades to the auction window rather than guessing."""
    forecast = pf.compute_price_forecast(
        _price_series(), None, _weather(),
        now=_NOW, local_tz=UTC,
    )
    assert {d.source for d in forecast.days} == {PRICE_STAT_SOURCE_ACTUAL}
    assert forecast.shape_days == 0


def test_no_weather_still_publishes_a_full_week():
    """Weather is optional: the engine falls back on its own running averages."""
    forecast = pf.compute_price_forecast(
        _price_series(), _history(), None,
        now=_NOW, local_tz=UTC,
    )
    assert len(forecast.days) == 7
    modelled = [d for d in forecast.days if d.source != PRICE_STAT_SOURCE_ACTUAL]
    assert modelled and all(d.source == PRICE_STAT_SOURCE_MODEL for d in modelled)



# ---------------------------------------------------------------------------
# History maintenance
# ---------------------------------------------------------------------------


def test_vintage_is_captured_once_and_never_revised():
    """Features freeze at the lead time so training matches inference."""
    history = PriceCurveHistory()
    first = pf.capture_feature_vintage(history, _weather(wind=20.0), _TODAY)
    assert first is not None
    target = _TODAY + timedelta(days=pf.PRICE_FORECAST_VINTAGE_LEAD_DAYS)
    assert first.vintage_by_day()[target].wind_speed_kmh == 20.0

    # A later cycle with different weather must not overwrite the frozen row.
    again = pf.capture_feature_vintage(first, _weather(wind=99.0), _TODAY)
    assert again is None


def test_vintage_is_not_captured_without_a_weather_forecast_for_the_target_day():
    """No weather for the day means no features to freeze, so nothing is captured."""
    assert pf.capture_feature_vintage(PriceCurveHistory(), None, _TODAY) is None


def test_settle_days_records_settled_days_and_uses_the_vintage():
    """A settled day is recorded with the features frozen for it, not today's."""
    history = PriceCurveHistory()
    captured = pf.capture_feature_vintage(
        history, _weather(wind=7.0),
        _TODAY - timedelta(days=pf.PRICE_FORECAST_VINTAGE_LEAD_DAYS),
    )
    assert captured is not None

    settled = pf.settle_days(
        captured, _price_series(), _weather(wind=42.0),
        _TODAY, UTC, retention_days=400,
    )
    assert settled is not None
    record = settled.by_day()[_TODAY]
    assert record.wind_speed_kmh == 7.0          # the frozen vintage, not 42.0
    assert record.curve is not None and len(record.curve) == 24
    assert settled.vintages == ()                # consumed once its day settled


def test_settle_days_is_idempotent():
    """Re-running the same cycle records nothing new."""
    settled = pf.settle_days(
        PriceCurveHistory(), _price_series(), _weather(),
        _TODAY, UTC, retention_days=400,
    )
    assert settled is not None
    assert pf.settle_days(
        settled, _price_series(), _weather(),
        _TODAY, UTC, retention_days=400,
    ) is None


def test_settle_days_rebuilds_a_discarded_shape_state_from_the_stored_records():
    """A history loaded without its learned state is replayed on the next cycle.

    No new day settles in that cycle, so the rebuild must not wait for one.
    """
    settled = pf.settle_days(
        _history(n=30), _price_series(), _weather(),
        _TODAY, UTC, retention_days=400,
    )
    assert settled is not None
    unlearned = replace(settled, shape_state=None)

    rebuilt = pf.settle_days(
        unlearned, _price_series(), _weather(), _TODAY, UTC, retention_days=400,
        latitude=_LAT, longitude=_LON,
    )
    assert rebuilt is not None
    assert rebuilt.shape_state is not None
    assert rebuilt.shape_state.days_seen > 0
    assert pf.settle_days(
        rebuilt, _price_series(), _weather(), _TODAY, UTC, retention_days=400,
        latitude=_LAT, longitude=_LON,
    ) is None                                    # and only once


def test_settle_days_prunes_beyond_retention():
    """Records older than the retention window are dropped."""
    old = PriceDayRecord(day=_TODAY - timedelta(days=500))
    settled = pf.settle_days(
        PriceCurveHistory(records=(old,)), _price_series(), _weather(),
        _TODAY, UTC, retention_days=400,
    )
    assert settled is not None
    assert old.day not in settled.by_day()


def test_daily_price_stats_labels_match_the_generation_day_labels():
    """The week-ahead price view keys align with the week-ahead generation view."""
    forecast = pf.compute_price_forecast(
        _price_series(), _history(), _weather(),
        now=_NOW, local_tz=UTC,
    )
    stats = forecast.daily_price_stats()
    assert set(stats) == {
        "price_today", "price_tomorrow", "price_d2", "price_d3",
        "price_d4", "price_d5", "price_d6",
    }
    assert stats["price_today"]["source"] == PRICE_STAT_SOURCE_ACTUAL
    assert set(stats["price_today"]) == {
        "day", "horizon_days", "source", "peak_1h_eur_kwh",
        "peak_4h_eur_kwh", "trough_1h_eur_kwh", "trough_4h_eur_kwh",
        "spread_4h_eur_kwh", "confidence",
    }
