"""Tests for pipeline/base_load.py — pure Python, no HA mocking needed.

Covers the mean-over-daily-buckets profile builder and the unchanged
battery-runtime estimator. The profile inputs are
``ConsumptionDailyBuckets`` records built directly here; the
``inbound/consumption_daily.py`` aggregation path is exercised in
``tests/test_consumption_daily.py``.
"""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.sun_sale.contract.models import (
    BaseLoadProfile,
    BaseLoadSlot,
    BatteryConfig,
    BatteryStatus,
    ConsumptionDailyBuckets,
    ConsumptionDayRecord,
)
from custom_components.sun_sale.pipeline.base_load import (
    DEFAULT_STUB_KW,
    MIN_BUCKET_DAYS,
    MIN_HISTORY_DAYS,
    SIMULATION_STEP_MINUTES,
    _percentile,
    build_base_load_profile,
    estimate_battery_runtime,
)

UTC = UTC
RIGA = ZoneInfo("Europe/Riga")    # UTC+2 in winter, UTC+3 in summer
FULL_COVERAGE = tuple([1.0] * 24)


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------

def _record(
    local_date_val: date,
    hour_kwh,
    hour_completeness=None,
    finalised_at: datetime | None = None,
    hour_load_kwh=None,
) -> ConsumptionDayRecord:
    """Build a ConsumptionDayRecord; pads hour_kwh / hour_completeness to 24.

    ``hour_kwh`` and ``hour_load_kwh`` may each be a single float (broadcast to
    24 hours) or a length-24 iterable; ``hour_load_kwh`` defaults to ``hour_kwh``.
    ``hour_completeness`` defaults to ``FULL_COVERAGE``. The ``finalised_at``
    defaults to a fixed reference time.
    """
    def hourly(v) -> tuple[float, ...]:
        if isinstance(v, (int, float)):
            return tuple([float(v)] * 24)
        return tuple(float(x) for x in v)

    kwh = hourly(hour_kwh)
    load = kwh if hour_load_kwh is None else hourly(hour_load_kwh)
    assert len(kwh) == 24
    assert len(load) == 24
    cov = (
        FULL_COVERAGE
        if hour_completeness is None
        else tuple(float(v) for v in hour_completeness)
    )
    assert len(cov) == 24
    return ConsumptionDayRecord(
        local_date=local_date_val,
        hour_kwh=kwh,
        hour_load_kwh=load,
        hour_completeness=cov,
        finalised_at=finalised_at or datetime(2026, 5, 16, 0, tzinfo=UTC),
    )


def _buckets(records) -> ConsumptionDailyBuckets:
    """Wrap an iterable of records into a sorted ConsumptionDailyBuckets."""
    return ConsumptionDailyBuckets(
        records=tuple(sorted(records, key=lambda r: r.local_date))
    )


def _battery_status(soc: float = 0.8, total_capacity_kwh: float = 10.0):
    return BatteryStatus(
        total_capacity_kwh=total_capacity_kwh,
        max_charge_power_kw=5.0,
        max_discharge_power_kw=5.0,
        soc=soc,
        remaining_capacity_kwh=soc * total_capacity_kwh,
    )


def _battery_config(min_soc: float = 0.10):
    return BatteryConfig(
        nominal_capacity_kwh=10.0,
        purchase_price_eur=5000.0,
        rated_cycle_life=6000,
        max_charge_power_kw=5.0,
        max_discharge_power_kw=5.0,
        min_soc=min_soc,
        max_soc=0.95,
        round_trip_efficiency=0.90,
    )


# ---------------------------------------------------------------------------
# _percentile (feeds the overall_p10 / overall_median diagnostics)
# ---------------------------------------------------------------------------

def test_percentile_empty_returns_zero():
    assert _percentile([], 0.5) == 0.0


def test_percentile_single_value():
    assert _percentile([2.5], 0.10) == 2.5
    assert _percentile([2.5], 0.99) == 2.5


def test_percentile_p15_of_ten_values():
    # Sorted [1..10], P15 → rank = 0.15 × 9 = 1.35 → between idx 1 (=2) and
    # idx 2 (=3) at frac 0.35 = 2 + (3-2)*0.35 = 2.35.
    assert _percentile(list(range(1, 11)), 0.15) == pytest.approx(2.35)


def test_percentile_p100_returns_max():
    assert _percentile([1.0, 2.0, 3.0], 1.0) == 3.0


def test_percentile_p0_returns_min():
    assert _percentile([3.0, 1.0, 2.0], 0.0) == 1.0


