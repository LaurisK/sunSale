"""Ordered pre-DAG primary-assembly steps for the coordinator cycle.

``_async_update_data`` used to assemble the cycle's ``primary`` dict through
~10 inline "contribute to ``primary``, maybe persist" blocks. Each block is
individually simple; the aggregate was unreviewable and only testable through
the whole coordinator. This module extracts each block into a small
:class:`CycleStep` so the coordinator loop becomes a flat, ordered list and each
step is unit-testable in isolation.

**The load-bearing invariant** (documented in the original code): the DAG must
receive every primary key *even when a disk write fails*. Each step therefore
splits into two phases:

- :meth:`CycleStep.seed` — infallible, I/O-free; deposits the fallback primary
  value. Runs unguarded.
- :meth:`CycleStep.persist` — best-effort I/O (store appends/saves) plus any
  post-write re-injection. Runs inside the coordinator's ``_guarded()`` so a
  failure logs and the cycle continues.

Steps never hold the coordinator — every dependency (stores, the resampler,
config, and the few coordinator bound methods that carry per-cycle anchor state)
is constructor-injected. Steps communicate only through ``primary``, under the
real contract types the DAG consumes — never under fake keys. A step needing a
value from an earlier one in a shape the DAG does not model should take a
constructor-injected collaborator rather than inventing a side channel.
"""
from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from ..contract.const import (
    COUNTER_SNAPSHOT_HISTORY_RETENTION_DAYS,
    DEFAULT_BUY_ORDER_HOURS,
    DEFAULT_SCHEDULE_ALLOW_DISCHARGE_TO_GRID,
    DEFAULT_SCHEDULE_ALLOW_FEED_IN,
    DEFAULT_SCHEDULE_ALLOW_GRID_CHARGING,
    DEFAULT_SCHEDULE_DISCHARGE_GATE,
    DEFAULT_SCHEDULE_FEED_IN_FLOOR,
    DEFAULT_SCHEDULE_LOAD_RESERVE,
    DEFAULT_SCHEDULE_LOAD_RESERVE_DAYS,
    DEFAULT_SCHEDULE_MAX_DISCHARGE_TO_GRID_KW,
    DEFAULT_SCHEDULE_MODE_CHANGE_PENALTY_EUR_PER_KWH,
    DEFAULT_SCHEDULE_OVERFILL_BOOST_PCT,
    DEFAULT_SCHEDULE_PRECHARGE,
    DEFAULT_SCHEDULE_PRECHARGE_DAYS,
    DEFAULT_SCHEDULE_PRECHARGE_HAIRCUT_PCT,
    DEFAULT_SCHEDULE_PRECHARGE_TARGET_SOC_PCT,
    DEFAULT_SCHEDULE_PROFITABILITY_TILT_ALPHA,
    DEFAULT_SCHEDULE_TERMINAL_VALUE_DISCOUNT,
    DEFAULT_SCHEDULE_USE_STANDBY,
    SCHEDULE_LOAD_RESERVE_DAYS_MAX,
    SCHEDULE_LOAD_RESERVE_DAYS_MIN,
    SCHEDULE_MAX_DISCHARGE_TO_GRID_KW_MAX,
    SCHEDULE_MAX_DISCHARGE_TO_GRID_KW_MIN,
    SCHEDULE_MODE_CHANGE_PENALTY_MAX,
    SCHEDULE_MODE_CHANGE_PENALTY_MIN,
    SCHEDULE_OVERFILL_BOOST_PCT_MAX,
    SCHEDULE_OVERFILL_BOOST_PCT_MIN,
    SCHEDULE_PRECHARGE_DAYS_MAX,
    SCHEDULE_PRECHARGE_DAYS_MIN,
    SCHEDULE_PRECHARGE_HAIRCUT_PCT_MAX,
    SCHEDULE_PRECHARGE_HAIRCUT_PCT_MIN,
    SCHEDULE_PRECHARGE_TARGET_SOC_PCT_MAX,
    SCHEDULE_PRECHARGE_TARGET_SOC_PCT_MIN,
    SCHEDULE_PROFITABILITY_TILT_ALPHA_MAX,
    SCHEDULE_PROFITABILITY_TILT_ALPHA_MIN,
    SCHEDULE_TERMINAL_VALUE_DISCOUNT_MAX,
    SCHEDULE_TERMINAL_VALUE_DISCOUNT_MIN,
    STORAGE_KEY_DERIVED_POWER,
    WEATHER_REFRESH_MINUTES,
)
from ..contract.models import (
    AcPortPowerReading,
    BackupPowerReading,
    BakedObservedHistory,
    BatteryReading,
    BuyOrder,
    CapacityObservation,
    ConsumptionDailyBuckets,
    CounterSnapshotHistory,
    DerivedPowerHistory,
    EstimatedCapacity,
    GenerationReading,
    GridExportPowerHistory,
    GridExportTodayReading,
    GridImportPowerHistory,
    GridImportTodayReading,
    InverterModeHistory,
    MonthlyBillState,
    NordpoolData,
    PriceCurveHistory,
    PriceHistory,
    PvPowerHistory,
    PvPowerReading,
    RunningBuyAverage,
    RunningSellAverage,
    SchedulePolicy,
    SolarData,
    SunSaleConfig,
    WeatherForecastData,
    YesterdayPrices,
)
from ..inbound.consumption_daily import try_finalise_yesterday_consumption
from ..inbound.observer.battery_trade import bought_kwh_between
from ..inbound.observer.derived import build_derived_power_sample
from ..inbound.observer.generation import GENERATION_SIDE_ID
from ..inbound.observer.grid import GRID_EXPORT_SIDE_ID, GRID_IMPORT_SIDE_ID
from ..inbound.observer.recorder_resample import RecorderResampler, merge_by_timestamp
from ..inbound.pre_rollover_snapshot import maybe_capture_snapshots
from ..inbound.weather import WeatherTranslator
from .history_stores import (
    DERIVED_POWER_SPEC,
    SAMPLE_HISTORY_SPECS,
    append_and_inject,
)
from .persistent_store import PersistentStore
from .store_codecs import YesterdayBuckets, rotate_yesterday_buckets

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from ..pipeline.battery import CapacityEstimator

