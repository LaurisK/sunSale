"""Tests for the buy order (stage 4): the stakeholder's X kWh bought within N hours.

Pure Python plus fakes for the one store; no HA required. The planner scenarios drive
``optimize_schedule`` over an hourly, dark (no sun) horizon of ten slots on 2024-01-15
(UTC) on a 10 kWh battery limited to 1 kW both ways, so one GridCharge slot moves 1 kWh
of storage. A slot buys for ``1.21 x spot + 0.0484`` and sells for ``spot - 0.025``;
at a spot of 0.10 or less nothing sells above the battery's cycle cost (0.0926), so no
stage but the order trades unless a test raises a spot on purpose.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.sun_sale.contract.models import (
    BaseLoadProfile,
    BaseLoadSlot,
    BatteryState,
    BuyOrder,
    CalculationResult,
    DegradationCost,
    DerivedPowerHistory,
    DerivedPowerSample,
    GenerationSeries,
    GenerationSlot,
    PriceSeries,
    RunningSellAverage,
    Schedule,
    SchedulePolicy,
    StorageMode,
)
from custom_components.sun_sale.inbound.pricing import build_price_series
from custom_components.sun_sale.orchestration.coordinator import SunSaleCoordinator
from custom_components.sun_sale.orchestration.cycle_steps import BuyOrderStep, ScheduleKnobs
from custom_components.sun_sale.orchestration.store_codecs import (
    _deserialize_buy_order,
    _serialize_buy_order,
)
from custom_components.sun_sale.pipeline.battery import degradation_cost_per_kwh
from custom_components.sun_sale.pipeline.calculation import calculate
from custom_components.sun_sale.pipeline.dag_engine import NodeContext
from custom_components.sun_sale.pipeline.nodes.tier4 import ScheduleNode
from custom_components.sun_sale.pipeline.schedule import LoadReserve, optimize_schedule
from tests.conftest import (
    BASE_DT,
    default_battery_config,
    default_battery_state,
    default_tariff_config,
    make_price,
)
from tools.checks.schedule import _check_buy_order

NOW = BASE_DT
STAGE_BUY_ORDER = 4
STAGE_SELL_BAR = 5
_CAP_KWH = 10.0
_FLOOR_SOC = 0.10
_LUMP_KWH = 1.0          # one GridCharge hour at 1 kW

# No slot sells above the cycle cost; hours 2-6 are the five cheapest of an eight-hour
# window, hours 8 and 9 (after it) are the cheapest of all.
_SPOTS_CHEAP_NIGHT = [0.10, 0.10, 0.05, 0.04, 0.045, 0.035, 0.055, 0.10, 0.01, 0.01]
# Cheap hours 6-9 at 0.0726 buy; the other hours 0.1694 buy.
_SPOTS_CHEAP_AT_END = [0.10] * 6 + [0.02] * 4


def _order(kwh: float, hours: float, *, remaining: float | None = None) -> BuyOrder:
    """An order placed at NOW for ``kwh`` due ``hours`` later."""
    return BuyOrder(
        placed_kwh=kwh, placed_at=NOW, deadline=NOW + timedelta(hours=hours),
        remaining_kwh=kwh if remaining is None else remaining, counted_until=NOW,
    )


def _profile(drain_kw: float | None) -> BaseLoadProfile | None:
    """A baseload profile with the same drain (and house load) in every local hour."""
    if drain_kw is None:
        return None
    return BaseLoadProfile(
        slots=tuple(
            BaseLoadSlot(
                hour=h, baseload_kw=drain_kw, sample_count=1, is_fallback=False,
                house_load_kw=drain_kw,
            )
            for h in range(24)
        ),
        fallback_kw=drain_kw, overall_p10_kw=drain_kw, overall_median_kw=drain_kw,
        confidence=1.0, sample_count=1, distinct_days=1, computed_at=NOW,
    )


def _plan(
    spots: list[float], soc: float, order: BuyOrder | None, *,
    drain_kw: float | None = None, sun_kwh_by_hour: dict[int, float] | None = None, **kwargs,
) -> Schedule:
    """Run the planner on the hourly horizon, dark unless ``sun_kwh_by_hour`` says otherwise."""
    battery = replace(
        default_battery_config(), max_charge_power_kw=1.0, max_discharge_power_kw=1.0,
    )
    state = default_battery_state(soc)
    wear = degradation_cost_per_kwh(battery, state)
    prices = build_price_series(
        [make_price(h, spot) for h, spot in enumerate(spots)], default_tariff_config(), now=NOW,
    )
    generation = GenerationSeries(slots=tuple(
        GenerationSlot(
            start=NOW + timedelta(hours=hour), end=NOW + timedelta(hours=hour + 1),
            expected_kwh=kwh,
        )
        for hour, kwh in (sun_kwh_by_hour or {}).items()
    ))
    calc = calculate(prices, generation, NOW)
    kwargs.setdefault("terminal_value_discount", 0.0)
    return optimize_schedule(
        prices, calc, battery, state, wear, NOW,
        base_load_profile=_profile(drain_kw), local_tz=UTC, buy_order=order, **kwargs,
    )


def _stage_4_hours(schedule: Schedule) -> list[int]:
    return [s.start.hour for s in schedule.slots if s.stage == STAGE_BUY_ORDER]


def _soc_at_end_of_hour(schedule: Schedule, hour: int) -> float:
    return schedule.slots[hour].expected_soc_after


# ---------------------------------------------------------------------------
# Stage 4 in the planner
# ---------------------------------------------------------------------------


def test_the_order_is_bought_in_the_cheapest_slots_of_its_window_and_none_after_the_deadline():
    schedule = _plan(_SPOTS_CHEAP_NIGHT, 0.30, _order(5.0, 8))
    hours = _stage_4_hours(schedule)
    assert hours == [2, 3, 4, 5, 6], f"stage-4 slots {hours}, not the five cheapest of the window"
    assert all(schedule.slots[h].mode is StorageMode.GridCharge for h in hours)
    assert schedule.buy_order is not None
    assert schedule.buy_order.planned_kwh == pytest.approx(5.0, abs=_LUMP_KWH)
    assert all(
        s.stage != STAGE_BUY_ORDER for s in schedule.slots[8:]
    ), "stage 4 bought after the deadline"


def test_the_order_buys_nothing_after_the_deadline_even_where_stored_energy_keeps_a_value():
    """Hours 8 and 9 buy at 0.0726, under what energy left at the end is worth: other stages may take them."""
    spots = [0.20] * 8 + [0.02, 0.02]
    schedule = _plan(spots, _FLOOR_SOC, _order(2.0, 8), terminal_value_discount=1.0)
    hours = _stage_4_hours(schedule)
    assert hours, "geometry: the order buys nothing"
    assert all(h < 8 for h in hours), f"stage-4 slots {hours} after the deadline"


def test_the_order_lifts_the_charge_at_the_deadline_by_the_ordered_energy():
    without = _plan(_SPOTS_CHEAP_NIGHT, 0.30, None)
    with_order = _plan(_SPOTS_CHEAP_NIGHT, 0.30, _order(5.0, 8))
    gained_kwh = (
        _soc_at_end_of_hour(with_order, 7) - _soc_at_end_of_hour(without, 7)
    ) * _CAP_KWH
    assert gained_kwh == pytest.approx(5.0, abs=_LUMP_KWH)


def test_the_order_sits_on_top_of_what_the_house_reserve_holds():
    reserve = LoadReserve(storage_kwh=2.0, house_kwh=2.0)
    without = _plan(_SPOTS_CHEAP_AT_END, _FLOOR_SOC, None, load_reserve=reserve)
    with_order = _plan(_SPOTS_CHEAP_AT_END, _FLOOR_SOC, _order(2.0, 10), load_reserve=reserve)
    assert any(s.stage == 3 for s in without.slots), "geometry: stage 3 buys nothing"
    gained_kwh = (
        _soc_at_end_of_hour(with_order, 9) - _soc_at_end_of_hour(without, 9)
    ) * _CAP_KWH
    assert gained_kwh >= 2.0 - _LUMP_KWH, (
        f"the order added {gained_kwh:.2f} kWh to what stage 3 holds, not 2 kWh"
    )
    assert [s.stage for s in without.slots if s.stage == 3] == [
        s.stage for s in with_order.slots if s.stage == 3
    ], "the order took the slots stage 3 chose"


def test_the_order_is_bought_on_top_of_the_charge_the_battery_keeps_for_the_house():
    """A battery that drains 0.3 kW into the house must still end the window 2 kWh above the plain plan."""
    without = _plan(_SPOTS_CHEAP_NIGHT, 0.60, None, drain_kw=0.3)
    with_order = _plan(_SPOTS_CHEAP_NIGHT, 0.60, _order(2.0, 8), drain_kw=0.3)
    gained_kwh = (
        _soc_at_end_of_hour(with_order, 7) - _soc_at_end_of_hour(without, 7)
    ) * _CAP_KWH
    assert gained_kwh >= 2.0 - _LUMP_KWH


def test_the_energy_bought_for_the_order_is_not_held_back_so_a_later_sale_may_use_it():
    """A sell slot after the deadline above the bar sells the order's energy: no hold at the end."""
    spots = [0.20] * 6 + [0.325] + [0.20] * 3
    average = RunningSellAverage(0.25, NOW.date())
    kwargs = dict(discharge_gate_enabled=True, running_average=average)
    without = _plan(spots, _FLOOR_SOC, None, **kwargs)
    with_order = _plan(spots, _FLOOR_SOC, _order(3.0, 4), **kwargs)
    assert without.slots[6].mode is not StorageMode.Discharge, "geometry: sells with no order"
    assert with_order.slots[6].mode is StorageMode.Discharge
    assert with_order.slots[6].stage == STAGE_SELL_BAR
    assert 0 < len(_stage_4_hours(with_order)) <= 4, "geometry: the order buys nothing in its window"


