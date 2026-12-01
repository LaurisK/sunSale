"""Tests for stage 3, the house reserve: the next days' house load does not run on expensive power.

Pure Python, no HA required. The scenarios drive ``optimize_schedule`` over an hourly,
dark (no sun) horizon on 2024-01-15 (UTC) on a 10 kWh battery limited to 1 kW both ways,
so one GridCharge slot moves 1 kWh of storage. A slot buys for ``1.21 x spot + 0.0484``;
the terminal discount is 0, so the flat terminal value is 0 and the reserve's value is
``saving ratio x median buy - wear`` alone. The house load H is what the grid supplies
and the drain D what the battery spends supplying it; the saving ratio is H / D.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, timedelta
from statistics import median
from types import SimpleNamespace

import pytest

from custom_components.sun_sale.contract.models import (
    BaseLoadProfile,
    BaseLoadSlot,
    BatteryState,
    CalculationResult,
    DegradationCost,
    GenerationSeries,
    GenerationSlot,
    Precharge,
    PriceSeries,
    RunningBuyAverage,
    RunningSellAverage,
    Schedule,
    SchedulePolicy,
    StorageMode,
)
from custom_components.sun_sale.inbound.pricing import build_price_series
from custom_components.sun_sale.pipeline.battery import degradation_cost_per_kwh
from custom_components.sun_sale.pipeline.calculation import calculate
from custom_components.sun_sale.pipeline.dag_engine import NodeContext
from custom_components.sun_sale.pipeline.nodes.tier4 import ScheduleNode
from custom_components.sun_sale.pipeline.schedule import (
    LoadReserve,
    estimate_load_reserve_kwh,
    optimize_schedule,
)
from tests.conftest import (
    BASE_DT,
    default_battery_config,
    default_battery_state,
    default_tariff_config,
    make_price,
)

NOW = BASE_DT
STAGE_HOUSE_RESERVE = 3
_CAP_KWH = 10.0
_FLOOR_SOC = 0.10
_LUMP_KWH = 1.0          # one GridCharge hour at 1 kW

# Hourly spots, 10 slots. Buy = 1.21 x spot + 0.0484: five dear hours at 0.4114,
# one middling at 0.1452 (h5) and four cheap ones at 0.0726 (h6-h9). Median buy 0.2783.
# The cheap hours come last, so no later hour drains what they buy.
_SPOTS_CHEAP_AT_END = [0.30] * 5 + [0.08] + [0.02] * 4


def _profile(drain_kw: float | None, house_load_kw: float | None) -> BaseLoadProfile | None:
    """A baseload profile with the same house load and drain in every local hour."""
    if drain_kw is None:
        return None
    return BaseLoadProfile(
        slots=tuple(
            BaseLoadSlot(
                hour=h, baseload_kw=drain_kw, sample_count=1, is_fallback=False,
                house_load_kw=house_load_kw,
            )
            for h in range(24)
        ),
        fallback_kw=drain_kw, overall_p10_kw=drain_kw, overall_median_kw=drain_kw,
        confidence=1.0, sample_count=1, distinct_days=1, computed_at=NOW,
    )


def _plan(
    spots: list[float], soc: float, load_reserve: LoadReserve | None, *,
    house_load_kw: float | None = 0.18, drain_kw: float | None = 0.30, **kwargs,
):
    """Run the planner on a dark horizon; returns (price series, wear per kWh, schedule)."""
    battery = replace(
        default_battery_config(), max_charge_power_kw=1.0, max_discharge_power_kw=1.0,
    )
    state = default_battery_state(soc)
    wear = degradation_cost_per_kwh(battery, state)
    prices = build_price_series(
        [make_price(h, spot) for h, spot in enumerate(spots)],
        default_tariff_config(), now=NOW,
    )
    calc = calculate(prices, GenerationSeries(slots=()), NOW)
    kwargs.setdefault("terminal_value_discount", 0.0)
    schedule = optimize_schedule(
        prices, calc, battery, state, wear, NOW,
        base_load_profile=_profile(drain_kw, house_load_kw), local_tz=UTC,
        load_reserve=load_reserve, **kwargs,
    )
    return prices, wear, schedule


def _stage_3_hours(schedule: Schedule) -> list[int]:
    return [s.start.hour for s in schedule.slots if s.stage == STAGE_HOUSE_RESERVE]


def _end_kwh(schedule: Schedule) -> float:
    """Energy above the planning floor the plan ends with."""
    return (schedule.slots[-1].expected_soc_after - _FLOOR_SOC) * _CAP_KWH


def _precharge(average: float, target_soc: float) -> Precharge:
    """An armed stock-up (stage 2) with the given buy average and target."""
    return Precharge(
        average=RunningBuyAverage(average, NOW.date()), active=True, target_soc=target_soc,
    )


# ---------------------------------------------------------------------------
# The reserve and its saving ratio
# ---------------------------------------------------------------------------


def _gen_with_totals(**totals: float) -> GenerationSeries:
    """Tomorrow's slots at 1 kWh in hours 10-13, plus the given daily totals."""
    tomorrow = NOW + timedelta(days=1)
    return GenerationSeries(
        slots=tuple(
            GenerationSlot(
                start=tomorrow.replace(hour=h), end=tomorrow.replace(hour=h) + timedelta(hours=1),
                expected_kwh=1.0,
            )
            for h in range(10, 14)
        ),
        total_tomorrow_kwh=4.0, **totals,
    )