# Guard factory: ``coordinator._guarded`` — a context manager that swallows and
# logs a best-effort step's exception. Injected so steps can guard sub-items
# (e.g. per-history-spec appends) without holding the coordinator.
GuardFactory = Callable[[str], AbstractContextManager[None]]


def _clamp(value: float, lo: float, hi: float) -> float:
    """Return ``value`` clamped into ``[lo, hi]`` and coerced to ``float``.

    Args:
        value: User-set knob value (already coerced from the Number entity).
        lo: Inclusive lower bound.
        hi: Inclusive upper bound.

    Returns:
        ``value`` clamped to the closed interval; NaN inputs collapse to ``lo``.
    """
    try:
        v = float(value)
    except (TypeError, ValueError):
        return lo
    if v != v:    # NaN check — NaN != NaN by IEEE-754
        return lo
    if v < lo:
        return lo
    if v > hi:
        return hi
    return v


@dataclass(slots=True)
class ScheduleKnobs:
    """The user-set schedule knobs, owned by the coordinator.

    One mutable instance lives on the coordinator; the switch and number
    entities write it by field name and restore their persisted state into it.
    ``slots=True`` makes a misspelt field name raise instead of silently
    creating a new attribute that nothing reads. Defaults come only from
    ``contract.const``. :meth:`SunSaleCoordinator.read_schedule_knobs` returns a
    per-cycle copy with the capability-derived fields below filled in, which
    :class:`SchedulePolicyStep` then clamps into a ``SchedulePolicy``.
    """

    use_standby: bool = DEFAULT_SCHEDULE_USE_STANDBY
    allow_grid_charging: bool = DEFAULT_SCHEDULE_ALLOW_GRID_CHARGING
    allow_feed_in: bool = DEFAULT_SCHEDULE_ALLOW_FEED_IN
    allow_discharge_to_grid: bool = DEFAULT_SCHEDULE_ALLOW_DISCHARGE_TO_GRID
    mode_change_penalty_eur_per_kwh: float = DEFAULT_SCHEDULE_MODE_CHANGE_PENALTY_EUR_PER_KWH
    profitability_tilt_alpha: float = DEFAULT_SCHEDULE_PROFITABILITY_TILT_ALPHA
    terminal_value_discount: float = DEFAULT_SCHEDULE_TERMINAL_VALUE_DISCOUNT
    max_discharge_to_grid_kw: float | None = DEFAULT_SCHEDULE_MAX_DISCHARGE_TO_GRID_KW
    load_reserve_enabled: bool = DEFAULT_SCHEDULE_LOAD_RESERVE
    load_reserve_days: float = DEFAULT_SCHEDULE_LOAD_RESERVE_DAYS
    buy_order_hours: float = DEFAULT_BUY_ORDER_HOURS
    discharge_gate_enabled: bool = DEFAULT_SCHEDULE_DISCHARGE_GATE
    overfill_boost_pct: float = DEFAULT_SCHEDULE_OVERFILL_BOOST_PCT
    feed_in_floor_enabled: bool = DEFAULT_SCHEDULE_FEED_IN_FLOOR
    precharge_enabled: bool = DEFAULT_SCHEDULE_PRECHARGE
    precharge_days: float = DEFAULT_SCHEDULE_PRECHARGE_DAYS
    precharge_target_soc_pct: float = DEFAULT_SCHEDULE_PRECHARGE_TARGET_SOC_PCT
    precharge_haircut_pct: float = DEFAULT_SCHEDULE_PRECHARGE_HAIRCUT_PCT
    # Filled per cycle from the deployment config and the driver's live
    # capability; never written by an entity.
    export_limit_kw: float | None = None
    max_battery_charge_kw: float | None = None
    max_battery_discharge_kw: float | None = None
    power_off_available: bool = False


