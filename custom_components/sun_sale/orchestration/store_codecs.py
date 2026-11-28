"""Declarative registry for the coordinator's singleton persistent stores.

The rolling *sample-history* stores are already captured declaratively in
:mod:`.history_stores` (:class:`HistoryStoreSpec`). This module gives the
remaining *singleton* stores — one value per store, not a rolling sample list —
the same treatment: each store's serialise/deserialise codec pair, plus an
optional empty-value factory, lives in one :class:`SingletonStoreSpec` table
entry instead of a hand-written function pair and a per-store setup block in
``coordinator.py``.

Deliberately excluded: the capacity store. Its deserialiser closes over runtime
config (``round_trip_efficiency``, ``nominal_capacity_kwh``) and carries the
schema-purge logic in :meth:`CapacityEstimator.from_dict`, so it stays a bespoke
declaration in the coordinator's ``async_setup``.

On-disk compatibility is load-bearing: the storage keys, ``STORAGE_VERSION``,
and every payload shape here are byte-identical to the codecs they replaced.
``tests/test_store_roundtrip.py`` pins that with golden payloads.
"""
from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from ..contract.const import (
    STORAGE_KEY_BAKED_OBSERVED,
    STORAGE_KEY_BUY_AVERAGE,
    STORAGE_KEY_BUY_ORDER,
    STORAGE_KEY_CONSUMPTION_DAILY,
    STORAGE_KEY_COUNTER_SNAPSHOT,
    STORAGE_KEY_MODE_HISTORY,
    STORAGE_KEY_MONTHLY_BILL,
    STORAGE_KEY_PRICE_CURVE_HISTORY,
    STORAGE_KEY_PRICE_HISTORY,
    STORAGE_KEY_SELL_AVERAGE,
    STORAGE_KEY_YESTERDAY,
)
from ..contract.models import (
    BakedDayRecord,
    BakedObservedHistory,
    BuyOrder,
    ConsumptionDailyBuckets,
    ConsumptionDayRecord,
    CounterSnapshotHistory,
    CounterSnapshotRecord,
    DailyPeak,
    DayClass,
    DayFeatureVintage,
    InverterModeChange,
    InverterModeHistory,
    MonthlyBillState,
    OnlineShapeState,
    PredictedDay,
    PriceCurveHistory,
    PriceDayRecord,
    PriceEntry,
    PriceErrorPoint,
    RunningBuyAverage,
    RunningSellAverage,
    SlotKwh,
    SolarEntry,
    StorageMode,
)
from ..pipeline import online_shape
from .persistent_store import decode_rows

# ---------------------------------------------------------------------------
# Spec type + registry
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SingletonStoreSpec:
    """Declarative spec for one non-history persistent store.

    Attributes:
        storage_key: Domain-global base storage key; the coordinator applies
            :func:`entry_storage_key` to namespace it per config entry.
        serialize: Convert the stored value to a JSON-serialisable dict.
        deserialize: Reconstruct the stored value from a payload dict.
        default: Factory for the empty value used when the store holds nothing
            yet (fresh install / first cycle). ``None`` when the read sites
            treat an absent value as meaningful (e.g. the monthly-bill ledger).
    """

    storage_key: str
    serialize: Callable[[Any], dict]
    deserialize: Callable[[dict], Any]
    default: Callable[[], Any] | None = field(default=None)


# ---------------------------------------------------------------------------
# Yesterday/today two-bucket state
# ---------------------------------------------------------------------------

@dataclass
class YesterdayBuckets:
    """In-memory state for the two-bucket yesterday/today price + solar store."""

    yesterday_date: str | None = None
    yesterday_nordpool: list[PriceEntry] = field(default_factory=list)
    yesterday_solar: list[SolarEntry] = field(default_factory=list)
    today_date: str | None = None
    today_nordpool: list[PriceEntry] = field(default_factory=list)
    today_solar: list[SolarEntry] = field(default_factory=list)