# ---------------------------------------------------------------------------
# build_base_load_profile — sparsity / fallback
# ---------------------------------------------------------------------------

def test_empty_buckets_returns_sparse_profile_with_stub():
    now = datetime(2026, 5, 16, 12, tzinfo=UTC)
    profile = build_base_load_profile(_buckets([]), RIGA, now=now)

    assert profile.confidence is None
    assert profile.sample_count == 0
    assert profile.distinct_days == 0
    assert len(profile.slots) == 24
    assert profile.fallback_kw == DEFAULT_STUB_KW
    for slot in profile.slots:
        assert slot.is_fallback
        assert slot.baseload_kw == DEFAULT_STUB_KW
        assert slot.sample_count == 0


def test_below_min_history_days_returns_sparse():
    now = datetime(2026, 5, 16, 12, tzinfo=UTC)
    # MIN_HISTORY_DAYS = 7; supply 3 records.
    records = [
        _record(date(2026, 5, h + 12), hour_kwh=0.5) for h in range(3)
    ]
    profile = build_base_load_profile(_buckets(records), RIGA, now=now)

    assert profile.distinct_days == 3
    assert profile.confidence is None
    # Sparse-path fallback is the mean of the qualified values.
    assert profile.fallback_kw == pytest.approx(0.5)
    for slot in profile.slots:
        assert slot.baseload_kw == pytest.approx(0.5)
        assert slot.is_fallback


def test_minimum_history_yields_confidence():
    now = datetime(2026, 5, 16, 12, tzinfo=UTC)
    records = [
        _record(date(2026, 5, 16) - timedelta(days=d + 1), hour_kwh=0.3)
        for d in range(MIN_HISTORY_DAYS)
    ]
    profile = build_base_load_profile(
        _buckets(records), RIGA, now=now, window_days=30,
    )

    assert profile.confidence is not None
    assert profile.distinct_days == MIN_HISTORY_DAYS
    assert profile.confidence == pytest.approx(MIN_HISTORY_DAYS / 30.0)


# ---------------------------------------------------------------------------
# build_base_load_profile — per-hour mean
# ---------------------------------------------------------------------------

def test_hour_value_is_mean_of_qualified_days_including_heavy_days():
    """18 days at 5 kWh and 2 at 0.3 in hour 18: the hour is the mean, not a floor."""
    now = datetime(2026, 5, 16, 12, tzinfo=UTC)
    records = []
    for d in range(20):
        kwh = [0.1] * 24
        kwh[18] = 0.3 if d < 2 else 5.0
        records.append(_record(date(2026, 5, 1) + timedelta(days=d), hour_kwh=kwh))
    profile = build_base_load_profile(
        _buckets(records), RIGA, now=now, window_days=30,
    )

    assert profile.slots[18].baseload_kw == pytest.approx((2 * 0.3 + 18 * 5.0) / 20)
    assert profile.slots[3].baseload_kw == pytest.approx(0.1)


def test_one_heavy_day_raises_its_hour_by_its_share():
    """One 7 kWh day among nine 0.2 kWh days lifts that hour to the plain mean."""
    now = datetime(2026, 5, 16, 12, tzinfo=UTC)
    records = []
    for d in range(10):
        kwh = [0.2] * 24
        if d == 5:
            kwh[22] = 7.0
        records.append(_record(date(2026, 5, 1) + timedelta(days=d), hour_kwh=kwh))
    profile = build_base_load_profile(
        _buckets(records), RIGA, now=now, window_days=30,
    )

    assert profile.slots[22].baseload_kw == pytest.approx((9 * 0.2 + 7.0) / 10)
    assert not profile.slots[22].is_fallback


def test_fallback_is_mean_of_all_qualified_values():
    """A sparse hour takes the mean over every qualified value of every hour."""
    now = datetime(2026, 5, 16, 12, tzinfo=UTC)
    records = []
    for d in range(8):
        kwh = [0.2] * 24
        kwh[12] = 1.0
        cov = list(FULL_COVERAGE)
        if d < 5:
            cov[10] = 0.0
        records.append(_record(
            date(2026, 5, 1) + timedelta(days=d), hour_kwh=kwh, hour_completeness=cov,
        ))
    profile = build_base_load_profile(
        _buckets(records), RIGA, now=now, window_days=30,
    )

    # 22 hours x 8 days at 0.2, hour 12 x 8 days at 1.0, hour 10 x 3 days at 0.2.
    expected = (22 * 8 * 0.2 + 8 * 1.0 + 3 * 0.2) / (22 * 8 + 8 + 3)
    assert profile.slots[10].is_fallback
    assert profile.slots[10].baseload_kw == pytest.approx(expected)
    assert profile.fallback_kw == pytest.approx(expected)