def _reserve_of(profile: BaseLoadProfile, **kwargs) -> LoadReserve:
    """The reserve for one dark day (d2) after a horizon ending at NOW + 2 days."""
    return estimate_load_reserve_kwh(
        _gen_with_totals(total_d2_kwh=20.0), profile,
        horizon_end=NOW + timedelta(days=2), now=NOW, local_tz=UTC, eff=0.9, days=1, **kwargs,
    )


def test_reserve_reports_the_grid_kwh_the_house_would_buy_beside_the_storage_kwh():
    """20 dark hours, H 0.18 kW and D 0.30 kW: 6 storage kWh against 3.6 grid kWh."""
    reserve = _reserve_of(_profile(0.30, 0.18))
    assert reserve.storage_kwh == pytest.approx(20 * 0.30)
    assert reserve.house_kwh == pytest.approx(20 * 0.18)


def test_reserve_without_a_house_load_split_saves_the_round_trip_efficiency():
    """A profile with no learned house load: the grid kWh per storage kWh is the efficiency."""
    reserve = _reserve_of(_profile(0.30, None))
    assert reserve.house_kwh / reserve.storage_kwh == pytest.approx(0.9)


def test_reserve_leaves_out_the_hours_the_sun_covers():
    """A sunny hour that covers the house load adds neither storage nor grid kWh."""
    dark = _reserve_of(_profile(0.30, 0.18))
    sunny_hours = 4          # hours 10-13 carry the day's 20 kWh: 5 kWh each, far above H
    assert dark.house_kwh == pytest.approx((24 - sunny_hours) * 0.18)


# ---------------------------------------------------------------------------
# Stage 3 buys the remainder where it is worth it
# ---------------------------------------------------------------------------


def test_stage_3_buys_only_in_slots_priced_under_the_saving_ratio_bar():
    """H 0.18 / D 0.30 (ratio 0.6), stock-up idle: stage 3 buys where p + 2 x wear < 0.6 x median buy."""
    prices, wear, schedule = _plan(
        _SPOTS_CHEAP_AT_END, _FLOOR_SOC, LoadReserve(storage_kwh=3.0, house_kwh=1.8),
        precharge=_precharge(average=0.05, target_soc=0.5),
    )
    bar = 0.6 * median(s.buy_eur_kwh for s in prices.slots)
    bought = [s for s in schedule.slots if s.stage == STAGE_HOUSE_RESERVE]
    assert bought, "stage 3 bought nothing although cheap slots clear the bar"
    for slot, price in zip(schedule.slots, prices.slots, strict=True):
        if slot.stage == STAGE_HOUSE_RESERVE:
            assert slot.mode is StorageMode.GridCharge
            assert price.buy_eur_kwh + 2 * wear < bar, f"hour {slot.start.hour} priced over the bar"
    assert schedule.house_reserve is not None
    assert schedule.house_reserve.active is True
    assert schedule.house_reserve.saving_ratio == pytest.approx(0.6)
    assert schedule.house_reserve.value_eur_kwh == pytest.approx(bar - wear)