def test_a_deadline_between_slot_ends_makes_the_last_whole_slot_the_window():
    order = replace(_order(5.0, 0), deadline=NOW + timedelta(hours=4, minutes=30))
    schedule = _plan(_SPOTS_CHEAP_NIGHT, 0.30, order)
    assert schedule.buy_order is not None
    assert schedule.buy_order.boundary == NOW + timedelta(hours=4)
    assert max(_stage_4_hours(schedule)) < 4


def test_a_deadline_after_the_horizon_puts_the_boundary_at_the_end_of_the_plan():
    schedule = _plan(_SPOTS_CHEAP_NIGHT, 0.30, _order(3.0, 48))
    assert schedule.buy_order is not None
    assert schedule.buy_order.boundary == NOW + timedelta(hours=10)
    assert schedule.buy_order.active is True


def test_the_price_of_the_order_tops_the_dearest_buy_of_the_window():
    schedule = _plan(_SPOTS_CHEAP_NIGHT, 0.30, _order(5.0, 8))
    prices = build_price_series(
        [make_price(h, s) for h, s in enumerate(_SPOTS_CHEAP_NIGHT)], default_tariff_config(), now=NOW,
    )
    window_buys = [p.buy_eur_kwh for p in prices.slots[:8]]
    assert schedule.buy_order is not None
    assert schedule.buy_order.price_eur_kwh > max(window_buys)


