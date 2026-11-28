"""Tests for inbound/consumption_daily.py — pure Python, no HA required."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.sun_sale.contract.const import (
    CONSUMPTION_DAILY_MIN_HOUR_COMPLETENESS,
)
from custom_components.sun_sale.contract.models import (
    ConsumptionDailyBuckets,
    ConsumptionDayRecord,
    DerivedPowerHistory,
    DerivedPowerSample,
)
from custom_components.sun_sale.inbound.consumption_daily import (
    backfill_from_derived_history,
    try_finalise_dates,
    try_finalise_yesterday_consumption,
)

UTC = UTC
RIGA = ZoneInfo("Europe/Riga")


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------

def _sample(
    ts: datetime,
    ac_port: float = 0.0,
    backup: float = 0.0,
    grid_net: float = 0.0,
    solar: float = 0.0,
    battery: float = 0.0,
) -> DerivedPowerSample:
    """Build a DerivedPowerSample with named kW components, as given."""
    return DerivedPowerSample(
        timestamp=ts,
        ac_port_kw_signed=ac_port,
        backup_kw=backup,
        grid_net_kw_signed=grid_net,
        solar_kw=solar,
        battery_kw_signed=battery,
    )


def _supplied(ts: datetime, consumption_kw: float, losses_kw: float = 0.0) -> DerivedPowerSample:
    """Build a sample of the battery supplying the house: no sun, no grid.

    The house takes ``consumption_kw`` through the AC port and the battery gives
    that plus the inverter's ``losses_kw``, so the house drain is their sum.
    """
    return _sample(
        ts, ac_port=consumption_kw, battery=-(consumption_kw + losses_kw),
    )


def _samples_on_local_day(
    local_d: date,
    *,
    consumption_kw_fn,
    samples_per_hour: int = 12,   # one per 5-minute coordinator cycle
    local_tz=RIGA,
) -> list[DerivedPowerSample]:
    """Generate samples evenly spaced across one local date.

    ``consumption_kw_fn(local_hour, idx_in_hour) → kW`` decides the house
    drain (the battery supplying it, no losses). The result spans ``samples_per_hour`` samples per local
    hour, with timestamps at integer-minute boundaries.
    """
    out = []
    step_minutes = 60 // samples_per_hour
    local_midnight = datetime(local_d.year, local_d.month, local_d.day, tzinfo=local_tz)
    for h in range(24):
        for i in range(samples_per_hour):
            ts_local = local_midnight + timedelta(hours=h, minutes=i * step_minutes)
            out.append(_supplied(
                ts_local.astimezone(UTC), consumption_kw_fn(h, i),
            ))
    return out


# ---------------------------------------------------------------------------
# try_finalise_yesterday_consumption
# ---------------------------------------------------------------------------

def test_finalise_writes_yesterday_record():
    """A full day of derived samples produces one ConsumptionDayRecord at full coverage."""
    yesterday_local = date(2026, 5, 15)
    now = datetime(2026, 5, 16, 10, tzinfo=UTC)
    samples = _samples_on_local_day(
        yesterday_local, consumption_kw_fn=lambda h, i: 0.3,
    )
    history = DerivedPowerHistory(samples=tuple(samples))

    updated = try_finalise_yesterday_consumption(
        derived_history=history,
        existing=ConsumptionDailyBuckets(records=()),
        local_tz=RIGA,
        now=now,
    )

    assert len(updated.records) == 1
    record = updated.records[0]
    assert record.local_date == yesterday_local
    assert all(v == pytest.approx(0.3) for v in record.hour_kwh)
    assert all(c == pytest.approx(1.0) for c in record.hour_completeness)
    assert record.finalised_at == now


def test_finalise_hour_value_of_battery_supplied_house_is_consumption_plus_losses():
    """House 0.1 kW + inverter losses 0.08 kW, battery supplying: every hour reads 0.18 kWh."""
    yesterday_local = date(2026, 5, 15)
    samples = [
        _supplied(s.timestamp, 0.1, 0.08)
        for s in _samples_on_local_day(yesterday_local, consumption_kw_fn=lambda h, i: 0.0)
    ]

    updated = try_finalise_yesterday_consumption(
        derived_history=DerivedPowerHistory(samples=tuple(samples)),
        existing=ConsumptionDailyBuckets(records=()),
        local_tz=RIGA,
        now=datetime(2026, 5, 16, 10, tzinfo=UTC),
    )

    record = updated.records[0]
    assert all(v == pytest.approx(0.18) for v in record.hour_kwh)
    assert all(c == pytest.approx(1.0) for c in record.hour_completeness)


def test_finalise_hour_load_of_battery_supplied_house_is_consumption_alone():
    """House 0.1 kW + inverter losses 0.08 kW: every hour reads drain 0.18 and load 0.10."""
    yesterday_local = date(2026, 5, 15)
    samples = [
        _supplied(s.timestamp, 0.1, 0.08)
        for s in _samples_on_local_day(yesterday_local, consumption_kw_fn=lambda h, i: 0.0)
    ]

    updated = try_finalise_yesterday_consumption(
        derived_history=DerivedPowerHistory(samples=tuple(samples)),
        existing=ConsumptionDailyBuckets(records=()),
        local_tz=RIGA,
        now=datetime(2026, 5, 16, 10, tzinfo=UTC),
    )

    record = updated.records[0]
    assert all(v == pytest.approx(0.18) for v in record.hour_kwh)
    assert all(v == pytest.approx(0.10) for v in record.hour_load_kwh)


def test_finalise_hour_load_leaves_out_the_same_samples_as_the_drain():
    """Half an hour supplied by the battery, half a grid charge: both means and the cover agree."""
    # 12:00-12:30 supplied (house 0.2 kW, losses 0.1 kW); 12:30-13:00 a 3 kW grid charge,
    # which is a trade and holds nothing.
    samples = [
        _supplied(datetime(2026, 5, 15, 12, 0, tzinfo=RIGA).astimezone(UTC), 0.2, 0.1),
        _sample(
            datetime(2026, 5, 15, 12, 30, tzinfo=RIGA).astimezone(UTC),
            battery=3.0, grid_net=3.2, ac_port=0.0,
        ),
    ]

    updated = try_finalise_dates(
        derived_history=DerivedPowerHistory(samples=tuple(samples)),
        existing=ConsumptionDailyBuckets(records=()),
        local_tz=RIGA,
        now=datetime(2026, 5, 16, 10, tzinfo=UTC),
        target_dates=[date(2026, 5, 15)],
    )

    record = updated.records[0]
    assert record.hour_kwh[12] == pytest.approx(0.3)
    assert record.hour_load_kwh[12] == pytest.approx(0.2)
    assert record.hour_completeness[12] == pytest.approx(0.5, rel=1e-3)


def test_finalise_is_idempotent():
    """A second call on the same cycle returns the same store object."""
    yesterday_local = date(2026, 5, 15)
    now = datetime(2026, 5, 16, 10, tzinfo=UTC)
    samples = _samples_on_local_day(
        yesterday_local, consumption_kw_fn=lambda h, i: 0.4,
    )
    history = DerivedPowerHistory(samples=tuple(samples))

    once = try_finalise_yesterday_consumption(
        derived_history=history,
        existing=ConsumptionDailyBuckets(records=()),
        local_tz=RIGA,
        now=now,
    )
    twice = try_finalise_yesterday_consumption(
        derived_history=history, existing=once, local_tz=RIGA, now=now,
    )

    assert twice is once


def test_finalise_skips_when_no_samples_for_yesterday():
    """No samples in yesterday's local window → no record appended."""
    now = datetime(2026, 5, 16, 10, tzinfo=UTC)
    # All samples land in today's local date.
    today_local = date(2026, 5, 16)
    samples = _samples_on_local_day(
        today_local, consumption_kw_fn=lambda h, i: 0.5,
    )
    history = DerivedPowerHistory(samples=tuple(samples))

    updated = try_finalise_yesterday_consumption(
        derived_history=history,
        existing=ConsumptionDailyBuckets(records=()),
        local_tz=RIGA,
        now=now,
    )

    assert updated.records == ()


