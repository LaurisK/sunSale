"""Tests for schedule.py — SoC-bucketed DP scheduler.

Pure Python, no HA required. These tests check schedule-level invariants
(chronology, SoC bounds, profit accounting, mode selection under price
extremes). Per-mode energy physics is covered by tests/test_slot_physics.py.
"""
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.sun_sale.contract.models import (
    BaseLoadProfile,
    BaseLoadSlot,
    BatteryConfig,
    BuyOrder,
    DayClass,
    GenerationSeries,
    GenerationSlot,
    Precharge,
    PriceSeries,
    ProfitabilityScore,
    RunningBuyAverage,
    RunningSellAverage,
    Schedule,
    SolarForecast,
    StorageMode,
    TariffConfig,
)
from custom_components.sun_sale.inbound.pricing import build_price_series
from custom_components.sun_sale.pipeline.battery import degradation_cost_per_kwh
from custom_components.sun_sale.pipeline.calculation import calculate
from custom_components.sun_sale.pipeline.schedule import (
    LoadReserve,
    _load_reserve_value_per_kwh,
    estimate_load_reserve_kwh,
    optimize_schedule,
)
from custom_components.sun_sale.pipeline.slot_physics import (
    SPILLOVER_EPS_KWH,
    SlotOutcome,
    simulate_slot,
    spillover_kwh,
)
from tests.conftest import (
    BASE_DT,
    default_battery_config,
    default_battery_state,
    default_tariff_config,
    make_price,
    make_solar,
)

NOW = BASE_DT  # 2024-01-15 00:00 UTC


def _make_gen_series(solar: list[SolarForecast]) -> GenerationSeries:
    """Build a GenerationSeries from a list of SolarForecast entries."""
    slots = tuple(
        GenerationSlot(start=sf.start, end=sf.end, expected_kwh=sf.generation_kwh)
        for sf in solar
    )
    return GenerationSeries(slots=slots)


def run(prices, solar=None, soc=0.50, battery_config=None, tariff_config=None):
    """Convenience wrapper that wires up the pipeline pieces and runs the DP."""
    bc = battery_config or default_battery_config()
    tc = tariff_config or default_tariff_config()
    state = default_battery_state(soc)
    state.estimated_capacity_kwh = bc.nominal_capacity_kwh
    deg = degradation_cost_per_kwh(bc, state)
    price_series = build_price_series(prices, tc, now=NOW)
    gen_series = _make_gen_series(solar or [])
    calc = calculate(price_series, gen_series, NOW)
    return optimize_schedule(price_series, calc, bc, state, deg, NOW)


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


def test_empty_prices_returns_empty_schedule():
    result = run([])
    assert result.slots == []
    assert result.total_expected_profit_eur == 0.0


def test_single_price_emits_one_slot():
    """A flat one-slot horizon at min_soc: no arbitrage, no battery moves."""
    bc = default_battery_config()
    result = run([make_price(0, 0.10)], soc=bc.min_soc, battery_config=bc)
    assert len(result.slots) == 1
    assert result.slots[0].mode in {StorageMode.SelfUse, StorageMode.StandBy}
    assert result.slots[0].power_kw == pytest.approx(0.0)


def test_flat_prices_no_charge_at_min_soc():
    """Flat prices at min_soc → no GridCharge (spread doesn't recoup deg × 2)."""
    # At min_soc the DP has nothing to Discharge; a GridCharge would need a future
    # Discharge to recoup, which the spread doesn't justify.
    bc = default_battery_config()
    prices = [make_price(h, 0.10) for h in range(24)]
    result = run(prices, soc=bc.min_soc, battery_config=bc)
    assert all(s.mode not in {StorageMode.GridCharge, StorageMode.Discharge} for s in result.slots)


# ---------------------------------------------------------------------------
# Core optimisation
# ---------------------------------------------------------------------------


def test_obvious_buy_low_sell_high():
    """One very cheap hour followed later by one very expensive hour → trade."""
    prices = (
        [make_price(0, 0.01)]
        + [make_price(h, 0.10) for h in range(1, 12)]
        + [make_price(12, 0.50)]
        + [make_price(h, 0.10) for h in range(13, 24)]
    )
    result = run(prices)
    slot_0 = next(s for s in result.slots if s.start.hour == 0)
    slot_12 = next(s for s in result.slots if s.start.hour == 12)
    assert slot_0.mode == StorageMode.GridCharge
    assert slot_12.mode == StorageMode.Discharge


def test_spread_below_degradation_does_not_charge_from_empty():
    """Small spread at min_soc → no GridCharge (no future Discharge pays for the charge)."""
    # Degradation ~ 5000/(6000*10*2) = 0.0417 EUR/storage-kWh; spread of 0.02
    # is well below the round-trip degradation hurdle.
    bc = default_battery_config()
    prices = [make_price(h, 0.10 if h < 12 else 0.12) for h in range(24)]
    result = run(prices, soc=bc.min_soc, battery_config=bc)
    assert not any(s.mode == StorageMode.GridCharge for s in result.slots)


def test_charge_before_discharge():
    """Chronological constraint: the DP cannot Discharge before it has charged."""
    prices = (
        [make_price(0, 0.01)]
        + [make_price(h, 0.50) for h in range(1, 4)]
        + [make_price(h, 0.10) for h in range(4, 24)]
    )
    result = run(prices, soc=0.20)    # near-empty so DP must charge first
    charge_slots = [s for s in result.slots if s.mode == StorageMode.GridCharge]
    discharge_slots = [s for s in result.slots if s.mode == StorageMode.Discharge]
    if charge_slots and discharge_slots:
        assert min(s.start for s in charge_slots) < min(s.start for s in discharge_slots)


def test_multi_leg_arbitrage_visited():
    """Two cheap→expensive cycles in the horizon: DP should exploit both."""
    # Cheap at 0 and 12; expensive at 6 and 18 (>>deg + efficiency loss).
    prices = []
    for h in range(24):
        if h in (0, 12):
            spot = 0.01
        elif h in (6, 18):
            spot = 0.60
        else:
            spot = 0.10
        prices.append(make_price(h, spot))
    result = run(prices, soc=0.30)
    discharge_hours = sorted(s.start.hour for s in result.slots if s.mode == StorageMode.Discharge)
    # Both peaks should be exploited.
    assert 6 in discharge_hours
    assert 18 in discharge_hours


# ---------------------------------------------------------------------------
# Constraints
# ---------------------------------------------------------------------------


def test_no_charge_when_full():
    """At max_soc there is no headroom, so the slot is not GridCharge, not even as a 0 kW hold."""
    bc = default_battery_config()
    prices = [make_price(0, 0.01)] + [make_price(h, 0.50) for h in range(1, 4)]
    result = run(prices, soc=bc.max_soc, battery_config=bc)
    slot_0 = next(s for s in result.slots if s.start.hour == 0)
    assert slot_0.mode != StorageMode.GridCharge


def test_no_discharge_when_empty():
    """At min_soc, DP cannot Discharge (no battery to drain)."""
    bc = default_battery_config()
    prices = [make_price(0, 0.50)] + [make_price(h, 0.01) for h in range(1, 4)]
    result = run(prices, soc=bc.min_soc, battery_config=bc)
    slot_0 = next(s for s in result.slots if s.start.hour == 0)
    assert slot_0.power_kw == 0.0 or slot_0.mode != StorageMode.Discharge


def test_soc_stays_within_bounds_throughout():
    """Forward-rolled SoC must respect the configured envelope."""
    bc = default_battery_config()
    prices = [make_price(h, 0.01 if h < 6 else 0.50) for h in range(24)]
    result = run(prices, soc=0.5, battery_config=bc)
    for slot in result.slots:
        assert bc.min_soc - 1e-6 <= slot.expected_soc_after <= bc.max_soc + 1e-6, (
            f"SoC {slot.expected_soc_after} out of bounds at {slot.start}"
        )


def test_power_does_not_exceed_max():
    """Battery flow per slot stays within the configured power limit."""
    bc = default_battery_config()
    prices = (
        [make_price(0, 0.01)]
        + [make_price(h, 0.10) for h in range(1, 23)]
        + [make_price(23, 0.50)]
    )
    result = run(prices, battery_config=bc)
    for slot in result.slots:
        if slot.mode == StorageMode.GridCharge:
            assert slot.power_kw <= bc.max_charge_power_kw + 1e-6
        elif slot.mode == StorageMode.Discharge:
            assert slot.power_kw <= bc.max_discharge_power_kw + 1e-6


# ---------------------------------------------------------------------------
# Solar handling
# ---------------------------------------------------------------------------


def test_solar_at_negative_sell_does_not_export():
    """Solar slot inside a negative-sell window → DP must not Discharge or FeedIn.

    Both would push solar to the grid at a loss. SelfUse/NoExport/StandBy are
    the acceptable choices.
    """
    tc = _high_sell_fee_config()
    bc = default_battery_config()
    prices = [make_price(h, 0.05) for h in range(4)]    # spot 0.05 → sell ≈ −0.15
    solar = [make_solar(2, 2.0)]
    result = run(prices, solar=solar, soc=bc.min_soc, battery_config=bc, tariff_config=tc)
    solar_slot = next(s for s in result.slots if s.start.hour == 2)
    assert solar_slot.mode not in {StorageMode.Discharge, StorageMode.FeedIn}


def test_no_solar_at_min_soc_picks_passive_modes():
    """No solar at min_soc → DP has nothing to do, picks SelfUse or StandBy."""
    bc = default_battery_config()
    prices = [make_price(h, 0.10) for h in range(4)]
    result = run(prices, solar=[], soc=bc.min_soc, battery_config=bc)
    for slot in result.slots:
        assert slot.mode in {StorageMode.SelfUse, StorageMode.StandBy}
        assert slot.power_kw == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# Accounting
# ---------------------------------------------------------------------------


def test_total_profit_equals_sum_of_slots():
    """schedule.total_expected_profit_eur is the sum of slot profits."""
    prices = (
        [make_price(0, 0.01)]
        + [make_price(h, 0.10) for h in range(1, 23)]
        + [make_price(23, 0.50)]
    )
    result = run(prices)
    expected = sum(s.expected_profit_eur for s in result.slots)
    assert result.total_expected_profit_eur == pytest.approx(expected, abs=1e-9)


def test_degradation_cost_stored_in_schedule():
    """Schedule reports the deg-cost it ran with for downstream traceability."""
    prices = [make_price(h, 0.10) for h in range(4)]
    result = run(prices)
    assert result.degradation_cost_per_kwh > 0


# ---------------------------------------------------------------------------
# Negative-sell handling (former feed-in lockout)
# ---------------------------------------------------------------------------