def test_without_grid_charging_the_order_buys_nothing_and_is_reported_inactive():
    schedule = _plan(_SPOTS_CHEAP_NIGHT, 0.30, _order(5.0, 8), allow_grid_charging=False)
    assert _stage_4_hours(schedule) == []
    assert schedule.buy_order is not None
    assert schedule.buy_order.active is False
    assert schedule.buy_order.remaining_kwh == 5.0


def test_an_order_past_its_deadline_buys_nothing_and_is_reported_inactive():
    schedule = _plan(_SPOTS_CHEAP_NIGHT, 0.30, _order(5.0, -1))
    assert _stage_4_hours(schedule) == []
    assert schedule.buy_order is not None
    assert schedule.buy_order.active is False


@pytest.mark.parametrize("order", [None, _order(5.0, 8, remaining=0.0), _order(0.0, 8)])
def test_no_order_or_a_spent_one_leaves_the_plan_to_the_other_stages(order):
    plain = _plan(_SPOTS_CHEAP_NIGHT, 0.30, None)
    schedule = _plan(_SPOTS_CHEAP_NIGHT, 0.30, order)
    assert [s.mode for s in schedule.slots] == [s.mode for s in plain.slots]
    assert schedule.buy_order is None


def test_the_order_never_discharges_the_battery_to_the_grid_for_itself():
    """Stage 4 only buys: any Discharge in the plan comes from another stage."""
    schedule = _plan(_SPOTS_CHEAP_NIGHT, 0.80, _order(5.0, 8))
    assert all(s.stage != STAGE_BUY_ORDER for s in schedule.slots if s.mode is StorageMode.Discharge)


