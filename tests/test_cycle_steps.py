"""Unit tests for the pre-DAG cycle steps (orchestration/cycle_steps.py).

Each step is exercised through the same ``seed → guarded persist`` pattern the
coordinator loop uses, with fake stores/primaries — the scenarios previously
only reachable through the whole coordinator: a store-write failure still seeds
the primary, empty-store defaults, rotation at the date boundary, the resample
merge order.
"""
from __future__ import annotations

import contextlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from custom_components.sun_sale.contract.const import (
    STORAGE_KEY_DERIVED_POWER,
)
from custom_components.sun_sale.contract.models import (
    AcPortPowerReading,
    BackupPowerReading,
    BakedObservedHistory,
    BatteryReading,
    CapacityObservation,
    ConsumptionDailyBuckets,
    CounterSnapshotHistory,
    DerivedPowerHistory,
    DerivedPowerSample,
    EstimatedCapacity,
    GenerationReading,
    GridExportTodayReading,
    GridImportTodayReading,
    InverterModeHistory,
    MonthlyBillState,
    NordpoolData,
    PriceCurveHistory,
    PriceEntry,
    PriceHistory,
    PvPowerHistory,
    PvPowerReading,
    RunningBuyAverage,
    RunningSellAverage,
    SchedulePolicy,
    SolarData,
    SolarEntry,
    YesterdayPrices,
)
from custom_components.sun_sale.orchestration.cycle_steps import (
    CapacityStep,
    ConsumptionDailyStep,
    DerivedSampleStep,
    PreRolloverSnapshotStep,
    RecorderResampleStep,
    SampleHistoryStep,
    ScheduleKnobs,
    SchedulePolicyStep,
    StoredPrimariesStep,
    YesterdayRotationStep,
)
from custom_components.sun_sale.orchestration.history_stores import (
    PV_POWER_SPEC,
    SAMPLE_HISTORY_SPECS,
)
from custom_components.sun_sale.orchestration.store_codecs import YesterdayBuckets
from custom_components.sun_sale.pipeline.battery import CapacityEstimator

_TZ = ZoneInfo("Europe/Vilnius")   # UTC+3 in July — exercises the local/UTC gap
_CFG = SimpleNamespace(local_tz=_TZ)
# 2026-07-10 09:00 UTC → 12:00 local; local date 2026-07-10, yesterday 2026-07-09.
_NOW = datetime(2026, 7, 10, 9, 0, tzinfo=UTC)


@contextlib.contextmanager
def _swallow_guard(label):
    """Mimic ``coordinator._guarded`` — swallow the persist phase's exceptions."""
    try:
        yield
    except Exception:
        pass


class FakeStore:
    """Minimal stand-in for PersistentStore with optional save failure."""

    def __init__(self, value=None, fail_save=False):
        """Store an initial value; ``fail_save`` makes every save raise."""
        self.value = value
        self.fail_save = fail_save
        self.saves: list = []

    async def save(self, value):
        """Record and apply the save, or raise when ``fail_save`` is set."""
        if self.fail_save:
            raise RuntimeError("disk full")
        self.value = value
        self.saves.append(value)

    async def append_and_trim(self, new_item, cutoff, timestamp_fn):
        """Mirror PersistentStore.append_and_trim for history stores."""
        items = [x for x in list(self.value or []) if timestamp_fn(x) >= cutoff]
        items.append(new_item)
        await self.save(items)


async def _run(step, primary, now=_NOW):
    """Drive one step exactly as the coordinator loop does (seed → guarded persist)."""
    step.seed(primary, now)
    with _swallow_guard(step.label):
        await step.persist(primary, now)


# ---------------------------------------------------------------------------
# YesterdayRotationStep
# ---------------------------------------------------------------------------