def _parse_nordpool_entries(payload: dict) -> list[PriceEntry]:
    """Deserialise a list of price entries from a stored payload dict."""
    return decode_rows(
        payload.get("nordpool"),
        lambda e: PriceEntry(
            start=datetime.fromisoformat(e["start"]),
            end=datetime.fromisoformat(e["end"]),
            price_eur_kwh=e["price"],
        ),
        "stored price",
    )


def _parse_solar_entries(payload: dict) -> list[SolarEntry]:
    """Deserialise a list of solar entries from a stored payload dict."""
    return decode_rows(
        payload.get("solar"),
        lambda e: SolarEntry(
            start=datetime.fromisoformat(e["start"]),
            end=datetime.fromisoformat(e["end"]),
            expected_kwh=e["kwh"],
            source=e["source"],
        ),
        "stored solar",
    )


def _serialize_yesterday(buckets: YesterdayBuckets) -> dict:
    """Serialise yesterday buckets to the two-bucket storage layout."""
    def _ser_nordpool(xs: list[PriceEntry]) -> list[dict]:
        """Serialise a list of Nordpool price entries to dicts."""
        return [{"start": e.start.isoformat(), "end": e.end.isoformat(), "price": e.price_eur_kwh} for e in xs]

    def _ser_solar(xs: list[SolarEntry]) -> list[dict]:
        """Serialise a list of solar forecast entries to dicts."""
        return [
            {"start": e.start.isoformat(), "end": e.end.isoformat(), "kwh": e.expected_kwh, "source": e.source}
            for e in xs
        ]

    return {
        "yesterday": {
            "date":     buckets.yesterday_date,
            "nordpool": _ser_nordpool(buckets.yesterday_nordpool),
            "solar":    _ser_solar(buckets.yesterday_solar),
        },
        "today": {
            "date":     buckets.today_date,
            "nordpool": _ser_nordpool(buckets.today_nordpool),
            "solar":    _ser_solar(buckets.today_solar),
        },
    }


def _deserialize_yesterday(d: dict) -> YesterdayBuckets:
    """Deserialise yesterday buckets, handling the legacy single-bucket layout."""
    if "yesterday" in d or "today" in d:
        y = d.get("yesterday")
        t = d.get("today")
        y = y if isinstance(y, dict) else {}
        t = t if isinstance(t, dict) else {}
        return YesterdayBuckets(
            yesterday_date=y.get("date"),
            yesterday_nordpool=_parse_nordpool_entries(y),
            yesterday_solar=_parse_solar_entries(y),
            today_date=t.get("date"),
            today_nordpool=_parse_nordpool_entries(t),
            today_solar=_parse_solar_entries(t),
        )
    # Legacy single-bucket layout {"date","nordpool","solar"} — treat as yesterday.
    return YesterdayBuckets(
        yesterday_date=d.get("date"),
        yesterday_nordpool=_parse_nordpool_entries(d),
        yesterday_solar=_parse_solar_entries(d),
    )


def rotate_yesterday_buckets(
    buckets: YesterdayBuckets,
    today_str: str,
    today_nordpool: list[PriceEntry],
    today_solar: list[SolarEntry],
) -> YesterdayBuckets:
    """Apply day-rollover rotation and replace the today slice.

    On the first save of a new local day the previous today bucket becomes
    yesterday; within the same day only the today slice is overwritten.

    Args:
        buckets: Current bucket state.
        today_str: ISO date string for the current local day.
        today_nordpool: Today's price entries to store.
        today_solar: Today's solar entries to store.

    Returns:
        Updated YesterdayBuckets.
    """
    if buckets.today_date is not None and buckets.today_date != today_str:
        return YesterdayBuckets(
            yesterday_date=buckets.today_date,
            yesterday_nordpool=buckets.today_nordpool,
            yesterday_solar=buckets.today_solar,
            today_date=today_str,
            today_nordpool=today_nordpool,
            today_solar=today_solar,
        )
    return YesterdayBuckets(
        yesterday_date=buckets.yesterday_date,
        yesterday_nordpool=buckets.yesterday_nordpool,
        yesterday_solar=buckets.yesterday_solar,
        today_date=today_str,
        today_nordpool=today_nordpool,
        today_solar=today_solar,
    )