def test_stage_3_buys_no_more_than_the_remainder_and_one_lump():
    """The plan ends holding the reserve to within one GridCharge lump, not far above it."""
    reserve_kwh = 2.0
    _, _, schedule = _plan(
        _SPOTS_CHEAP_AT_END, _FLOOR_SOC, LoadReserve(storage_kwh=reserve_kwh, house_kwh=1.2),
    )
    assert _stage_3_hours(schedule), "stage 3 bought nothing"
    assert _end_kwh(schedule) <= reserve_kwh + _LUMP_KWH + 1e-6


def test_a_thin_saving_ratio_buys_nothing_at_prices_that_clear_a_dear_one():
    """H 0.05 / D 0.15 (ratio 0.33): the same cheap slots no longer clear the bar."""
    prices, wear, thin = _plan(
        _SPOTS_CHEAP_AT_END, _FLOOR_SOC, LoadReserve(storage_kwh=3.0, house_kwh=1.0),
        house_load_kw=0.05, drain_kw=0.15,
    )
    assert _stage_3_hours(thin) == []
    assert thin.house_reserve is not None
    assert thin.house_reserve.saving_ratio == pytest.approx(1.0 / 3.0)
    assert thin.house_reserve.value_eur_kwh == pytest.approx(
        thin.house_reserve.saving_ratio * median(s.buy_eur_kwh for s in prices.slots) - wear,
    )


def test_a_higher_saving_ratio_buys_slots_a_lower_one_leaves():
    """Ratio 0.9 (no split) clears the 0.1452 slot that ratio 0.6 leaves, when the cheap ones run out."""
    spots = [0.30] * 5 + [0.02] * 1 + [0.08] * 4
    reserve = LoadReserve(storage_kwh=3.0, house_kwh=1.8)
    _, _, learned = _plan(spots, _FLOOR_SOC, reserve)
    _, _, undivided = _plan(
        spots, _FLOOR_SOC, LoadReserve(storage_kwh=3.0, house_kwh=2.7),
        house_load_kw=None, drain_kw=0.30,
    )
    assert len(_stage_3_hours(undivided)) > len(_stage_3_hours(learned))


def test_the_reserve_is_repriced_even_when_stage_3_buys_nothing():
    """Reserve already held: no purchase, yet the planner values it at what it saves the house."""
    _, _, schedule = _plan(
        _SPOTS_CHEAP_AT_END, 0.4, LoadReserve(storage_kwh=1.0, house_kwh=0.6),
        house_load_kw=None, drain_kw=None,
    )
    assert _stage_3_hours(schedule) == []
    assert schedule.house_reserve is not None
    assert schedule.house_reserve.active is False
    assert schedule.terminal.reserve_eur_kwh == pytest.approx(schedule.house_reserve.value_eur_kwh)


def test_the_reserve_is_priced_at_its_value_even_when_the_refill_price_is_higher():
    """Ratio 0.33: the reserve saves less than a cheap refill costs, and the price is the saving."""
    prices, wear, schedule = _plan(
        _SPOTS_CHEAP_AT_END, 0.4, LoadReserve(storage_kwh=3.0, house_kwh=1.0),
        house_load_kw=None, drain_kw=None,
    )
    refill = min(s.buy_eur_kwh for s in prices.slots) + wear
    assert schedule.house_reserve is not None
    assert refill > schedule.house_reserve.value_eur_kwh, "not the geometry under test"
    assert schedule.terminal.reserve_eur_kwh == pytest.approx(schedule.house_reserve.value_eur_kwh)