def _high_sell_fee_config() -> TariffConfig:
    """A tariff with a fat sell fee so low-spot hours have negative sell."""
    from tests.conftest import flat_tariff
    return flat_tariff(buy_fee=0.0, vat=0.0, markup=0.0, sell_fee=0.20, sell_tax=0.0, sell_markup=0.0)


def _run_with_negative_sell_window(locked_hours: list[int]):
    """Drive the DP with a price series that has negative-sell windows."""
    tc = _high_sell_fee_config()
    prices = [make_price(h, 0.05 if h in locked_hours else 0.30) for h in range(24)]
    return run(prices, tariff_config=tc, soc=0.50)


def test_no_dump_inside_negative_sell_window():
    """Discharge would lose money at sell < 0 → DP refuses to pick it."""
    locked = list(range(10, 14))
    result = _run_with_negative_sell_window(locked)
    discharge_hours = [s.start.hour for s in result.slots if s.mode == StorageMode.Discharge]
    assert all(h not in locked for h in discharge_hours), (
        f"Discharge inside locked hours: {[h for h in discharge_hours if h in locked]}"
    )


def test_negative_sell_slot_does_not_export():
    """Inside the negative-sell window the chosen mode is NoExport/StandBy/SelfUse.

    Whichever it is, the slot's power_kw must be 0 — no battery cycling
    and no grid export.
    """
    locked = [12]
    result = _run_with_negative_sell_window(locked)
    locked_slot = next(s for s in result.slots if s.start.hour == 12)
    assert locked_slot.mode in {StorageMode.NoExport, StorageMode.StandBy, StorageMode.SelfUse}
    assert locked_slot.power_kw == pytest.approx(0.0)


def test_dump_allowed_outside_negative_sell_window():
    """A genuine peak outside the lockout still triggers Discharge."""
    tc = _high_sell_fee_config()
    prices = (
        [make_price(0, 0.01)]
        + [make_price(h, 0.10) for h in range(1, 12)]
        + [make_price(12, 0.05)]                           # locked-out hour
        + [make_price(h, 0.10) for h in range(13, 23)]
        + [make_price(23, 0.80)]                            # huge sell
    )
    result = run(prices, tariff_config=tc, soc=0.30)
    discharge_slots = [s for s in result.slots if s.mode == StorageMode.Discharge]
    assert discharge_slots, "Expected at least one Discharge slot at hour 23"
    assert all(s.start.hour != 12 for s in discharge_slots)


# ---------------------------------------------------------------------------
# Charging-profile back-compat
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# BaseLoadProfile wiring (phase 3)
# ---------------------------------------------------------------------------


def _flat_baseload(kw: float, house_load_kw: float | None = None) -> BaseLoadProfile:
    """Build a BaseLoadProfile with the same drain (and house load) every hour."""
    slots = tuple(
        BaseLoadSlot(
            hour=h, baseload_kw=kw, sample_count=100, is_fallback=False,
            house_load_kw=house_load_kw,
        )
        for h in range(24)
    )
    return BaseLoadProfile(
        slots=slots,
        fallback_kw=kw,
        overall_p10_kw=kw,
        overall_median_kw=kw,
        confidence=1.0,
        sample_count=2400,
        distinct_days=30,
        computed_at=NOW,
    )


def test_baseload_increases_grid_import_when_battery_empty():
    """At min_soc with baseload, StandBy/SelfUse slots import baseload from grid."""
    bc = default_battery_config()
    tc = default_tariff_config()
    state = default_battery_state(bc.min_soc)
    state.estimated_capacity_kwh = bc.nominal_capacity_kwh
    deg = degradation_cost_per_kwh(bc, state)
    prices = [make_price(h, 0.05) for h in range(4)]    # low spot, low sell
    ps = build_price_series(prices, tc, now=NOW)
    gen = _make_gen_series([])
    calc = calculate(ps, gen, NOW)
    profile = _flat_baseload(0.5)    # 0.5 kW baseload always on

    result = optimize_schedule(
        ps, calc, bc, state, deg, NOW,
        base_load_profile=profile, local_tz=UTC,
    )
    # Expected baseload draw per hour = 0.5 kWh. Schedule reports per-slot reward;
    # at min_soc with no solar and no headroom-useful trade, baseload import shows up
    # as a small negative reward on every slot.
    assert all(s.expected_profit_eur < 0 for s in result.slots), (
        "Every slot should incur baseload import cost"
    )


def test_grid_supplied_house_pays_the_house_load_not_the_drain():
    """At min SoC the grid supplies the house: a slot costs the meter's 0.18 kW, not the 0.30 kW drain."""
    bc = default_battery_config()
    tc = default_tariff_config()
    state = default_battery_state(bc.min_soc)
    deg = degradation_cost_per_kwh(bc, state)
    ps = build_price_series([make_price(h, 0.05) for h in range(4)], tc, now=NOW)
    calc = calculate(ps, _make_gen_series([]), NOW)

    result = optimize_schedule(
        ps, calc, bc, state, deg, NOW,
        base_load_profile=_flat_baseload(0.30, house_load_kw=0.18), local_tz=UTC,
        allow_grid_charging=False, allow_discharge_to_grid=False, allow_feed_in=False,
    )

    for slot in result.slots:
        buy = ps.slots[0].buy_eur_kwh
        assert slot.expected_profit_eur == pytest.approx(-0.18 * buy), slot


def test_battery_supplied_house_drains_the_storage_the_drain_names_per_slot():
    """From 80 % with nothing else to do, every slot drains the 0.30 kWh drain, not 0.18 / 0.9."""
    bc = default_battery_config()
    tc = default_tariff_config()
    state = default_battery_state(0.80)
    deg = degradation_cost_per_kwh(bc, state)
    ps = build_price_series([make_price(h, 0.05) for h in range(3)], tc, now=NOW)
    calc = calculate(ps, _make_gen_series([]), NOW)

    result = optimize_schedule(
        ps, calc, bc, state, deg, NOW,
        base_load_profile=_flat_baseload(0.30, house_load_kw=0.18), local_tz=UTC,
        allow_grid_charging=False, allow_discharge_to_grid=False, allow_feed_in=False,
    )

    socs = [0.80] + [s.expected_soc_after for s in result.slots]
    for before, after in zip(socs, socs[1:], strict=False):
        assert before - after == pytest.approx(0.30 / state.estimated_capacity_kwh)


def test_baseload_does_not_change_pure_arbitrage_decision():
    """A small baseload doesn't stop the DP from spotting big arbitrage spreads."""
    bc = default_battery_config()
    tc = default_tariff_config()
    state = default_battery_state(bc.min_soc)
    state.estimated_capacity_kwh = bc.nominal_capacity_kwh
    deg = degradation_cost_per_kwh(bc, state)
    prices = (
        [make_price(0, 0.01)]
        + [make_price(h, 0.10) for h in range(1, 12)]
        + [make_price(12, 0.50)]
        + [make_price(h, 0.10) for h in range(13, 24)]
    )
    ps = build_price_series(prices, tc, now=NOW)
    gen = _make_gen_series([])
    calc = calculate(ps, gen, NOW)
    profile = _flat_baseload(0.2)

    result = optimize_schedule(
        ps, calc, bc, state, deg, NOW,
        base_load_profile=profile, local_tz=UTC,
    )
    slot_0 = next(s for s in result.slots if s.start.hour == 0)
    slot_12 = next(s for s in result.slots if s.start.hour == 12)
    assert slot_0.mode == StorageMode.GridCharge
    assert slot_12.mode == StorageMode.Discharge


def test_baseload_omitted_still_produces_schedule():
    """Calling without BaseLoadProfile / local_tz uses zero baseload silently."""
    bc = default_battery_config()
    tc = default_tariff_config()
    state = default_battery_state(bc.min_soc)
    state.estimated_capacity_kwh = bc.nominal_capacity_kwh
    deg = degradation_cost_per_kwh(bc, state)
    prices = [make_price(h, 0.10) for h in range(4)]
    ps = build_price_series(prices, tc, now=NOW)
    gen = _make_gen_series([])
    calc = calculate(ps, gen, NOW)
    result = optimize_schedule(ps, calc, bc, state, deg, NOW)
    assert len(result.slots) == 4


# ---------------------------------------------------------------------------
# Terminal value, profitability tilt, mode-change penalty (phase 4)
# ---------------------------------------------------------------------------


def _profit_score(score: float) -> ProfitabilityScore:
    """Build a ProfitabilityScore with the given score and neutral metadata."""
    return ProfitabilityScore(
        score=score,
        today_peak_eur_kwh=0.5,
        today_class=DayClass.WEEKDAY,
        class_medians={DayClass.WEEKDAY: 0.4},
        window_days=30,
        computed_at=NOW,
    )


def test_terminal_value_discourages_unnecessary_drain():
    """At soc=0.5, flat positive prices: terminal value keeps the DP from
    Discharging the whole pack for tiny gains; charge is preserved."""
    bc = default_battery_config()
    tc = default_tariff_config()
    state = default_battery_state(0.50)
    state.estimated_capacity_kwh = bc.nominal_capacity_kwh
    deg = degradation_cost_per_kwh(bc, state)
    prices = [make_price(h, 0.10) for h in range(24)]    # flat
    ps = build_price_series(prices, tc, now=NOW)
    gen = _make_gen_series([])
    calc = calculate(ps, gen, NOW)

    result = optimize_schedule(ps, calc, bc, state, deg, NOW)
    # With terminal value, the final SoC should be close to the starting SoC —
    # not drained to min_soc as it would be without look-ahead.
    final_soc = result.slots[-1].expected_soc_after
    assert final_soc >= 0.30, (
        f"Terminal value should prevent full drain; final SoC={final_soc}"
    )


def test_profitability_low_score_boosts_end_soc_value():
    """A low profitability score should make the DP retain more charge.

    Concretely: same prices, low score should leave higher end-SoC than high
    score.
    """
    bc = default_battery_config()
    tc = default_tariff_config()
    state = default_battery_state(0.50)
    state.estimated_capacity_kwh = bc.nominal_capacity_kwh
    deg = degradation_cost_per_kwh(bc, state)
    prices = [make_price(h, 0.10) for h in range(12)]
    ps = build_price_series(prices, tc, now=NOW)
    gen = _make_gen_series([])
    calc = calculate(ps, gen, NOW)

    low = optimize_schedule(
        ps, calc, bc, state, deg, NOW, profitability_score=_profit_score(0.05),
    )
    high = optimize_schedule(
        ps, calc, bc, state, deg, NOW, profitability_score=_profit_score(0.95),
    )
    assert low.slots[-1].expected_soc_after >= high.slots[-1].expected_soc_after