def test_finalise_hour_value_is_consumption_plus_losses():
    """Per-sample house drain = consumption + inverter losses, split over the sign axes."""
    now = datetime(2026, 5, 16, 10, tzinfo=UTC)
    # One sample at local 12:30 splits the load across the three sign axes:
    # consumption 0.1 + 0.2 + 0.5 = 0.8 kW; losses 0 - (-0.4) - 0.2 - 0.1 = 0.1 kW.
    local_half_past_noon = datetime(2026, 5, 15, 12, 30, tzinfo=RIGA).astimezone(UTC)
    samples = [
        _sample(ts=local_half_past_noon, ac_port=0.2, backup=0.1, grid_net=0.5, battery=-0.4),
    ]
    history = DerivedPowerHistory(samples=tuple(samples))

    updated = try_finalise_yesterday_consumption(
        derived_history=history,
        existing=ConsumptionDailyBuckets(records=()),
        local_tz=RIGA,
        now=now,
    )

    record = updated.records[0]
    # Only the noon hour has a sample.
    assert record.hour_kwh[12] == pytest.approx(0.9)
    # The sample is held from 12:30 to the end of the hour: half the hour is covered.
    assert record.hour_completeness[12] == pytest.approx(0.5, rel=1e-3)
    # Every other hour is empty.
    for h in range(24):
        if h == 12:
            continue
        assert record.hour_kwh[h] == 0.0
        assert record.hour_completeness[h] == 0.0