def test_completeness_below_threshold_excludes_hour():
    """A day where hour 5 had only 50% coverage doesn't feed that hour bucket."""
    now = datetime(2026, 5, 16, 12, tzinfo=UTC)
    # 8 normal days at 0.3 kWh everywhere, 1 day with hour 5 stuck at coverage 0.5.
    records = []
    for d in range(8):
        records.append(_record(
            date(2026, 5, 1) + timedelta(days=d), hour_kwh=0.3,
        ))
    bad_cov = list(FULL_COVERAGE)
    bad_cov[5] = 0.5
    bad_hourly = [0.3] * 24
    bad_hourly[5] = 0.01    # would drag the floor down if it qualified
    records.append(_record(
        date(2026, 5, 9), hour_kwh=bad_hourly, hour_completeness=bad_cov,
    ))
    profile = build_base_load_profile(
        _buckets(records), RIGA, now=now, window_days=30,
    )

    # Hour 5's bucket received 8 qualified values (all 0.3) — floor = 0.3.
    assert profile.slots[5].sample_count == 8
    assert profile.slots[5].baseload_kw == pytest.approx(0.3)
    # Hour 6 had 9 qualified values (all 0.3).
    assert profile.slots[6].sample_count == 9


def test_min_bucket_days_falls_back():
    """An hour with too few qualifying day-contributions uses the cross-bucket fallback."""
    now = datetime(2026, 5, 16, 12, tzinfo=UTC)
    # 8 days qualify globally; hour 10 has completeness 0.0 on 5 of them so
    # only 3 qualify for that bucket — below MIN_BUCKET_DAYS = 5.
    records = []
    for d in range(8):
        cov = list(FULL_COVERAGE)
        if d < 5:
            cov[10] = 0.0
        records.append(_record(
            date(2026, 5, 1) + timedelta(days=d),
            hour_kwh=0.4,
            hour_completeness=cov,
        ))
    profile = build_base_load_profile(
        _buckets(records), RIGA, now=now, window_days=30,
    )

    assert profile.slots[10].is_fallback
    assert profile.slots[10].sample_count < MIN_BUCKET_DAYS
    assert profile.slots[10].baseload_kw == pytest.approx(profile.fallback_kw)
    # Other hours qualify (8 contributions each) → floor = 0.4.
    assert profile.slots[11].sample_count == 8
    assert profile.slots[11].baseload_kw == pytest.approx(0.4)
    assert not profile.slots[11].is_fallback


def test_records_outside_window_excluded():
    """Records whose local_date is older than window_days are dropped."""
    now = datetime(2026, 5, 16, 12, tzinfo=UTC)
    # 60 days ago: huge load that would dominate if included.
    ancient = _record(date(2026, 3, 17), hour_kwh=9.0)
    # 8 recent days at 0.2 kWh.
    recent = [
        _record(date(2026, 5, 16) - timedelta(days=d + 1), hour_kwh=0.2)
        for d in range(8)
    ]
    profile = build_base_load_profile(
        _buckets([ancient, *recent]), RIGA, now=now, window_days=30,
    )

    # distinct_days reflects only the recent contributions.
    assert profile.distinct_days == 8
    for slot in profile.slots:
        assert slot.baseload_kw == pytest.approx(0.2)


# ---------------------------------------------------------------------------
# Misc invariants
# ---------------------------------------------------------------------------

def test_profile_at_uses_local_hour():
    now = datetime(2026, 1, 30, 12, tzinfo=UTC)
    profile = build_base_load_profile(_buckets([]), RIGA, now=now)
    # Even with a stub-fallback profile, .at() should resolve to the local-hour slot.
    t = datetime(2026, 1, 30, 0, tzinfo=UTC)    # 02:00 Riga winter
    assert profile.at(t, RIGA) == profile.slots[2].baseload_kw


def test_house_load_hour_is_mean_of_qualified_days_beside_the_drain():
    """Each hour carries the mean drain and, separately, the mean house load."""
    now = datetime(2026, 5, 16, 12, tzinfo=UTC)
    records = []
    for d in range(10):
        drain = [0.30] * 24
        load = [0.18] * 24
        if d < 5:
            drain[20], load[20] = 1.0, 0.6
        records.append(_record(
            date(2026, 5, 1) + timedelta(days=d), hour_kwh=drain, hour_load_kwh=load,
        ))
    profile = build_base_load_profile(_buckets(records), RIGA, now=now, window_days=30)

    assert profile.slots[20].baseload_kw == pytest.approx((5 * 1.0 + 5 * 0.30) / 10)
    assert profile.slots[20].house_load_kw == pytest.approx((5 * 0.6 + 5 * 0.18) / 10)
    assert profile.slots[3].house_load_kw == pytest.approx(0.18)