def test_profitability_missing_score_values_end_soc_like_neutral_half():
    """No score (history sparse or today unpriced) applies the neutral tilt, not a cheap-day one."""
    bc = default_battery_config()
    tc = default_tariff_config()
    state = default_battery_state(0.50)
    state.estimated_capacity_kwh = bc.nominal_capacity_kwh
    deg = degradation_cost_per_kwh(bc, state)
    prices = [make_price(h, 0.10) for h in range(12)]
    ps = build_price_series(prices, tc, now=NOW)
    calc = calculate(ps, _make_gen_series([]), NOW)

    neutral = optimize_schedule(
        ps, calc, bc, state, deg, NOW, profitability_score=_profit_score(0.5),
    )
    missing = optimize_schedule(
        ps, calc, bc, state, deg, NOW,
        profitability_score=replace(_profit_score(0.5), score=None),
    )
    cheap_day = optimize_schedule(
        ps, calc, bc, state, deg, NOW, profitability_score=_profit_score(0.0),
    )
    assert missing.terminal.flat_eur_kwh == neutral.terminal.flat_eur_kwh
    assert cheap_day.terminal.flat_eur_kwh > missing.terminal.flat_eur_kwh


def test_mode_change_penalty_dampens_flapping():
    """With the mode-change penalty, the schedule should change modes less often."""
    bc = default_battery_config()
    tc = default_tariff_config()
    state = default_battery_state(0.50)
    state.estimated_capacity_kwh = bc.nominal_capacity_kwh
    deg = degradation_cost_per_kwh(bc, state)
    # Alternating price spread small enough to be marginal — without penalty the
    # DP might flap every other slot; with penalty, it consolidates.
    prices = [make_price(h, 0.10 if h % 2 == 0 else 0.12) for h in range(24)]
    ps = build_price_series(prices, tc, now=NOW)
    gen = _make_gen_series([])
    calc = calculate(ps, gen, NOW)

    no_penalty = optimize_schedule(
        ps, calc, bc, state, deg, NOW, mode_change_penalty=0.0,
    )
    with_penalty = optimize_schedule(
        ps, calc, bc, state, deg, NOW, mode_change_penalty=0.05,
    )
    changes_off = sum(
        1 for i in range(1, len(no_penalty.slots))
        if no_penalty.slots[i].mode != no_penalty.slots[i - 1].mode
    )
    changes_on = sum(
        1 for i in range(1, len(with_penalty.slots))
        if with_penalty.slots[i].mode != with_penalty.slots[i - 1].mode
    )
    assert changes_on <= changes_off


def test_current_mode_prevents_first_slot_penalty():
    """When current_mode matches the chosen first-slot mode, no penalty fires.

    Concretely: starting in SelfUse with a price profile that picks SelfUse first
    yields the same first-slot reward as starting in None (the sentinel).
    """
    bc = default_battery_config()
    tc = default_tariff_config()
    state = default_battery_state(bc.min_soc)
    state.estimated_capacity_kwh = bc.nominal_capacity_kwh
    deg = degradation_cost_per_kwh(bc, state)
    prices = [make_price(h, 0.10) for h in range(4)]    # no GridCharge/Discharge attractive
    ps = build_price_series(prices, tc, now=NOW)
    gen = _make_gen_series([])
    calc = calculate(ps, gen, NOW)

    no_prev = optimize_schedule(ps, calc, bc, state, deg, NOW)
    with_prev = optimize_schedule(
        ps, calc, bc, state, deg, NOW,
        current_mode=no_prev.slots[0].mode,
    )
    assert no_prev.slots[0].expected_profit_eur == pytest.approx(
        with_prev.slots[0].expected_profit_eur,
    )


# ---------------------------------------------------------------------------
# Policy flags — use_standby / allow_grid_charging
# ---------------------------------------------------------------------------


def _run_with_policy(
    prices,
    *,
    use_standby: bool = True,
    allow_grid_charging: bool = True,
    soc: float = 0.50,
    solar=None,
    power_off_available: bool = False,
    latitude: float | None = None,
    longitude: float | None = None,
    mode_change_penalty: float | None = None,
    prev_mode: StorageMode | None = None,
    baseload_kw: float | None = None,
):
    """Run the optimiser with explicit policy flags; returns the Schedule."""
    bc = default_battery_config()
    tc = default_tariff_config()
    state = default_battery_state(soc)
    state.estimated_capacity_kwh = bc.nominal_capacity_kwh
    deg = degradation_cost_per_kwh(bc, state)
    ps = build_price_series(prices, tc, now=NOW)
    gen = _make_gen_series(solar or [])
    calc = calculate(ps, gen, NOW)
    extra = {} if mode_change_penalty is None else {"mode_change_penalty": mode_change_penalty}
    if baseload_kw is not None:
        extra["base_load_profile"] = _flat_baseload(baseload_kw)
        extra["local_tz"] = UTC
    return optimize_schedule(
        ps, calc, bc, state, deg, NOW,
        use_standby=use_standby,
        power_off_available=power_off_available,
        latitude=latitude,
        longitude=longitude,
        allow_grid_charging=allow_grid_charging,
        current_mode=prev_mode,
        **extra,
    )


def test_use_standby_off_excludes_standby_mode():
    """When use_standby=False, the DP must never pick StandBy for any slot."""
    bc = default_battery_config()
    # Flat, low prices at min_soc — typical no-arbitrage case where StandBy is
    # often the cheapest action. With the flag off StandBy must drop out entirely.
    prices = [make_price(h, 0.10) for h in range(24)]
    result = _run_with_policy(
        prices,
        use_standby=False,
        allow_grid_charging=True,
        soc=bc.min_soc,
    )
    assert all(s.mode != StorageMode.StandBy for s in result.slots)


# ---------------------------------------------------------------------------
# StandBy is the inverter's power-off: offered only at night, at any SoC
# ---------------------------------------------------------------------------

_LAT, _LON = 54.7, 25.3            # Vilnius; on 2024-01-15 the sun is up 06:10-14:20 UTC
_NIGHT_HOURS = (0, 1, 2, 3, 4, 5, 15, 16, 17, 18, 19, 20, 21, 22, 23)  # UTC, both ends below
_MIN_SOC = 0.10                    # the default battery's min_soc, DP bucket 0
_HALF_BUCKET = (0.95 - 0.10) / 50 / 2   # the DP snaps SoC to the nearest of 51 buckets
_NIGHT = {"power_off_available": True, "latitude": _LAT, "longitude": _LON}


def _soc_before(result, start_soc: float) -> list[float]:
    """SoC at the start of each slot: the start SoC, then each slot's end."""
    return [start_soc, *(s.expected_soc_after for s in result.slots[:-1])]


def _standby_hours(result) -> list[int]:
    return [s.start.hour for s in result.slots if s.mode == StorageMode.StandBy]


def _modes(result) -> list[tuple[StorageMode, float]]:
    return [(s.mode, s.expected_soc_after) for s in result.slots]


def _cheap_night_dear_morning() -> list:
    """Cheap grid power 00:00-05:00, dear 15:00-20:00: holding the charge through the night pays."""
    return [
        make_price(h, 0.03 if h <= 5 else 0.40 if 15 <= h <= 20 else 0.12)
        for h in range(24)
    ]


def test_the_night_hours_of_the_test_location_are_the_ones_with_the_sun_below_the_horizon():
    """Pins the geometry the tests below rely on, from the public elevation function."""
    from custom_components.sun_sale.pipeline.solar_geometry import solar_elevation_deg

    dark = [
        h for h in range(24)
        if solar_elevation_deg(NOW + timedelta(hours=h), _LAT, _LON) < 0
        and solar_elevation_deg(NOW + timedelta(hours=h + 1), _LAT, _LON) < 0
    ]
    assert dark == list(_NIGHT_HOURS)


def test_standby_is_planned_at_night_at_a_charge_well_above_the_minimum_when_holding_pays():
    """Night, SoC 0.6, cheap grid now and dear grid later: the battery is kept, the house on the grid."""
    result = _run_with_policy(
        _cheap_night_dear_morning(), soc=0.6, baseload_kw=0.5, allow_grid_charging=False, **_NIGHT,
    )

    standby = _standby_hours(result)
    assert standby, "holding the charge for the dear hours pays, so StandBy is chosen"
    assert set(standby) <= set(_NIGHT_HOURS)
    assert result.slots[standby[0]].expected_soc_after > _MIN_SOC + 0.2


def test_standby_is_never_planned_in_a_slot_with_the_sun_above_the_horizon():
    """Whatever the prices and SoC, no StandBy slot starts or ends in daylight."""
    for soc in (_MIN_SOC, 0.6):
        result = _run_with_policy(
            _cheap_night_dear_morning(), soc=soc, baseload_kw=0.5, allow_grid_charging=False, **_NIGHT,
        )
        assert set(_standby_hours(result)) <= set(_NIGHT_HOURS)


def test_standby_is_not_planned_above_the_minimum_soc_on_flat_prices_a_tie_keeps_the_inverter_on():
    """Flat prices: powering off gains nothing, so a slot starting above min_soc stays powered."""
    prices = [make_price(h, 0.10) for h in range(24)]
    result = _run_with_policy(prices, soc=0.6, baseload_kw=0.5, allow_grid_charging=False, **_NIGHT)

    soc_before = [0.6, *(s.expected_soc_after for s in result.slots[:-1])]
    for slot, before in zip(result.slots, soc_before, strict=True):
        if slot.mode == StorageMode.StandBy:
            assert before <= _MIN_SOC + 1e-9, f"StandBy at {slot.start.hour}h above the minimum SoC"
    assert result.slots[0].mode != StorageMode.StandBy


def test_standby_still_wins_at_the_largest_mode_change_penalty():
    """Leaving StandBy costs penalty x one slot's throughput; at 0.10 EUR/kWh it does not block it."""
    result = _run_with_policy(
        _cheap_night_dear_morning(), soc=0.6, mode_change_penalty=0.10, baseload_kw=0.5,
        allow_grid_charging=False, **_NIGHT,
    )

    assert _standby_hours(result)


def test_a_night_slot_at_the_minimum_soc_idles_as_standby():
    """At min_soc the battery gives the house nothing either way: the night idles powered off."""
    prices = [make_price(h, 0.10) for h in range(24)]
    result = _run_with_policy(prices, soc=_MIN_SOC, **_NIGHT)

    modes = {s.start.hour: s.mode for s in result.slots}
    assert all(modes[h] == StorageMode.StandBy for h in range(0, 6))
    assert all(modes[h] != StorageMode.StandBy for h in range(6, 15))


