"""Per-day consumption-bucket finalisation + bootstrap backfill.

Each local day is rolled up exactly once — after the day has ended — into a
``ConsumptionDayRecord`` carrying 24 hour-bucket kWh values (time-weighted) and
the per-hour share of the hour that the derived samples cover.
The rolling window of records feeds ``pipeline.base_load.build_base_load_profile``
which derives the per-hour P15 floor.

Pure Python — no Home Assistant imports.

Two entry points:

  - ``try_finalise_yesterday_consumption`` — called every cycle from the
    coordinator. Writes yesterday's record at most once, then trims.
  - ``backfill_from_derived_history`` — called once on coordinator startup
    when the consumption-daily store is empty (or sparse). Re-aggregates
    any complete local days already present in the rolling
    ``DerivedPowerHistory`` so the baseload profile bootstraps 1–2 days
    earlier than the cold-start path would allow.

Aggregation matches ``inbound/observer/derived.consumption_kw``:
``consumption_kw = max(0, backup + ac_port_signed + grid_net_signed)``.
"""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime, timedelta
from datetime import tzinfo as TzInfo

from ..contract.const import CONSUMPTION_DAILY_WINDOW_DAYS
from ..contract.models import (
    ConsumptionDailyBuckets,
    ConsumptionDayRecord,
    DerivedPowerHistory,
    DerivedPowerSample,
)
from .observer.derived import consumption_kw
from .observer.engine import held_mean_over_window

_HOUR = timedelta(hours=1)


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
    each sample holds its consumption_kw until the next one, exactly as in the
    observed-series engine: an hour's kWh is the time-weighted mean power times
    one hour, and its completeness is the share of the hour the held samples
    cover. A mean over the rows would let a burst of changes outweigh a value
    that stayed put.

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
    hour_completeness: list[float] = []
    for h in range(24):
        held_windows = [
            held
            for hour_start in sorted(windows_by_hour.get(h, ()))
            if (held := held_mean_over_window(
                ordered, stamps, consumption_kw,
                window_start=hour_start, window_end=hour_start + _HOUR,
                carry_limit=_HOUR,
            )) is not None
        ]
        covered_s = sum(w.covered_s for w in held_windows)
        if covered_s <= 0.0:
            hour_kwh.append(0.0)
            hour_completeness.append(0.0)
            continue
        # A repeated local hour (clocks going back) has two windows: weight by cover.
        mean_kw = sum(w.mean_kw * w.covered_s for w in held_windows) / covered_s
        hour_kwh.append(round(mean_kw, 6))
        hour_completeness.append(round(min(1.0, covered_s / _HOUR.total_seconds()), 4))

    return ConsumptionDayRecord(
        local_date=target_date_local,
        hour_kwh=tuple(hour_kwh),
        hour_completeness=tuple(hour_completeness),
        finalised_at=finalised_at,
    )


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