def test_house_load_of_a_sparse_hour_is_the_mean_of_every_qualified_load():
    now = datetime(2026, 5, 16, 12, tzinfo=UTC)
    records = []
    for d in range(8):
        load = [0.2] * 24
        load[12] = 1.0
        cov = list(FULL_COVERAGE)
        if d < 5:
            cov[10] = 0.0
        records.append(_record(
            date(2026, 5, 1) + timedelta(days=d), hour_kwh=0.5, hour_load_kwh=load,
            hour_completeness=cov,
        ))
    profile = build_base_load_profile(_buckets(records), RIGA, now=now, window_days=30)

    expected = (22 * 8 * 0.2 + 8 * 1.0 + 3 * 0.2) / (22 * 8 + 8 + 3)
    assert profile.slots[10].is_fallback
    assert profile.slots[10].house_load_kw == pytest.approx(expected)


def test_house_load_of_a_sparse_profile_is_the_mean_of_the_qualified_loads():
    now = datetime(2026, 5, 16, 12, tzinfo=UTC)
    records = [
        _record(date(2026, 5, h + 12), hour_kwh=0.5, hour_load_kwh=0.3) for h in range(3)
    ]
    profile = build_base_load_profile(_buckets(records), RIGA, now=now)

    assert profile.confidence is None
    for slot in profile.slots:
        assert slot.house_load_kw == pytest.approx(0.3)


def test_no_history_leaves_the_house_load_unknown():
    profile = build_base_load_profile(
        _buckets([]), RIGA, now=datetime(2026, 5, 16, 12, tzinfo=UTC),
    )

    assert all(slot.house_load_kw is None for slot in profile.slots)


# ---------------------------------------------------------------------------
# BaseLoadProfile.house_load_at / cover_efficiency_at
# ---------------------------------------------------------------------------

_T = datetime(2026, 1, 30, 12, tzinfo=UTC)
_EFF = 0.9


def _drain_and_load(drain_kw: float, house_load_kw: float | None) -> BaseLoadProfile:
    """A profile with the same drain and house load in every hour."""
    slots = tuple(
        BaseLoadSlot(
            hour=h, baseload_kw=drain_kw, sample_count=100, is_fallback=False,
            house_load_kw=house_load_kw,
        )
        for h in range(24)
    )
    return BaseLoadProfile(
        slots=slots, fallback_kw=drain_kw, overall_p10_kw=drain_kw,
        overall_median_kw=drain_kw, confidence=1.0, sample_count=2400,
        distinct_days=30, computed_at=_T,
    )


def test_house_load_at_returns_the_learned_house_load():
    assert _drain_and_load(0.30, 0.18).house_load_at(_T, RIGA) == pytest.approx(0.18)


def test_house_load_at_without_a_learned_load_is_the_drain():
    assert _drain_and_load(0.30, None).house_load_at(_T, RIGA) == pytest.approx(0.30)


def test_cover_efficiency_is_the_load_over_the_drain_when_below_the_round_trip_efficiency():
    assert _drain_and_load(0.30, 0.18).cover_efficiency_at(_T, RIGA, _EFF) == pytest.approx(0.6)


def test_cover_efficiency_never_exceeds_the_round_trip_efficiency():
    assert _drain_and_load(0.20, 0.19).cover_efficiency_at(_T, RIGA, _EFF) == pytest.approx(_EFF)


@pytest.mark.parametrize(
    ("drain_kw", "house_load_kw"),
    [(0.30, None), (0.30, 0.0), (0.0, 0.18), (0.0, None)],
    ids=["no load learned", "zero load", "zero drain", "no load, zero drain"],
)
def test_cover_efficiency_is_the_round_trip_efficiency_when_a_figure_is_missing_or_zero(
    drain_kw, house_load_kw,
):
    assert _drain_and_load(drain_kw, house_load_kw).cover_efficiency_at(
        _T, RIGA, _EFF,
    ) == pytest.approx(_EFF)


# ---------------------------------------------------------------------------
# estimate_battery_runtime (API unchanged)
# ---------------------------------------------------------------------------