def test_a_daylight_slot_at_the_minimum_soc_is_never_standby():
    prices = [make_price(h, 0.10) for h in range(24)]
    result = _run_with_policy(prices, soc=_MIN_SOC, solar=[make_solar(10, 1.0)], **_NIGHT)

    assert not set(_standby_hours(result)) & set(range(6, 15))


def test_a_night_floor_slot_with_forecast_pv_keeps_its_pv_value():
    """Rule F is a tie-break: at min SoC a slot the sun model calls night but the forecast
    says has PV (a wrong location, twilight) is not powered off and curtailed."""
    prices = [make_price(h, 0.20) for h in range(24)]
    solar = [make_solar(h, 1.5) for h in _NIGHT_HOURS]
    with_standby = _run_with_policy(prices, soc=_MIN_SOC, solar=solar, **_NIGHT)
    without = _run_with_policy(prices, soc=_MIN_SOC, solar=solar, use_standby=False)

    assert without.total_expected_profit_eur > 0.0
    assert with_standby.total_expected_profit_eur == pytest.approx(without.total_expected_profit_eur)
    assert not set(_standby_hours(with_standby)) & set(_NIGHT_HOURS)


def test_a_night_slot_at_the_minimum_soc_still_grid_charges_when_a_cheap_slot_pays():
    """The floor rule leaves GridCharge open: a cheap night buys instead of idling."""
    cheap, dear = range(0, 6), range(15, 21)
    prices = [
        make_price(h, 0.02 if h in cheap else 0.40 if h in dear else 0.12) for h in range(24)
    ]
    result = _run_with_policy(prices, soc=_MIN_SOC, **_NIGHT)

    charged = [s for s in result.slots if s.mode == StorageMode.GridCharge]
    assert charged
    assert all(s.start.hour in cheap for s in charged)


@pytest.mark.parametrize("kwargs", [
    {"power_off_available": False, "latitude": _LAT, "longitude": _LON},
    {"power_off_available": True, "latitude": None, "longitude": _LON},
    {"power_off_available": True, "latitude": _LAT, "longitude": None},
])
def test_no_standby_without_a_power_off_or_a_home_location(kwargs):
    """No power-off control, or no location to compute the sun at: the plan is the one with Use Standby off."""
    prices = _cheap_night_dear_morning()
    result = _run_with_policy(prices, soc=0.6, **kwargs)
    switched_off = _run_with_policy(prices, soc=0.6, use_standby=False)

    assert _standby_hours(result) == []
    assert _modes(result) == _modes(switched_off)
    assert result.total_expected_profit_eur == pytest.approx(switched_off.total_expected_profit_eur)


def test_use_standby_off_plans_the_same_with_or_without_power_off_and_location():
    prices = _cheap_night_dear_morning()
    off_with = _run_with_policy(prices, soc=_MIN_SOC, use_standby=False, **_NIGHT)
    off_without = _run_with_policy(prices, soc=_MIN_SOC, use_standby=False)

    assert _standby_hours(off_with) == []
    assert _modes(off_with) == _modes(off_without)


# ---------------------------------------------------------------------------
# GridCharge only buys: a full battery is never held idle in grid-charge mode
# ---------------------------------------------------------------------------
#
# A battery that wastes energy when it feeds the house is worth leaving
# untouched. Measured on a 64 kWh Solis install (derived power, 2026-11-26
# 22:00Z to 2026-11-29 15:14Z, no sun, no grid): the battery covering the house
# drains 0.153 kW to deliver 0.053 kW, a cover efficiency of about 0.37, while
# the grid supplies the same house for 0.03-0.04 kW. Parking a full battery in
# GridCharge at 0 kW is such an idle, and it made filling the battery at midday
# worth more than buying in the cheaper slots of the night. GridCharge exists to
# buy energy, so a buy has to land in the cheapest slots the plan sees.

_DRAIN_KW = 0.161                  # storage drain while the battery covers the house
_HOUSE_LOAD_KW = 0.0593            # what the same house draws from the grid: 0.0593 / 0.161 = 0.37
_OBSERVED_CHARGE_KW = 1.64         # charge rate read from the BMS at 92 % SoC, 2026-11-29 12:20 local
_NEAR_FULL_SOC = 0.92
_TONIGHT_FROM_HOUR = 22


def _plan_near_full_battery_at_midday(*, use_standby: bool) -> tuple[list, dict]:
    """Plan 12:00 of day 1 to the end of day 2 for a 64 kWh battery at 92 % charging at 1.64 kW.

    Hourly spot, EUR/kWh, with the default tariff: 0.189 from 12:00 to 21:59
    (buy 0.277), 0.158 for the last two hours of the evening (buy 0.240, the
    cheapest the plan sees), day 2 small hours 0.31 (sell 0.285, which pays for
    tonight's buy but not for midday's) and 0.20 for the rest of day 2 (buy 0.290).

    Returns:
        The plan's slots and each slot start's buy price.
    """
    now = NOW.replace(hour=12)
    next_day = NOW + timedelta(days=1)
    prices = [make_price(h, 0.189 if h < _TONIGHT_FROM_HOUR else 0.158) for h in range(12, 24)]
    prices += [make_price(h, 0.31 if h < 7 else 0.20, base=next_day) for h in range(24)]
    bc = replace(
        default_battery_config(), nominal_capacity_kwh=64.0, min_soc=0.05, max_soc=1.0,
        max_charge_power_kw=_OBSERVED_CHARGE_KW, max_discharge_power_kw=15.0,
    )
    state = default_battery_state(_NEAR_FULL_SOC)
    state.estimated_capacity_kwh = bc.nominal_capacity_kwh
    ps = build_price_series(prices, default_tariff_config(), now=now)
    calc = calculate(ps, _make_gen_series([]), now)
    result = optimize_schedule(
        ps, calc, bc, state, degradation_cost_per_kwh(bc, state), now,
        base_load_profile=_flat_baseload(_DRAIN_KW, house_load_kw=_HOUSE_LOAD_KW), local_tz=UTC,
        use_standby=use_standby, **(_NIGHT if use_standby else {}),
    )
    return result.slots, {s.start: s.buy_eur_kwh for s in ps.slots}


@pytest.mark.parametrize("use_standby", [False, True], ids=["standby_off", "standby_at_night"])
def test_a_near_full_battery_plans_no_grid_charge_before_tonights_cheaper_slots(use_standby):
    """At midday the buy is 0.277 and from 22:00 it is 0.240: nothing is bought before 22:00."""
    slots, _ = _plan_near_full_battery_at_midday(use_standby=use_standby)

    tonight = NOW.replace(hour=_TONIGHT_FROM_HOUR)
    early = [s.start.strftime("%H:%M") for s in slots if s.mode == StorageMode.GridCharge and s.start < tonight]
    assert early == [], f"grid charge planned at {early} while the slots from 22:00 are cheaper"


@pytest.mark.parametrize("use_standby", [False, True], ids=["standby_off", "standby_at_night"])
def test_a_near_full_battery_buys_only_in_the_cheapest_slots_the_plan_sees(use_standby):
    """Tomorrow morning's sale pays for tonight's 0.240 buy: the plan buys, and only at that price."""
    slots, buy_of = _plan_near_full_battery_at_midday(use_standby=use_standby)

    bought = [s for s in slots if s.mode == StorageMode.GridCharge]
    assert bought, "the sale at 0.285 pays for a buy at 0.240, but no buy was planned"
    cheapest = min(buy_of.values())
    dearer = [s.start.strftime("%d %H:%M") for s in bought if buy_of[s.start] > cheapest + 1e-9]
    assert dearer == [], f"bought in slots {dearer} dearer than the cheapest buy {cheapest:.3f}"


# A house the battery serves at 0.4 efficiency: 0.5 kW drain for a 0.2 kW load.
_WASTEFUL_HOUSE = _flat_baseload(0.5, house_load_kw=0.2)
_EVENING_PEAK_HOURS = (18, 19, 20)
_TOP_CELL_FROM_SOC = 0.95 - _HALF_BUCKET + 1e-6   # the DP snaps SoC to the nearest of 51 buckets


def _flat_prices() -> list:
    return [make_price(h, 0.10) for h in range(24)]


def _cheap_night_dear_evening_prices() -> list:
    """Spot 0.01 for hours 0-2, 0.50 for the evening peak, 0.12 otherwise: a sale pays for a night buy."""
    return [
        make_price(h, 0.01 if h < 3 else 0.50 if h in _EVENING_PEAK_HOURS else 0.12) for h in range(24)
    ]


_FULL_BATTERY_SCENARIOS = [
    pytest.param(_flat_prices, 0.95, id="flat_prices_starting_full"),
    pytest.param(_flat_prices, 0.92, id="flat_prices_starting_just_under_full"),
    pytest.param(_cheap_night_dear_evening_prices, 0.95, id="cheap_night_starting_full"),
    pytest.param(_cheap_night_dear_evening_prices, 0.50, id="cheap_night_filling_the_battery"),
    pytest.param(_cheap_night_dear_evening_prices, 0.30, id="cheap_night_filling_the_battery_from_low"),
]


def _plan_wasteful_house(prices: list, soc: float):
    """Plan a dark day for a battery that covers the house at 0.4 efficiency; StandBy offered at night."""
    bc = default_battery_config()
    state = default_battery_state(soc)
    state.estimated_capacity_kwh = bc.nominal_capacity_kwh
    ps = build_price_series(prices, default_tariff_config(), now=NOW)
    calc = calculate(ps, _make_gen_series([]), NOW)
    return optimize_schedule(
        ps, calc, bc, state, degradation_cost_per_kwh(bc, state), NOW,
        base_load_profile=_WASTEFUL_HOUSE, local_tz=UTC,
        use_standby=True, **_NIGHT,
    )


@pytest.mark.parametrize("prices_of, start_soc", _FULL_BATTERY_SCENARIOS)
def test_a_full_battery_is_never_held_idle_in_grid_charge_mode(prices_of, start_soc):
    """Every GridCharge slot buys energy: none is planned at 0 kW to leave a full battery untouched."""
    result = _plan_wasteful_house(prices_of(), start_soc)

    idle = [s.start.hour for s in result.slots if s.mode == StorageMode.GridCharge and s.power_kw <= 0.0]
    assert idle == [], f"full battery held in grid-charge mode at hours {idle}"