class CycleStep:
    """One pre-DAG contribution to the cycle's ``primary`` dict.

    Subclasses override :meth:`seed` and/or :meth:`persist`; both default to a
    no-op so a step declares only the phase it needs. ``label`` names the step
    in the coordinator's ``_guarded()`` log for the persist phase.
    """

    label: str = "cycle step"

    def seed(self, primary: dict, now: datetime) -> None:
        """Deposit the fallback primary value(s). Infallible and I/O-free."""

    async def persist(self, primary: dict, now: datetime) -> None:
        """Best-effort I/O + post-write re-injection. Runs inside ``_guarded()``."""


class YesterdayRotationStep(CycleStep):
    """Inject yesterday prices/solar and rotate the two-bucket store at rollover.

    Day boundaries are LOCAL so the chart's yesterday/today/tomorrow axis aligns
    with the persisted store: computing from ``now.date()`` (UTC) would leave a
    UTC-offset-sized window after local midnight where the store holds "today's
    UTC date" but the lookup asks for "yesterday LOCAL", silently dropping
    yesterday from the chart.

    ``seed`` mutates ``SolarData.entries`` in place to prepend yesterday's
    stored solar (so the forecast series spans yesterday→tomorrow). ``persist``
    filters today's slices back out and rotates the store — a best-effort write
    that must not abort the cycle now the primaries are already assembled.
    """

    label = "yesterday-bucket rotation"

    def __init__(self, store: PersistentStore, config: SunSaleConfig) -> None:
        """Bind the two-bucket store and config (for the local timezone)."""
        self._store = store
        self._config = config

    def seed(self, primary: dict, now: datetime) -> None:
        """Inject ``YesterdayPrices`` and prepend yesterday's stored solar."""
        local_now = now.astimezone(self._config.local_tz)
        yesterday_str = (local_now.date() - timedelta(days=1)).isoformat()
        buckets = (self._store.value if self._store else None) or YesterdayBuckets()

        # Pricing: pass yesterday in via a primary input; inbound.pricing owns
        # the 72h yesterday→today→tomorrow assembly. Stored data older than
        # yesterday is treated as empty.
        yesterday_pricing_entries = (
            tuple(buckets.yesterday_nordpool)
            if buckets.yesterday_date == yesterday_str
            else ()
        )
        primary[YesterdayPrices] = YesterdayPrices(entries=yesterday_pricing_entries)

        solar_data: SolarData | None = primary.get(SolarData)
        if buckets.yesterday_date == yesterday_str and solar_data is not None:
            solar_data.entries = buckets.yesterday_solar + solar_data.entries

    async def persist(self, primary: dict, now: datetime) -> None:
        """Persist today's slice and rotate yesterday at LOCAL date rollover."""
        nordpool_data: NordpoolData | None = primary.get(NordpoolData)
        solar_data: SolarData | None = primary.get(SolarData)
        if nordpool_data is None or solar_data is None or self._store is None:
            return
        local = self._config.local_tz
        today_str = now.astimezone(local).date().isoformat()
        buckets = self._store.value or YesterdayBuckets()
        today_nordpool = [
            e for e in nordpool_data.entries
            if e.priced
            and e.start.astimezone(local).date().isoformat() == today_str
        ]
        today_solar = [
            e for e in solar_data.entries
            if e.start.astimezone(local).date().isoformat() == today_str
        ]
        new_buckets = rotate_yesterday_buckets(buckets, today_str, today_nordpool, today_solar)
        # The slice changes a few times a day; a rewrite of an equal value is
        # a 38 KiB flash write that records nothing.
        if new_buckets != self._store.value:
            await self._store.save(new_buckets)