def _stage_4_kwh(schedule: Schedule) -> float:
    """Storage kWh the stage-4 GridCharge slots of the plan move."""
    return sum(s.power_kw for s in schedule.slots if s.stage == STAGE_BUY_ORDER)


def _check_of(schedule: Schedule):
    """Run the deep check's buy-order test on the plan, as the debug view would hand it over."""
    assert schedule.buy_order is not None
    order = schedule.buy_order
    return _check_buy_order(
        SimpleNamespace(
            inputs={}, pipeline={"pricing": {
                "resolution_s": 3600,
                "slots": [
                    {"start": (NOW + timedelta(hours=h)).isoformat(), "buy": 0.1, "priced": True}
                    for h in range(len(schedule.slots))
                ],
            }},
        ),
        {
            "active": order.active, "remaining_kwh": order.remaining_kwh,
            "deadline": order.deadline.isoformat(), "price_eur_kwh": order.price_eur_kwh,
            "planned_kwh": order.planned_kwh,
        },
        [
            {
                "start": s.start.isoformat(), "end": s.end.isoformat(), "stage": s.stage,
                "mode": "grid_charge" if s.mode is StorageMode.GridCharge else s.mode.value,
                "power_kw": s.power_kw,
            }
            for s in schedule.slots
        ],
    )


# Hours 0-1 and 6-7 are dark and cheap (0.0726 / 0.0847 buy), the sun hours 2-5 and the
# deadline hours are dearer; the order buys in hours 0 and 1.
_SPOTS_DARK_CHEAP_AT_BOTH_ENDS = [0.02, 0.03, 0.10, 0.10, 0.10, 0.10, 0.05, 0.06, 0.20, 0.20]
_SUN_KWH_BY_HOUR = {2: 1.5, 3: 1.5, 4: 1.5, 5: 1.5}


def test_the_order_buys_its_kwh_from_the_grid_when_the_sun_fills_the_battery_in_its_window():
    """A house drawing 0.3 kW and 4 x 1.5 kWh of sun: the sun's stored energy is not the order's."""
    schedule = _plan(
        _SPOTS_DARK_CHEAP_AT_BOTH_ENDS, 0.30, _order(2.0, 8),
        drain_kw=0.3, sun_kwh_by_hour=_SUN_KWH_BY_HOUR,
    )
    assert schedule.buy_order is not None and schedule.buy_order.active
    assert _stage_4_kwh(schedule) == pytest.approx(2.0, abs=_LUMP_KWH), (
        f"stage 4 buys {_stage_4_kwh(schedule):.2f} kWh from the grid, not the ordered 2 kWh"
    )
    assert _stage_4_hours(schedule) == [0, 1], "the order did not buy in the cheapest window slots"


def test_the_sun_the_window_stores_is_not_counted_as_the_order_when_the_battery_has_room_for_both():
    """The same order bought on a dark horizon is bought again in full when the sun comes."""
    dark = _plan(_SPOTS_DARK_CHEAP_AT_BOTH_ENDS, 0.30, _order(2.0, 8), drain_kw=0.3)
    sunny = _plan(
        _SPOTS_DARK_CHEAP_AT_BOTH_ENDS, 0.30, _order(2.0, 8),
        drain_kw=0.3, sun_kwh_by_hour=_SUN_KWH_BY_HOUR,
    )
    assert _stage_4_kwh(sunny) == pytest.approx(_stage_4_kwh(dark), abs=_LUMP_KWH)