def test_yesterday_seed_injects_prices_and_prepends_solar():
    """seed injects yesterday prices and prepends yesterday's stored solar."""
    pe = PriceEntry(start=_NOW, end=_NOW + timedelta(hours=1), price_eur_kwh=0.1)
    se_y = SolarEntry(start=_NOW - timedelta(days=1), end=_NOW, expected_kwh=0.5, source="y")
    se_t = SolarEntry(start=_NOW, end=_NOW + timedelta(hours=1), expected_kwh=0.7, source="t")
    store = FakeStore(YesterdayBuckets(
        yesterday_date="2026-07-09", yesterday_nordpool=[pe], yesterday_solar=[se_y],
    ))
    primary = {SolarData: SolarData(entries=[se_t])}
    YesterdayRotationStep(store, _CFG).seed(primary, _NOW)
    assert primary[YesterdayPrices].entries == (pe,)
    assert primary[SolarData].entries == [se_y, se_t]


def test_yesterday_seed_stale_date_yields_empty_prices():
    """A stale yesterday date (not local-yesterday) yields empty yesterday prices."""
    pe = PriceEntry(start=_NOW, end=_NOW, price_eur_kwh=0.1)
    store = FakeStore(YesterdayBuckets(yesterday_date="2020-01-01", yesterday_nordpool=[pe]))
    primary = {}
    YesterdayRotationStep(store, _CFG).seed(primary, _NOW)
    assert primary[YesterdayPrices].entries == ()


async def test_yesterday_persist_rotates_at_local_date_boundary():
    """persist rolls the previous today bucket into yesterday on a new local day."""
    old_pe = PriceEntry(start=_NOW - timedelta(days=1), end=_NOW, price_eur_kwh=0.2)
    store = FakeStore(YesterdayBuckets(today_date="2026-07-09", today_nordpool=[old_pe]))
    today_pe = PriceEntry(start=_NOW, end=_NOW + timedelta(hours=1), price_eur_kwh=0.3)
    primary = {
        NordpoolData: NordpoolData(entries=[today_pe], resolution=timedelta(hours=1)),
        SolarData: SolarData(entries=[]),
    }
    await _run(YesterdayRotationStep(store, _CFG), primary)
    saved = store.saves[-1]
    assert saved.yesterday_date == "2026-07-09"
    assert saved.yesterday_nordpool == [old_pe]
    assert saved.today_date == "2026-07-10"
    assert saved.today_nordpool == [today_pe]


# ---------------------------------------------------------------------------
# SampleHistoryStep
# ---------------------------------------------------------------------------

async def test_sample_history_appends_and_injects():
    """persist appends this cycle's reading and injects the updated window."""
    reading = PvPowerReading(power_w=5.0, timestamp=_NOW)
    stores = {PV_POWER_SPEC.storage_key: FakeStore(value=[])}
    primary = {PV_POWER_SPEC.reading_type: reading}
    await _run(SampleHistoryStep(stores, _swallow_guard), primary)
    hist = primary[PvPowerHistory]
    assert hist.samples[-1] == reading


async def test_sample_history_append_failure_keeps_seeded_window():
    """A store-write failure is isolated; the seeded (un-appended) window stays."""
    existing = PvPowerReading(power_w=1.0, timestamp=_NOW - timedelta(hours=1))
    reading = PvPowerReading(power_w=5.0, timestamp=_NOW)
    stores = {PV_POWER_SPEC.storage_key: FakeStore(value=[existing], fail_save=True)}
    primary = {PV_POWER_SPEC.reading_type: reading}
    await _run(SampleHistoryStep(stores, _swallow_guard), primary)
    # DAG still receives the key, holding only the pre-append sample.
    assert primary[PvPowerHistory].samples == (existing,)


def test_sample_history_seed_covers_every_spec():
    """seed injects a history primary for every sample-history spec."""
    stores = {spec.storage_key: FakeStore(value=[]) for spec in SAMPLE_HISTORY_SPECS}
    primary = {}
    SampleHistoryStep(stores, _swallow_guard).seed(primary, _NOW)
    for spec in SAMPLE_HISTORY_SPECS:
        assert spec.history_type in primary


