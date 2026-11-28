"""Round-trip + golden-payload tests for every persisted store type.

Two guards against the schema-drift class that poisoned the capacity estimate
(fixed 2026-06-13):

1. **Round-trip** — for every store spec (rolling sample histories in
   ``ALL_HISTORY_SPECS`` and singletons in ``SINGLETON_STORE_SPECS``), plus the
   bespoke capacity estimator, assert ``deserialize(json(serialize(x))) == x``.
   The JSON hop (not just a dict round-trip) catches non-JSON-safe values —
   HA's ``Store`` persists JSON.

2. **Golden payloads** — ``tests/fixtures/store_payloads/<storage_key>.json``
   holds one frozen, realistic payload per singleton store. A test deserialises
   each and asserts its key fields. **These fixtures are append-only:** changing
   one means a stored-schema change and must come with a ``STORAGE_VERSION``
   bump or an explicit in-codec migration path (as ``CapacityEstimator.from_dict``
   already does for the schema-version purge). Regenerate them only via
   ``tools/gen_store_fixtures`` when that condition is met.
"""
from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from custom_components.sun_sale.contract.const import (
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
from custom_components.sun_sale.contract.models import (
    BakedDayRecord,
    BakedObservedHistory,
    BuyOrder,
    CapacityObservation,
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
    PriceCurveHistory,
    PriceDayRecord,
    PriceEntry,
    RunningBuyAverage,
    RunningSellAverage,
    SlotKwh,
    SolarEntry,
    StorageMode,
)
from custom_components.sun_sale.orchestration.history_stores import ALL_HISTORY_SPECS
from custom_components.sun_sale.orchestration.store_codecs import (
    SINGLETON_STORE_SPECS,
    YesterdayBuckets,
)
from custom_components.sun_sale.pipeline.battery import (
    _CAPACITY_SCHEMA_VERSION,
    CapacityEstimator,
)

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "store_payloads"

_T0 = datetime(2026, 7, 10, 8, 0, tzinfo=UTC)
_T1 = datetime(2026, 7, 10, 8, 5, tzinfo=UTC)
_T2 = datetime(2026, 7, 11, 12, 30, tzinfo=UTC)


def _json_roundtrip(payload: dict) -> dict:
    """Return ``payload`` after a JSON encode/decode hop (mirrors HA's Store)."""
    return json.loads(json.dumps(payload))


# ---------------------------------------------------------------------------
# Representative-value factories — 2–3 instances each, edge cases included
# ---------------------------------------------------------------------------

def _rep_history(spec) -> list:
    """Build a representative reading list for a history spec from its field_map.

    Each spec's ``reading_type`` is ``timestamp`` + the ``field_map`` value
    fields. We assign distinct floats (including a negative and a zero) so the
    round-trip exercises sign and empty-ish edges regardless of the concrete
    reading type.
    """
    value_rows = (
        {attr: 0.0 for _jk, attr in spec.field_map},
        {attr: 1.5 for _jk, attr in spec.field_map},
        {attr: -2.25 for _jk, attr in spec.field_map},
    )
    stamps = (_T0, _T1, _T2)
    return [
        spec.reading_type(timestamp=ts, **vals)
        for ts, vals in zip(stamps, value_rows, strict=True)
    ]


def _rep_consumption_daily() -> ConsumptionDailyBuckets:
    """Return a two-day consumption rollup with full 24-hour tuples."""
    kwh = tuple(float(h) * 0.1 for h in range(24))
    load = tuple(float(h) * 0.06 for h in range(24))
    cov = tuple(1.0 for _ in range(24))
    zero_cov = tuple(0.0 for _ in range(24))
    return ConsumptionDailyBuckets(records=(
        ConsumptionDayRecord(
            local_date=date(2026, 7, 9), hour_kwh=kwh, hour_load_kwh=load,
            hour_completeness=cov, finalised_at=_T0,
        ),
        ConsumptionDayRecord(
            local_date=date(2026, 7, 10), hour_kwh=tuple(0.0 for _ in range(24)),
            hour_load_kwh=tuple(0.0 for _ in range(24)),
            hour_completeness=zero_cov, finalised_at=_T2,
        ),
    ))


def _rep_price_history() -> list[DailyPeak]:
    """Return daily peaks covering all three day-classes, incl. a negative peak."""
    return [
        DailyPeak(day=date(2026, 7, 9), peak_eur_kwh=0.2531, day_class=DayClass.WEEKDAY),
        DailyPeak(day=date(2026, 7, 11), peak_eur_kwh=-0.014, day_class=DayClass.WEEKEND),
        DailyPeak(day=date(2026, 7, 13), peak_eur_kwh=0.0, day_class=DayClass.HOLIDAY),
    ]


def _rep_price_curve_history() -> PriceCurveHistory:
    """Return settled day records plus a pending vintage.

    Covers the optional fields in both directions: one record with weather
    features and one with none of it (an install with no weather entity), so a
    codec that drops ``None`` handling is caught. The golden payload this must
    equal is an older shape that still carries keys of fields since removed.
    """
    return PriceCurveHistory(
        records=(
            PriceDayRecord(day=date(2026, 7, 9), wind_speed_kmh=21.4, temperature_c=17.5),
            PriceDayRecord(day=date(2026, 7, 11)),
        ),
        vintages=(
            DayFeatureVintage(
                day=date(2026, 7, 15), lead_days=2,
                wind_speed_kmh=12.0, temperature_c=19.25,
            ),
        ),
    )


def _rep_monthly_bill() -> MonthlyBillState:
    """Return a ledger with multiple days, incl. a negative (net-revenue) day."""
    return MonthlyBillState(finalized_days=(
        ("2026-07-09", 1.25),
        ("2026-07-10", -0.5),
        ("2026-07-11", 0.0),
    ))


def _rep_yesterday() -> YesterdayBuckets:
    """Return two-bucket state with populated yesterday + today slices."""
    return YesterdayBuckets(
        yesterday_date="2026-07-09",
        yesterday_nordpool=[PriceEntry(start=_T0, end=_T1, price_eur_kwh=0.12)],
        yesterday_solar=[SolarEntry(start=_T0, end=_T1, expected_kwh=0.4, source="fcst")],
        today_date="2026-07-10",
        today_nordpool=[PriceEntry(start=_T1, end=_T2, price_eur_kwh=-0.03)],
        today_solar=[SolarEntry(start=_T1, end=_T2, expected_kwh=0.0, source="fcst")],
    )


def _rep_mode_history() -> InverterModeHistory:
    """Return a mode history spanning several distinct modes."""
    return InverterModeHistory(samples=(
        InverterModeChange(timestamp=_T0, mode=StorageMode.SelfUse, raw_state=1),
        InverterModeChange(timestamp=_T1, mode=StorageMode.GridCharge, raw_state=33),
        InverterModeChange(timestamp=_T2, mode=StorageMode.UNKNOWN, raw_state=999),
    ))


def _rep_counter_snapshot() -> CounterSnapshotHistory:
    """Return counter snapshots for all three sides."""
    return CounterSnapshotHistory(records=(
        CounterSnapshotRecord(side_id="generation", captured_at=_T0, today_total_kwh=12.3),
        CounterSnapshotRecord(side_id="grid_import", captured_at=_T0, today_total_kwh=0.0),
        CounterSnapshotRecord(side_id="grid_export", captured_at=_T0, today_total_kwh=4.56),
    ))


def _rep_baked_observed() -> BakedObservedHistory:
    """Return baked records incl. an empty-slots failed-source record."""
    return BakedObservedHistory(records=(
        BakedDayRecord(
            date_str="2026-07-09", side_id="generation", counter_total_used=20.0,
            source_kind="dedicated_sensor",
            baked_slots=(SlotKwh(start=_T0, end=_T1, kwh=1.0), SlotKwh(start=_T1, end=_T2, kwh=2.0)),
            baked_sum=3.0, baked_at=_T2,
        ),
        BakedDayRecord(
            date_str="2026-07-09", side_id="grid_export", counter_total_used=0.0,
            source_kind="failed_no_source", baked_slots=(), baked_sum=0.0, baked_at=_T2,
        ),
    ))


def _rep_sell_average() -> RunningSellAverage:
    """Return a running average with a negative value (sell prices can go below zero)."""
    return RunningSellAverage(value_eur_kwh=-0.0125, day=date(2026, 7, 10))


def _rep_buy_average() -> RunningBuyAverage:
    """Return a running buy-price average with a typical positive value."""
    return RunningBuyAverage(value_eur_kwh=0.1175, day=date(2026, 7, 10))


def _rep_buy_order() -> BuyOrder:
    """Return a part-filled order: 3.25 of 8.5 kWh left, counted up to 5 minutes after placing."""
    return BuyOrder(
        placed_kwh=8.5, placed_at=_T0, deadline=_T0 + timedelta(hours=12),
        remaining_kwh=3.25, counted_until=_T1,
    )


# storage_key -> representative singleton value
_SINGLETON_REPRESENTATIVE = {
    STORAGE_KEY_CONSUMPTION_DAILY: _rep_consumption_daily,
    STORAGE_KEY_PRICE_HISTORY: _rep_price_history,
    STORAGE_KEY_PRICE_CURVE_HISTORY: _rep_price_curve_history,
    STORAGE_KEY_MONTHLY_BILL: _rep_monthly_bill,
    STORAGE_KEY_YESTERDAY: _rep_yesterday,
    STORAGE_KEY_MODE_HISTORY: _rep_mode_history,
    STORAGE_KEY_COUNTER_SNAPSHOT: _rep_counter_snapshot,
    STORAGE_KEY_BAKED_OBSERVED: _rep_baked_observed,
    STORAGE_KEY_SELL_AVERAGE: _rep_sell_average,
    STORAGE_KEY_BUY_AVERAGE: _rep_buy_average,
    STORAGE_KEY_BUY_ORDER: _rep_buy_order,
}


# ---------------------------------------------------------------------------
# Round-trip: history specs
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("spec", ALL_HISTORY_SPECS, ids=lambda s: s.storage_key)
def test_history_spec_json_roundtrip(spec):
    """A history spec reconstructs an identical reading list after a JSON hop."""
    readings = _rep_history(spec)
    restored = spec.deserialize(_json_roundtrip(spec.serialize(readings)))
    assert restored == readings


@pytest.mark.parametrize("spec", ALL_HISTORY_SPECS, ids=lambda s: s.storage_key)
def test_history_spec_empty_roundtrip(spec):
    """An empty history serialises and reloads to an empty list."""
    assert spec.deserialize(_json_roundtrip(spec.serialize([]))) == []


# ---------------------------------------------------------------------------
# Round-trip: singleton specs
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("spec", SINGLETON_STORE_SPECS, ids=lambda s: s.storage_key)
def test_singleton_spec_json_roundtrip(spec):
    """A singleton spec reconstructs an equal value after a JSON hop."""
    value = _SINGLETON_REPRESENTATIVE[spec.storage_key]()
    restored = spec.deserialize(_json_roundtrip(spec.serialize(value)))
    assert restored == value


@pytest.mark.parametrize("spec", SINGLETON_STORE_SPECS, ids=lambda s: s.storage_key)
def test_singleton_spec_default_is_empty(spec):
    """When a spec declares a default factory it produces an empty container."""
    if spec.default is None:
        pytest.skip("no default declared (absent value is meaningful)")
    empty = spec.default()
    # Re-serialising the empty default and reloading it must be a fixed point.
    assert spec.deserialize(_json_roundtrip(spec.serialize(empty))) == empty


def test_every_singleton_spec_has_a_representative():
    """Guard: a newly added singleton store must gain a representative here."""
    covered = {s.storage_key for s in SINGLETON_STORE_SPECS}
    assert covered == set(_SINGLETON_REPRESENTATIVE)


# ---------------------------------------------------------------------------
# Round-trip: capacity estimator (bespoke, config-closed codec)
# ---------------------------------------------------------------------------

def test_capacity_estimator_json_roundtrip():
    """The capacity estimator reloads identically with matching rt-eff/nominal."""
    est = CapacityEstimator(
        nominal_capacity_kwh=28.0,
        observations=[
            CapacityObservation(timestamp=_T0, soc_start=0.2, soc_end=0.8,
                                energy_kwh=15.0, direction="charge"),
            CapacityObservation(timestamp=_T1, soc_start=0.9, soc_end=0.3,
                                energy_kwh=14.0, direction="discharge"),
        ],
        round_trip_efficiency=0.92,
    )
    payload = _json_roundtrip(est.to_dict())
    restored = CapacityEstimator.from_dict(payload, 0.92, 28.0)
    assert restored.to_dict() == est.to_dict()


# ---------------------------------------------------------------------------
# Golden payloads
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("spec", SINGLETON_STORE_SPECS, ids=lambda s: s.storage_key)
def test_golden_payload_deserializes(spec):
    """The frozen on-disk fixture for each store deserialises to its value.

    Golden fixtures are append-only — see the module docstring. A codec change
    that renames or drops a field breaks this test, which is the point.
    """
    fixture = FIXTURE_DIR / f"{spec.storage_key}.json"
    assert fixture.exists(), f"missing golden fixture: {fixture}"
    payload = json.loads(fixture.read_text())
    restored = spec.deserialize(payload)
    # The golden payload is the serialised representative — deserialising it
    # must reproduce that same value.
    assert restored == _SINGLETON_REPRESENTATIVE[spec.storage_key]()


@pytest.mark.parametrize("key", [STORAGE_KEY_SELL_AVERAGE, STORAGE_KEY_BUY_AVERAGE])
def test_running_average_unusable_payload_loads_as_none(key):
    """A malformed payload becomes None so the schedule reseeds, never a fake zero."""
    spec = next(sp for sp in SINGLETON_STORE_SPECS if sp.storage_key == key)
    for bad in ({}, {"value": "x", "day": "2026-07-10"}, {"value": 0.1, "day": "nope"}, {"value": 0.1}):
        assert spec.deserialize(bad) is None


def test_buy_order_unusable_payload_loads_as_none():
    """A malformed or impossible order becomes None (nothing is bought), never a made-up order."""
    spec = next(sp for sp in SINGLETON_STORE_SPECS if sp.storage_key == STORAGE_KEY_BUY_ORDER)
    good = json.loads((FIXTURE_DIR / f"{STORAGE_KEY_BUY_ORDER}.json").read_text())
    for bad in (
        {},
        {**good, "remaining_kwh": "x"},
        {**good, "deadline": "nope"},
        {**good, "remaining_kwh": -1.0},
        {**good, "placed_kwh": float("nan")},
        {**good, "deadline": "2026-07-10T20:00:00"},   # no UTC offset: not an instant
    ):
        assert spec.deserialize(bad) is None


def test_capacity_stale_schema_purges_to_nominal():
    """A pre-fix (schema_version 1) capacity fixture resets to nominal on load.

    Pins the exact 2026-06-13 bug: pre-schema-2 observations were built from a
    fabricated 0.5-SoC fallback and are unrecoverable poison, so ``from_dict``
    must discard them and fall back to the nominal capacity.
    """
    fixture = FIXTURE_DIR / "capacity_stale_schema.json"
    payload = json.loads(fixture.read_text())
    assert payload["schema_version"] < _CAPACITY_SCHEMA_VERSION
    restored = CapacityEstimator.from_dict(payload, 0.92, 28.0)
    # Poison observations dropped; estimate collapses back to nominal.
    assert restored.to_dict()["observations"] == []
    assert restored.estimated_capacity_kwh == pytest.approx(28.0)


def _price_curve_spec():
    """Return the price-curve history store spec."""
    return next(
        s for s in SINGLETON_STORE_SPECS if s.storage_key == STORAGE_KEY_PRICE_CURVE_HISTORY
    )


def test_price_curve_payload_with_retired_keys_loads_and_keeps_its_curve():
    """A payload written when records carried bands, negative hours and solar still loads.

    The keys of the retired fields (``cls``, ``p1``, ``p3``, ``p4``, ``t1``, ``t3``, ``t4``,
    ``nh``, ``mean``, ``solar``, ``ngen``) are ignored, and what the engine trains
    on — the day, its weather and its curve — survives.
    """
    curve = [round(0.05 + hour / 100, 4) for hour in range(24)]
    payload = {
        "records": [{
            "day": "2026-07-09", "cls": "weekday", "p1": 0.2531, "p3": 0.2, "p4": 0.2104,
            "t1": 0.0031, "t3": 0.01, "t4": 0.0142, "nh": 3.25, "mean": 0.0912,
            "solar": 42.9, "ngen": 8.4, "wind": 21.4, "temp": 17.5, "cloud": 40.0,
            "curve": curve, "pcurve": None,
        }],
        "vintages": [{"day": "2026-07-15", "lead": 1, "wind": 12.0, "temp": 19.25,
                      "solar": 38.1, "cloud": 10.0}],
        "predictions": [], "errors": [], "shape": None,
    }

    restored = _price_curve_spec().deserialize(json.loads(json.dumps(payload)))

    assert len(restored.records) == 1, "a record with retired keys was dropped"
    record = restored.records[0]
    assert record.curve == tuple(curve)
    assert (record.wind_speed_kmh, record.temperature_c, record.cloud_coverage_pct) == (21.4, 17.5, 40.0)
    assert restored.vintages[0].wind_speed_kmh == 12.0


def test_price_curve_history_with_curves_round_trips_without_the_retired_keys():
    """What is written now carries none of the retired keys and reads back equal."""
    spec = _price_curve_spec()
    history = PriceCurveHistory(records=(
        PriceDayRecord(
            day=date(2026, 7, 9), wind_speed_kmh=21.4, temperature_c=17.5,
            cloud_coverage_pct=40.0, curve=tuple(round(0.05 + hour / 100, 4) for hour in range(24)),
            predicted_curve=tuple(round(0.04 + hour / 100, 4) for hour in range(24)),
        ),
    ))

    payload = _json_roundtrip(spec.serialize(history))

    assert set(payload["records"][0]) == {"day", "wind", "temp", "cloud", "curve", "pcurve"}
    assert spec.deserialize(payload) == history


def test_consumption_daily_payload_without_basis_loads_as_empty_buckets():
    """A payload from before the house-drain basis held consumption-only values: dropped.

    Mixing those into the house-drain mean would bias the learned profile low for
    30 days, so the old history is discarded once and the backfill refills it.
    """
    spec = next(sp for sp in SINGLETON_STORE_SPECS if sp.storage_key == STORAGE_KEY_CONSUMPTION_DAILY)
    payload = json.loads((FIXTURE_DIR / "consumption_daily_consumption_basis.json").read_text())
    assert "basis" not in payload
    assert payload["records"]

    assert spec.deserialize(payload) == ConsumptionDailyBuckets(records=())


def test_consumption_daily_payload_with_another_basis_loads_as_empty_buckets():
    """Only the current basis marker is accepted."""
    spec = next(sp for sp in SINGLETON_STORE_SPECS if sp.storage_key == STORAGE_KEY_CONSUMPTION_DAILY)
    payload = json.loads((FIXTURE_DIR / "sun_sale_consumption_daily.json").read_text())
    payload["basis"] = "consumption"

    assert spec.deserialize(payload) == ConsumptionDailyBuckets(records=())


def test_consumption_daily_payload_of_the_drain_only_basis_loads_as_empty_buckets():
    """Records that hold the drain without the house load are dropped, not read with a missing load."""
    spec = next(sp for sp in SINGLETON_STORE_SPECS if sp.storage_key == STORAGE_KEY_CONSUMPTION_DAILY)
    payload = json.loads((FIXTURE_DIR / "sun_sale_consumption_daily.json").read_text())
    payload["basis"] = "house_drain"
    for record in payload["records"]:
        del record["load"]

    assert spec.deserialize(payload) == ConsumptionDailyBuckets(records=())


def test_consumption_daily_record_without_the_house_load_series_is_skipped():
    spec = next(sp for sp in SINGLETON_STORE_SPECS if sp.storage_key == STORAGE_KEY_CONSUMPTION_DAILY)
    payload = json.loads((FIXTURE_DIR / "sun_sale_consumption_daily.json").read_text())
    del payload["records"][0]["load"]

    restored = spec.deserialize(payload)

    assert [r.local_date for r in restored.records] == [date(2026, 7, 10)]
