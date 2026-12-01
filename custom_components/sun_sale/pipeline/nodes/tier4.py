"""Tier 4 DAG nodes — consume Tier 1–3 outputs."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import timedelta

from ...contract.models import (
    BaseLoadProfile,
    BatteryConfig,
    BatteryState,
    BuyOrder,
    CalculationResult,
    DegradationCost,
    DerivedPowerHistory,
    GenerationSeries,
    InverterModeReading,
    Precharge,
    PriceSeries,
    ProfitabilityScore,
    RunningBuyAverage,
    RunningSellAverage,
    Schedule,
    SchedulePolicy,
)
from ...inbound.observer.battery_trade import RealizedPrices, realized_trade_prices
from .. import discharge_gate, precharge
from .. import schedule as schedule_module
from ..dag_engine import DagNode, NodeContext

_LOGGER = logging.getLogger(__name__)


def _capped_battery(
    battery: BatteryConfig, policy: SchedulePolicy,
) -> BatteryConfig:
    """Return ``battery`` with its power limits reduced to the hardware's ceilings.

    The configured charge/discharge power sets the DP's per-slot energy envelope
    in ``slot_physics``. When the inverter's control registers advertise a lower
    ceiling than the configuration claims — solis_modbus bounding the battery
    current numbers at 200 A, which at a 51.2 V bus is ~10.24 kW against a
    configured 15 kW — planning against the configured value budgets transfers
    the hardware cannot perform. The policy carries the already-reduced legs
    (see ``InverterCapability``, which includes the battery's live BMS limit, so
    a leg may be ``0.0``: no battery flow in that direction); this substitutes
    them in.

    Args:
        battery: The configured battery limits.
        policy: Schedule policy carrying the resolved hardware legs. ``None``
            on either leg leaves that limit as configured.

    Returns:
        ``battery`` unchanged when neither leg is constrained, otherwise a copy
        with the reduced power limits.
    """
    charge = policy.max_battery_charge_kw
    discharge = policy.max_battery_discharge_kw
    if charge is None and discharge is None:
        return battery
    return replace(
        battery,
        max_charge_power_kw=min(battery.max_charge_power_kw, charge)
        if charge is not None else battery.max_charge_power_kw,
        max_discharge_power_kw=min(battery.max_discharge_power_kw, discharge)
        if discharge is not None else battery.max_discharge_power_kw,
    )


class ScheduleNode(DagNode):
    """DP scheduler over (slot, soc_bucket) → Schedule(StorageMode per slot).

    Consumes the BaseLoadProfile so the DP's per-slot physics accounts for
    household draw (slot_physics.simulate_slot uses it to model
    battery-discharge-for-load and AC deficit/surplus).
    """

    output_type = Schedule
    consumes = [
        PriceSeries,
        CalculationResult,
        GenerationSeries,
        BatteryState,
        DegradationCost,
        BaseLoadProfile,
        SchedulePolicy,
    ]
    # ProfitabilityScore is read via ctx.get (the schedule still runs without
    # it), but it is a *secondary* output of ProfitabilityNode, so it must be
    # declared here to force ScheduleNode's derived tier above its producer.
    # Listing it under consumes would make a failed ProfitabilityNode skip the
    # whole schedule; consumes_optional raises the tier without gating
    # readiness. InverterModeReading is not listed — it is a primary
    # (translator) input with no producer node, so it carries no ordering
    # concern (same pattern as ForecastErrorNode / MonthlyBillNode).
    # RunningSellAverage / RunningBuyAverage / BuyOrder are likewise stored
    # primaries read via ctx.get.
    consumes_optional = [ProfitabilityScore]

    async def _compute(self, ctx: NodeContext) -> Schedule:
        """Run the DP scheduler and produce a StorageMode-tagged Schedule."""
        price_series = ctx.require(PriceSeries)
        calc = ctx.require(CalculationResult)
        battery_state = ctx.require(BatteryState)
        deg_cost = ctx.require(DegradationCost)
        base_load_profile = ctx.require(BaseLoadProfile)
        generation = ctx.require(GenerationSeries)
        # Optional inputs — schedule still runs without them. ProfitabilityScore
        # is tier-ordered via consumes_optional (above); InverterModeReading is
        # a primary input.
        profit_score = ctx.get(ProfitabilityScore)
        mode_reading = ctx.get(InverterModeReading)
        current_mode = mode_reading.mode if mode_reading is not None else None
        policy = ctx.get(SchedulePolicy) or SchedulePolicy()

        today = ctx.now.astimezone(ctx.config.local_tz).date()
        battery = _capped_battery(ctx.config.battery, policy)

        # Both averages learn from what the battery really traded on the day that
        # just ended (the derived-power samples, a stored primary read via
        # ctx.get), so that pass only runs while one of them is due its daily
        # fold. Folded every cycle, gate / precharge on or off, so the figures
        # keep learning; the coordinator persists each when the local day moves
        # on (the same object comes back while the stored value is current).
        stored_sell = ctx.get(RunningSellAverage)
        stored_buy = ctx.get(RunningBuyAverage)
        realized = RealizedPrices(None, None)
        history = ctx.get(DerivedPowerHistory)
        if history is not None and any(
            a is None or a.day < today for a in (stored_sell, stored_buy)
        ):
            realized = realized_trade_prices(
                history, price_series, today - timedelta(days=1), ctx.config.local_tz,
            )
        # With no history at all the averages start at the favourable end of the
        # confirmed prices: the lowest buy, the highest sell.
        priced = price_series.priced_slots
        running_average = discharge_gate.fold_running(
            RunningSellAverage, stored_sell, realized.sell, today,
            seed=max((s.sell_eur_kwh for s in priced), default=None),
        )

        # The buy twin of the average above; the precharge decision itself is
        # made only when the feature is on and the planner may grid-charge at
        # all.
        running_buy = discharge_gate.fold_running(
            RunningBuyAverage, stored_buy, realized.buy, today,
            seed=min((s.buy_eur_kwh for s in priced), default=None),
        )
        precharge_plan = Precharge(average=running_buy)
        if policy.precharge_enabled and policy.allow_grid_charging:
            precharge_plan = precharge.plan_precharge(
                running_buy, price_series, generation, base_load_profile,
                battery, battery_state, ctx.now, ctx.config.local_tz,
                days=policy.precharge_days, target_soc=policy.precharge_target_soc,
                haircut=policy.precharge_haircut,
            )

        # Charge the house will need after the horizon, valued at buy price
        # (see estimate_load_reserve_kwh). The horizon ends where the DP's slots
        # do: the last slot the calculation priced.
        load_reserve: schedule_module.LoadReserve | None = None
        if policy.load_reserve_days > 0 and calc.slots:
            load_reserve = schedule_module.estimate_load_reserve_kwh(
                generation, base_load_profile,
                horizon_end=calc.slots[-1].end,
                now=ctx.now,
                local_tz=ctx.config.local_tz,
                eff=ctx.config.battery.round_trip_efficiency,
                days=policy.load_reserve_days,
            )

        # The solve is 0.2-0.6 s of pure CPU; run it in a worker thread so the
        # event loop keeps serving Home Assistant. Safe because optimize_schedule
        # reads only its arguments (frozen dataclasses, plus BatteryState which
        # nothing writes during a cycle) and touches no module state.
        schedule = await asyncio.to_thread(
            schedule_module.optimize_schedule,
            price_series=price_series,
            calc=calc,
            battery_config=battery,
            battery_state=battery_state,
            degradation_cost=deg_cost.value_kwh,
            now=ctx.now,
            base_load_profile=base_load_profile,
            local_tz=ctx.config.local_tz,
            profitability_score=profit_score,
            current_mode=current_mode,
            mode_change_penalty=policy.mode_change_penalty_eur_per_kwh,
            use_standby=policy.use_standby,
            power_off_available=policy.power_off_available,
            latitude=ctx.config.latitude,
            longitude=ctx.config.longitude,
            allow_grid_charging=policy.allow_grid_charging,
            allow_feed_in=policy.allow_feed_in,
            allow_discharge_to_grid=policy.allow_discharge_to_grid,
            profitability_tilt_alpha=policy.profitability_tilt_alpha,
            terminal_value_discount=policy.terminal_value_discount,
            max_discharge_to_grid_kw=policy.max_discharge_to_grid_kw,
            export_limit_kw=policy.export_limit_kw,
            load_reserve=load_reserve,
            running_average=running_average,
            discharge_gate_enabled=policy.discharge_gate_enabled,
            overfill_boost=policy.overfill_boost,
            precharge=precharge_plan,
            feed_in_floor_enabled=policy.feed_in_floor_enabled,
            buy_order=ctx.get(BuyOrder),
        )

        return schedule