def test_a_grid_charge_priced_over_the_bar_is_a_trade_and_not_tagged_as_the_reserve():
    """Cheap slots over the bar are bought to cover dear hours later; stage 3 does not claim them."""
    spots = [0.30] * 3 + [0.02] * 5 + [0.5] * 2
    prices, wear, schedule = _plan(
        spots, _FLOOR_SOC, LoadReserve(storage_kwh=3.0, house_kwh=1.8),
    )
    assert schedule.house_reserve is not None
    assert schedule.house_reserve.active is True
    bar = schedule.house_reserve.value_eur_kwh - wear
    charges = [
        (slot, price) for slot, price in zip(schedule.slots, prices.slots, strict=True)
        if slot.mode is StorageMode.GridCharge
    ]
    over_bar = [slot for slot, price in charges if price.buy_eur_kwh > bar]
    assert over_bar, "no GridCharge over the bar, so this is not the geometry under test"
    assert all(slot.stage == 6 for slot in over_bar)
    assert all(
        price.buy_eur_kwh < bar for slot, price in charges if slot.stage == STAGE_HOUSE_RESERVE
    )


# ---------------------------------------------------------------------------
# Stage 2 (stock-up) and stage 3 share the cheap slots
# ---------------------------------------------------------------------------


_THREE_CHEAP_SLOTS = [0.30] * 4 + [0.08] + [0.02] * 3


def test_stage_3_buys_the_rest_after_stage_2_when_the_reserve_is_larger_than_the_target():
    """Stock-up target 20 %, reserve 3 kWh: stage 2 buys first, stage 3 adds only what is left."""
    _, _, schedule = _plan(
        _THREE_CHEAP_SLOTS, _FLOOR_SOC, LoadReserve(storage_kwh=3.0, house_kwh=1.8),
        precharge=_precharge(average=0.10, target_soc=0.20),
    )
    stages = [s.stage for s in schedule.slots if s.mode is StorageMode.GridCharge]
    assert 2 in stages, "stage 2 did not buy, so this is not the geometry under test"
    assert STAGE_HOUSE_RESERVE in stages
    assert schedule.house_reserve is not None
    assert schedule.house_reserve.end_kwh_before is not None
    assert schedule.house_reserve.remainder_kwh == pytest.approx(
        3.0 - schedule.house_reserve.end_kwh_before,
    )
    assert _end_kwh(schedule) <= 3.0 + _LUMP_KWH + 1e-6


def test_stage_3_buys_nothing_when_the_stock_up_target_already_covers_the_reserve():
    """Stock-up target 30 % = 2 kWh >= the 2 kWh reserve: stage 3 is inactive."""
    _, _, schedule = _plan(
        _THREE_CHEAP_SLOTS, _FLOOR_SOC, LoadReserve(storage_kwh=2.0, house_kwh=1.2),
        precharge=_precharge(average=0.10, target_soc=0.30),
    )
    assert any(s.stage == 2 for s in schedule.slots), "stage 2 did not buy"
    assert _stage_3_hours(schedule) == []
    assert schedule.house_reserve is not None
    assert schedule.house_reserve.active is False
    assert schedule.house_reserve.remainder_kwh == 0.0


# ---------------------------------------------------------------------------
# Later stages keep the reserve
# ---------------------------------------------------------------------------


def test_the_sell_bar_does_not_sell_the_reserve_at_less_than_it_saves_the_house():
    """Battery holds exactly the reserve; sales between the refill price and the saving stay unsold.

    Spot 0.21 sells at 0.185, worth 0.125 per storage kWh after efficiency and wear: over the
    capped refill price (0.114, the cheap h0 slot plus wear) but under what the reserve saves
    the house (0.23). With the gate open (average 0.05) the sell-bar stage would still sell the
    reserve at the capped price, as no GridCharge is left to refill it.
    """
    spots = [0.02] + [0.21] * 6 + [0.26]
    reserve = LoadReserve(storage_kwh=3.0, house_kwh=2.7)
    _, _, schedule = _plan(
        spots, _FLOOR_SOC + reserve.storage_kwh / _CAP_KWH, reserve,
        house_load_kw=None, drain_kw=None,
        running_average=RunningSellAverage(0.05, NOW.date()), discharge_gate_enabled=True,
    )
    assert not any(s.stage == 5 for s in schedule.slots)
    assert _end_kwh(schedule) >= reserve.storage_kwh - _LUMP_KWH