def _finalised_hour(samples, hour: int, local_day: date = date(2026, 5, 15)):
    """Finalise ``local_day`` from ``samples`` and return ``(kwh, completeness)`` of one hour."""
    updated = try_finalise_dates(
        derived_history=DerivedPowerHistory(samples=tuple(samples)),
        existing=ConsumptionDailyBuckets(records=()),
        local_tz=RIGA,
        now=datetime(2026, 5, 16, 10, tzinfo=UTC),
        target_dates=[local_day],
    )
    record = updated.records[0]
    return record.hour_kwh[hour], record.hour_completeness[hour]


def _at(hour: int, minute: int, second: int = 0) -> datetime:
    """Return a UTC instant for a local time on 2026-05-15 (Riga); seconds may exceed 59."""
    local = datetime(2026, 5, 15, hour, minute, tzinfo=RIGA) + timedelta(seconds=second)
    return local.astimezone(UTC)


def test_finalise_a_value_held_steady_counts_for_as_long_as_it_was_held():
    """Change-only rows: 0.3 kW held for 50 min, then a burst of 60 rows at 3 kW in 10 min.

    The hour's energy is 0.3 x 50/60 + 3 x 10/60 = 0.75 kWh; a mean over the
    rows would read 2.96 kWh, because the burst outnumbers the steady stretch.
    """
    samples = [_supplied(_at(12, 0), 0.3)]
    samples += [_supplied(_at(12, 50, 10 * i), 3.0) for i in range(60)]

    kwh, completeness = _finalised_hour(samples, 12)

    assert kwh == pytest.approx(0.75, abs=1e-4)
    assert completeness == pytest.approx(1.0)


def test_finalise_does_not_depend_on_the_order_of_the_samples():
    """Samples arrive in any order; the aggregate is the same."""
    samples = [_supplied(_at(12, 0), 0.3)]
    samples += [_supplied(_at(12, 50, 10 * i), 3.0) for i in range(60)]

    forward = _finalised_hour(samples, 12)
    backward = _finalised_hour(list(reversed(samples)), 12)

    assert backward == pytest.approx(forward)


def test_finalise_the_last_sample_of_the_previous_hour_holds_into_the_next():
    """A sample at 11:50 still holds at 12:00 until the first sample of the hour."""
    samples = [_supplied(_at(11, 50), 2.0), _supplied(_at(12, 30), 1.0)]

    kwh, completeness = _finalised_hour(samples, 12)

    # 2 kW for 30 min, then 1 kW for 30 min.
    assert kwh == pytest.approx(1.5)
    assert completeness == pytest.approx(1.0)