class SampleHistoryStep(CycleStep):
    """Append each cycle's reading to its rolling sample-history store.

    Seeds every ``*History`` primary with the un-appended window first so that
    if an append (a disk write) fails, the DAG still receives the key and the
    cycle — including the inverter dispatch — proceeds. Each spec's append is
    guarded independently so one store's failure cannot skip the others.
    """

    label = "sample histories"

    def __init__(self, history_stores: dict[str, PersistentStore], guard: GuardFactory) -> None:
        """Bind the rolling-history store registry and the per-item guard."""
        self._history_stores = history_stores
        self._guard = guard

    def seed(self, primary: dict, now: datetime) -> None:
        """Seed each spec's history primary with its current (un-appended) window."""
        for spec in SAMPLE_HISTORY_SPECS:
            store = self._history_stores.get(spec.storage_key)
            primary[spec.history_type] = spec.build_history(store)

    async def persist(self, primary: dict, now: datetime) -> None:
        """Append this cycle's reading per spec, re-injecting the updated window."""
        for spec in SAMPLE_HISTORY_SPECS:
            store = self._history_stores.get(spec.storage_key)
            with self._guard(f"history append {spec.storage_key}"):
                await append_and_inject(
                    spec, store, primary, primary.get(spec.reading_type), now,
                )


class DerivedSampleStep(CycleStep):
    """Compose and append the cross-stream derived-power sample.

    Combines AC-port + backup + battery (carrying battery_power + grid_net) + PV
    into one synchronised tuple, persisted as a rolling history so the
    consumption + losses observers can power-average per slot. The composer
    returns ``None`` when any source is unavailable this cycle — a partial sample
    would bias the per-slot mean asymmetrically. Must run after the translators
    have populated the four reading primaries.
    """

    label = "derived-power append"

    def __init__(self, history_stores: dict[str, PersistentStore]) -> None:
        """Bind the rolling-history store registry (for the derived store)."""
        self._history_stores = history_stores

    def _store(self) -> PersistentStore | None:
        """Return the derived-power history store, or None before setup."""
        return self._history_stores.get(STORAGE_KEY_DERIVED_POWER)

    def seed(self, primary: dict, now: datetime) -> None:
        """Seed the derived-power history primary with its current window."""
        primary[DERIVED_POWER_SPEC.history_type] = DERIVED_POWER_SPEC.build_history(self._store())

    async def persist(self, primary: dict, now: datetime) -> None:
        """Compose this cycle's derived sample and append it (re-injecting)."""
        derived_sample = build_derived_power_sample(
            now=now,
            ac_port=primary.get(AcPortPowerReading),
            backup=primary.get(BackupPowerReading),
            battery=primary.get(BatteryReading),
            pv=primary.get(PvPowerReading),
        )
        await append_and_inject(
            DERIVED_POWER_SPEC, self._store(), primary, derived_sample, now,
        )