# ---------------------------------------------------------------------------
# DerivedSampleStep
# ---------------------------------------------------------------------------

async def test_derived_sample_appends_when_all_inputs_present():
    """persist composes and appends a derived sample when every input is present."""
    store = FakeStore(value=[])
    primary = {
        AcPortPowerReading: AcPortPowerReading(power_kw=0.1, timestamp=_NOW),
        BackupPowerReading: BackupPowerReading(power_kw=0.0, timestamp=_NOW),
        BatteryReading: _battery_reading(),
        PvPowerReading: PvPowerReading(power_w=2000.0, timestamp=_NOW),
    }
    await _run(DerivedSampleStep({STORAGE_KEY_DERIVED_POWER: store}), primary)
    assert len(store.value) == 1
    assert isinstance(store.value[0], DerivedPowerSample)


async def test_derived_sample_skips_when_input_missing():
    """persist appends nothing when any of the five inputs is missing."""
    store = FakeStore(value=[])
    primary = {AcPortPowerReading: AcPortPowerReading(power_kw=0.1, timestamp=_NOW)}
    await _run(DerivedSampleStep({STORAGE_KEY_DERIVED_POWER: store}), primary)
    assert store.value == []
    assert primary[DerivedPowerHistory].samples == ()


# ---------------------------------------------------------------------------
# RecorderResampleStep
# ---------------------------------------------------------------------------

async def test_recorder_resample_merges_full_resolution_samples():
    """persist merges the resampler's extra samples into the seeded primary."""
    coarse = PvPowerReading(power_w=1000.0, timestamp=_NOW)
    extra = PvPowerReading(power_w=1500.0, timestamp=_NOW + timedelta(minutes=1))

    class _Resampler:
        async def update(self, hass, start, end):
            return {"pv": [extra]}

    primary = {PvPowerHistory: PvPowerHistory(samples=(coarse,))}
    step = RecorderResampleStep(object(), _Resampler(), _CFG)
    await _run(step, primary)
    assert set(primary[PvPowerHistory].samples) == {coarse, extra}


async def test_recorder_resample_noop_leaves_primary_untouched():
    """An empty resample result leaves the seeded primary unchanged."""
    coarse = PvPowerReading(power_w=1000.0, timestamp=_NOW)

    class _Resampler:
        async def update(self, hass, start, end):
            return {}

    primary = {PvPowerHistory: PvPowerHistory(samples=(coarse,))}
    await _run(RecorderResampleStep(object(), _Resampler(), _CFG), primary)
    assert primary[PvPowerHistory].samples == (coarse,)


def _first_cycle_sources(*, signed_only: bool):
    """Return resample sources for a grid sensor pair, or a single signed sensor."""
    from custom_components.sun_sale.inbound.observer.recorder_resample import ResampleSources
    from custom_components.sun_sale.inbound.telemetry import GenericCodec

    return ResampleSources(
        pv_power="", ac_port_power="", backup_power="",
        grid_import_power="" if signed_only else "sensor.grid_import",
        grid_export_power="" if signed_only else "sensor.grid_export",
        signed_grid_power="sensor.grid_net" if signed_only else "",
        entity_ids={}, codec=GenericCodec(),
    )


