"""Tests for the excess / emergency verdict (``pipeline/energy_alert.py``).

Behaviour comes from the task rule: five states on the price-level sensor, emergency
over excess over the price class; excess by two paths over the slots with confirmed
prices; emergency when the grid is down and the household-only runtime on the
learned capacity is under the limit. Plans are hand-built (SoC after each slot and
spillover per slot), so each test names the geometry it checks.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.sun_sale.contract.const import MAX_PRICE_LEVEL_EMERGENCY_HOURS
from custom_components.sun_sale.contract.models import (
    BaseLoadProfile,
    BaseLoadSlot,
    BatteryConfig,
    BatteryStatus,
    EnergyAlert,
    ExcessReason,
    PriceLevelConfig,
    PriceSeries,
    PriceSlot,
    Schedule,
    ScheduleSlot,
    StorageMode,
)
from custom_components.sun_sale.pipeline.base_load import DEFAULT_HORIZON_HOURS
from custom_components.sun_sale.pipeline.energy_alert import energy_alert
from custom_components.sun_sale.pipeline.slot_physics import SPILLOVER_EPS_KWH

_T0 = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
_STEP = timedelta(minutes=15)
_MIN_SOC = 0.10
_MARK = 0.50
_CONFIG = PriceLevelConfig(excess_mark_soc=_MARK, emergency_hours=24.0)
_BATTERY = BatteryConfig(
    nominal_capacity_kwh=10.0, purchase_price_eur=3000.0, rated_cycle_life=6000,
    max_charge_power_kw=5.0, max_discharge_power_kw=5.0, min_soc=_MIN_SOC, max_soc=1.0,
    round_trip_efficiency=0.9,
)


def _plan(*slots: tuple[float, float]) -> Schedule:
    """Return a plan of 15-min slots from ``_T0``; each tuple is (SoC after, spillover kWh)."""
    return Schedule(
        slots=[
            ScheduleSlot(
                start=_T0 + _STEP * i, end=_T0 + _STEP * (i + 1), mode=StorageMode.SelfUse,
                power_kw=0.0, expected_soc_after=soc_after, expected_profit_eur=0.0,
                reason="test", spillover_kwh=spill,
            )
            for i, (soc_after, spill) in enumerate(slots)
        ],
        total_expected_profit_eur=0.0, degradation_cost_per_kwh=0.0, computed_at=_T0,
    )


def _prices(n: int, buy: dict[int, float] | None = None, unpriced: set[int] | None = None) -> PriceSeries:
    """Return ``n`` 15-min price slots from ``_T0`` at 0.10; ``buy`` overrides, ``unpriced`` drops the price."""
    buy = buy or {}
    unpriced = unpriced or set()
    return PriceSeries(
        slots=tuple(
            PriceSlot(
                start=_T0 + _STEP * i, end=_T0 + _STEP * (i + 1), buy_eur_kwh=buy.get(i, 0.10),
                sell_eur_kwh=0.05, spot_eur_kwh=0.05, sources=("test",), priced=i not in unpriced,
            )
            for i in range(n)
        ),
        resolution=_STEP, computed_at=_T0,
    )


def _status(soc: float, configured_kwh: float = 10.0) -> BatteryStatus:
    """Return a battery snapshot at ``soc`` on ``configured_kwh``."""
    return BatteryStatus(
        total_capacity_kwh=configured_kwh, max_charge_power_kw=5.0, max_discharge_power_kw=5.0,
        soc=soc, remaining_capacity_kwh=soc * configured_kwh,
    )


def _load(*hourly_kw: float) -> BaseLoadProfile:
    """Return a 24-bucket profile; ``hourly_kw`` fills the buckets from local hour 12 (UTC), the last repeats."""
    kw = [hourly_kw[-1]] * 24
    for i, value in enumerate(hourly_kw):
        kw[12 + i] = value
    return BaseLoadProfile(
        slots=tuple(BaseLoadSlot(hour=h, baseload_kw=kw[h], sample_count=10, is_fallback=False) for h in range(24)),
        fallback_kw=kw[-1], overall_p10_kw=kw[-1], overall_median_kw=kw[-1], confidence=1.0,
        sample_count=240, distinct_days=10, computed_at=_T0,
    )


def _run(
    *,
    plan: Schedule | None = None,
    prices: PriceSeries | None = None,
    soc: float | None = 0.55,
    learned_kwh: float | None = 10.0,
    configured_kwh: float = 10.0,
    battery: BatteryConfig = _BATTERY,
    load: BaseLoadProfile | None = None,
    grid: bool | None = True,
    config: PriceLevelConfig = _CONFIG,
    now: datetime = _T0 + timedelta(minutes=1),
):
    """Run the verdict with sensible defaults: grid up, 0.55 SoC, a long quiet base load."""
    return energy_alert(
        schedule=plan, price_series=prices,
        battery_status=None if soc is None else _status(soc, configured_kwh),
        learned_capacity_kwh=learned_kwh, battery_config=battery,
        base_load_profile=load if load is not None else _load(0.5),
        grid_available=grid, config=config, local_tz=UTC, now=now,
    )


# --- Excess, path 1: spillover while the battery is at or above the mark ------

def test_excess_stakeholder_example_dip_below_mark_before_spillover_is_no_status():
    # 55 -> 85 -> 30 -> 100 with spillover in the last slot: the plan dips under the mark first.
    result = _run(plan=_plan((0.85, 0.0), (0.30, 0.0), (1.00, 2.0)), prices=_prices(3), soc=0.55)
    assert result.excess is None
    assert result.alert is None


def test_excess_spillover_reached_while_above_mark_is_on():
    result = _run(plan=_plan((0.85, 0.0), (0.95, 0.0), (1.00, 2.0)), prices=_prices(3), soc=0.55)
    assert result.alert is EnergyAlert.EXCESS
    assert result.excess.reason is ExcessReason.SPILLOVER
    assert result.excess.slot_start == _T0 + _STEP * 2
    assert result.excess.start_soc == pytest.approx(0.95)


def test_excess_soc_exactly_at_the_mark_counts_as_at_or_above():
    result = _run(plan=_plan((1.00, 2.0)), prices=_prices(1), soc=0.50)
    assert result.alert is EnergyAlert.EXCESS


def test_excess_soc_below_the_mark_is_off_even_with_spillover_next_slot():
    result = _run(plan=_plan((1.00, 2.0)), prices=_prices(1), soc=0.49)
    assert result.alert is None


def test_excess_plan_touching_the_mark_exactly_before_the_spillover_stays_on():
    result = _run(plan=_plan((0.50, 0.0), (1.00, 2.0)), prices=_prices(2), soc=0.55)
    assert result.alert is EnergyAlert.EXCESS
    assert result.excess.slot_start == _T0 + _STEP


@pytest.mark.parametrize("spill_kwh", [8.9e-16, 0.0005, SPILLOVER_EPS_KWH])
def test_excess_spillover_up_to_one_watt_hour_is_not_spillover(spill_kwh: float):
    result = _run(plan=_plan((0.95, 0.0), (1.00, spill_kwh)), prices=_prices(2), soc=0.80)
    assert result.alert is None


def test_excess_spillover_just_over_one_watt_hour_is_on():
    result = _run(plan=_plan((0.95, 0.0), (1.00, SPILLOVER_EPS_KWH * 1.5)), prices=_prices(2), soc=0.80)
    assert result.alert is EnergyAlert.EXCESS


def test_excess_needs_spillover_energy_in_the_plan():
    result = _run(plan=_plan((0.85, 0.0), (0.95, 0.0), (1.00, 0.0)), prices=_prices(3), soc=0.55)
    assert result.alert is None


def test_excess_spillover_in_the_current_slot_counts():
    result = _run(plan=_plan((1.00, 0.4)), prices=_prices(1), soc=0.80)
    assert result.alert is EnergyAlert.EXCESS
    assert result.excess.slot_start == _T0


def test_excess_spillover_only_in_an_unpriced_slot_is_off():
    result = _run(plan=_plan((0.85, 0.0), (1.00, 2.0)), prices=_prices(2, unpriced={1}), soc=0.55)
    assert result.alert is None


def test_excess_turns_off_once_the_soc_falls_below_the_mark():
    plan, prices = _plan((1.00, 2.0)), _prices(1)
    assert _run(plan=plan, prices=prices, soc=0.60).alert is EnergyAlert.EXCESS
    assert _run(plan=plan, prices=prices, soc=0.40).alert is None


def test_excess_turns_off_once_no_spillover_is_planned():
    prices = _prices(2)
    assert _run(plan=_plan((0.9, 0.0), (1.0, 2.0)), prices=prices).alert is EnergyAlert.EXCESS
    assert _run(plan=_plan((0.9, 0.0), (1.0, 0.0)), prices=prices).alert is None


def test_excess_walk_starts_at_the_slot_covering_now_with_the_plans_own_soc():
    # Now is in the 2nd slot; the 1st slot ended at 0.30, so the walk starts below the mark
    # whatever the live SoC says: the plan and the SoC it started from are never mixed.
    plan, prices = _plan((0.30, 0.0), (1.00, 2.0)), _prices(2)
    result = _run(plan=plan, prices=prices, soc=0.90, now=_T0 + _STEP + timedelta(minutes=1))
    assert result.alert is None


def test_excess_stale_plan_started_above_the_mark_is_on_whatever_the_live_soc():
    plan, prices = _plan((0.80, 0.0), (1.00, 2.0)), _prices(2)
    result = _run(plan=plan, prices=prices, soc=0.20, now=_T0 + _STEP + timedelta(minutes=1))
    assert result.alert is EnergyAlert.EXCESS


def test_excess_slots_already_over_are_not_in_view():
    plan, prices = _plan((1.00, 2.0), (0.9, 0.0)), _prices(2)
    result = _run(plan=plan, prices=prices, soc=0.80, now=_T0 + _STEP + timedelta(minutes=1))
    assert result.alert is None


# --- Excess, path 2: negative buy price ahead and the plan never reaches min SoC ---

def test_excess_negative_buy_ahead_with_soc_above_min_all_the_way_is_on():
    plan = _plan((0.30, 0.0), (0.25, 0.0), (0.20, 0.0))
    result = _run(plan=plan, prices=_prices(3, buy={2: -0.05}), soc=0.35)
    assert result.alert is EnergyAlert.EXCESS
    assert result.excess.reason is ExcessReason.NEGATIVE_BUY
    assert result.excess.slot_start == _T0 + _STEP * 2


def test_excess_negative_buy_ahead_but_plan_hits_min_soc_before_it_is_off():
    plan = _plan((0.30, 0.0), (_MIN_SOC, 0.0), (0.30, 0.0))
    result = _run(plan=plan, prices=_prices(3, buy={2: -0.05}), soc=0.35)
    assert result.alert is None


def test_excess_negative_buy_ahead_with_the_soc_at_min_now_is_off():
    result = _run(plan=_plan((0.30, 0.0), (0.30, 0.0)), prices=_prices(2, buy={1: -0.05}), soc=_MIN_SOC)
    assert result.alert is None


def test_excess_current_slot_negative_buy_is_on_even_at_min_soc():
    result = _run(plan=_plan((_MIN_SOC, 0.0)), prices=_prices(1, buy={0: -0.05}), soc=_MIN_SOC)
    assert result.alert is EnergyAlert.EXCESS
    assert result.excess.reason is ExcessReason.NEGATIVE_BUY


def test_excess_stays_on_through_every_negative_slot():
    plan = _plan((0.3, 0.0), (0.3, 0.0), (0.3, 0.0), (0.3, 0.0))
    prices = _prices(4, buy={1: -0.05, 2: -0.02})
    for now in (_T0 + timedelta(minutes=1), _T0 + _STEP + timedelta(minutes=1), _T0 + _STEP * 2 + timedelta(minutes=1)):
        assert _run(plan=plan, prices=prices, soc=0.3, now=now).alert is EnergyAlert.EXCESS, now


def test_excess_off_after_the_last_negative_slot():
    plan = _plan((0.3, 0.0), (0.3, 0.0), (0.3, 0.0))
    prices = _prices(3, buy={0: -0.05})
    assert _run(plan=plan, prices=prices, soc=0.3, now=_T0 + _STEP + timedelta(minutes=1)).alert is None


def test_excess_zero_buy_price_is_not_negative():
    result = _run(plan=_plan((0.3, 0.0), (0.3, 0.0)), prices=_prices(2, buy={1: 0.0}), soc=0.35)
    assert result.alert is None


def test_excess_negative_buy_in_an_unpriced_slot_is_ignored():
    result = _run(
        plan=_plan((0.3, 0.0), (0.3, 0.0)), prices=_prices(2, buy={1: -0.05}, unpriced={1}), soc=0.35,
    )
    assert result.alert is None


def test_excess_negative_buy_does_not_need_the_soc_to_reach_the_mark():
    # SoC 35 % is under the 50 % mark (path 1 is off), yet path 2 holds.
    result = _run(plan=_plan((0.35, 0.0), (0.35, 0.0)), prices=_prices(2, buy={1: -0.05}), soc=0.35)
    assert result.excess.reason is ExcessReason.NEGATIVE_BUY


# --- Excess: missing inputs ----------------------------------------------------

@pytest.mark.parametrize("missing", ["plan", "prices", "soc"])
def test_excess_is_absent_when_an_input_is_missing(missing: str):
    kwargs = {"plan": _plan((1.00, 2.0)), "prices": _prices(1), "soc": 0.80}
    kwargs[missing] = None
    assert _run(**kwargs).excess is None


# --- Emergency -----------------------------------------------------------------
# Flat 1 kW base load: runtime in hours = (SoC - min SoC) x learned capacity kWh.

def test_emergency_grid_down_and_runtime_under_the_limit_is_on():
    # (0.6 - 0.1) x 46 kWh = 23 kWh at 1 kW = 23 h < 24 h.
    result = _run(soc=0.6, learned_kwh=46.0, load=_load(1.0), grid=False)
    assert result.alert is EnergyAlert.EMERGENCY
    assert result.runtime_minutes == pytest.approx(23 * 60, abs=1.0)


def test_emergency_runtime_exactly_at_the_limit_is_off():
    # Dyadic figures make the 5-minute walk land on 1440.0 min exactly:
    # (0.75 - 0.25) x 36 kWh = 18 kWh at 0.75 kW = 24 h = the limit.
    battery = BatteryConfig(
        nominal_capacity_kwh=36.0, purchase_price_eur=3000.0, rated_cycle_life=6000,
        max_charge_power_kw=5.0, max_discharge_power_kw=5.0, min_soc=0.25, max_soc=1.0,
        round_trip_efficiency=0.9,
    )
    result = _run(soc=0.75, learned_kwh=36.0, battery=battery, load=_load(0.75), grid=False)
    assert result.runtime_minutes == 24 * 60
    assert result.emergency_limit_hours == 24.0
    assert result.alert is None


def test_emergency_runtime_over_the_limit_is_off():
    result = _run(soc=0.6, learned_kwh=49.0, load=_load(1.0), grid=False)  # 24.5 h
    assert result.alert is None
    assert result.runtime_minutes == pytest.approx(24.5 * 60, abs=1.0)


def test_emergency_runtime_lasting_past_the_walk_horizon_is_off():
    result = _run(soc=0.9, learned_kwh=500.0, load=_load(0.5), grid=False)
    assert result.alert is None
    assert result.runtime_minutes is None


@pytest.mark.parametrize("grid", [True, None])
def test_emergency_needs_the_grid_reported_down(grid: bool | None):
    result = _run(soc=0.2, learned_kwh=10.0, load=_load(1.0), grid=grid)  # 1 h runtime
    assert result.alert is None
    assert result.grid_available is grid


def test_emergency_uses_the_learned_capacity_not_the_configured_one():
    # Configured 100 kWh would last 50 h; the learned 20 kWh lasts 10 h.
    short = _run(soc=0.6, configured_kwh=100.0, learned_kwh=20.0, load=_load(1.0), grid=False)
    assert short.alert is EnergyAlert.EMERGENCY
    # Configured 10 kWh would last 5 h; the learned 60 kWh lasts 30 h.
    long = _run(soc=0.6, configured_kwh=10.0, learned_kwh=60.0, load=_load(1.0), grid=False)
    assert long.alert is None
    assert long.remaining_kwh_usable == pytest.approx(30.0)


def test_emergency_follows_the_base_load_hour_by_hour():
    # 5 kW for the first two hours, then 0.1 kW: 10.2 kWh usable lasts 2 h + 0.2 kWh / 0.1 kW = 4 h.
    load = _load(5.0, 5.0, 0.1)
    short = _run(soc=0.6, learned_kwh=20.4, load=load, grid=False,
                 config=PriceLevelConfig(emergency_hours=5.0))
    assert short.runtime_minutes == pytest.approx(4 * 60, abs=1.0)
    assert short.alert is EnergyAlert.EMERGENCY
    assert _run(soc=0.6, learned_kwh=20.4, load=load, grid=False,
                config=PriceLevelConfig(emergency_hours=3.0)).alert is None


def test_emergency_battery_at_or_below_min_soc_is_zero_runtime():
    result = _run(soc=_MIN_SOC, learned_kwh=10.0, load=_load(1.0), grid=False)
    assert result.alert is EnergyAlert.EMERGENCY
    assert result.runtime_minutes == 0.0


def test_emergency_form_maximum_equals_the_walk_horizon():
    assert MAX_PRICE_LEVEL_EMERGENCY_HOURS == DEFAULT_HORIZON_HOURS


def test_emergency_needs_soc_capacity_and_base_load():
    assert _run(soc=None, grid=False).alert is None
    assert _run(learned_kwh=None, grid=False).alert is None
    no_profile = energy_alert(
        schedule=None, price_series=None, battery_status=_status(0.2), learned_capacity_kwh=10.0,
        battery_config=_BATTERY, base_load_profile=None, grid_available=False,
        config=_CONFIG, local_tz=UTC, now=_T0,
    )
    assert no_profile.alert is None


def test_emergency_needs_no_prices_and_no_plan():
    result = _run(plan=None, prices=None, soc=0.2, load=_load(1.0), grid=False)
    assert result.alert is EnergyAlert.EMERGENCY


# --- Precedence ----------------------------------------------------------------

def test_emergency_outranks_excess():
    result = _run(plan=_plan((1.00, 2.0)), prices=_prices(1), soc=0.55, learned_kwh=5.0,
                  load=_load(1.0), grid=False)
    assert result.alert is EnergyAlert.EMERGENCY
    assert result.excess is not None  # excess still holds; it is the alert that is outranked


def test_excess_is_the_alert_when_the_grid_is_up():
    result = _run(plan=_plan((1.00, 2.0)), prices=_prices(1), soc=0.55, learned_kwh=5.0,
                  load=_load(1.0), grid=True)
    assert result.alert is EnergyAlert.EXCESS


def test_neither_state_leaves_the_alert_empty_for_the_price_class():
    assert _run(plan=_plan((0.6, 0.0)), prices=_prices(1), soc=0.55).alert is None