class RecorderResampleStep(CycleStep):
    """Lift the observer streams to the inverter's native update rate.

    The resampler fetches only the recorder rows since the last cycle, keeps a
    trimmed in-memory buffer per source sensor, and rebuilds the full-resolution
    samples — merged into each stream's primary before the DAG averages them per
    slot. Best-effort: on recorder failure the coarse per-tick primaries seeded
    by :class:`SampleHistoryStep` / :class:`DerivedSampleStep` are used as-is, so
    this step **must run after** those two have seeded the four history keys.
    The whole thing is ``persist`` (recorder I/O); ``seed`` is a no-op.
    """

    label = "recorder resample"

    _MERGE_TARGETS: tuple[tuple[str, type], ...] = (
        ("pv", PvPowerHistory),
        ("grid_import", GridImportPowerHistory),
        ("grid_export", GridExportPowerHistory),
        ("derived", DerivedPowerHistory),
    )

    def __init__(self, hass: HomeAssistant, resampler: RecorderResampler, config: SunSaleConfig) -> None:
        """Bind HA (for recorder reads), the resampler, and config."""
        self._hass = hass
        self._resampler = resampler
        self._config = config

    async def persist(self, primary: dict, now: datetime) -> None:
        """Resample the observer streams and merge into the history primaries."""
        local_midnight = now.astimezone(self._config.local_tz).replace(
            hour=0, minute=0, second=0, microsecond=0,
        )
        resample_start = local_midnight.astimezone(UTC) - timedelta(days=1)
        resampled = await self._resampler.update(self._hass, resample_start, now)
        for key, history_type in self._MERGE_TARGETS:
            extra = resampled.get(key)
            if not extra:
                continue
            current = primary.get(history_type)
            existing = current.samples if current is not None else ()
            primary[history_type] = history_type(
                samples=merge_by_timestamp(existing, extra),
            )


class BuyOrderStep(CycleStep):
    """Count the buy order down by the energy the battery really charged from the grid.

    Runs after :class:`RecorderResampleStep`, so the derived-power history holds
    every sample the inverter published. ``seed`` is the one place the remainder
    is decremented (pure: stored order + history + ``now``) and injects the
    order as a primary; ``persist`` saves it when it changed. The user's writes
    go through the coordinator; the store holds the one record both write.
    """

    label = "buy order"

    def __init__(self, store: PersistentStore) -> None:
        """Bind the buy-order store."""
        self._store = store

    def seed(self, primary: dict, now: datetime) -> None:
        """Inject the stored order counted down to ``now`` (``None`` when none is placed)."""
        order: BuyOrder | None = self._store.value if self._store else None
        if order is not None:
            order = _counted_down(order, primary.get(DerivedPowerHistory), now)
        primary[BuyOrder] = order

    async def persist(self, primary: dict, now: datetime) -> None:
        """Save the counted-down order when it differs from the stored one."""
        order: BuyOrder | None = primary.get(BuyOrder)
        if order is not None and self._store is not None and order != self._store.value:
            await self._store.save(order)


def _counted_down(
    order: BuyOrder, history: DerivedPowerHistory | None, now: datetime,
) -> BuyOrder:
    """Return ``order`` with the grid→battery energy since it was last counted taken off.

    Args:
        order: The stored order.
        history: Derived-power samples including this cycle's; ``None`` counts nothing.
        now: Cycle time; the new ``counted_until``.

    Returns:
        The order with ``remaining_kwh`` reduced by the energy bought in
        ``[counted_until, now)`` and at 0 from the deadline on; unchanged once
        spent or when ``now`` is not past ``counted_until``.
    """
    if not order.remaining_kwh > 0.0 or now <= order.counted_until:
        return order
    if now >= order.deadline:
        return replace(order, remaining_kwh=0.0, counted_until=now)
    bought = (
        bought_kwh_between(history, order.counted_until, now) if history is not None else 0.0
    )
    return replace(
        order, remaining_kwh=max(0.0, order.remaining_kwh - bought), counted_until=now,
    )


class PreRolloverSnapshotStep(CycleStep):
    """Capture per-side today-total counters within the late-evening window.

    Gives the next-day bake-in an authoritative value when no dedicated
    yesterday-total sensor is mapped. ``seed`` injects the current (pre-capture)
    history so the DAG always receives the key — it consumes this via
    ``ctx.require``, so a missing key would raise ``MissingDependencyError``.
    ``persist`` captures, saves
    on change, and re-injects the post-capture history.
    """

    label = "pre-rollover snapshot capture"

    def __init__(self, store: PersistentStore, config: SunSaleConfig) -> None:
        """Bind the counter-snapshot store and config (for the local timezone)."""
        self._store = store
        self._config = config

    def _current(self) -> CounterSnapshotHistory:
        """Return the stored snapshot history, or an empty one before first save."""
        return (self._store.value if self._store else None) or CounterSnapshotHistory(records=())

    def seed(self, primary: dict, now: datetime) -> None:
        """Seed the counter-snapshot primary with the pre-capture history."""
        primary[CounterSnapshotHistory] = self._current()

    async def persist(self, primary: dict, now: datetime) -> None:
        """Capture within the rollover window and re-inject the updated history."""
        if self._store is None:
            return
        current = self._current()
        updated = maybe_capture_snapshots(
            snapshot_history=current,
            sources=[
                (GENERATION_SIDE_ID, primary.get(GenerationReading)),
                (GRID_IMPORT_SIDE_ID, primary.get(GridImportTodayReading)),
                (GRID_EXPORT_SIDE_ID, primary.get(GridExportTodayReading)),
            ],
            now=now,
            local_tz=self._config.local_tz,
            retention_days=COUNTER_SNAPSHOT_HISTORY_RETENTION_DAYS,
        )
        # Inject the computed history before the (best-effort) save so the DAG
        # sees this cycle's capture even if the disk write then fails.
        primary[CounterSnapshotHistory] = updated
        if updated is not current:
            await self._store.save(updated)