@pytest.mark.parametrize("signed_only", [False, True], ids=["directional", "signed-only"])
async def test_the_first_cycle_after_a_restart_covers_yesterday_from_the_recorder(
    monkeypatch, signed_only,
):
    """With empty coarse histories, the resampler alone fills yesterday-local 00:00 → now.

    This is the window the former setup-time grid backfill supplied, for the same
    sensors, so the monthly bill's slots have data on the first cycle.
    """
    import custom_components.sun_sale.inbound.observer.recorder_resample as rr
    from custom_components.sun_sale.contract.models import (
        GridExportPowerHistory,
        GridImportPowerHistory,
    )
    from custom_components.sun_sale.inbound.observer.recorder_resample import RecorderResampler

    yesterday_midnight = datetime(2026, 7, 9, 0, 0, tzinfo=_TZ).astimezone(UTC)
    rows = {
        "sensor.grid_import": [(yesterday_midnight + timedelta(minutes=1), 2.0, "kW")],
        "sensor.grid_export": [(yesterday_midnight + timedelta(minutes=2), 1.0, "kW")],
        "sensor.grid_net": [
            (yesterday_midnight + timedelta(minutes=1), 2.0, "kW"),
            (yesterday_midnight + timedelta(minutes=2), -1.0, "kW"),
        ],
    }

    async def fake_fetch(hass, entity_id, start, end):
        return [r for r in rows.get(entity_id, []) if start <= r[0] <= end]

    monkeypatch.setattr(rr, "fetch_series", fake_fetch)
    resampler = RecorderResampler(_first_cycle_sources(signed_only=signed_only))
    primary = {
        GridImportPowerHistory: GridImportPowerHistory(samples=()),
        GridExportPowerHistory: GridExportPowerHistory(samples=()),
    }

    await _run(RecorderResampleStep(object(), resampler, _CFG), primary)

    imports = primary[GridImportPowerHistory].samples
    exports = primary[GridExportPowerHistory].samples
    assert imports and imports[0].timestamp == yesterday_midnight + timedelta(minutes=1)
    assert exports and exports[-1].timestamp == yesterday_midnight + timedelta(minutes=2)
    assert max(s.power_kw for s in imports) == 2.0
    assert max(s.power_kw for s in exports) == 1.0


# ---------------------------------------------------------------------------
# PreRolloverSnapshotStep
# ---------------------------------------------------------------------------

def test_pre_rollover_seed_injects_empty_history():
    """seed injects an empty snapshot history when the store holds nothing."""
    primary = {}
    PreRolloverSnapshotStep(FakeStore(value=None), _CFG).seed(primary, _NOW)
    assert primary[CounterSnapshotHistory] == CounterSnapshotHistory(records=())


async def test_pre_rollover_captures_inside_window():
    """persist captures per-side counters when now is within the rollover window."""
    # 2026-07-10 20:40 UTC → 23:40 local — inside the 23:30–23:59 window.
    now = datetime(2026, 7, 10, 20, 40, tzinfo=UTC)
    store = FakeStore(value=CounterSnapshotHistory(records=()))
    primary = {
        GenerationReading: GenerationReading(today_total_kwh=12.0, timestamp=now),
        GridImportTodayReading: GridImportTodayReading(today_total_kwh=3.0, timestamp=now),
        GridExportTodayReading: GridExportTodayReading(today_total_kwh=4.0, timestamp=now),
    }
    await _run(PreRolloverSnapshotStep(store, _CFG), primary, now=now)
    assert len(store.saves) == 1
    assert len(primary[CounterSnapshotHistory].records) == 3


# ---------------------------------------------------------------------------
# StoredPrimariesStep
# ---------------------------------------------------------------------------

def test_stored_primaries_seeds_all_keys_with_defaults():
    """seed injects every stored primary, defaulting empties and passing bill None."""
    primary = {}
    StoredPrimariesStep(
        baked_store=FakeStore(value=None),
        monthly_bill_store=FakeStore(value=None),
        price_history_store=FakeStore(value=None),
        price_curve_store=FakeStore(value=None),
        mode_history_store=FakeStore(value=None),
        sell_average_store=FakeStore(value=None),
    ).seed(primary, _NOW)
    assert primary[BakedObservedHistory] == BakedObservedHistory(records=())
    assert primary[MonthlyBillState] is None      # None is meaningful, not defaulted
    assert primary[PriceHistory] == PriceHistory(peaks=())
    assert primary[PriceCurveHistory] == PriceCurveHistory()
    assert primary[InverterModeHistory] == InverterModeHistory(samples=())
    # None = cold start; the schedule seeds the average from today's prices.
    assert primary[RunningSellAverage] is None
    assert primary[RunningBuyAverage] is None


