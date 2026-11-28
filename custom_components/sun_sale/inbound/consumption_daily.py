"""Per-day consumption-bucket finalisation + bootstrap backfill.

Each local day is rolled up exactly once — after the day has ended — into a
``ConsumptionDayRecord`` carrying 24 hour-bucket kWh values (time-weighted) of
the house drain and of the house load, and the per-hour share of the hour that
the derived samples cover.
The rolling window of records feeds ``pipeline.base_load.build_base_load_profile``
which derives the per-hour mean of both.

Pure Python — no Home Assistant imports.

Two entry points:

  - ``try_finalise_yesterday_consumption`` — called every cycle from the
    coordinator. Writes yesterday's record at most once, then trims.
  - ``backfill_from_derived_history`` — called once on coordinator startup
    when the consumption-daily store is empty (or sparse). Re-aggregates
    any complete local days already present in the rolling
    ``DerivedPowerHistory`` so the baseload profile bootstraps 1–2 days
    earlier than the cold-start path would allow.

A record's hour value is the mean **house drain**
(``inbound/observer/derived.house_drain_kw``: consumption plus inverter losses)
over the samples where the battery or the sun supplies the house, and the
**house load** (``derived.consumption_kw``, what the grid supplies when the
battery does not) over the same samples. Samples of a
grid trade and of an idle inverter with the house on the grid
(``derived.is_house_drain_sample``) are left out; the span they would hold is
uncovered, so an hour that is mostly such samples falls under the completeness
gate and does not count.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, date, datetime, timedelta
from datetime import tzinfo as TzInfo

from ..contract.const import CONSUMPTION_DAILY_WINDOW_DAYS
from ..contract.models import (
    ConsumptionDailyBuckets,
    ConsumptionDayRecord,
    DerivedPowerHistory,
    DerivedPowerSample,
)
from .observer.derived import consumption_kw, house_drain_kw, is_house_drain_sample
from .observer.engine import HeldMean, held_mean_over_window

_HOUR = timedelta(hours=1)


def _house_drain_or_none(s: DerivedPowerSample) -> float | None:
    """Return the sample's house drain in kW, or None when it is not a drain sample."""
    return house_drain_kw(s) if is_house_drain_sample(s) else None


def _house_load_or_none(s: DerivedPowerSample) -> float | None:
    """Return the sample's house load in kW, or None when it is not a drain sample."""
    return consumption_kw(s) if is_house_drain_sample(s) else None


def try_finalise_yesterday_consumption(
    derived_history: DerivedPowerHistory,
    existing: ConsumptionDailyBuckets,
    local_tz: TzInfo,
    now: datetime,
    window_days: int = CONSUMPTION_DAILY_WINDOW_DAYS,
) -> ConsumptionDailyBuckets:
    """Append yesterday's hour-bucket rollup; trim records past the window.

    Idempotent per local date: if a record already exists for yesterday,
    only trimming runs. Returns the input ``existing`` object unchanged
    when nothing was added and nothing was trimmed.

    Args:
        derived_history: Rolling derived-power samples persisted by the
            coordinator.
        existing: Current rolling consumption-daily history.
        local_tz: Local timezone defining the day boundary.
        now: Cycle timestamp (UTC).
        window_days: Maximum records to retain after trimming.

    Returns:
        Updated ``ConsumptionDailyBuckets`` with at most one new record
        (yesterday) and old records trimmed.
    """
    yesterday_local = (now.astimezone(local_tz) - timedelta(days=1)).date()
    return try_finalise_dates(
        derived_history=derived_history,
        existing=existing,
        local_tz=local_tz,
        now=now,
        target_dates=(yesterday_local,),
        window_days=window_days,
    )


