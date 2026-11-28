"""The price-curve history survives the coordinator's first cycle of a local day.

The first cycle after local midnight is the one that captures a feature vintage,
freezes a prediction, banks errors and settles days in a row. Each of those
rebuilds the history, so a step that forgets a field loses it at every midnight.
These tests drive the coordinator's own method, not the pure functions one by
one, because the order in which the steps hand the history on is the behaviour.
"""
from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, time, timedelta
from unittest.mock import MagicMock

from custom_components.sun_sale.contract.const import CONF_NORDPOOL_ENTITY
from custom_components.sun_sale.contract.models import (
    GenerationSeries,
    OnlineShapeState,
    PredictedDay,
    PriceCurveHistory,
    PriceErrorPoint,
    PriceForecast,
    PriceSeries,
    PriceSlot,
    SunSaleConfig,
    WeatherDaily,
    WeatherForecastData,
)
from custom_components.sun_sale.orchestration.coordinator import SunSaleCoordinator
from custom_components.sun_sale.pipeline import online_shape
from tests.conftest import default_battery_config, default_tariff_config

_NOW = datetime(2026, 7, 28, 0, 5, tzinfo=UTC)
_TODAY = _NOW.date()
_TOMORROW = _TODAY + timedelta(days=1)
_YESTERDAY = _TODAY - timedelta(days=1)
_PRIOR_DAYS_LEARNED = 5


class _FakeStore:
    """Holds a value and records what was saved, like the persistent store does."""

    def __init__(self, value: PriceCurveHistory) -> None:
        self.value: PriceCurveHistory | None = value
        self.saved: list[PriceCurveHistory] = []

    async def save(self, value: PriceCurveHistory) -> None:
        """Record the saved history."""
        self.saved.append(value)
        self.value = value


def _flat_curve(level: float) -> tuple[float, ...]:
    """Return 24 equal hourly prices."""
    return (level,) * 24


def _hourly_series(days: tuple[date, ...], spot: float) -> PriceSeries:
    """Return a fully priced hourly series covering whole local days (UTC)."""
    slots = []
    for day in days:
        midnight = datetime.combine(day, time(0), UTC)
        for hour in range(24):
            start = midnight + timedelta(hours=hour)
            slots.append(PriceSlot(
                start=start, end=start + timedelta(hours=1),
                buy_eur_kwh=spot + 0.1, sell_eur_kwh=spot - 0.02,
                spot_eur_kwh=spot, sources=("test",),
            ))
    return PriceSeries(
        slots=tuple(slots), resolution=timedelta(hours=1), computed_at=_NOW,
    )


def _learned_state() -> OnlineShapeState:
    """Return an engine state that has already absorbed several days."""
    state = online_shape.initial_state()
    for offset in range(_PRIOR_DAYS_LEARNED):
        day = _TODAY - timedelta(days=30 + offset)
        state = online_shape.absorb(
            state,
            online_shape.DayInputs(day=day, bucket=online_shape.bucket_of(day)),
            list(_flat_curve(0.10)),
        )
    return state


def _history_with_everything() -> PriceCurveHistory:
    """Return a history holding a prediction, a banked error and a shape state."""
    return PriceCurveHistory(
        predictions=(
            PredictedDay(day=_TODAY, lead_days=1, curve=_flat_curve(0.08)),
            PredictedDay(day=_TOMORROW, lead_days=1, curve=_flat_curve(0.09)),
        ),
        errors=(PriceErrorPoint(
            start=datetime.combine(_YESTERDAY, time(12), UTC),
            forecast_eur_kwh=0.10, actual_eur_kwh=0.12, error_eur_kwh=0.02,
        ),),
        shape_state=_learned_state(),
    )


def _run_first_cycle_of_the_day(history: PriceCurveHistory) -> PriceCurveHistory:
    """Run the coordinator's price-curve step once and return what it saved."""
    entry = MagicMock()
    entry.data = {CONF_NORDPOOL_ENTITY: "sensor.nordpool"}
    coordinator = SunSaleCoordinator(MagicMock(), entry)
    coordinator._sun_sale_config = SunSaleConfig(
        tariff=default_tariff_config(), battery=default_battery_config(),
        latitude=54.7, longitude=25.3,
    )
    store = _FakeStore(history)
    coordinator._price_curve_store = store  # type: ignore[assignment]

    price_series = _hourly_series((_TODAY, _TOMORROW), spot=0.06)
    secondary = {
        PriceSeries: price_series,
        GenerationSeries: GenerationSeries(slots=()),
        PriceForecast: PriceForecast(),
    }
    primary = {WeatherForecastData: WeatherForecastData(days=(
        WeatherDaily(day=_TOMORROW, wind_speed_kmh=20.0, temperature_c=15.0),
    ))}
    asyncio.run(coordinator._save_price_curve_history(primary, secondary, _NOW))
    assert store.saved, "the first cycle of a day saved nothing, so the scenario is not the midnight one"
    return store.saved[-1]


def test_midnight_cycle_keeps_the_banked_forecast_errors():
    """Errors banked earlier are still in the saved history after the cycle."""
    saved = _run_first_cycle_of_the_day(_history_with_everything())
    kept = [e for e in saved.errors if e.start.date() == _YESTERDAY]
    assert kept, "the banked error for yesterday was wiped by the midnight cycle"


def test_midnight_cycle_keeps_the_frozen_prediction_for_today():
    """Today's frozen prediction stays until today is over, for the forecast fill."""
    saved = _run_first_cycle_of_the_day(_history_with_everything())
    assert _TODAY in saved.prediction_by_day(), "today's frozen prediction was wiped by the midnight cycle"


def test_midnight_cycle_records_the_prediction_on_the_settled_day():
    """The settled record carries the prediction the day was frozen with."""
    saved = _run_first_cycle_of_the_day(_history_with_everything())
    record = saved.by_day().get(_TODAY)
    assert record is not None, "today was not settled by the cycle"
    assert record.predicted_curve == _flat_curve(0.08), "the settled day lost its frozen prediction"


def test_midnight_cycle_advances_the_learned_shape_instead_of_relearning_it():
    """The engine state continues from what it had learned, one day further."""
    saved = _run_first_cycle_of_the_day(_history_with_everything())
    assert saved.shape_state is not None, "the shape state was wiped by the midnight cycle"
    assert saved.shape_state.days_seen == _PRIOR_DAYS_LEARNED + 1, (
        "the shape state was rebuilt from the stored records instead of advanced"
    )