def test_stored_primaries_injects_the_persisted_sell_average():
    """seed hands the schedule the stored running average unchanged."""
    avg = RunningSellAverage(value_eur_kwh=0.12, day=_NOW.date())
    primary = {}
    StoredPrimariesStep(
        baked_store=FakeStore(value=None),
        monthly_bill_store=FakeStore(value=None),
        price_history_store=FakeStore(value=None),
        price_curve_store=FakeStore(value=None),
        mode_history_store=FakeStore(value=None),
        sell_average_store=FakeStore(value=avg),
    ).seed(primary, _NOW)
    assert primary[RunningSellAverage] is avg


# ---------------------------------------------------------------------------
# ConsumptionDailyStep
# ---------------------------------------------------------------------------

async def test_consumption_daily_seed_and_reinject_empty():
    """seed and persist both inject an empty rollup when nothing is stored."""
    primary = {}
    step = ConsumptionDailyStep(
        FakeStore(value=None), {STORAGE_KEY_DERIVED_POWER: FakeStore(value=[])}, _CFG,
    )
    await _run(step, primary)
    assert primary[ConsumptionDailyBuckets] == ConsumptionDailyBuckets(records=())


# ---------------------------------------------------------------------------
# CapacityStep
# ---------------------------------------------------------------------------

async def test_capacity_step_saves_observation_and_reinjects():
    """persist feeds a built observation to the estimator and saves it."""
    est = CapacityEstimator(nominal_capacity_kwh=28.0, round_trip_efficiency=1.0)
    store = FakeStore()
    obs = CapacityObservation(timestamp=_NOW, soc_start=0.2, soc_end=0.8,
                              energy_kwh=15.0, direction="charge")
    primary = {BatteryReading: _battery_reading()}
    await _run(CapacityStep(est, store, lambda reading, now: obs), primary)
    assert store.saves == [est]
    assert isinstance(primary[EstimatedCapacity], EstimatedCapacity)


async def test_capacity_seed_survives_persist_failure():
    """The invariant: seed injects the estimate even if the persist phase fails."""
    est = CapacityEstimator(nominal_capacity_kwh=28.0, round_trip_efficiency=1.0)
    obs = CapacityObservation(timestamp=_NOW, soc_start=0.2, soc_end=0.8,
                              energy_kwh=15.0, direction="charge")
    store = FakeStore(fail_save=True)
    primary = {BatteryReading: _battery_reading()}
    # _run wraps persist in the swallow-guard, mirroring the coordinator loop.
    await _run(CapacityStep(est, store, lambda reading, now: obs), primary)
    assert EstimatedCapacity in primary


# ---------------------------------------------------------------------------
# SchedulePolicyStep
# ---------------------------------------------------------------------------

def test_schedule_policy_clamps_out_of_range_knobs():
    """seed clamps the numeric knobs into their valid ranges."""
    knobs = ScheduleKnobs(
        use_standby=True, allow_grid_charging=False, allow_feed_in=True,
        allow_discharge_to_grid=False,
        mode_change_penalty_eur_per_kwh=999.0,
        profitability_tilt_alpha=-999.0,
        terminal_value_discount=999.0,
        max_discharge_to_grid_kw=None,
    )
    primary = {}
    SchedulePolicyStep(lambda: knobs).seed(primary, _NOW)
    pol = primary[SchedulePolicy]
    assert pol.use_standby is True
    assert pol.max_discharge_to_grid_kw is None
    # Knobs default export_limit_kw to None → policy stays uncapped.
    assert pol.export_limit_kw is None
    # Clamped values differ from the wild inputs (exact bounds live in const).
    assert pol.mode_change_penalty_eur_per_kwh != 999.0
    assert pol.profitability_tilt_alpha != -999.0