def backfill_from_derived_history(
    derived_history: DerivedPowerHistory,
    existing: ConsumptionDailyBuckets,
    local_tz: TzInfo,
    now: datetime,
    window_days: int = CONSUMPTION_DAILY_WINDOW_DAYS,
) -> ConsumptionDailyBuckets:
    """Seed the consumption-daily store from any complete local days in derived history.

    Identifies the distinct local dates spanned by derived samples and
    finalises every date strictly older than today (today is still in
    progress and is left for the regular per-cycle hook). Idempotent —
    records already present are skipped. Safe to invoke on every restart.

    Args:
        derived_history: Rolling derived-power samples persisted by the
            coordinator. Typically holds ~2 days at the standard retention.
        existing: Current rolling consumption-daily history.
        local_tz: Local timezone defining the day boundary.
        now: Coordinator-startup timestamp (UTC).
        window_days: Maximum records to retain after trimming.

    Returns:
        Updated ``ConsumptionDailyBuckets`` seeded with backfilled records.
    """
    if not derived_history.samples:
        return _trim(existing, now=now, local_tz=local_tz, window_days=window_days)

    today_local = now.astimezone(local_tz).date()
    candidate_dates = {
        s.timestamp.astimezone(local_tz).date()
        for s in derived_history.samples
    }
    targets = sorted(d for d in candidate_dates if d < today_local)
    return try_finalise_dates(
        derived_history=derived_history,
        existing=existing,
        local_tz=local_tz,
        now=now,
        target_dates=targets,
        window_days=window_days,
    )


def try_finalise_dates(
    derived_history: DerivedPowerHistory,
    existing: ConsumptionDailyBuckets,
    local_tz: TzInfo,
    now: datetime,
    target_dates: Iterable[date],
    window_days: int = CONSUMPTION_DAILY_WINDOW_DAYS,
) -> ConsumptionDailyBuckets:
    """Finalise each target local date (idempotent) and trim to the window.

    Iterates ``target_dates`` in input order; for each date with no
    existing record, aggregates the derived samples falling on that local
    date and appends a new ``ConsumptionDayRecord``. Dates with no samples
    produce no record (they cannot be backfilled later either — the
    derived history retention is short).

    Args:
        derived_history: Rolling derived-power samples.
        existing: Current consumption-daily history.
        local_tz: Local timezone.
        now: Cycle timestamp (UTC) — used as ``finalised_at`` on new records.
        target_dates: Local dates to consider for finalisation.
        window_days: Maximum records to retain after trimming.

    Returns:
        Updated ``ConsumptionDailyBuckets``.
    """
    existing_dates = {r.local_date for r in existing.records}
    new_records: list[ConsumptionDayRecord] = list(existing.records)
    added = False

    for d in target_dates:
        if d in existing_dates:
            continue
        record = _aggregate_day_from_derived(
            samples=derived_history.samples,
            target_date_local=d,
            local_tz=local_tz,
            finalised_at=now,
        )
        if record is None:
            continue
        new_records.append(record)
        existing_dates.add(d)
        added = True

    if not added:
        return _trim(
            existing, now=now, local_tz=local_tz, window_days=window_days,
        )

    new_records.sort(key=lambda r: r.local_date)
    return _trim(
        ConsumptionDailyBuckets(records=tuple(new_records)),
        now=now,
        local_tz=local_tz,
        window_days=window_days,
    )