# ---------------------------------------------------------------------------
# Per-store serialisation codecs
# ---------------------------------------------------------------------------

# What a consumption-daily record's hour values measure: the house drain and the
# house load. A payload without this marker holds other values and is dropped on
# load; the startup backfill refills the days the derived history still covers.
CONSUMPTION_DAILY_BASIS = "house_load_drain"


def _serialize_consumption_daily(buckets: ConsumptionDailyBuckets) -> dict:
    """Serialise the rolling per-day hour-bucket house-drain and house-load history."""
    return {
        "basis": CONSUMPTION_DAILY_BASIS,
        "records": [
            {
                "date":  r.local_date.isoformat(),
                "kwh":   list(r.hour_kwh),
                "load":  list(r.hour_load_kwh),
                "cov":   list(r.hour_completeness),
                "at":    r.finalised_at.isoformat(),
            }
            for r in buckets.records
        ]
    }


def _deserialize_consumption_daily(d: dict) -> ConsumptionDailyBuckets:
    """Deserialise the rolling per-day hour-bucket house-drain and house-load history.

    A payload without the current ``basis`` marker holds different quantities
    and loads as empty buckets. Malformed records are skipped (and counted in a
    warning) so a single bad row cannot block startup. Records that don't carry
    a full 24-tuple for each of ``kwh``, ``load`` and ``cov`` are dropped — the
    builder requires fixed shape.
    """
    def decode(r: dict) -> ConsumptionDayRecord:
        """Decode one day record; a row without a full 24-tuple is rejected."""
        kwh = tuple(float(x) for x in r["kwh"])
        load = tuple(float(x) for x in r["load"])
        cov = tuple(float(x) for x in r["cov"])
        if len(kwh) != 24 or len(load) != 24 or len(cov) != 24:
            raise ValueError("a day record needs 24 hourly values")
        return ConsumptionDayRecord(
            local_date=date.fromisoformat(r["date"]),
            hour_kwh=kwh,
            hour_load_kwh=load,
            hour_completeness=cov,
            finalised_at=datetime.fromisoformat(r["at"]),
        )

    if CONSUMPTION_DAILY_BASIS != d.get("basis"):
        return ConsumptionDailyBuckets(records=())
    records = decode_rows(d.get("records"), decode, "consumption day")
    return ConsumptionDailyBuckets(records=tuple(records))


def _serialize_price_history(peaks: list[DailyPeak]) -> dict:
    """Serialise a list of daily peaks."""
    return {
        "peaks": [{"day": p.day.isoformat(), "peak": p.peak_eur_kwh, "class": p.day_class.value} for p in peaks]
    }


def _deserialize_price_history(d: dict) -> list[DailyPeak]:
    """Deserialise a list of daily peaks, skipping malformed entries."""
    return decode_rows(
        d.get("peaks"),
        lambda p: DailyPeak(
            day=date.fromisoformat(p["day"]),
            peak_eur_kwh=p["peak"],
            day_class=DayClass(p["class"]),
        ),
        "daily peak",
    )


def _serialize_price_curve_history(history: PriceCurveHistory) -> dict:
    """Serialise the rolling settled-day price curves.

    Keys are abbreviated because this store holds one record per day for well
    over a year; the payload is written on every rollover and the shorthand
    roughly halves it.
    """
    return {
        "records": [
            {
                "day": r.day.isoformat(),
                "wind": r.wind_speed_kmh,
                "temp": r.temperature_c,
                "cloud": r.cloud_coverage_pct,
                # Four decimals is a hundredth of a cent per kWh — below any
                # price the market quotes, and it keeps 24 floats a day cheap.
                "curve": ([round(v, 4) for v in r.curve] if r.curve else None),
                "pcurve": ([round(v, 4) for v in r.predicted_curve]
                           if r.predicted_curve else None),
            }
            for r in history.records
        ],
        "vintages": [
            {
                "day": v.day.isoformat(),
                "lead": v.lead_days,
                "wind": v.wind_speed_kmh,
                "temp": v.temperature_c,
                "cloud": v.cloud_coverage_pct,
            }
            for v in history.vintages
        ],
        "predictions": [
            {
                "day": p.day.isoformat(),
                "lead": p.lead_days,
                "curve": [round(v, 4) for v in p.curve],
            }
            for p in history.predictions
        ],
        # Banked on override, not at settlement, so it outlives the prediction
        # it came from and a restart cannot lose the day's measured error.
        "errors": [
            {
                "t": e.start.isoformat(),
                "f": round(e.forecast_eur_kwh, 4),
                "a": round(e.actual_eur_kwh, 4),
            }
            for e in history.errors
        ],
        "shape": _serialize_shape_state(history.shape_state),
    }