# ---------------------------------------------------------------------------
# Off, and no purchase possible
# ---------------------------------------------------------------------------


def test_with_load_reserve_off_there_is_no_house_reserve_report():
    _, _, schedule = _plan(_SPOTS_CHEAP_AT_END, _FLOOR_SOC, None)
    assert schedule.house_reserve is None
    assert _stage_3_hours(schedule) == []


def test_without_grid_charging_stage_3_buys_nothing_and_reports_inactive():
    _, _, schedule = _plan(
        _SPOTS_CHEAP_AT_END, _FLOOR_SOC, LoadReserve(storage_kwh=3.0, house_kwh=1.8),
        allow_grid_charging=False,
    )
    assert _stage_3_hours(schedule) == []
    assert schedule.house_reserve is not None
    assert schedule.house_reserve.active is False


def test_a_zero_reserve_leaves_the_plan_to_the_other_stages():
    _, _, with_zero = _plan(_SPOTS_CHEAP_AT_END, _FLOOR_SOC, LoadReserve(0.0, 0.0))
    _, _, without = _plan(_SPOTS_CHEAP_AT_END, _FLOOR_SOC, None)
    assert [s.mode for s in with_zero.slots] == [s.mode for s in without.slots]
    assert with_zero.house_reserve is not None
    assert with_zero.house_reserve.active is False


# ---------------------------------------------------------------------------
# ScheduleNode hands the reserve to the planner and publishes the stage's report
# ---------------------------------------------------------------------------


def _node_context(*, load_reserve_days: int) -> NodeContext:
    """A NodeContext with what ScheduleNode reads: a dark two-day forecast and a split house load."""
    battery = default_battery_config()
    state = default_battery_state(_FLOOR_SOC)
    prices = build_price_series(
        [make_price(h, 0.30 if h < 12 else 0.05) for h in range(24)],
        default_tariff_config(), now=NOW,
    )
    generation = GenerationSeries(
        slots=(), total_today_kwh=1.0, total_tomorrow_kwh=1.0, total_d2_kwh=1.0,
        total_d3_kwh=1.0,
    )
    primary = {
        PriceSeries: prices,
        CalculationResult: calculate(prices, generation, NOW),
        BatteryState: state,
        DegradationCost: DegradationCost(value_kwh=degradation_cost_per_kwh(battery, state)),
        BaseLoadProfile: _profile(0.30, 0.18),
        GenerationSeries: generation,
        SchedulePolicy: SchedulePolicy(load_reserve_days=load_reserve_days),
    }
    config = SimpleNamespace(local_tz=UTC, battery=battery, latitude=None, longitude=None)
    return NodeContext(primary=primary, secondary={}, config=config, now=NOW)


async def test_node_reports_the_house_reserve_with_the_learned_saving_ratio():
    schedule = await ScheduleNode()._compute(_node_context(load_reserve_days=2))
    assert schedule.house_reserve is not None
    assert schedule.house_reserve.reserve_kwh > 0
    assert schedule.house_reserve.saving_ratio == pytest.approx(0.6)


async def test_node_reports_no_house_reserve_at_zero_load_reserve_days():
    schedule = await ScheduleNode()._compute(_node_context(load_reserve_days=0))
    assert schedule.house_reserve is None
    assert schedule.terminal is not None
    assert schedule.terminal.reserve_kwh == 0.0


async def test_node_sizes_the_reserve_for_one_day_when_set_to_one():
    one = await ScheduleNode()._compute(_node_context(load_reserve_days=1))
    two = await ScheduleNode()._compute(_node_context(load_reserve_days=2))
    assert one.house_reserve is not None and two.house_reserve is not None
    assert 0 < one.house_reserve.reserve_kwh < two.house_reserve.reserve_kwh