def _flat_profile(kw: float, now: datetime) -> BaseLoadProfile:
    """A profile where every hour returns ``kw`` regardless of bucketing."""
    slots = tuple(
        BaseLoadSlot(hour=h, baseload_kw=kw, sample_count=100, is_fallback=False)
        for h in range(24)
    )
    return BaseLoadProfile(
        slots=slots,
        fallback_kw=kw,
        overall_p10_kw=kw,
        overall_median_kw=kw,
        confidence=1.0,
        sample_count=100 * 24,
        distinct_days=30,
        computed_at=now,
    )


def test_runtime_zero_when_soc_at_min():
    now = datetime(2026, 5, 16, 12, tzinfo=UTC)
    status = _battery_status(soc=0.10)
    cfg = _battery_config(min_soc=0.10)
    profile = _flat_profile(0.5, now)

    est = estimate_battery_runtime(status, cfg, profile, RIGA, now)
    assert est.remaining_kwh_usable == 0.0
    assert est.runtime_minutes == 0.0
    assert est.until == now


def test_runtime_constant_drain():
    """10 kWh battery, min_soc 10% → 9 kWh usable, 1 kW baseload → 9 hours."""
    now = datetime(2026, 5, 16, 12, tzinfo=UTC)
    status = _battery_status(soc=1.0, total_capacity_kwh=10.0)
    cfg = _battery_config(min_soc=0.10)
    profile = _flat_profile(1.0, now)

    est = estimate_battery_runtime(status, cfg, profile, RIGA, now)
    assert est.remaining_kwh_usable == pytest.approx(9.0)
    assert est.runtime_minutes == pytest.approx(9 * 60, abs=SIMULATION_STEP_MINUTES)
    assert est.until is not None
    assert (est.until - now).total_seconds() / 60 == pytest.approx(
        9 * 60, abs=SIMULATION_STEP_MINUTES,
    )
    assert est.avg_drain_kw_next_hour == pytest.approx(1.0)


def test_runtime_partial_step_interpolation():
    """Verify the final mid-step interpolation lands at the right minute."""
    now = datetime(2026, 5, 16, 12, tzinfo=UTC)
    # usable = (0.105 - 0.10) * 10 = 0.05 kWh, drain 1.0 kW → 3 min.
    status = _battery_status(soc=0.105, total_capacity_kwh=10.0)
    cfg = _battery_config(min_soc=0.10)
    profile = _flat_profile(1.0, now)

    est = estimate_battery_runtime(status, cfg, profile, RIGA, now)
    assert est.runtime_minutes == pytest.approx(3.0, abs=0.1)


def test_runtime_horizon_limits_simulation():
    """If horizon ends before drain, runtime is None."""
    now = datetime(2026, 5, 16, 12, tzinfo=UTC)
    status = _battery_status(soc=1.0, total_capacity_kwh=100.0)  # huge battery
    cfg = _battery_config(min_soc=0.10)
    profile = _flat_profile(0.5, now)

    est = estimate_battery_runtime(
        status, cfg, profile, RIGA, now, horizon_hours=2,
    )
    # 100 * 0.9 = 90 kWh usable; at 0.5 kW = 180 hours. Horizon = 2h.
    assert est.runtime_minutes is None
    assert est.until is None
    assert est.horizon_hours == 2


def test_runtime_drain_follows_profile_per_hour():
    """Profile with varying per-hour baseload drains at the correct rate."""
    now = datetime(2026, 5, 16, 12, tzinfo=UTC)
    status = _battery_status(soc=1.0, total_capacity_kwh=10.0)
    cfg = _battery_config(min_soc=0.10)

    # Build a profile where local hour 15 (Riga UTC+3 summer) draws 4 kW,
    # all other hours 0.5 kW. now is UTC 12 = Riga 15:00 → first hour at local 15.
    slots = tuple(
        BaseLoadSlot(
            hour=h,
            baseload_kw=4.0 if h == 15 else 0.5,
            sample_count=100, is_fallback=False,
        )
        for h in range(24)
    )
    profile = BaseLoadProfile(
        slots=slots, fallback_kw=0.5, overall_p10_kw=0.5, overall_median_kw=0.5,
        confidence=1.0, sample_count=2400, distinct_days=30, computed_at=now,
    )

    est = estimate_battery_runtime(status, cfg, profile, RIGA, now)
    # First hour drains at 4 kW (local 15:00) → 4 kWh in hour 1.
    # Remaining 5 kWh @ 0.5 kW = 10 hours → total runtime ≈ 11 hours.
    assert est.runtime_minutes == pytest.approx(11 * 60, abs=SIMULATION_STEP_MINUTES)
    assert est.avg_drain_kw_next_hour == pytest.approx(4.0)
