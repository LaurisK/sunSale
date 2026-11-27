"""Tier 3 DAG nodes — consume Tier 1–2 outputs."""
from __future__ import annotations

import logging

from ...contract.models import (
    BaseLoadProfile,
    BatteryState,
    BatteryStatus,
    CalculationResult,
    ForecastErrorSeries,
    GenerationSeries,
    InverterModeHistory,
    MonthlyBillResult,
    MonthlyBillState,
    ObservedGenerationSeries,
    ObservedGridSeries,
    PriceCurveHistory,
    PriceForecast,
    PriceSeries,
    WeatherForecastData,
)
from ...inbound.holiday_calendar import holiday_predicate
from .. import calculation, forecast_error, online_shape
from .. import monthly_bill as monthly_bill_module
from .. import price_forecast as price_forecast_module
from ..dag_engine import DagNode, NodeContext

_LOGGER = logging.getLogger(__name__)


class ForecastErrorNode(DagNode):
    """Forecast vs observed generation per slot → ForecastErrorSeries.

    InverterModeHistory comes from primary and is NOT listed in consumes to
    avoid self-referential DAG wiring (it is updated downstream in the same
    cycle); it lets the series censor curtailment-suspect no-export slots.
    """

    output_type = ForecastErrorSeries
    consumes = [GenerationSeries, ObservedGenerationSeries]

    async def _compute(self, ctx: NodeContext) -> ForecastErrorSeries:
        """Align forecast and observed slots and compute the error statistics."""
        return forecast_error.build_forecast_error_series(
            forecast=ctx.require(GenerationSeries),
            observed=ctx.require(ObservedGenerationSeries),
            now=ctx.now,
            mode_history=ctx.get(InverterModeHistory),
        )


class MonthlyBillNode(DagNode):
    """Accumulate per-slot electricity bill from yday 00:00 to now → MonthlyBillResult.

    Consumes ObservedGridSeries (per-slot gross import/export kWh) and PriceSeries
    (buy/sell prices) to compute net cost per slot. A carry persists the bill from
    month_start to yday_start; it advances at day rollover and resets at month rollover.
    MonthlyBillState comes from primary (loaded by coordinator) and is NOT listed in
    consumes like InverterModeHistory, as optional persistent state.
    Tier 3 because it depends on ObservedGridSeries (T2).
    """

    output_type = MonthlyBillResult
    consumes = [PriceSeries, ObservedGridSeries]

    async def _compute(self, ctx: NodeContext) -> MonthlyBillResult:
        """Compute monthly electricity bill: carry + per-slot yday-to-now costs."""
        result = monthly_bill_module.build_monthly_bill_result(
            grid_series=ctx.require(ObservedGridSeries),
            price_series=ctx.require(PriceSeries),
            stored_state=ctx.get(MonthlyBillState),
            local_tz=ctx.config.local_tz,
            now=ctx.now,
        )
        return result


class LockoutNode(DagNode):
    """Detect feed-in lockout windows and per-slot flags → CalculationResult."""

    output_type = CalculationResult
    consumes = [PriceSeries, GenerationSeries, BatteryState]

    async def _compute(self, ctx: NodeContext) -> CalculationResult:
        """Detect feed-in lockout windows and per-slot solar attribution."""
        price_series = ctx.require(PriceSeries)
        generation = ctx.require(GenerationSeries)
        battery_state = ctx.require(BatteryState)

        result = calculation.calculate(
            prices=price_series,
            generation=generation,
            battery_state=battery_state,
            now=ctx.now,
        )
        return result


class PriceForecastNode(DagNode):
    """Week-ahead daily price statistics → PriceForecast.

    Settled auction days are reported verbatim; the rest are predicted from the
    install's own day-class climatology, corrected by a weather model only in
    proportion to that model's measured out-of-sample skill. ``PriceCurveHistory``
    and ``WeatherForecastData`` are primaries read via ``ctx.get`` — both are
    optional, and the forecast degrades rather than failing when either is
    absent (a fresh install has no history; an install with no weather
    integration has no weather).

    ``BatteryStatus`` and ``BaseLoadProfile`` size the headroom used to split
    each day's negative-price generation into what the site could absorb and
    what it cannot. Without a battery size the split is left unreported rather
    than guessed.
    """

    output_type = PriceForecast
    consumes = [PriceSeries, GenerationSeries]
    # Battery size and baseload only refine the absorbable/surplus split; a
    # forecast without them is still complete, so neither gates readiness.
    consumes_optional = [BatteryStatus, BaseLoadProfile]

    async def _compute(self, ctx: NodeContext) -> PriceForecast:
        """Build the week-ahead price forecast for the configured horizon."""
        battery = ctx.get(BatteryStatus)
        history = ctx.get(PriceCurveHistory)
        return price_forecast_module.compute_price_forecast(
            price_series=ctx.require(PriceSeries),
            history=history,
            weather=ctx.get(WeatherForecastData),
            generation=ctx.require(GenerationSeries),
            negative_threshold_eur_kwh=price_forecast_module.export_break_even(ctx.config.tariff),
            now=ctx.now,
            local_tz=ctx.config.local_tz,
            battery_capacity_kwh=battery.total_capacity_kwh if battery else None,
            base_load=ctx.get(BaseLoadProfile),
            shape_state=history.shape_state if history is not None else None,
            latitude=ctx.config.latitude,
            longitude=ctx.config.longitude,
            is_holiday=holiday_predicate(ctx.config.holiday_country),
            neighbour_share=online_shape.neighbour_share_fn(
                ctx.config.holiday_country, holiday_predicate,
            ),
            tariff=ctx.config.tariff,
        )