def _aggregate_day_from_derived(
    samples: Sequence[DerivedPowerSample],
    target_date_local: date,
    local_tz: TzInfo,
    finalised_at: datetime,
) -> ConsumptionDayRecord | None:
    """Bucket derived samples by local hour for one local date.

    The stream is change-only (the recorder writes a row when a value moves), so
    each sample holds its house drain (and house load) until the next one, exactly as in the
    observed-series engine: an hour's kWh is the time-weighted mean power times
    one hour, and its completeness is the share of the hour the held samples
    cover. A mean over the rows would let a burst of changes outweigh a value
    that stayed put. A sample that is not a house-drain sample holds nothing:
    its span is uncovered.

    Returns ``None`` when no sample falls on ``target_date_local`` — the
    caller will not append a record in that case so the rolling window
    stays an accurate count of finalised days.

    Args:
        samples: Derived-power samples (any order).
        target_date_local: Local date to aggregate.
        local_tz: Local timezone for date / hour dispatch.
        finalised_at: UTC timestamp stored on the returned record.

    Returns:
        ConsumptionDayRecord, or None when no relevant samples exist.
    """
    ordered = sorted(samples, key=lambda s: s.timestamp)
    stamps = [s.timestamp for s in ordered]
    windows_by_hour: dict[int, set[datetime]] = {}
    for s in ordered:
        local_t = s.timestamp.astimezone(local_tz)
        if local_t.date() != target_date_local:
            continue
        hour_start = local_t.replace(minute=0, second=0, microsecond=0).astimezone(UTC)
        windows_by_hour.setdefault(local_t.hour, set()).add(hour_start)

    if not windows_by_hour:
        return None

    hour_kwh: list[float] = []
    hour_load_kwh: list[float] = []
    hour_completeness: list[float] = []
    for h in range(24):
        hour_starts = sorted(windows_by_hour.get(h, ()))
        drain_windows = _held_windows(ordered, stamps, _house_drain_or_none, hour_starts)
        load_windows = _held_windows(ordered, stamps, _house_load_or_none, hour_starts)
        # Both extractors leave out the same samples, so the covered span is the same.
        covered_s = sum(w.covered_s for w in drain_windows)
        if covered_s <= 0.0:
            hour_kwh.append(0.0)
            hour_load_kwh.append(0.0)
            hour_completeness.append(0.0)
            continue
        hour_kwh.append(round(_cover_weighted_mean_kw(drain_windows), 6))
        hour_load_kwh.append(round(_cover_weighted_mean_kw(load_windows), 6))
        hour_completeness.append(round(min(1.0, covered_s / _HOUR.total_seconds()), 4))

    return ConsumptionDayRecord(
        local_date=target_date_local,
        hour_kwh=tuple(hour_kwh),
        hour_load_kwh=tuple(hour_load_kwh),
        hour_completeness=tuple(hour_completeness),
        finalised_at=finalised_at,
    )


def _held_windows(
    ordered: Sequence[DerivedPowerSample],
    stamps: Sequence[datetime],
    extract: Callable[[DerivedPowerSample], float | None],
    hour_starts: Iterable[datetime],
) -> list[HeldMean]:
    """Return the held mean of each local-hour window that has a covered span.

    Args:
        ordered: All derived samples, sorted by timestamp.
        stamps: ``ordered``'s timestamps, in the same order.
        extract: Sample → kW, or None for a sample that holds nothing.
        hour_starts: UTC start of each one-hour window (a repeated local hour
            has two).

    Returns:
        The windows that have a mean.
    """
    return [
        held
        for hour_start in hour_starts
        if (held := held_mean_over_window(
            ordered, stamps, extract,
            window_start=hour_start, window_end=hour_start + _HOUR,
            carry_limit=_HOUR,
        )) is not None
    ]


def _cover_weighted_mean_kw(windows: Sequence[HeldMean]) -> float:
    """Return the mean kW of held windows, each weighted by the span it covers.

    A repeated local hour (clocks going back) has two windows.

    Args:
        windows: Held means with a positive total covered span.

    Returns:
        The cover-weighted mean power in kW.
    """
    covered_s = sum(w.covered_s for w in windows)
    return sum(w.mean_kw * w.covered_s for w in windows) / covered_s


def _trim(
    buckets: ConsumptionDailyBuckets,
    now: datetime,
    local_tz: TzInfo,
    window_days: int,
) -> ConsumptionDailyBuckets:
    """Drop records whose local_date lies outside the rolling window.

    Args:
        buckets: Current rolling history.
        now: Cycle timestamp (UTC).
        local_tz: Local timezone.
        window_days: Window length in days; only records with
            ``local_date > (today_local - window_days)`` are retained.

    Returns:
        Trimmed history. Returns the input when nothing changed.
    """
    if not buckets.records:
        return buckets
    today_local = now.astimezone(local_tz).date()
    cutoff = today_local - timedelta(days=window_days)
    kept = tuple(r for r in buckets.records if r.local_date > cutoff)
    if len(kept) == len(buckets.records):
        return buckets
    return ConsumptionDailyBuckets(records=kept)