def test_finalise_a_sample_too_old_to_hold_into_the_hour_is_not_carried_in():
    """After an outage longer than an hour the stale value does not fill the next hour."""
    samples = [_supplied(_at(9, 0), 5.0), _supplied(_at(12, 30), 1.0)]

    kwh, completeness = _finalised_hour(samples, 12)

    # Only 12:30 -> 13:00 is covered, and only by the 1 kW sample.
    assert kwh == pytest.approx(1.0)
    assert completeness == pytest.approx(0.5)


def test_finalise_completeness_is_covered_time_not_sample_count():
    """Few change-only rows that cover the whole hour are a complete hour."""
    samples = [_supplied(_at(12, 0), 0.4), _supplied(_at(12, 20), 0.4)]

    _, completeness = _finalised_hour(samples, 12)

    assert completeness == pytest.approx(1.0)


def test_finalise_clamps_negative_consumption_and_losses_to_zero():
    """A sample with net negative terms (cross-cycle sensor mismatch) yields 0 kW."""
    now = datetime(2026, 5, 16, 10, tzinfo=UTC)
    local_noon = datetime(2026, 5, 15, 12, tzinfo=RIGA).astimezone(UTC)
    samples = [
        # consumption -1.0 - 0.5 -> 0; losses 0 - 2.0 + 1.0 -> 0.
        _sample(ts=local_noon, ac_port=-1.0, backup=0.0, grid_net=-0.5, battery=2.0),
    ]
    history = DerivedPowerHistory(samples=tuple(samples))

    updated = try_finalise_yesterday_consumption(
        derived_history=history,
        existing=ConsumptionDailyBuckets(records=()),
        local_tz=RIGA,
        now=now,
    )

    assert updated.records[0].hour_kwh[12] == 0.0


@pytest.mark.parametrize(
    "left_out",
    [
        pytest.param({"battery": 5.0, "grid_net": 5.0}, id="grid_charge"),
        pytest.param({"battery": -5.0, "grid_net": -5.0}, id="sale_to_grid"),
        pytest.param({"battery": 0.0, "grid_net": 0.2}, id="inverter_idle_house_on_grid"),
    ],
)
def test_finalise_left_out_sample_leaves_its_span_uncovered_not_held_over(left_out):
    """Battery supplying 0.2 kW at 12:00, a left-out sample at 12:30: half the hour counts, at 0.2 kW."""
    samples = [_supplied(_at(12, 0), 0.2), _sample(_at(12, 30), **left_out)]

    kwh, completeness = _finalised_hour(samples, 12)

    assert kwh == pytest.approx(0.2)
    assert completeness == pytest.approx(0.5)


def test_finalise_hour_of_grid_trade_does_not_qualify_for_the_profile():
    """A 30-minute grid charge leaves cover 0.5, under the completeness gate."""
    samples = [_supplied(_at(12, 0), 0.2), _sample(_at(12, 30), battery=5.0, grid_net=5.0)]

    _, completeness = _finalised_hour(samples, 12)

    assert completeness < CONSUMPTION_DAILY_MIN_HOUR_COMPLETENESS


def test_finalise_pv_charge_with_small_house_import_is_kept():
    """Solar charging the battery while the house draws 0.1 kW from the grid is not a trade."""
    # consumption 0.9 + 0.1 = 1.0 kW; losses 3.0 - 2.0 - 0.9 = 0.1 kW.
    samples = [_sample(_at(12, 0), solar=3.0, battery=2.0, ac_port=0.9, grid_net=0.1)]

    kwh, completeness = _finalised_hour(samples, 12)

    assert kwh == pytest.approx(1.1)
    assert completeness == pytest.approx(1.0)


def test_finalise_trims_to_window():
    """Records outside ``window_days`` get dropped on the next finalise."""
    yesterday_local = date(2026, 5, 15)
    now = datetime(2026, 5, 16, 10, tzinfo=UTC)
    old_record = ConsumptionDayRecord(
        local_date=date(2026, 3, 1),
        hour_kwh=tuple([0.1] * 24),
        hour_load_kwh=tuple([0.1] * 24),
        hour_completeness=tuple([1.0] * 24),
        finalised_at=datetime(2026, 3, 2, tzinfo=UTC),
    )
    samples = _samples_on_local_day(
        yesterday_local, consumption_kw_fn=lambda h, i: 0.2,
    )
    history = DerivedPowerHistory(samples=tuple(samples))

    updated = try_finalise_yesterday_consumption(
        derived_history=history,
        existing=ConsumptionDailyBuckets(records=(old_record,)),
        local_tz=RIGA,
        now=now,
        window_days=30,
    )

    assert old_record not in updated.records
    assert len(updated.records) == 1
    assert updated.records[0].local_date == yesterday_local