def _serialize_shape_state(state: OnlineShapeState | None) -> dict | None:
    """Serialise the online shape engine's learned state.

    Args:
        state: Learned state, or None when the engine has never run.

    Returns:
        A plain dict, or None. Positions are meaningful only against
        ``pipeline.online_shape``; a state whose shape no longer matches that
        module's effector table is discarded on read rather than migrated,
        because the engine relearns a usable state within weeks.
    """
    if state is None:
        return None
    return {
        "levels": [round(v, 6) for v in state.levels],
        "silhouettes": [[round(v, 6) for v in row] for row in state.silhouettes],
        "bucket_days": list(state.bucket_days),
        "weights": [[[round(v, 6) for v in knot] for knot in effector]
                    for effector in state.weights],
        "days_seen": state.days_seen,
        "rev": online_shape.STATE_REVISION,
    }


def _deserialize_shape_state(d: dict | None) -> OnlineShapeState | None:
    """Rebuild the online shape engine's state, or None when unusable."""
    if not isinstance(d, dict):
        return None
    # A state without the current revision was trained on a different input
    # meaning; None makes the next cycle replay it from the stored records.
    if d.get("rev") != online_shape.STATE_REVISION:
        return None
    try:
        state = OnlineShapeState(
            levels=tuple(float(v) for v in d["levels"]),
            silhouettes=tuple(tuple(float(v) for v in row) for row in d["silhouettes"]),
            bucket_days=tuple(int(v) for v in d["bucket_days"]),
            weights=tuple(
                tuple(tuple(float(v) for v in knot) for knot in effector)
                for effector in d["weights"]
            ),
            days_seen=int(d.get("days_seen", 0)),
        )
    except (KeyError, ValueError, TypeError):
        return None
    return state if online_shape.state_matches(state) else None


def _decode_price_day(r: dict) -> PriceDayRecord:
    """Decode one settled-day record."""
    return PriceDayRecord(
        day=date.fromisoformat(r["day"]),
        # Stored records may still carry keys of fields that no longer
        # exist (day class, peak and trough bands, mean, negative hours
        # and generation, solar total); they are never read.
        wind_speed_kmh=_opt_float(r.get("wind")),
        temperature_c=_opt_float(r.get("temp")),
        cloud_coverage_pct=_opt_float(r.get("cloud")),
        curve=_opt_curve(r.get("curve")),
        predicted_curve=_opt_curve(r.get("pcurve")),
    )


def _decode_vintage(v: dict) -> DayFeatureVintage:
    """Decode one frozen feature vintage."""
    return DayFeatureVintage(
        day=date.fromisoformat(v["day"]),
        lead_days=int(v.get("lead", 0)),
        wind_speed_kmh=_opt_float(v.get("wind")),
        temperature_c=_opt_float(v.get("temp")),
        cloud_coverage_pct=_opt_float(v.get("cloud")),
    )


def _decode_prediction(entry: dict) -> PredictedDay:
    """Decode one frozen prediction; a row without a usable curve is rejected."""
    curve = _opt_curve(entry.get("curve"))
    if curve is None:
        raise ValueError("a prediction needs a 24-hour curve")
    return PredictedDay(
        day=date.fromisoformat(entry["day"]),
        lead_days=int(entry.get("lead", 1)),
        curve=curve,
    )