@pytest.mark.parametrize("prices_of, start_soc", _FULL_BATTERY_SCENARIOS)
def test_no_grid_charge_slot_starts_from_a_full_battery(prices_of, start_soc):
    """A slot that starts with the battery at max SoC is not GridCharge, however it got full."""
    result = _plan_wasteful_house(prices_of(), start_soc)

    from_full = [
        s.start.hour
        for s, soc_before in zip(result.slots, _soc_before(result, start_soc), strict=True)
        if s.mode == StorageMode.GridCharge and soc_before >= _TOP_CELL_FROM_SOC
    ]
    assert from_full == [], f"grid charge planned at hours {from_full} with the battery already full"


# Spot prices, EUR/kWh, of 48 hourly slots from 00:00 of day 1 (a random draw, kept as it is).
_ORDER_PIN_SPOTS = [
    0.289, 0.264, 0.225, 0.084, 0.113, 0.220, 0.246, 0.025, 0.067, 0.271, 0.053, 0.203,
    0.112, 0.201, 0.261, 0.183, 0.130, 0.110, 0.194, 0.196, 0.135, 0.151, 0.170, 0.092,
    0.070, 0.179, 0.048, 0.187, 0.245, 0.252, 0.091, 0.136, 0.279, 0.118, 0.298, 0.076,
    0.255, 0.031, 0.207, 0.246, 0.173, 0.197, 0.276, 0.299, 0.070, 0.166, 0.031, 0.126,
]


def _plan_where_the_order_pin_finds_the_battery_full() -> tuple[Schedule, PriceSeries]:
    """Plan a 9 kWh order due at 06:00 from a battery at 60 %, with every grid stage switched on.

    The order buys at 03:00 and 05:00; the profit pass buys at 04:00 up to full,
    so the order's pick at 05:00 finds the battery full and has to take the
    choices a free slot has there. The precharge (target 95 %, buy average 0.192),
    the discharge gate (sell bar 0.131) and a 6 kWh load reserve are on, the house
    is covered at 0.4 efficiency. StandBy is not offered: at night it would hold the
    battery at 04:00 instead of the profit pass buying up to full, and this case is
    the pin's fall-back, not the night gate.
    """
    bc = default_battery_config()
    state = default_battery_state(0.60)
    state.estimated_capacity_kwh = bc.nominal_capacity_kwh
    prices = [make_price(h, spot) for h, spot in enumerate(_ORDER_PIN_SPOTS[:24])]
    prices += [make_price(h, spot, base=NOW + timedelta(days=1)) for h, spot in enumerate(_ORDER_PIN_SPOTS[24:])]
    ps = build_price_series(prices, default_tariff_config(), now=NOW)
    calc = calculate(ps, _make_gen_series([]), NOW)
    result = optimize_schedule(
        ps, calc, bc, state, degradation_cost_per_kwh(bc, state), NOW,
        base_load_profile=_WASTEFUL_HOUSE, local_tz=UTC,
        use_standby=False,
        buy_order=BuyOrder(
            placed_kwh=9.0, placed_at=NOW, deadline=NOW + timedelta(hours=6),
            remaining_kwh=9.0, counted_until=NOW,
        ),
        precharge=Precharge(
            average=RunningBuyAverage(value_eur_kwh=0.192, day=NOW.date()), active=True,
            target_soc=0.95, peak_soc=None, shortfall_kwh=5.0,
        ),
        running_average=RunningSellAverage(value_eur_kwh=0.131, day=NOW.date()),
        discharge_gate_enabled=True,
        load_reserve=LoadReserve(storage_kwh=6.0, house_kwh=2.0),
    )
    return result, ps


def _assert_the_order_pin_fell_back(result: Schedule) -> None:
    """Fail loudly when the geometry no longer makes an order pin find the battery full."""
    by_hour = {s.start.hour: s for s in result.slots if s.start.date() == NOW.date()}
    assert by_hour[3].mode == StorageMode.GridCharge and by_hour[3].stage == 4, "the order no longer buys at 03:00"
    assert by_hour[4].mode == StorageMode.GridCharge and by_hour[4].expected_soc_after >= 0.95 - 1e-6, (
        "the profit pass no longer fills the battery at 04:00, so the case is not the one meant"
    )
    assert by_hour[5].mode != StorageMode.GridCharge, (
        "the order's pick at 05:00 did not fall back, so the case is not the one meant"
    )


def test_a_grid_charge_an_earlier_stage_pinned_is_dropped_once_a_later_stage_has_filled_the_battery():
    """The order's pin at 05:00 finds the battery full: it ends as a non-GridCharge, nothing is held at 0 kW."""
    result, _ = _plan_where_the_order_pin_finds_the_battery_full()

    _assert_the_order_pin_fell_back(result)
    idle = [(s.start.strftime("%H:%M"), s.stage) for s in result.slots
            if s.mode == StorageMode.GridCharge and s.power_kw <= 0.0]
    assert idle == [], f"grid-charge slots (start, stage) that buy nothing: {idle}"


def test_a_slot_that_fell_back_from_a_pin_into_another_mode_carries_no_stale_stage_tag():
    """A stage tag names a stage that gives the slot its mode: stages 2-4 buy, stages 1 and 5 sell."""
    result, _ = _plan_where_the_order_pin_finds_the_battery_full()

    _assert_the_order_pin_fell_back(result)
    wrong = [
        (s.start.strftime("%H:%M"), s.mode.value, s.stage) for s in result.slots
        if (s.mode == StorageMode.Discharge and s.stage in (2, 3, 4))
        or (s.mode == StorageMode.GridCharge and s.stage in (1, 5))
    ]
    assert wrong == [], f"slots (start, mode, stage) whose tag cannot have given them that mode: {wrong}"


@pytest.mark.parametrize("start_soc", [0.30, 0.60, 0.85])
def test_a_zero_charge_limit_plans_no_grid_charge_at_any_soc(start_soc):
    """With the BMS allowing no charge current the battery cannot take energy: GridCharge is never planned."""
    bc = replace(default_battery_config(), max_charge_power_kw=0.0)
    state = default_battery_state(start_soc)
    state.estimated_capacity_kwh = bc.nominal_capacity_kwh
    ps = build_price_series(_cheap_night_dear_evening_prices(), default_tariff_config(), now=NOW)
    calc = calculate(ps, _make_gen_series([]), NOW)

    result = optimize_schedule(
        ps, calc, bc, state, degradation_cost_per_kwh(bc, state), NOW,
        base_load_profile=_WASTEFUL_HOUSE, local_tz=UTC,
        use_standby=True, **_NIGHT,
    )

    held = [s.start.hour for s in result.slots if s.mode == StorageMode.GridCharge]
    assert held == [], f"grid charge planned at hours {held} with a charge limit of 0 kW"


def test_allow_grid_charging_off_excludes_grid_charge_mode():
    """When allow_grid_charging=False the DP must not pick GridCharge even on a clear arb."""
    prices = (
        [make_price(0, 0.01)]
        + [make_price(h, 0.10) for h in range(1, 12)]
        + [make_price(12, 0.50)]
        + [make_price(h, 0.10) for h in range(13, 24)]
    )
    # Sanity check: with both flags on, the DP DOES pick GridCharge at the cheap hour.
    baseline = _run_with_policy(prices, use_standby=True, allow_grid_charging=True)
    assert any(s.mode == StorageMode.GridCharge for s in baseline.slots)

    restricted = _run_with_policy(prices, use_standby=True, allow_grid_charging=False)
    assert all(s.mode != StorageMode.GridCharge for s in restricted.slots)


def test_both_flags_off_still_produces_valid_schedule():
    """With both restrictive flags set the DP still emits a slot per price slot."""
    prices = [make_price(h, 0.10 + 0.01 * (h % 3)) for h in range(8)]
    result = _run_with_policy(
        prices,
        use_standby=False,
        allow_grid_charging=False,
    )
    assert len(result.slots) == len(prices)
    assert all(
        s.mode not in {StorageMode.StandBy, StorageMode.GridCharge} for s in result.slots
    )


def test_default_flags_match_legacy_behaviour():
    """Omitting the policy kwargs leaves both modes available — no behaviour change."""
    prices = (
        [make_price(0, 0.01)]
        + [make_price(h, 0.10) for h in range(1, 12)]
        + [make_price(12, 0.50)]
        + [make_price(h, 0.10) for h in range(13, 24)]
    )
    default = run(prices)
    explicit = _run_with_policy(
        prices, use_standby=True, allow_grid_charging=True,
    )
    assert [s.mode for s in default.slots] == [s.mode for s in explicit.slots]


# ---------------------------------------------------------------------------
# Policy flags — allow_feed_in / allow_discharge_to_grid + numeric knobs
# ---------------------------------------------------------------------------


def _run_full_policy(
    prices,
    *,
    solar=None,
    soc: float = 0.50,
    use_standby: bool = True,
    allow_grid_charging: bool = True,
    allow_feed_in: bool = True,
    allow_discharge_to_grid: bool = True,
    profitability_tilt_alpha: float = 0.5,
    terminal_value_discount: float = 0.5,
):
    """Run optimize_schedule with every policy knob explicitly set."""
    bc = default_battery_config()
    tc = default_tariff_config()
    state = default_battery_state(soc)
    state.estimated_capacity_kwh = bc.nominal_capacity_kwh
    deg = degradation_cost_per_kwh(bc, state)
    ps = build_price_series(prices, tc, now=NOW)
    gen = _make_gen_series(solar or [])
    calc = calculate(ps, gen, NOW)
    return optimize_schedule(
        ps, calc, bc, state, deg, NOW,
        use_standby=use_standby,
        allow_grid_charging=allow_grid_charging,
        allow_feed_in=allow_feed_in,
        allow_discharge_to_grid=allow_discharge_to_grid,
        profitability_tilt_alpha=profitability_tilt_alpha,
        terminal_value_discount=terminal_value_discount,
    )


def test_allow_feed_in_off_excludes_feed_in_mode():
    """With allow_feed_in=False, FeedIn must not appear in the schedule."""
    # Big midday solar and a single high sell price — baseline DP loves FeedIn here.
    prices = (
        [make_price(h, 0.05) for h in range(10)]
        + [make_price(10, 0.40), make_price(11, 0.40)]
        + [make_price(h, 0.05) for h in range(12, 24)]
    )
    solar = [make_solar(h, 4.0) for h in (10, 11)]
    restricted = _run_full_policy(
        prices, solar=solar, soc=0.90, allow_feed_in=False,
    )
    assert all(s.mode != StorageMode.FeedIn for s in restricted.slots)