class WeatherStep(CycleStep):
    """Fetch the daily weather forecast feeding the week-ahead price forecast.

    Throttled rather than fetched every cycle: the source publishes a daily
    forecast that changes a few times a day, so re-asking every five minutes
    would be pure overhead. The cached value is re-seeded in between, and any
    failure leaves an empty forecast — the price forecast treats weather as an
    optional accuracy input and falls back to its climatology baseline.
    """

    label = "weather forecast"

    def __init__(self, hass: HomeAssistant, translator: WeatherTranslator, config: SunSaleConfig) -> None:
        """Bind HA, the weather translator, and config (for the local timezone)."""
        self._hass = hass
        self._translator = translator
        self._config = config
        self._cached = WeatherForecastData()
        self._fetched_at: datetime | None = None

    def seed(self, primary: dict, now: datetime) -> None:
        """Seed the cached forecast so the key always exists."""
        primary[WeatherForecastData] = self._cached

    async def persist(self, primary: dict, now: datetime) -> None:
        """Refresh the forecast when the cache has aged out, then re-inject."""
        stale = (
            self._fetched_at is None
            or (now - self._fetched_at) >= timedelta(minutes=WEATHER_REFRESH_MINUTES)
        )
        if stale:
            fetched = await self._translator.fetch(self._hass, self._config.local_tz)
            # Keep the previous forecast on a failed or empty fetch rather than
            # blanking a usable one; the days it covers are still valid.
            if fetched.days:
                self._cached = fetched
            self._fetched_at = now
        primary[WeatherForecastData] = self._cached


class StoredPrimariesStep(CycleStep):
    """Inject the read-only stored primaries the DAG consumes each cycle.

    Pure seeds — every value is read straight from a store (or the sun.sun
    entity) with its empty fallback; there is no persist phase. ``MonthlyBillState``
    is injected raw (``None`` is meaningful — the bill node distinguishes "no
    ledger yet" from "empty ledger"). The prior-cycle ``InverterModeHistory`` tip
    is a few minutes stale (re-written downstream in ``_dispatch_inverter_mode``),
    which is harmless: only the in-progress slot is affected and it is still
    accumulating anyway.
    """

    label = "stored primaries"

    def __init__(
        self,
        *,
        baked_store: PersistentStore,
        monthly_bill_store: PersistentStore,
        price_history_store: PersistentStore,
        price_curve_store: PersistentStore,
        mode_history_store: PersistentStore,
        sell_average_store: PersistentStore | None = None,
        buy_average_store: PersistentStore | None = None,
    ) -> None:
        """Bind the read-only stores."""
        self._baked_store = baked_store
        self._monthly_bill_store = monthly_bill_store
        self._price_history_store = price_history_store
        self._price_curve_store = price_curve_store
        self._mode_history_store = mode_history_store
        self._sell_average_store = sell_average_store
        self._buy_average_store = buy_average_store

    def seed(self, primary: dict, now: datetime) -> None:
        """Inject baked/bill/price/mode histories and the running averages."""
        primary[BakedObservedHistory] = (
            self._baked_store.value if self._baked_store else None
        ) or BakedObservedHistory(records=())
        primary[MonthlyBillState] = (
            self._monthly_bill_store.value if self._monthly_bill_store else None
        )
        primary[PriceHistory] = PriceHistory(
            peaks=tuple((self._price_history_store.value or []) if self._price_history_store else []),
        )
        primary[PriceCurveHistory] = (
            self._price_curve_store.value if self._price_curve_store else None
        ) or PriceCurveHistory()
        primary[InverterModeHistory] = (
            self._mode_history_store.value if self._mode_history_store else None
        ) or InverterModeHistory(samples=())
        # Raw: ``None`` (cold start) tells the schedule to seed the average
        # from today's prices.
        primary[RunningSellAverage] = (
            self._sell_average_store.value if self._sell_average_store else None
        )
        primary[RunningBuyAverage] = (
            self._buy_average_store.value if self._buy_average_store else None
        )