@pytest.mark.parametrize("soc", [0.10, 0.22, 0.30, 0.50])
@pytest.mark.parametrize("drain_kw", [0.15, 0.30, 0.50])
def test_the_order_buys_its_kwh_when_the_battery_would_otherwise_idle_overnight(soc, drain_kw):
    """With StandBy open, idle slots draw no battery; the purchase is still the ordered 3 kWh."""
    spots = [0.15, 0.15, 0.05, 0.04, 0.045, 0.035, 0.055, 0.15, 0.30, 0.30]
    schedule = _plan(spots, soc, _order(3.0, 8), drain_kw=drain_kw, use_standby=True)
    assert _stage_4_kwh(schedule) == pytest.approx(3.0, abs=_LUMP_KWH), (
        f"stage 4 buys {_stage_4_kwh(schedule):.2f} kWh for a 3 kWh order"
    )
    assert all(h < 8 for h in _stage_4_hours(schedule)), "stage 4 bought after the deadline"


def test_the_deep_check_accepts_the_plan_with_sun_in_the_window():
    schedule = _plan(
        _SPOTS_DARK_CHEAP_AT_BOTH_ENDS, 0.30, _order(2.0, 8),
        drain_kw=0.3, sun_kwh_by_hour=_SUN_KWH_BY_HOUR,
    )
    assert _check_of(schedule).problems == []


@pytest.mark.parametrize("soc", [0.10, 0.22, 0.30, 0.50])
def test_the_deep_check_accepts_the_plan_that_idles_overnight(soc):
    spots = [0.15, 0.15, 0.05, 0.04, 0.045, 0.035, 0.055, 0.15, 0.30, 0.30]
    schedule = _plan(spots, soc, _order(3.0, 8), drain_kw=0.3, use_standby=True)
    assert _check_of(schedule).problems == []


# ---------------------------------------------------------------------------
# ScheduleNode hands the stored order to the planner
# ---------------------------------------------------------------------------


def _node_context(order: BuyOrder | None) -> NodeContext:
    """A NodeContext with what ScheduleNode reads, plus the buy order primary when given."""
    battery = replace(default_battery_config(), max_charge_power_kw=1.0, max_discharge_power_kw=1.0)
    state = default_battery_state(0.30)
    prices = build_price_series(
        [make_price(h, s) for h, s in enumerate(_SPOTS_CHEAP_NIGHT)], default_tariff_config(), now=NOW,
    )
    generation = GenerationSeries(slots=())
    primary = {
        PriceSeries: prices,
        CalculationResult: calculate(prices, generation, NOW),
        BatteryState: state,
        DegradationCost: DegradationCost(value_kwh=degradation_cost_per_kwh(battery, state)),
        BaseLoadProfile: _profile(0.1),
        GenerationSeries: generation,
        SchedulePolicy: SchedulePolicy(terminal_value_discount=0.0),
    }
    if order is not None:
        primary[BuyOrder] = order
    config = SimpleNamespace(local_tz=UTC, battery=battery, latitude=None, longitude=None)
    return NodeContext(primary=primary, secondary={}, config=config, now=NOW)


async def test_node_plans_the_stored_order():
    schedule = await ScheduleNode()._compute(_node_context(_order(3.0, 8)))
    assert schedule.buy_order is not None
    assert schedule.buy_order.active is True
    assert len(_stage_4_hours(schedule)) >= 2


async def test_node_with_no_order_reports_none():
    schedule = await ScheduleNode()._compute(_node_context(None))
    assert schedule.buy_order is None


# ---------------------------------------------------------------------------
# BuyOrderStep: the remaining kWh counts down from the energy really bought
# ---------------------------------------------------------------------------


class _MemoryStore:
    """A fake of ``PersistentStore``: the cached value and what was saved."""

    def __init__(self, value: BuyOrder | None = None) -> None:
        self.value = value
        self.saves: list[BuyOrder] = []

    async def save(self, value: BuyOrder) -> None:
        self.value = value
        self.saves.append(value)