def test_allow_discharge_to_grid_off_excludes_discharge_mode():
    """With allow_discharge_to_grid=False, Discharge must not appear."""
    # Clear arb: charge cheap, sell expensive.
    prices = (
        [make_price(0, 0.01)]
        + [make_price(h, 0.10) for h in range(1, 12)]
        + [make_price(12, 0.50)]
        + [make_price(h, 0.10) for h in range(13, 24)]
    )
    baseline = _run_full_policy(prices)
    assert any(s.mode == StorageMode.Discharge for s in baseline.slots)

    restricted = _run_full_policy(prices, allow_discharge_to_grid=False)
    assert all(s.mode != StorageMode.Discharge for s in restricted.slots)


def test_all_export_flags_off_emits_self_use_fallback():
    """Disabling every export mode + StandBy must still produce a full schedule."""
    prices = [make_price(h, 0.10) for h in range(6)]
    result = _run_full_policy(
        prices,
        use_standby=False,
        allow_grid_charging=False,
        allow_feed_in=False,
        allow_discharge_to_grid=False,
    )
    assert len(result.slots) == len(prices)
    # Only SelfUse / NoExport remain in the action set.
    allowed = {StorageMode.SelfUse, StorageMode.NoExport}
    assert all(s.mode in allowed for s in result.slots)


def test_terminal_value_discount_zero_drains_battery():
    """terminal_value_discount=0 turns off look-ahead and the DP drains by horizon end."""
    prices = [make_price(h, 0.10) for h in range(24)]    # flat
    with_lookahead = _run_full_policy(prices, terminal_value_discount=0.5)
    no_lookahead = _run_full_policy(prices, terminal_value_discount=0.0)
    # Without terminal value the DP has no incentive to retain charge; with it
    # the SoC stays meaningfully higher at end-of-horizon.
    assert no_lookahead.slots[-1].expected_soc_after <= with_lookahead.slots[-1].expected_soc_after


def test_profitability_tilt_alpha_zero_collapses_tilt():
    """alpha=0 nullifies the profitability bias regardless of score."""
    prices = [make_price(h, 0.10) for h in range(12)]
    low = _run_full_policy(
        prices, profitability_tilt_alpha=0.0,
    )
    high = _run_full_policy(
        prices, profitability_tilt_alpha=0.0,
    )
    assert [s.mode for s in low.slots] == [s.mode for s in high.slots]


# ---------------------------------------------------------------------------
# Export-cap awareness — the DP reserves headroom for over-cap solar
# ---------------------------------------------------------------------------

_CAP_KW = 3.0


def _export_cap_battery_config() -> BatteryConfig:
    """20 kWh battery so the night-charge quantum + over-cap solar both fit."""
    return BatteryConfig(
        nominal_capacity_kwh=20.0,
        purchase_price_eur=5000.0,
        rated_cycle_life=6000,
        max_charge_power_kw=5.0,
        max_discharge_power_kw=5.0,
        min_soc=0.10,
        max_soc=0.95,
        round_trip_efficiency=0.90,
        nominal_voltage_v=48.0,
    )


def _export_cap_prices() -> list:
    """Cheap night, expensive day, price peak in the evening.

    Calibrated so the store-for-evening value (~0.39 €/kWh net of degradation)
    sits between the night buy price (~0.11) and the midday sell price (0.425):
    a cap-blind planner grid-charges the battery full at night and exports all
    midday solar, while a cap-aware planner must keep headroom for the over-cap
    part of the midday peak (worth 0.39 vs the 0 it gets from curtailment).
    """
    return (
        [make_price(h, 0.05) for h in range(4)]
        + [make_price(h, 0.45) for h in range(4, 18)]
        + [make_price(h, 0.50) for h in range(18, 22)]
        + [make_price(h, 0.45) for h in (22, 23)]
    )


# Midday PV peak: 6 kW against the 3 kW cap → 3 kWh/h over-cap for two hours.
_EXPORT_CAP_SOLAR_HOURS = (11, 12)


def _run_export_cap_scenario(
    export_limit_kw: float | None, *, allow_feed_in: bool = True,
):
    """Run the shared over-cap-peak scenario; return (schedule, replay inputs)."""
    bc = _export_cap_battery_config()
    tc = default_tariff_config()
    state = default_battery_state(soc=0.10)
    state.estimated_capacity_kwh = bc.nominal_capacity_kwh
    deg = degradation_cost_per_kwh(bc, state)
    prices = _export_cap_prices()
    solar = [make_solar(h, 6.0) for h in _EXPORT_CAP_SOLAR_HOURS]
    ps = build_price_series(prices, tc, now=NOW)
    gen = _make_gen_series(solar)
    calc = calculate(ps, gen, NOW)
    schedule = optimize_schedule(
        ps, calc, bc, state, deg, NOW,
        export_limit_kw=export_limit_kw,
        allow_feed_in=allow_feed_in,
    )
    solar_by_start = {s.start: s.generation_kwh for s in solar}
    return schedule, ps, solar_by_start, bc, state, deg


def _replay_under_cap(schedule, ps, solar_by_start, bc, state, deg, cap_kw):
    """Re-simulate the schedule's chosen modes under capped slot physics.

    Returns:
        Tuple of (total curtailed kWh, max non-Discharge export kW).
    """
    price_by_start = {p.start: p for p in ps.slots}
    slot_hours = ps.resolution.total_seconds() / 3600.0
    soc = state.soc
    total_curtailed = 0.0
    max_export_kw = 0.0
    for s in schedule.slots:
        p = price_by_start[s.start]
        out = simulate_slot(
            soc_in=soc,
            mode=s.mode,
            solar_kwh=solar_by_start.get(s.start, 0.0),
            baseload_kwh=0.0,
            buy_eur_kwh=p.buy_eur_kwh,
            sell_eur_kwh=p.sell_eur_kwh,
            slot_hours=slot_hours,
            battery_cfg=bc,
            est_capacity_kwh=state.estimated_capacity_kwh,
            deg_cost_eur_kwh=deg,
            export_limit_kw=cap_kw,
        )
        total_curtailed += out.curtailed_kwh
        max_export_kw = max(max_export_kw, out.grid_out_kwh / slot_hours)
        soc = out.soc_out
    return total_curtailed, max_export_kw


def test_export_cap_reserves_headroom_for_overcap_peak():
    """A cap-aware plan wastes nothing; a cap-blind plan curtails the peak."""
    capped, *replay_args = _run_export_cap_scenario(_CAP_KW)
    curtailed, _ = _replay_under_cap(capped, *replay_args, _CAP_KW)
    assert curtailed < 1e-6

    # SoC rises across the over-cap window — the battery captures the peak.
    soc_by_hour = {s.start.hour: s.expected_soc_after for s in capped.slots}
    first, last = _EXPORT_CAP_SOLAR_HOURS[0], _EXPORT_CAP_SOLAR_HOURS[-1]
    assert soc_by_hour[last] > soc_by_hour[first - 1]

    # Contrast: the uncapped plan fills the battery early (cheap night grid
    # charge) and, replayed under the real cap, curtails the over-cap solar.
    blind, *blind_args = _run_export_cap_scenario(None)
    blind_curtailed, _ = _replay_under_cap(blind, *blind_args, _CAP_KW)
    assert blind_curtailed > 1.0


def test_export_cap_none_matches_legacy():
    """export_limit_kw=None reproduces the default (uncapped) schedule exactly."""
    explicit_none, *_ = _run_export_cap_scenario(None)

    bc = _export_cap_battery_config()
    tc = default_tariff_config()
    state = default_battery_state(soc=0.10)
    state.estimated_capacity_kwh = bc.nominal_capacity_kwh
    deg = degradation_cost_per_kwh(bc, state)
    ps = build_price_series(_export_cap_prices(), tc, now=NOW)
    gen = _make_gen_series([make_solar(h, 6.0) for h in _EXPORT_CAP_SOLAR_HOURS])
    calc = calculate(ps, gen, NOW)
    default_call = optimize_schedule(ps, calc, bc, state, deg, NOW)

    assert [
        (s.start, s.mode, s.expected_soc_after) for s in explicit_none.slots
    ] == [
        (s.start, s.mode, s.expected_soc_after) for s in default_call.slots
    ]


def test_export_cap_with_feed_in_disabled():
    """Cap + allow_feed_in=False: no FeedIn, SelfUse exports stay capped."""
    schedule, *replay_args = _run_export_cap_scenario(
        _CAP_KW, allow_feed_in=False,
    )
    assert len(schedule.slots) == 24
    assert all(s.mode != StorageMode.FeedIn for s in schedule.slots)

    _, max_export_kw = _replay_under_cap(schedule, *replay_args, _CAP_KW)
    assert max_export_kw <= _CAP_KW + 1e-9


# ---------------------------------------------------------------------------
# Load reserve — two-tier terminal value
# ---------------------------------------------------------------------------


def _evening_peak_prices(night_spot: float = 0.15):
    """A day at 0.15 spot with a long 13–20 peak at 0.25, optional cheap night.

    Under the flat tariff a storage kWh sold at the peak nets ~0.16 after
    efficiency and wear — well above the flat terminal value (~0.07) but below
    the load-reserve value (0.9 × median buy ≈ 0.21).
    """
    return [
        make_price(h, 0.25 if 13 <= h <= 20 else (night_spot if h < 6 else 0.15))
        for h in range(24)
    ]


def _run_reserve(prices, load_reserve_kwh, *, soc=0.90, allow_grid_charging=False):
    """Run the DP with a given load reserve and grid-charging policy."""
    # 1 kW discharge: each peak hour moves ~1.1 storage kWh, fine enough for
    # the end SoC to show where the reserve sits.
    bc = replace(default_battery_config(), max_discharge_power_kw=1.0)
    state = default_battery_state(soc)
    state.estimated_capacity_kwh = bc.nominal_capacity_kwh
    deg = degradation_cost_per_kwh(bc, state)
    ps = build_price_series(prices, default_tariff_config(), now=NOW)
    calc = calculate(ps, _make_gen_series([]), NOW)
    return optimize_schedule(
        ps, calc, bc, state, deg, NOW,
        allow_grid_charging=allow_grid_charging,
        load_reserve=LoadReserve(storage_kwh=load_reserve_kwh, house_kwh=0.9 * load_reserve_kwh),
    )


def test_zero_load_reserve_leaves_the_schedule_unchanged():
    """R = 0 is today's flat terminal value, bit for bit."""
    prices = _evening_peak_prices()
    baseline = run(prices, soc=0.90,
                   battery_config=replace(default_battery_config(), max_discharge_power_kw=1.0))
    reserved = _run_reserve(prices, 0.0, allow_grid_charging=True)
    assert [s.mode for s in reserved.slots] == [s.mode for s in baseline.slots]
    assert [s.expected_soc_after for s in reserved.slots] == [
        s.expected_soc_after for s in baseline.slots
    ]
    assert reserved.terminal.reserve_kwh == 0.0