class ConsumptionDailyStep(CycleStep):
    """Finalise yesterday's consumption rollup once per local date.

    The finalise hook is idempotent — when yesterday's record already exists only
    trimming runs, so calling every cycle is fine. Runs after
    :class:`RecorderResampleStep` so the finalise sees the full-resolution
    derived history. ``seed`` injects the current rollup; ``persist`` finalises
    (saving on change) and re-injects the latest window for the baseload node.
    """

    label = "consumption-daily finalise"

    def __init__(
        self,
        store: PersistentStore,
        history_stores: dict[str, PersistentStore],
        config: SunSaleConfig,
    ) -> None:
        """Bind the consumption store, history registry, and config."""
        self._store = store
        self._history_stores = history_stores
        self._config = config

    def _current(self) -> ConsumptionDailyBuckets:
        """Return the stored rollup, or an empty one before first save."""
        return (self._store.value if self._store else None) or ConsumptionDailyBuckets(records=())

    def seed(self, primary: dict, now: datetime) -> None:
        """Seed the consumption-daily primary with the current rollup."""
        primary[ConsumptionDailyBuckets] = self._current()

    async def persist(self, primary: dict, now: datetime) -> None:
        """Finalise yesterday's rollup (best-effort) and re-inject the window."""
        derived_store = self._history_stores.get(STORAGE_KEY_DERIVED_POWER)
        if self._store is None or derived_store is None or self._config is None:
            return
        existing = self._store.value or ConsumptionDailyBuckets(records=())
        derived_for_finalise = primary.get(DerivedPowerHistory)
        if derived_for_finalise is None:
            derived_for_finalise = DerivedPowerHistory(
                samples=tuple(derived_store.value or []),
            )
        updated = try_finalise_yesterday_consumption(
            derived_history=derived_for_finalise,
            existing=existing,
            local_tz=self._config.local_tz,
            now=now,
        )
        # Inject the (possibly just-finalised) rollup before the best-effort save
        # so the baseload node sees it even if the disk write then fails.
        primary[ConsumptionDailyBuckets] = updated
        if updated is not existing:
            await self._store.save(updated)


class CapacityStep(CycleStep):
    """Observe battery throughput and inject the current capacity estimate.

    ``seed`` injects the pre-observation estimate so the DAG always has the key.
    ``persist`` builds this cycle's observation (via the coordinator's anchor-aware
    ``build_observation`` — kept there because it manages cross-cycle anchor
    state and is unit-tested directly), feeds it to the shared estimator, saves,
    and re-injects the post-observation estimate. The estimator object is shared
    with the sensors, so it is injected, not owned.
    """

    label = "capacity observation"

    def __init__(
        self,
        estimator: CapacityEstimator,
        capacity_store: PersistentStore,
        build_observation: Callable[[BatteryReading, datetime], CapacityObservation | None],
    ) -> None:
        """Bind the shared estimator, its store, and the observation builder."""
        self._estimator = estimator
        self._capacity_store = capacity_store
        self._build_observation = build_observation

    def _inject(self, primary: dict) -> None:
        """Inject the estimator's current capacity as a primary."""
        primary[EstimatedCapacity] = EstimatedCapacity(
            value_kwh=self._estimator.estimated_capacity_kwh,
        )

    def seed(self, primary: dict, now: datetime) -> None:
        """Seed the pre-observation capacity estimate."""
        self._inject(primary)

    async def persist(self, primary: dict, now: datetime) -> None:
        """Add this cycle's observation (best-effort save) and re-inject."""
        current_reading: BatteryReading | None = primary.get(BatteryReading)
        if current_reading is None:
            return
        obs = self._build_observation(current_reading, now)
        if obs is None:
            return
        self._estimator.add_observation(obs)
        # Re-inject the post-observation estimate before the best-effort save so
        # the DAG sees it even if the disk write then fails (the estimator is
        # already mutated in memory regardless).
        self._inject(primary)
        if self._capacity_store is not None:
            await self._capacity_store.save(self._estimator)