def _decode_error_point(entry: dict) -> PriceErrorPoint:
    """Decode one banked forecast error."""
    forecast = float(entry["f"])
    actual = float(entry["a"])
    return PriceErrorPoint(
        start=datetime.fromisoformat(entry["t"]),
        forecast_eur_kwh=forecast,
        actual_eur_kwh=actual,
        # Recomputed rather than stored: it is a difference of the two
        # fields beside it, and a stored third could contradict them.
        error_eur_kwh=actual - forecast,
    )


def _deserialize_price_curve_history(d: dict) -> PriceCurveHistory:
    """Deserialise settled-day price statistics, skipping malformed records."""
    records = decode_rows(d.get("records"), _decode_price_day, "price day")
    records.sort(key=lambda r: r.day)

    vintages = decode_rows(d.get("vintages"), _decode_vintage, "feature vintage")
    vintages.sort(key=lambda v: v.day)

    predictions = decode_rows(d.get("predictions"), _decode_prediction, "predicted day")
    predictions.sort(key=lambda p: p.day)

    errors = decode_rows(d.get("errors"), _decode_error_point, "price error")
    errors.sort(key=lambda e: e.start)

    return PriceCurveHistory(
        records=tuple(records),
        vintages=tuple(vintages),
        predictions=tuple(predictions),
        errors=tuple(errors),
        shape_state=_deserialize_shape_state(d.get("shape")),
    )


def _opt_curve(value: object) -> tuple[float, ...] | None:
    """Return a stored 24-hour curve, or None when absent or the wrong length."""
    if not isinstance(value, (list, tuple)) or len(value) != online_shape.HOURS:
        return None
    try:
        return tuple(float(v) for v in value)
    except (TypeError, ValueError):
        return None