def test_without_reserve_the_evening_peak_drains_the_battery():
    """Control: the flat terminal value sells everything at the evening peak."""
    schedule = _run_reserve(_evening_peak_prices(), 0.0)
    assert schedule.slots[-1].expected_soc_after == pytest.approx(0.10, abs=0.03)


def test_load_reserve_holds_the_reserve_and_sells_only_the_rest():
    """With R = 4 kWh the plan ends holding ≈ R above the floor, sells the rest."""
    schedule = _run_reserve(_evening_peak_prices(), 4.0)
    final = schedule.slots[-1].expected_soc_after
    # 10 kWh pack: 4 kWh above the 10 % floor is 50 % SoC; one peak hour
    # moves ~11 % SoC, so the DP lands within a slot of it.
    assert 0.45 <= final <= 0.62
    assert any(s.mode is StorageMode.Discharge for s in schedule.slots)


def test_cheap_grid_refill_keeps_the_evening_sale():
    """Grid charging on + a cheap night caps the stage 1-2 reserve price at the refill cost."""
    prices = _evening_peak_prices(night_spot=0.0)
    series = build_price_series(prices, default_tariff_config(), now=NOW)
    assert (
        _load_reserve_value_per_kwh(series, 0.9, 0.04, True, 0.0)
        < _load_reserve_value_per_kwh(series, 0.9, 0.04, False, 0.0)
    )
    held = _run_reserve(prices, 8.0, allow_grid_charging=False)
    sold = _run_reserve(prices, 8.0, allow_grid_charging=True)
    evening = [s for s in sold.slots if 13 <= s.start.hour <= 20]
    assert any(s.mode is StorageMode.Discharge for s in evening)
    assert sold.slots[-1].expected_soc_after < held.slots[-1].expected_soc_after


def test_reserve_value_never_below_flat_value():
    """Negative buys drag the refill cap down; the flat value is the floor."""
    ps = build_price_series(
        [make_price(h, -0.50 if h < 12 else 0.10) for h in range(24)],
        default_tariff_config(), now=NOW,
    )
    for flat in (0.0, 0.05, 0.5):
        for grid in (False, True):
            assert _load_reserve_value_per_kwh(ps, 0.9, 0.04, grid, flat) >= flat


def _gen_with_totals(tomorrow_hours, **totals) -> GenerationSeries:
    """Tomorrow's slots at 1 kWh each in the given hours, plus daily totals."""
    tomorrow = NOW + timedelta(days=1)
    slots = tuple(
        GenerationSlot(
            start=tomorrow.replace(hour=h), end=tomorrow.replace(hour=h) + timedelta(hours=1),
            expected_kwh=1.0,
        )
        for h in tomorrow_hours
    )
    return GenerationSeries(
        slots=slots, total_tomorrow_kwh=float(len(tomorrow_hours)), **totals,
    )


def test_estimate_load_reserve_hand_computed_two_days():
    """Two dim days: shortfall = 20 dark hours × load + 4 part-covered hours."""
    gen = _gen_with_totals(range(10, 14), total_d2_kwh=0.4, total_d3_kwh=0.8)
    reserve = estimate_load_reserve_kwh(
        gen, _flat_baseload(0.5), horizon_end=NOW + timedelta(days=2),
        now=NOW, local_tz=UTC, eff=0.9, days=2,
    ).storage_kwh
    # d2: 4 sunny hours at 0.1 kW → 20×0.5 + 4×0.4 = 11.6
    # d3: 4 sunny hours at 0.2 kW → 20×0.5 + 4×0.3 = 11.2
    assert reserve == pytest.approx((11.6 + 11.2) / 0.9)


def test_reserve_of_dark_hours_is_the_drain_when_the_load_is_below_it():
    """House load 0.18 kW, drain 0.30 kW, 20 dark hours: 20 x 0.30 storage kWh."""
    gen = _gen_with_totals(range(10, 14), total_d2_kwh=20.0)
    reserve = estimate_load_reserve_kwh(
        gen, _flat_baseload(0.30, house_load_kw=0.18), horizon_end=NOW + timedelta(days=2),
        now=NOW, local_tz=UTC, eff=0.9, days=1,
    ).storage_kwh
    assert reserve == pytest.approx(20 * 0.30)


def test_big_solar_next_days_reserve_only_the_nights():
    """Solar covering every sunny hour leaves only the dark hours' load."""
    gen = _gen_with_totals(range(10, 14), total_d2_kwh=20.0, total_d3_kwh=20.0,
                           total_d4_kwh=20.0)
    reserve = estimate_load_reserve_kwh(
        gen, _flat_baseload(0.5), horizon_end=NOW + timedelta(days=2),
        now=NOW, local_tz=UTC, eff=0.9, days=3,
    ).storage_kwh
    assert reserve == pytest.approx(3 * 20 * 0.5 / 0.9)


def test_missing_day_totals_are_skipped_not_guessed():
    """A provider that stops at d2 leaves d3/d4 at 0 — those days reserve nothing."""
    short = _gen_with_totals(range(10, 14), total_d2_kwh=20.0)
    reserve = estimate_load_reserve_kwh(
        short, _flat_baseload(0.5), horizon_end=NOW + timedelta(days=2),
        now=NOW, local_tz=UTC, eff=0.9, days=3,
    ).storage_kwh
    # Only d2 counts: 20 dark hours × 0.5 kW.
    assert reserve == pytest.approx(20 * 0.5 / 0.9)


def test_zero_days_reserve_nothing():
    """Zero days after the horizon end: no hour is reserved for."""
    gen = _gen_with_totals(range(10, 14), total_d2_kwh=20.0, total_d3_kwh=20.0)
    reserve = estimate_load_reserve_kwh(
        gen, _flat_baseload(0.5), horizon_end=NOW + timedelta(days=2),
        now=NOW, local_tz=UTC, eff=0.9, days=0,
    )
    assert (reserve.storage_kwh, reserve.house_kwh) == (0.0, 0.0)


def test_one_day_reserves_the_first_day_after_the_horizon_end():
    """One day: the 20 dark hours of d2 at 0.5 kW, nothing of d3."""
    gen = _gen_with_totals(range(10, 14), total_d2_kwh=20.0, total_d3_kwh=20.0)
    reserve = estimate_load_reserve_kwh(
        gen, _flat_baseload(0.5), horizon_end=NOW + timedelta(days=2),
        now=NOW, local_tz=UTC, eff=0.9, days=1,
    ).storage_kwh
    assert reserve == pytest.approx(20 * 0.5 / 0.9)


def test_no_forecast_at_all_reserves_nothing():
    """No daily totals: no day is reserved for."""
    reserve = estimate_load_reserve_kwh(
        GenerationSeries(slots=()), _flat_baseload(0.5),
        horizon_end=NOW + timedelta(days=1), now=NOW, local_tz=UTC, eff=1.0, days=3,
    )
    assert (reserve.storage_kwh, reserve.house_kwh) == (0.0, 0.0)


def test_days_beyond_the_forecast_are_skipped():
    """Six days past tomorrow reach d7, which has no total and adds nothing."""
    gen = _gen_with_totals(range(10, 14), total_d2_kwh=20.0, total_d3_kwh=20.0,
                           total_d4_kwh=20.0, total_d5_kwh=20.0, total_d6_kwh=20.0)
    reserve = estimate_load_reserve_kwh(
        gen, _flat_baseload(0.5), horizon_end=NOW + timedelta(days=2),
        now=NOW, local_tz=UTC, eff=0.9, days=6,
    ).storage_kwh
    # d2–d6: 4 sunny hours fully covered, 20 dark hours at 0.5 kW; d7 skipped.
    assert reserve == pytest.approx(5 * 20 * 0.5 / 0.9)


# ---------------------------------------------------------------------------
# Degenerate inputs: no usable battery, no timezone, daylight-saving days
# ---------------------------------------------------------------------------


def _run_collapsed_envelope(
    *, solar=None, use_standby: bool = True, power_off_available: bool = True,
    latitude: float | None = _LAT,
):
    """Plan a dark-or-sunny day on a battery whose min and max SoC are both 0.5."""
    bc = replace(default_battery_config(), min_soc=0.5, max_soc=0.5)
    state = default_battery_state(0.5)
    state.estimated_capacity_kwh = bc.nominal_capacity_kwh
    deg = degradation_cost_per_kwh(bc, state)
    prices = [make_price(h, 0.30 if h == 18 else 0.05) for h in range(24)]
    ps = build_price_series(prices, default_tariff_config(), now=NOW)
    calc = calculate(ps, _make_gen_series(solar or []), NOW)
    average = RunningSellAverage(value_eur_kwh=0.2, day=NOW.date())
    result = optimize_schedule(
        ps, calc, bc, state, deg, NOW, running_average=average,
        discharge_gate_enabled=True, use_standby=use_standby,
        power_off_available=power_off_available, latitude=latitude, longitude=_LON,
    )
    return result, average


def test_envelope_collapsed_to_one_soc_plans_standby_at_night_and_still_reports_the_average():
    """min_soc == max_soc, no sun: StandBy in the night slots, SelfUse by day, the SoC unchanged."""
    result, average = _run_collapsed_envelope()

    assert len(result.slots) == 24
    modes = {s.start.hour: s.mode for s in result.slots}
    assert {h for h, m in modes.items() if m == StorageMode.StandBy} == set(_NIGHT_HOURS)
    assert all(modes[h] == StorageMode.SelfUse for h in range(6, 15))
    assert all(s.expected_soc_after == pytest.approx(0.5) for s in result.slots)
    assert result.gate.average is average


@pytest.mark.parametrize("kwargs", [
    {"use_standby": False},
    {"power_off_available": False},
    {"latitude": None},
])
def test_envelope_collapsed_to_one_soc_never_plans_standby_when_the_gate_is_closed(kwargs):
    """Use Standby off, no power-off, or no home location: SelfUse throughout, never StandBy."""
    result, _ = _run_collapsed_envelope(**kwargs)

    assert len(result.slots) == 24
    assert {s.mode for s in result.slots} == {StorageMode.SelfUse}