class SchedulePolicyStep(CycleStep):
    """Build the clamped ``SchedulePolicy`` from the user-set knobs.

    Pure seed — reads the switch/number knobs through the injected reader and
    clamps the numeric ones into their valid ranges. No I/O.
    """

    label = "schedule policy"

    def __init__(self, read_knobs: Callable[[], ScheduleKnobs]) -> None:
        """Bind the knob-reader callable."""
        self._read_knobs = read_knobs

    def seed(self, primary: dict, now: datetime) -> None:
        """Inject the clamped schedule policy."""
        k = self._read_knobs()
        primary[SchedulePolicy] = SchedulePolicy(
            use_standby=k.use_standby,
            allow_grid_charging=k.allow_grid_charging,
            allow_feed_in=k.allow_feed_in,
            allow_discharge_to_grid=k.allow_discharge_to_grid,
            load_reserve_enabled=k.load_reserve_enabled,
            load_reserve_days=int(round(_clamp(
                k.load_reserve_days,
                SCHEDULE_LOAD_RESERVE_DAYS_MIN,
                SCHEDULE_LOAD_RESERVE_DAYS_MAX,
            ))),
            discharge_gate_enabled=k.discharge_gate_enabled,
            overfill_boost=_clamp(
                k.overfill_boost_pct,
                SCHEDULE_OVERFILL_BOOST_PCT_MIN,
                SCHEDULE_OVERFILL_BOOST_PCT_MAX,
            ) / 100.0,
            feed_in_floor_enabled=k.feed_in_floor_enabled,
            precharge_enabled=k.precharge_enabled,
            precharge_days=int(round(_clamp(
                k.precharge_days,
                SCHEDULE_PRECHARGE_DAYS_MIN,
                SCHEDULE_PRECHARGE_DAYS_MAX,
            ))),
            precharge_target_soc=_clamp(
                k.precharge_target_soc_pct,
                SCHEDULE_PRECHARGE_TARGET_SOC_PCT_MIN,
                SCHEDULE_PRECHARGE_TARGET_SOC_PCT_MAX,
            ) / 100.0,
            precharge_haircut=_clamp(
                k.precharge_haircut_pct,
                SCHEDULE_PRECHARGE_HAIRCUT_PCT_MIN,
                SCHEDULE_PRECHARGE_HAIRCUT_PCT_MAX,
            ) / 100.0,
            mode_change_penalty_eur_per_kwh=_clamp(
                k.mode_change_penalty_eur_per_kwh,
                SCHEDULE_MODE_CHANGE_PENALTY_MIN,
                SCHEDULE_MODE_CHANGE_PENALTY_MAX,
            ),
            profitability_tilt_alpha=_clamp(
                k.profitability_tilt_alpha,
                SCHEDULE_PROFITABILITY_TILT_ALPHA_MIN,
                SCHEDULE_PROFITABILITY_TILT_ALPHA_MAX,
            ),
            terminal_value_discount=_clamp(
                k.terminal_value_discount,
                SCHEDULE_TERMINAL_VALUE_DISCOUNT_MIN,
                SCHEDULE_TERMINAL_VALUE_DISCOUNT_MAX,
            ),
            max_discharge_to_grid_kw=(
                _clamp(
                    k.max_discharge_to_grid_kw,
                    SCHEDULE_MAX_DISCHARGE_TO_GRID_KW_MIN,
                    SCHEDULE_MAX_DISCHARGE_TO_GRID_KW_MAX,
                )
                if k.max_discharge_to_grid_kw is not None
                else None
            ),
            # Deployment config from the config flow, not a user-set entity
            # knob — passed through unclamped.
            export_limit_kw=k.export_limit_kw,
            # Hardware-resolved battery legs; already reduced against config by
            # the coordinator, so no further clamping here.
            max_battery_charge_kw=k.max_battery_charge_kw,
            max_battery_discharge_kw=k.max_battery_discharge_kw,
            power_off_available=k.power_off_available,
        )