def _history(*minutes_and_power: tuple[int, float, float]) -> DerivedPowerHistory:
    """Samples at ``(minutes after NOW, battery_kw, grid_net_kw)``."""
    return DerivedPowerHistory(samples=tuple(
        DerivedPowerSample(
            timestamp=NOW + timedelta(minutes=minute), ac_port_kw_signed=0.0, backup_kw=0.0,
            grid_net_kw_signed=grid, solar_kw=0.0, battery_kw_signed=battery,
        )
        for minute, battery, grid in minutes_and_power
    ))


def _steady(battery_kw: float, grid_kw: float, *, to_minute: int, from_minute: int = 0) -> DerivedPowerHistory:
    """A sample every five minutes of the same battery and grid power."""
    return _history(*((m, battery_kw, grid_kw) for m in range(from_minute, to_minute + 1, 5)))


async def _cycle(step: BuyOrderStep, history: DerivedPowerHistory | None, minute: int) -> dict:
    """Run one cycle of the step at ``minute`` after NOW; return the primary it filled."""
    primary: dict = {} if history is None else {DerivedPowerHistory: history}
    now = NOW + timedelta(minutes=minute)
    step.seed(primary, now)
    await step.persist(primary, now)
    return primary


async def test_three_kw_into_the_battery_from_the_grid_for_an_hour_takes_three_kwh_off_the_order():
    store = _MemoryStore(_order(5.0, 12))
    primary = await _cycle(BuyOrderStep(store), _steady(3.0, 3.0, to_minute=60), 60)
    assert primary[BuyOrder].remaining_kwh == pytest.approx(2.0)
    assert store.value is primary[BuyOrder]


async def test_charging_from_the_sun_while_the_grid_exports_does_not_count():
    store = _MemoryStore(_order(5.0, 12))
    primary = await _cycle(BuyOrderStep(store), _steady(3.0, -2.0, to_minute=60), 60)
    assert primary[BuyOrder].remaining_kwh == pytest.approx(5.0)


async def test_the_next_cycle_after_a_store_round_trip_counts_only_the_new_span():
    store = _MemoryStore(_order(8.0, 12))
    history = _steady(3.0, 3.0, to_minute=90)
    await _cycle(BuyOrderStep(store), history, 30)
    assert store.value is not None
    assert store.value.remaining_kwh == pytest.approx(6.5)

    reloaded = _MemoryStore(_deserialize_buy_order(_serialize_buy_order(store.value)))
    primary = await _cycle(BuyOrderStep(reloaded), history, 60)
    assert primary[BuyOrder].remaining_kwh == pytest.approx(5.0)


async def test_a_second_cycle_at_the_same_instant_counts_nothing_twice():
    store = _MemoryStore(_order(8.0, 12))
    history = _steady(3.0, 3.0, to_minute=60)
    step = BuyOrderStep(store)
    await _cycle(step, history, 30)
    await _cycle(step, history, 30)
    assert store.value is not None
    assert store.value.remaining_kwh == pytest.approx(6.5)


async def test_at_the_deadline_the_remainder_lapses():
    store = _MemoryStore(_order(5.0, 2))
    primary = await _cycle(BuyOrderStep(store), _steady(0.0, 0.0, to_minute=125), 125)
    assert primary[BuyOrder].remaining_kwh == 0.0


async def test_a_spent_order_stays_spent_and_writes_nothing_more():
    store = _MemoryStore(_order(5.0, 12, remaining=0.0))
    primary = await _cycle(BuyOrderStep(store), _steady(3.0, 3.0, to_minute=60), 60)
    assert primary[BuyOrder].remaining_kwh == 0.0
    assert store.saves == []


async def test_the_remainder_never_goes_below_zero():
    store = _MemoryStore(_order(1.0, 12))
    primary = await _cycle(BuyOrderStep(store), _steady(3.0, 3.0, to_minute=60), 60)
    assert primary[BuyOrder].remaining_kwh == 0.0


async def test_with_no_order_the_step_seeds_none_and_saves_nothing():
    store = _MemoryStore(None)
    primary = await _cycle(BuyOrderStep(store), _steady(3.0, 3.0, to_minute=60), 60)
    assert primary[BuyOrder] is None
    assert store.saves == []