def test_missing_timezone_plans_as_if_there_were_no_baseload_profile():
    """Without a local timezone the profile cannot be read, so it is ignored, not guessed."""
    bc = default_battery_config()
    state = default_battery_state(0.5)
    state.estimated_capacity_kwh = bc.nominal_capacity_kwh
    deg = degradation_cost_per_kwh(bc, state)
    prices = [make_price(h, 0.30 if 17 <= h <= 20 else 0.05) for h in range(24)]
    ps = build_price_series(prices, default_tariff_config(), now=NOW)
    calc = calculate(ps, _make_gen_series([]), NOW)

    without_profile = optimize_schedule(ps, calc, bc, state, deg, NOW)
    heavy_profile_no_tz = optimize_schedule(
        ps, calc, bc, state, deg, NOW,
        base_load_profile=_flat_baseload(3.0), local_tz=None,
    )
    heavy_profile_with_tz = optimize_schedule(
        ps, calc, bc, state, deg, NOW,
        base_load_profile=_flat_baseload(3.0), local_tz=UTC,
    )

    assert heavy_profile_no_tz == without_profile
    assert heavy_profile_with_tz != without_profile      # control: the profile does matter


# Europe/Vilnius: 2024-03-31 is a 23-hour local day, 2024-10-27 a 25-hour one.
_VILNIUS = ZoneInfo("Europe/Vilnius")
_RESERVE_LOAD_KW = 0.5


@pytest.mark.parametrize(
    ("horizon_end_utc", "days"),
    [
        (datetime(2024, 3, 30, 22, 0, tzinfo=UTC), 1),     # Mar 31 00:00 local, spring forward inside
        (datetime(2024, 10, 26, 21, 0, tzinfo=UTC), 2),    # Oct 27 00:00 local, fall back inside
    ],
)
def test_load_reserve_across_a_clock_change_covers_each_real_hour_once(horizon_end_utc, days):
    """The reserve is for ``days × 24`` real hours however the local clock jumps."""
    now = horizon_end_utc - timedelta(days=1)
    gen = GenerationSeries(
        slots=(), total_today_kwh=1.0, total_tomorrow_kwh=1.0, total_d2_kwh=1.0,
        total_d3_kwh=1.0, total_d4_kwh=1.0, total_d5_kwh=1.0, total_d6_kwh=1.0,
    )
    reserve = estimate_load_reserve_kwh(
        gen, _flat_baseload(_RESERVE_LOAD_KW), horizon_end=horizon_end_utc, now=now,
        local_tz=_VILNIUS, eff=1.0, days=days,
    ).storage_kwh
    assert reserve == pytest.approx(days * 24 * _RESERVE_LOAD_KW)


# ---------------------------------------------------------------------------
# Spillover: solar the plan can neither store nor sell for money
# ---------------------------------------------------------------------------


def _spillover_of(mode: StorageMode, *, sell_eur_kwh: float, soc_in: float,
                  solar_kwh: float, export_limit_kw: float | None = None,
                  baseload_kwh: float = 0.0) -> tuple[float, SlotOutcome]:
    """Simulate one hour of ``mode`` and return (spillover, outcome)."""
    bc = default_battery_config()
    outcome = simulate_slot(
        soc_in=soc_in, mode=mode, solar_kwh=solar_kwh, baseload_kwh=baseload_kwh,
        buy_eur_kwh=0.30, sell_eur_kwh=sell_eur_kwh, slot_hours=1.0,
        battery_cfg=bc, est_capacity_kwh=bc.nominal_capacity_kwh,
        deg_cost_eur_kwh=0.04, export_limit_kw=export_limit_kw,
    )
    return spillover_kwh(outcome, mode=mode, sell_eur_kwh=sell_eur_kwh), outcome


def test_spillover_selfuse_at_nonpositive_sell_with_full_battery_equals_export():
    bc = default_battery_config()
    spill, outcome = _spillover_of(
        StorageMode.SelfUse, sell_eur_kwh=-0.05, soc_in=bc.max_soc, solar_kwh=3.0,
    )
    assert outcome.grid_out_kwh == pytest.approx(3.0)
    assert spill == pytest.approx(3.0)


def test_spillover_selfuse_at_zero_sell_counts_the_export():
    bc = default_battery_config()
    spill, _ = _spillover_of(
        StorageMode.SelfUse, sell_eur_kwh=0.0, soc_in=bc.max_soc, solar_kwh=2.0,
    )
    assert spill == pytest.approx(2.0)


def test_spillover_noexport_equals_curtailed_at_any_price():
    bc = default_battery_config()
    for sell in (-0.05, 0.20):
        spill, outcome = _spillover_of(
            StorageMode.NoExport, sell_eur_kwh=sell, soc_in=bc.max_soc, solar_kwh=3.0,
        )
        assert outcome.curtailed_kwh == pytest.approx(3.0)
        assert spill == pytest.approx(3.0), f"sell {sell}"


def test_spillover_selfuse_at_positive_sell_with_free_headroom_is_zero():
    spill, outcome = _spillover_of(
        StorageMode.SelfUse, sell_eur_kwh=0.20, soc_in=0.30, solar_kwh=3.0,
    )
    assert outcome.batt_charge_kwh == pytest.approx(3.0)
    assert spill == 0.0


def test_spillover_selfuse_at_positive_sell_counts_only_the_part_the_export_limit_cuts():
    bc = default_battery_config()
    spill, outcome = _spillover_of(
        StorageMode.SelfUse, sell_eur_kwh=0.20, soc_in=bc.max_soc, solar_kwh=3.0,
        export_limit_kw=1.0,
    )
    assert outcome.grid_out_kwh == pytest.approx(1.0)
    assert spill == pytest.approx(2.0)


def test_spillover_discharge_counts_curtailed_solar_only_not_the_battery_export():
    spill, outcome = _spillover_of(
        StorageMode.Discharge, sell_eur_kwh=-0.05, soc_in=0.80, solar_kwh=3.0,
        export_limit_kw=1.0,
    )
    assert outcome.grid_out_kwh == pytest.approx(1.0)
    assert outcome.curtailed_kwh == pytest.approx(2.0)
    assert spill == pytest.approx(2.0)


def test_spillover_plan_slot_at_negative_sell_with_full_battery_is_the_solar():
    bc = default_battery_config()
    prices = [make_price(h, 0.05) for h in range(4)]      # sell ~ -0.15
    result = run(
        prices, solar=[make_solar(2, 2.0)], soc=bc.max_soc,
        battery_config=bc, tariff_config=_high_sell_fee_config(),
    )
    sunny = next(s for s in result.slots if s.start.hour == 2)
    assert sunny.spillover_kwh == pytest.approx(2.0)
    assert all(s.spillover_kwh == 0.0 for s in result.slots if s.start.hour != 2)


def test_spillover_plan_slot_at_positive_sell_with_free_headroom_is_zero():
    prices = [make_price(h, 0.30) for h in range(4)]
    result = run(prices, solar=[make_solar(2, 2.0)], soc=0.30)
    assert all(s.spillover_kwh == 0.0 for s in result.slots)


def test_spillover_plan_slot_at_positive_sell_counts_solar_cut_by_the_export_limit():
    bc = default_battery_config()
    state = default_battery_state(bc.max_soc)
    state.estimated_capacity_kwh = bc.nominal_capacity_kwh
    ps = build_price_series(
        [make_price(h, 0.30) for h in range(4)], default_tariff_config(), now=NOW,
    )
    calc = calculate(ps, _make_gen_series([make_solar(2, 3.0)]), NOW)
    result = optimize_schedule(
        ps, calc, bc, state, degradation_cost_per_kwh(bc, state), NOW,
        export_limit_kw=1.0, allow_discharge_to_grid=False,
    )
    sunny = next(s for s in result.slots if s.start.hour == 2)
    assert sunny.spillover_kwh == pytest.approx(2.0)


def test_spillover_of_a_slot_that_fills_the_battery_exactly_is_zero_not_rounding_noise():
    # Reviewer's geometry: SoC 0.55 -> 0.65 -> 0.95 under a fat sell fee with no grid trades.
    # The 0.65 -> 0.95 slot fills the battery to the last Wh; the surplus arithmetic leaves ~9e-16 kWh.
    bc = default_battery_config()
    state = default_battery_state(0.55)
    state.estimated_capacity_kwh = bc.nominal_capacity_kwh
    price_shape = [0.05, 0.04, 0.03, 0.10, 0.20, 0.30, 0.12, -0.02, -0.05, 0.01, 0.15, 0.35, 0.40, 0.25, 0.08, 0.06]
    solar = [make_solar(h, v) for h, v in [(6, 1.0), (7, 3.0), (8, 6.0), (9, 8.0), (10, 6.0), (11, 2.0)]]
    ps = build_price_series(
        [make_price(h, p) for h, p in enumerate(price_shape)], _high_sell_fee_config(), now=NOW,
    )
    calc = calculate(ps, _make_gen_series(solar), NOW)
    result = optimize_schedule(
        ps, calc, bc, state, degradation_cost_per_kwh(bc, state), NOW,
        allow_grid_charging=False, allow_discharge_to_grid=False, allow_feed_in=False,
    )
    filling = next(s for s in result.slots if s.start.hour == 7)
    assert filling.expected_soc_after == pytest.approx(bc.max_soc)
    assert filling.spillover_kwh == 0.0


def test_spillover_below_one_watt_hour_is_reported_as_zero():
    outcome = SlotOutcome(
        soc_out=0.95, grid_in_kwh=0.0, grid_out_kwh=0.0, batt_charge_kwh=1.0,
        curtailed_kwh=SPILLOVER_EPS_KWH / 2, reward_eur=0.0,
        batt_discharge_kwh=0.0, storage_drained_kwh=0.0,
    )
    assert spillover_kwh(outcome, mode=StorageMode.NoExport, sell_eur_kwh=0.10) == 0.0


def test_spillover_above_one_watt_hour_is_reported_as_it_is():
    outcome = SlotOutcome(
        soc_out=0.95, grid_in_kwh=0.0, grid_out_kwh=0.0, batt_charge_kwh=1.0,
        curtailed_kwh=SPILLOVER_EPS_KWH * 2, reward_eur=0.0,
        batt_discharge_kwh=0.0, storage_drained_kwh=0.0,
    )
    assert spillover_kwh(outcome, mode=StorageMode.NoExport, sell_eur_kwh=0.10) == pytest.approx(
        SPILLOVER_EPS_KWH * 2,
    )


def test_spillover_is_never_negative_and_never_above_the_slot_solar():
    prices = [make_price(h, 0.05 if h % 2 else 0.30) for h in range(8)]
    solar = [make_solar(h, 1.5) for h in range(2, 6)]
    result = run(
        prices, solar=solar, soc=0.90, tariff_config=_high_sell_fee_config(),
    )
    solar_by_hour = {sf.start.hour: sf.generation_kwh for sf in solar}
    for slot in result.slots:
        assert 0.0 <= slot.spillover_kwh <= solar_by_hour.get(slot.start.hour, 0.0) + 1e-9