def _opt_float(value: Any) -> float | None:
    """Return value as a float, preserving None for absent optional fields."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _serialize_counter_snapshot(history: CounterSnapshotHistory) -> dict:
    """Serialise the rolling pre-rollover counter snapshot history."""
    return {
        "records": [
            {
                "side": r.side_id,
                "ts":   r.captured_at.isoformat(),
                "kwh":  r.today_total_kwh,
            }
            for r in history.records
        ]
    }


def _deserialize_counter_snapshot(d: dict) -> CounterSnapshotHistory:
    """Deserialise the rolling pre-rollover counter snapshot history."""
    return CounterSnapshotHistory(records=tuple(decode_rows(
        d.get("records"),
        lambda r: CounterSnapshotRecord(
            side_id=r["side"],
            captured_at=datetime.fromisoformat(r["ts"]),
            today_total_kwh=float(r["kwh"]),
        ),
        "counter snapshot",
    )))


def _serialize_baked_observed(history: BakedObservedHistory) -> dict:
    """Serialise the rolling baked-observed history (one record per (date, side))."""
    return {
        "records": [
            {
                "date":   r.date_str,
                "side":   r.side_id,
                "ctotal": r.counter_total_used,
                "src":    r.source_kind,
                "slots":  [
                    {"s": s.start.isoformat(), "e": s.end.isoformat(), "kwh": s.kwh}
                    for s in r.baked_slots
                ],
                "sum":    r.baked_sum,
                "at":     r.baked_at.isoformat(),
            }
            for r in history.records
        ]
    }


def _deserialize_baked_observed(d: dict) -> BakedObservedHistory:
    """Deserialise the rolling baked-observed history.

    Malformed entries are skipped (and counted in a warning) so a single bad row
    cannot block startup. Slot lists with non-parseable timestamps are dropped wholesale.
    """
    def decode(r: dict) -> BakedDayRecord:
        """Decode one baked day; unparseable slot timestamps reject the whole day."""
        return BakedDayRecord(
            date_str=r["date"],
            side_id=r["side"],
            counter_total_used=float(r["ctotal"]),
            source_kind=r["src"],
            baked_slots=tuple(
                SlotKwh(
                    start=datetime.fromisoformat(slot["s"]),
                    end=datetime.fromisoformat(slot["e"]),
                    kwh=float(slot["kwh"]),
                )
                for slot in r["slots"]
            ),
            baked_sum=float(r["sum"]),
            baked_at=datetime.fromisoformat(r["at"]),
        )

    return BakedObservedHistory(records=tuple(decode_rows(d.get("records"), decode, "baked day")))


def _serialize_mode_history(history: InverterModeHistory) -> dict:
    """Serialise the rolling inverter-mode-change history."""
    return {
        "samples": [
            {"ts": s.timestamp.isoformat(), "mode": s.mode.value, "raw_state": s.raw_state}
            for s in history.samples
        ]
    }


def _deserialize_mode_history(d: dict) -> InverterModeHistory:
    """Deserialise the rolling inverter-mode-change history.

    Unknown mode strings (e.g. from older versions) are coerced to UNKNOWN so
    the integration starts cleanly after a release that retired a mode value.
    """
    def decode(s: dict) -> InverterModeChange:
        """Decode one mode change; an unknown mode string becomes UNKNOWN."""
        try:
            mode = StorageMode(s["mode"])
        except ValueError:
            mode = StorageMode.UNKNOWN
        return InverterModeChange(
            timestamp=datetime.fromisoformat(s["ts"]),
            mode=mode,
            # Accept the legacy "reg" key so histories persisted before the
            # raw_state rename still load.
            raw_state=int(s["raw_state"] if "raw_state" in s else s["reg"]),
        )

    return InverterModeHistory(samples=tuple(decode_rows(d.get("samples"), decode, "mode change")))


def _serialize_sell_average(avg: RunningSellAverage) -> dict:
    """Serialise the running sell-price average with its local-day watermark."""
    return {"value": avg.value_eur_kwh, "day": avg.day.isoformat()}


def _deserialize_sell_average(d: dict) -> RunningSellAverage | None:
    """Rebuild the running sell-price average from its stored dict.

    Args:
        d: Dict from HA's Store.async_load().

    Returns:
        The restored average, or ``None`` when the payload is unusable — the
        schedule then reseeds it from today's prices, which is a better start
        than a fabricated zero that would gate nothing.
    """
    return _average_from_dict(d, RunningSellAverage)


def _serialize_buy_average(avg: RunningBuyAverage) -> dict:
    """Serialise the running buy-price average with its local-day watermark."""
    return {"value": avg.value_eur_kwh, "day": avg.day.isoformat()}


def _deserialize_buy_average(d: dict) -> RunningBuyAverage | None:
    """Rebuild the running buy-price average from its stored dict.

    Args:
        d: Dict from HA's Store.async_load().

    Returns:
        The restored average, or ``None`` when the payload is unusable — the
        schedule then reseeds it from today's prices.
    """
    return _average_from_dict(d, RunningBuyAverage)


def _serialize_buy_order(order: BuyOrder) -> dict:
    """Serialise the buy order with its instants as ISO strings."""
    return {
        "placed_kwh": order.placed_kwh,
        "placed_at": order.placed_at.isoformat(),
        "deadline": order.deadline.isoformat(),
        "remaining_kwh": order.remaining_kwh,
        "counted_until": order.counted_until.isoformat(),
    }


def _deserialize_buy_order(d: dict) -> BuyOrder | None:
    """Rebuild the buy order from its stored dict.

    Args:
        d: Dict from HA's Store.async_load().

    Returns:
        The restored order, or ``None`` when the payload is unusable (no order
        is then placed, which is the safe reading: nothing is bought).
    """
    try:
        order = BuyOrder(
            placed_kwh=float(d["placed_kwh"]),
            placed_at=datetime.fromisoformat(d["placed_at"]),
            deadline=datetime.fromisoformat(d["deadline"]),
            remaining_kwh=float(d["remaining_kwh"]),
            counted_until=datetime.fromisoformat(d["counted_until"]),
        )
    except (KeyError, TypeError, ValueError):
        return None
    instants = (order.placed_at, order.deadline, order.counted_until)
    if any(t.tzinfo is None for t in instants):
        return None
    energies = (order.placed_kwh, order.remaining_kwh)
    if not all(math.isfinite(kwh) and kwh >= 0.0 for kwh in energies):
        return None
    return order


def _average_from_dict(d: dict, cls: type) -> Any:
    """Build a ``{value, day}`` running average of type ``cls``, or ``None`` if unusable."""
    try:
        return cls(value_eur_kwh=float(d["value"]), day=date.fromisoformat(d["day"]))
    except (KeyError, TypeError, ValueError):
        return None


def _serialize_monthly_bill(state: MonthlyBillState) -> dict:
    """Serialise the monthly bill ledger as a ``date_str → cost`` map."""
    return {"finalized_days": dict(state.finalized_days)}


def _deserialize_monthly_bill(d: dict) -> MonthlyBillState:
    """Deserialise the monthly bill ledger.

    Legacy entries (pre-ledger, carrying ``carry_eur`` / ``yday_str``) have no
    ``finalized_days`` key and deserialise to an empty ledger — the carry then
    rebuilds from the next priceable day forward (older days' prices are gone,
    so they are unrecoverable regardless).
    """
    raw = d.get("finalized_days")
    days = decode_rows(
        list(raw.items()) if isinstance(raw, dict) else [],
        lambda item: (str(item[0]), float(item[1])),
        "billed day",
    )
    return MonthlyBillState(finalized_days=tuple(days))


# ---------------------------------------------------------------------------
# Spec registry
# ---------------------------------------------------------------------------
# Order is cosmetic — each store is independent — but kept matching the
# historical hand-written setup sequence in ``coordinator.async_setup`` for
# reviewability. The capacity store is intentionally absent (see module
# docstring).

SINGLETON_STORE_SPECS: tuple[SingletonStoreSpec, ...] = (
    SingletonStoreSpec(
        storage_key=STORAGE_KEY_CONSUMPTION_DAILY,
        serialize=_serialize_consumption_daily,
        deserialize=_deserialize_consumption_daily,
        default=lambda: ConsumptionDailyBuckets(records=()),
    ),
    SingletonStoreSpec(
        storage_key=STORAGE_KEY_PRICE_HISTORY,
        serialize=_serialize_price_history,
        deserialize=_deserialize_price_history,
    ),
    SingletonStoreSpec(
        storage_key=STORAGE_KEY_PRICE_CURVE_HISTORY,
        serialize=_serialize_price_curve_history,
        deserialize=_deserialize_price_curve_history,
        default=lambda: PriceCurveHistory(records=()),
    ),
    SingletonStoreSpec(
        storage_key=STORAGE_KEY_MONTHLY_BILL,
        serialize=_serialize_monthly_bill,
        deserialize=_deserialize_monthly_bill,
    ),
    SingletonStoreSpec(
        storage_key=STORAGE_KEY_YESTERDAY,
        serialize=_serialize_yesterday,
        deserialize=_deserialize_yesterday,
        default=YesterdayBuckets,
    ),
    SingletonStoreSpec(
        storage_key=STORAGE_KEY_MODE_HISTORY,
        serialize=_serialize_mode_history,
        deserialize=_deserialize_mode_history,
        default=lambda: InverterModeHistory(samples=()),
    ),
    SingletonStoreSpec(
        storage_key=STORAGE_KEY_COUNTER_SNAPSHOT,
        serialize=_serialize_counter_snapshot,
        deserialize=_deserialize_counter_snapshot,
        default=lambda: CounterSnapshotHistory(records=()),
    ),
    SingletonStoreSpec(
        storage_key=STORAGE_KEY_BAKED_OBSERVED,
        serialize=_serialize_baked_observed,
        deserialize=_deserialize_baked_observed,
        default=lambda: BakedObservedHistory(records=()),
    ),
    SingletonStoreSpec(
        storage_key=STORAGE_KEY_SELL_AVERAGE,
        serialize=_serialize_sell_average,
        deserialize=_deserialize_sell_average,
    ),
    SingletonStoreSpec(
        storage_key=STORAGE_KEY_BUY_AVERAGE,
        serialize=_serialize_buy_average,
        deserialize=_deserialize_buy_average,
    ),
    SingletonStoreSpec(
        storage_key=STORAGE_KEY_BUY_ORDER,
        serialize=_serialize_buy_order,
        deserialize=_deserialize_buy_order,
    ),
)
