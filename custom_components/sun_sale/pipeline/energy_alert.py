"""Energy alert — the excess and emergency states of the price-level sensor.

``sensor.sunsale_price_level`` publishes ``emergency`` over ``excess`` over the
cheap / normal / expensive class. sunSale controls nothing with it; automations
consume it. The verdict is a pure function of the current plan, the price series,
the live battery and the grid status, evaluated whenever the sensor writes.

**View.** The slots with confirmed prices (``PriceSeries.priced_slots``); there is
no hours setting. The walk starts at the plan slot covering ``now`` and reads the
plan's own SoC trajectory: the first slot starts at the measured SoC when it is
the plan's first slot, any later start is the previous slot's planned end SoC, so
a live SoC is never mixed with an older plan.

**Excess, path 1.** On while the SoC is at or above the mark and the plan puts
more than ``SPILLOVER_EPS_KWH`` of ``spillover_kwh`` in view before its planned SoC drops below the mark. A plan
that dips under the mark first (55 % -> 85 % -> 30 % -> 100 % with spillover) shows
nothing. Off as soon as the SoC is below the mark or no spillover is planned.

**Excess, path 2.** On while a slot with a buy price below zero is in view and the
planned SoC stays above the minimum SoC all the way to it. It stays on through the
negative slots: inside the current slot only the price counts.

**Emergency.** On when the grid is reported down (``False``; unknown never counts)
and the household-only runtime to the minimum SoC is under the limit. The runtime
is ``estimate_battery_runtime`` fed the *learned* capacity — the same walk as the
battery-runtime sensor, which uses the configured size — hour by hour from the
base-load profile and ignoring solar. The walk's horizon is
``DEFAULT_HORIZON_HOURS``; a runtime that outlasts it is ``None``, never an
emergency. The limit is clamped once, where the setting is read
(``price_level.config_from_entry``), not here.

An input that is missing leaves its state absent: no plan, prices or SoC means no
excess; no SoC, capacity or base-load profile means no emergency.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime, tzinfo

from ..contract.models import (
    BaseLoadProfile,
    BatteryConfig,
    BatteryRuntimeEstimate,
    BatteryStatus,
    EnergyAlert,
    EnergyAlertStatus,
    ExcessReason,
    ExcessTrigger,
    PriceLevelConfig,
    PriceSeries,
    Schedule,
    ScheduleSlot,
)
from .base_load import estimate_battery_runtime
from .slot_physics import SPILLOVER_EPS_KWH

_MINUTES_PER_HOUR = 60.0


def energy_alert(
    schedule: Schedule | None,
    price_series: PriceSeries | None,
    battery_status: BatteryStatus | None,
    learned_capacity_kwh: float | None,
    battery_config: BatteryConfig,
    base_load_profile: BaseLoadProfile | None,
    grid_available: bool | None,
    config: PriceLevelConfig,
    local_tz: tzinfo,
    now: datetime,
) -> EnergyAlertStatus:
    """Return the excess / emergency verdict at ``now``.

    Args:
        schedule: The current plan, or None when there is none.
        price_series: The price series; only ``priced_slots`` are in view.
        battery_status: Live SoC (and the configured capacity, which is replaced
            by ``learned_capacity_kwh`` for the runtime), or None.
        learned_capacity_kwh: The estimated usable capacity, or None.
        battery_config: Supplies the minimum SoC.
        base_load_profile: Household base load per local hour, or None.
        grid_available: True grid present, False grid down, None unknown.
        config: The excess mark and the emergency limit.
        local_tz: HA's timezone, for the base-load hour buckets.
        now: Evaluation time.

    Returns:
        The verdict with the figures it rested on; ``alert`` is the state to
        publish in place of the price class, or None.
    """
    excess = None
    if schedule is not None and price_series is not None and battery_status is not None:
        buy_by_start = {s.start: s.buy_eur_kwh for s in price_series.priced_slots}
        excess = excess_trigger(
            schedule.slots, buy_by_start, battery_status.soc,
            battery_config.min_soc, config.excess_mark_soc, now,
        )

    runtime: BatteryRuntimeEstimate | None = None
    limit_hours: float | None = None
    emergency = False
    if battery_status is not None and learned_capacity_kwh is not None and base_load_profile is not None:
        runtime = estimate_battery_runtime(
            replace(battery_status, total_capacity_kwh=learned_capacity_kwh),
            battery_config, base_load_profile, local_tz, now,
        )
        limit_hours = config.emergency_hours
        emergency = (
            grid_available is False
            and runtime.runtime_minutes is not None
            and runtime.runtime_minutes < limit_hours * _MINUTES_PER_HOUR
        )

    alert = EnergyAlert.EMERGENCY if emergency else EnergyAlert.EXCESS if excess is not None else None
    return EnergyAlertStatus(
        alert=alert,
        excess=excess,
        grid_available=grid_available,
        min_soc=battery_config.min_soc,
        remaining_kwh_usable=runtime.remaining_kwh_usable if runtime is not None else None,
        runtime_minutes=runtime.runtime_minutes if runtime is not None else None,
        emergency_limit_hours=limit_hours,
        horizon_hours=runtime.horizon_hours if runtime is not None else None,
        computed_at=now,
    )


def excess_trigger(
    slots: Sequence[ScheduleSlot],
    buy_by_start: Mapping[datetime, float],
    soc_now: float,
    min_soc: float,
    mark_soc: float,
    now: datetime,
) -> ExcessTrigger | None:
    """Walk the plan from the slot covering ``now`` and return what puts excess on, if anything.

    Both paths run over the same slots; the first slot that satisfies a live path
    is the trigger.

    Args:
        slots: The plan's slots in time order.
        buy_by_start: Buy price of each slot with a confirmed price, by slot start;
            a slot absent here can neither spill nor be negative-priced.
        soc_now: Measured SoC (0-1), the start of the plan's first slot.
        min_soc: sunSale's minimum SoC (0-1).
        mark_soc: The excess mark (0-1).
        now: Evaluation time.

    Returns:
        The triggering slot, or None.
    """
    first = next((i for i, s in enumerate(slots) if s.end > now), None)
    if first is None:
        return None

    spill_alive = True      # SoC has stayed at or above the mark at every slot start so far
    negative_alive = True   # SoC has stayed above the minimum at every slot start so far
    for i in range(first, len(slots)):
        slot = slots[i]
        start_soc = soc_now if i == 0 else slots[i - 1].expected_soc_after
        buy = buy_by_start.get(slot.start)

        if negative_alive and buy is not None and buy < 0 and (i == first or start_soc > min_soc):
            return ExcessTrigger(ExcessReason.NEGATIVE_BUY, slot.start, start_soc)
        if start_soc < mark_soc:
            spill_alive = False
        if start_soc <= min_soc:
            negative_alive = False
        if spill_alive and buy is not None and slot.spillover_kwh > SPILLOVER_EPS_KWH:
            return ExcessTrigger(ExcessReason.SPILLOVER, slot.start, start_soc)
        if not spill_alive and not negative_alive:
            return None
    return None