def test_schedule_policy_carries_whether_the_driver_can_power_off():
    primary = {}
    SchedulePolicyStep(lambda: ScheduleKnobs(power_off_available=True)).seed(primary, _NOW)
    assert primary[SchedulePolicy].power_off_available is True

    primary = {}
    SchedulePolicyStep(lambda: ScheduleKnobs()).seed(primary, _NOW)
    assert primary[SchedulePolicy].power_off_available is False


def test_schedule_policy_passes_export_limit_unclamped():
    """seed forwards export_limit_kw as-is — deployment config, not a knob."""
    knobs = ScheduleKnobs(
        use_standby=True, allow_grid_charging=True, allow_feed_in=True,
        allow_discharge_to_grid=True,
        mode_change_penalty_eur_per_kwh=0.005,
        profitability_tilt_alpha=0.5,
        terminal_value_discount=0.5,
        max_discharge_to_grid_kw=None,
        export_limit_kw=8.0,
    )
    primary = {}
    SchedulePolicyStep(lambda: knobs).seed(primary, _NOW)
    assert primary[SchedulePolicy].export_limit_kw == 8.0


def _battery_reading() -> BatteryReading:
    """Build a minimal BatteryReading for the derived/capacity steps."""
    return BatteryReading(
        soc=0.5,
        power_kw=0.0,
        grid_power_kw=0.0,
        household_load_kw=0.2,
    )


def test_schedule_policy_passes_load_reserve_switch():
    """seed forwards the load-reserve switch; it defaults off."""
    base = dict(
        use_standby=True, allow_grid_charging=True, allow_feed_in=True,
        allow_discharge_to_grid=True,
        mode_change_penalty_eur_per_kwh=0.005,
        profitability_tilt_alpha=0.5,
        terminal_value_discount=0.5,
        max_discharge_to_grid_kw=None,
    )
    primary = {}
    SchedulePolicyStep(lambda: ScheduleKnobs(**base)).seed(primary, _NOW)
    assert primary[SchedulePolicy].load_reserve_enabled is False
    SchedulePolicyStep(
        lambda: ScheduleKnobs(**base, load_reserve_enabled=True),
    ).seed(primary, _NOW)
    assert primary[SchedulePolicy].load_reserve_enabled is True


def test_schedule_policy_clamps_load_reserve_knobs():
    """Days clamp to 3–6 and round to whole days; extra kWh never negative."""
    base = dict(
        use_standby=True, allow_grid_charging=True, allow_feed_in=True,
        allow_discharge_to_grid=True,
        mode_change_penalty_eur_per_kwh=0.005,
        profitability_tilt_alpha=0.5,
        terminal_value_discount=0.5,
        max_discharge_to_grid_kw=None,
        load_reserve_enabled=True,
    )
    for days, want_days in ((1, 3), (99, 6), (4.6, 5)):
        primary = {}
        SchedulePolicyStep(lambda d=days: ScheduleKnobs(
            **base, load_reserve_days=d,
        )).seed(primary, _NOW)
        pol = primary[SchedulePolicy]
        assert pol.load_reserve_days == want_days
        assert isinstance(pol.load_reserve_days, int)


def test_schedule_policy_passes_discharge_gate_and_converts_boost_to_a_fraction():
    """The gate switch is forwarded (default off); the boost goes from percent to fraction."""
    base = dict(
        use_standby=True, allow_grid_charging=True, allow_feed_in=True,
        allow_discharge_to_grid=True,
        mode_change_penalty_eur_per_kwh=0.005,
        profitability_tilt_alpha=0.5,
        terminal_value_discount=0.5,
        max_discharge_to_grid_kw=None,
    )
    primary = {}
    SchedulePolicyStep(lambda: ScheduleKnobs(**base)).seed(primary, _NOW)
    assert primary[SchedulePolicy].discharge_gate_enabled is False
    assert primary[SchedulePolicy].overfill_boost == pytest.approx(0.2)
    for pct, want in ((35.0, 0.35), (-10.0, 0.0), (250.0, 1.0)):
        SchedulePolicyStep(lambda p=pct: ScheduleKnobs(
            **base, discharge_gate_enabled=True, overfill_boost_pct=p,
        )).seed(primary, _NOW)
        assert primary[SchedulePolicy].discharge_gate_enabled is True
        assert primary[SchedulePolicy].overfill_boost == pytest.approx(want)