async def test_with_no_power_history_nothing_is_counted_but_the_cycle_is_still_marked_counted():
    store = _MemoryStore(_order(5.0, 12))
    primary = await _cycle(BuyOrderStep(store), None, 30)
    assert primary[BuyOrder].remaining_kwh == pytest.approx(5.0)


# ---------------------------------------------------------------------------
# The coordinator owns the order: the number entities place and re-anchor it
# ---------------------------------------------------------------------------


def _coordinator(order: BuyOrder | None = None) -> tuple[SunSaleCoordinator, _MemoryStore]:
    entry = MagicMock()
    entry.entry_id = "e1"
    entry.data = {}
    coord = SunSaleCoordinator(MagicMock(), entry)
    store = _MemoryStore(order)
    coord._buy_order_store = store  # noqa: SLF001
    return coord, store


async def test_placing_an_order_fixes_the_deadline_the_hours_after_now():
    coord, _ = _coordinator()
    coord.knobs.buy_order_hours = 6.0
    await coord.place_buy_order(5.0, now=NOW)
    assert coord.buy_order == BuyOrder(5.0, NOW, NOW + timedelta(hours=6), 5.0, NOW)


async def test_placing_a_new_amount_replaces_the_open_order_and_restarts_the_count():
    coord, _ = _coordinator(_order(5.0, 12, remaining=2.0))
    later = NOW + timedelta(hours=1)
    await coord.place_buy_order(7.5, now=later)
    assert coord.buy_order is not None
    assert (coord.buy_order.placed_kwh, coord.buy_order.remaining_kwh) == (7.5, 7.5)
    assert coord.buy_order.placed_at == later
    assert coord.buy_order.counted_until == later


async def test_placing_zero_cancels_the_order():
    coord, _ = _coordinator(_order(5.0, 12))
    await coord.place_buy_order(0.0, now=NOW)
    assert coord.buy_order is not None
    assert coord.buy_order.remaining_kwh == 0.0


async def test_changing_the_hours_moves_an_open_orders_deadline_to_now_plus_the_hours():
    coord, _ = _coordinator(_order(5.0, 12, remaining=3.0))
    later = NOW + timedelta(hours=2)
    await coord.set_buy_order_hours(4.0, now=later)
    assert coord.buy_order is not None
    assert coord.buy_order.deadline == later + timedelta(hours=4)
    assert coord.buy_order.remaining_kwh == 3.0
    assert coord.knobs.buy_order_hours == 4.0


async def test_changing_the_hours_does_not_revive_a_spent_order():
    coord, _ = _coordinator(_order(5.0, 12, remaining=0.0))
    await coord.set_buy_order_hours(4.0, now=NOW)
    assert coord.buy_order is not None
    assert coord.buy_order.remaining_kwh == 0.0
    assert coord.buy_order.deadline == NOW + timedelta(hours=12)


async def test_the_next_order_uses_the_hours_set_before_it():
    coord, _ = _coordinator()
    await coord.set_buy_order_hours(3.0, now=NOW)
    await coord.place_buy_order(2.0, now=NOW)
    assert coord.buy_order is not None
    assert coord.buy_order.deadline == NOW + timedelta(hours=3)


@pytest.mark.parametrize(("hours", "want"), [(0.0, 1.0), (500.0, 48.0)])
async def test_hours_outside_one_to_forty_eight_are_clamped(hours, want):
    coord, _ = _coordinator()
    coord.knobs.buy_order_hours = hours
    await coord.place_buy_order(2.0, now=NOW)
    assert coord.buy_order is not None
    assert coord.buy_order.deadline == NOW + timedelta(hours=want)


async def test_the_knob_default_is_a_whole_number_of_hours_inside_the_range():
    hours = ScheduleKnobs().buy_order_hours
    assert 1 <= hours <= 48
    assert float(hours).is_integer()



def test_the_cycle_hands_the_counted_order_to_the_debug_data():
    coord, _ = _coordinator()
    coord._capacity_estimator = MagicMock()  # noqa: SLF001
    coord._build_live_flow_sources = lambda: None  # noqa: SLF001
    order = _order(5.0, 12, remaining=3.0)
    data = coord._build_sensor_dict({BuyOrder: order}, {})  # noqa: SLF001
    assert data["buy_order"] is order