# ---------------------------------------------------------------------------
# backfill_from_derived_history
# ---------------------------------------------------------------------------

def test_backfill_seeds_complete_local_days():
    """Backfill produces records for every complete past local day in derived history."""
    now = datetime(2026, 5, 16, 14, tzinfo=UTC)
    # Two complete past days plus partial today.
    samples = (
        _samples_on_local_day(date(2026, 5, 14), consumption_kw_fn=lambda h, i: 0.3)
        + _samples_on_local_day(date(2026, 5, 15), consumption_kw_fn=lambda h, i: 0.4)
        + _samples_on_local_day(date(2026, 5, 16), consumption_kw_fn=lambda h, i: 0.5)
    )
    history = DerivedPowerHistory(samples=tuple(samples))

    updated = backfill_from_derived_history(
        derived_history=history,
        existing=ConsumptionDailyBuckets(records=()),
        local_tz=RIGA,
        now=now,
    )

    dates = sorted(r.local_date for r in updated.records)
    assert dates == [date(2026, 5, 14), date(2026, 5, 15)]
    # Today (2026-05-16) is NOT backfilled.
    assert all(r.local_date < date(2026, 5, 16) for r in updated.records)


def test_backfill_is_idempotent_with_existing_records():
    """Backfill doesn't overwrite or duplicate already-finalised dates."""
    now = datetime(2026, 5, 16, 14, tzinfo=UTC)
    existing_record = ConsumptionDayRecord(
        local_date=date(2026, 5, 14),
        hour_kwh=tuple([0.999] * 24),    # sentinel — must not be overwritten
        hour_load_kwh=tuple([0.999] * 24),
        hour_completeness=tuple([1.0] * 24),
        finalised_at=datetime(2026, 5, 15, tzinfo=UTC),
    )
    samples = _samples_on_local_day(
        date(2026, 5, 14), consumption_kw_fn=lambda h, i: 0.3,
    )
    history = DerivedPowerHistory(samples=tuple(samples))

    updated = backfill_from_derived_history(
        derived_history=history,
        existing=ConsumptionDailyBuckets(records=(existing_record,)),
        local_tz=RIGA,
        now=now,
    )

    assert len(updated.records) == 1
    assert updated.records[0] is existing_record


def test_backfill_with_empty_history():
    """No samples → no records; trimming runs but nothing to drop."""
    now = datetime(2026, 5, 16, 14, tzinfo=UTC)
    updated = backfill_from_derived_history(
        derived_history=DerivedPowerHistory(samples=()),
        existing=ConsumptionDailyBuckets(records=()),
        local_tz=RIGA,
        now=now,
    )
    assert updated.records == ()


# ---------------------------------------------------------------------------
# try_finalise_dates — explicit target dates
# ---------------------------------------------------------------------------

def test_finalise_dates_orders_output_by_local_date():
    """Mixed-order targets produce records sorted by local_date."""
    now = datetime(2026, 5, 16, 14, tzinfo=UTC)
    samples = (
        _samples_on_local_day(date(2026, 5, 12), consumption_kw_fn=lambda h, i: 0.2)
        + _samples_on_local_day(date(2026, 5, 14), consumption_kw_fn=lambda h, i: 0.3)
    )
    history = DerivedPowerHistory(samples=tuple(samples))

    updated = try_finalise_dates(
        derived_history=history,
        existing=ConsumptionDailyBuckets(records=()),
        local_tz=RIGA,
        now=now,
        target_dates=[date(2026, 5, 14), date(2026, 5, 12)],
    )

    assert [r.local_date for r in updated.records] == [
        date(2026, 5, 12), date(2026, 5, 14),
    ]