def test_schedule_policy_passes_the_feed_in_floor_switch():
    """The floor switch is forwarded to the policy (default off)."""
    base = dict(
        use_standby=True, allow_grid_charging=True, allow_feed_in=True,
        allow_discharge_to_grid=True,
        mode_change_penalty_eur_per_kwh=0.005,
        profitability_tilt_alpha=0.5,
        terminal_value_discount=0.5,
        max_discharge_to_grid_kw=None,
    )
    primary = {}
    SchedulePolicyStep(lambda: ScheduleKnobs(**base)).seed(primary, _NOW)
    assert primary[SchedulePolicy].feed_in_floor_enabled is False
    SchedulePolicyStep(
        lambda: ScheduleKnobs(**base, feed_in_floor_enabled=True),
    ).seed(primary, _NOW)
    assert primary[SchedulePolicy].feed_in_floor_enabled is True


def test_stored_primaries_injects_the_persisted_buy_average():
    """seed hands the schedule the stored running buy average unchanged."""
    avg = RunningBuyAverage(value_eur_kwh=0.14, day=_NOW.date())
    primary = {}
    StoredPrimariesStep(
        baked_store=FakeStore(value=None),
        monthly_bill_store=FakeStore(value=None),
        price_history_store=FakeStore(value=None),
        price_curve_store=FakeStore(value=None),
        mode_history_store=FakeStore(value=None),
        buy_average_store=FakeStore(value=avg),
    ).seed(primary, _NOW)
    assert primary[RunningBuyAverage] is avg


def test_schedule_policy_passes_precharge_and_clamps_its_knobs():
    """The switch is forwarded (default off); days are whole 1–7, the target a 10–100 % fraction."""
    base = dict(
        use_standby=True, allow_grid_charging=True, allow_feed_in=True,
        allow_discharge_to_grid=True,
        mode_change_penalty_eur_per_kwh=0.005,
        profitability_tilt_alpha=0.5,
        terminal_value_discount=0.5,
        max_discharge_to_grid_kw=None,
    )
    primary = {}
    SchedulePolicyStep(lambda: ScheduleKnobs(**base)).seed(primary, _NOW)
    pol = primary[SchedulePolicy]
    assert pol.precharge_enabled is False
    assert (pol.precharge_days, pol.precharge_target_soc) == (3, pytest.approx(0.8))
    assert pol.precharge_haircut == 0.0
    for days, pct, want_days, want_soc in (
        (5.0, 65.0, 5, 0.65), (0.0, 0.0, 1, 0.10), (30.0, 250.0, 7, 1.0), (2.6, 80.0, 3, 0.8),
    ):
        SchedulePolicyStep(lambda d=days, p=pct: ScheduleKnobs(
            **base, precharge_enabled=True, precharge_days=d, precharge_target_soc_pct=p,
        )).seed(primary, _NOW)
        pol = primary[SchedulePolicy]
        assert pol.precharge_enabled is True
        assert isinstance(pol.precharge_days, int) and pol.precharge_days == want_days
        assert pol.precharge_target_soc == pytest.approx(want_soc)
    for pct, want in ((10.0, 0.10), (-5.0, 0.0), (90.0, 0.5)):
        SchedulePolicyStep(lambda p=pct: ScheduleKnobs(
            **base, precharge_haircut_pct=p,
        )).seed(primary, _NOW)
        assert primary[SchedulePolicy].precharge_haircut == pytest.approx(want)
