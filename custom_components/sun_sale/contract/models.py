"""Shared data structures for sunSale. No logic, no HA imports."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, tzinfo
from enum import Enum

from .const import (
    DEFAULT_SCHEDULE_ALLOW_DISCHARGE_TO_GRID,
    DEFAULT_SCHEDULE_ALLOW_FEED_IN,
    DEFAULT_SCHEDULE_ALLOW_GRID_CHARGING,
    DEFAULT_SCHEDULE_DISCHARGE_GATE,
    DEFAULT_SCHEDULE_FEED_IN_FLOOR,
    DEFAULT_SCHEDULE_LOAD_RESERVE,
    DEFAULT_SCHEDULE_LOAD_RESERVE_DAYS,
    DEFAULT_SCHEDULE_MODE_CHANGE_PENALTY_EUR_PER_KWH,
    DEFAULT_SCHEDULE_OVERFILL_BOOST_PCT,
    DEFAULT_SCHEDULE_PRECHARGE,
    DEFAULT_SCHEDULE_PRECHARGE_DAYS,
    DEFAULT_SCHEDULE_PRECHARGE_HAIRCUT_PCT,
    DEFAULT_SCHEDULE_PRECHARGE_TARGET_SOC_PCT,
    DEFAULT_SCHEDULE_PROFITABILITY_TILT_ALPHA,
    DEFAULT_SCHEDULE_TERMINAL_VALUE_DISCOUNT,
    DEFAULT_SCHEDULE_USE_STANDBY,
)


@dataclass(frozen=True)
class PriceEntry:
    """Spot/import price for one time slot, from any price source.

    ``price_eur_kwh`` is the per-slot import (buy-side) market price.
    ``export_price_eur_kwh`` is an optional *separate* live export price for
    markets that publish a distinct feed-in stream (UK Octopus Outgoing, AU
    Amber feed-in); it is None for single-feed sources (Nordpool, ENTSO-e). A
    dynamic sell price uses it in place of ``price_eur_kwh`` where it is set.

    ``priced`` is False on a *placeholder* entry: one that exists only to hold
    a position in the slot grid because the market price for it is not known
    (tomorrow not published yet, or the price feed is unavailable). Its
    ``price_eur_kwh`` is a filler zero and must never be traded or billed on —
    see :class:`PriceSlot`.

    ``forecast`` is True on a placeholder the price-forecast engine has filled
    in: still ``priced=False``, but carrying the engine's predicted spot rather
    than a fabricated zero. See :class:`PriceSlot` for what may act on it.
    """
    start: datetime
    end: datetime
    price_eur_kwh: float
    export_price_eur_kwh: float | None = None
    priced: bool = True
    forecast: bool = False


@dataclass(frozen=True)
class TariffSwitch:
    """One switch point of a daily grid-fee schedule.

    The tariff applies from ``start_minute`` until the next switch's start,
    wrapping past midnight, so a schedule always covers 24 h.
    """
    start_minute: int  # Minutes from local midnight (0–1439)
    tariff: int        # 1-based grid-fee tariff number (T1 … T4)


@dataclass(frozen=True)
class DaySchedule:
    """Which grid-fee tariff is active when, for one season and day type."""
    season: str    # "all" | "summer" | "winter"
    day_type: str  # "workday" | "weekend" | "holiday"
    switches: tuple[TariffSwitch, ...]  # sorted by start_minute


@dataclass(frozen=True)
class PriceFormula:
    """One side (buy or sell) of the tariff: energy, markup, grid fee, VAT.

    Buy: ``(energy + markup + grid_fee) × (1 + vat)``; sell: ``(energy −
    markup − grid_fee) × (1 − vat)`` (see inbound/tariff.py). ``energy`` is
    the market price when ``energy_mode`` is dynamic, else ``fixed_price``.
    ``grid_fees`` holds 1, 2 or 4 per-kWh fees; with more than one, the
    ``schedules`` say which is active per season / day type / time of day,
    and a day type without a schedule of its own falls back to T1.
    """
    energy_mode: str = "dynamic"      # "dynamic" (market price) | "fixed"
    fixed_price: float = 0.0          # per kWh, the energy price when fixed
    markup: float = 0.0               # per kWh
    vat: float = 0.0                  # fractional, e.g. 0.21 for 21 %
    grid_fees: tuple[float, ...] = (0.0,)  # per kWh, T1 first
    seasons: bool = False             # separate summer / winter schedules
    weekends: bool = False            # Sat/Sun get their own schedule
    holidays: bool = False            # public holidays get their own schedule
    summer_start: tuple[int, int] = (4, 1)   # (month, day) the summer schedule starts
    winter_start: tuple[int, int] = (11, 1)  # (month, day) the winter schedule starts
    schedules: tuple[DaySchedule, ...] = ()


@dataclass(frozen=True)
class TariffConfig:
    """User-configured tariff: one price formula per direction."""
    buy: PriceFormula = field(default_factory=PriceFormula)
    sell: PriceFormula = field(default_factory=PriceFormula)


@dataclass(frozen=True)
class TariffResult:
    """Computed effective buy/sell prices for one hour."""
    hour: datetime
    spot_price: float
    buy_price: float   # Total cost to buy 1 kWh from grid (EUR/kWh)
    sell_price: float  # Total revenue from selling 1 kWh to grid (EUR/kWh)


@dataclass(frozen=True)
class BatteryConfig:
    """User-configured battery parameters (immutable)."""
    nominal_capacity_kwh: float
    purchase_price_eur: float
    rated_cycle_life: int
    max_charge_power_kw: float
    max_discharge_power_kw: float
    min_soc: float               # Minimum SoC to maintain (0.0–1.0)
    max_soc: float               # Maximum SoC to charge to (0.0–1.0)
    round_trip_efficiency: float  # e.g. 0.90 for 90%
    nominal_voltage_v: float = 48.0  # DC bus voltage; used for kW→A conversion on Solis


@dataclass(frozen=True)
class Limit:
    """One control point's resolved writable bound.

    The platform-neutral answer to "what will the hardware accept here", read
    live from whatever the platform's actuator advertises (on Solis: a
    ``number`` entity's ``min``/``max`` attributes, which upstream resolves from
    BMS mirror registers and may therefore change between cycles).

    ``known=False`` means no bound could be resolved at all — the entity is
    unmapped or missing from the state machine — which is distinct from a
    resolved bound that happens to be open on one side (``low``/``high`` of
    ``None``). Callers must not treat an unresolvable bound as "unconstrained":
    the write would still be rejected or clamped downstream.
    """
    low: float | None
    high: float | None
    known: bool

    def clamp(self, value: float) -> float:
        """Return ``value`` reduced into this bound.

        Args:
            value: Desired target in the control point's own unit.

        Returns:
            ``value`` bounded by ``low``/``high``; unchanged when this limit is
            not ``known`` or advertises no bound on the relevant side.
        """
        if not self.known:
            return value
        clamped = value
        if self.low is not None:
            clamped = max(clamped, self.low)
        if self.high is not None:
            clamped = min(clamped, self.high)
        return clamped

    @property
    def constrains(self) -> bool:
        """Return whether this limit actually bounds anything."""
        return self.known and (self.low is not None or self.high is not None)


UNKNOWN_LIMIT = Limit(low=None, high=None, known=False)


@dataclass(frozen=True)
class InverterCapability:
    """What the inverter will actually accept, resolved live each cycle.

    The platform-neutral projection of the per-control-point :class:`Limit`s
    into the kW vocabulary the planner speaks, so the DP can plan against the
    hardware's real envelope instead of the configured one. Powers are
    magnitudes (always ≥ 0).

    ``None`` on any field means "no bound resolved" — either genuinely
    unconstrained or unreadable; ``degraded`` names the control points whose
    bound could not be read, so the panel and the integration check can tell
    those two apart.

    ``battery_charge_limit_kw`` / ``battery_discharge_limit_kw`` are a different
    kind of bound: what the battery (its BMS) accepts *right now*, read live,
    not a control-point ceiling. They only reduce the planner's battery legs;
    commanded power never sees them. ``None`` = the platform does not expose the
    limit or it is unreadable. ``0.0`` is a real reading and is taken literally
    (the battery accepts nothing in that direction at the moment).

    ``power_off_available`` is whether the driver can power the inverter off for
    StandBy (Solis: its power switch and power-state readback are both mapped);
    the planner offers StandBy at night only where it is ``True``.
    """
    max_battery_charge_kw: float | None
    max_battery_discharge_kw: float | None
    max_export_kw: float | None
    max_grid_discharge_kw: float | None
    resolved_at: datetime
    degraded: tuple[str, ...] = ()
    battery_charge_limit_kw: float | None = None
    battery_discharge_limit_kw: float | None = None
    power_off_available: bool = False

    @staticmethod
    def reduce(configured: float | None, capable: float | None) -> float | None:
        """Return the binding value of a configured cap and a resolved capability.

        Capability may only *reduce* a configured cap, never raise it: the
        config expresses operator intent (or a deliberately conservative
        limit), while capability expresses a hardware ceiling. ``None`` on
        either side means that side does not constrain.

        Args:
            configured: The configured/planned cap in kW, or ``None``.
            capable: The resolved hardware ceiling in kW, or ``None``.

        Returns:
            The smaller of the two, or whichever one is not ``None``.
        """
        if configured is None:
            return capable
        if capable is None:
            return configured
        return min(configured, capable)


@dataclass
class BatteryState:
    """Current observed battery state."""
    soc: float                       # 0.0–1.0
    estimated_capacity_kwh: float    # Learned usable capacity


@dataclass(frozen=True)
class BatteryStatus:
    """Normalised battery snapshot: configured limits + current telemetry.

    Produced by `inbound/battery.py` from BatteryConfig + BatteryReading.
    Total capacity is the configured nominal value; remaining capacity is
    derived from the observed SoC.
    """
    total_capacity_kwh: float
    max_charge_power_kw: float
    max_discharge_power_kw: float
    soc: float                       # 0.0–1.0
    remaining_capacity_kwh: float    # soc * total_capacity_kwh


@dataclass(frozen=True)
class SolarForecast:
    """Predicted solar generation for one hour."""
    start: datetime
    end: datetime
    generation_kwh: float


@dataclass(frozen=True)
class ScheduleSlot:
    """One slot of the optimised battery schedule.

    ``mode`` is the Solis StorageMode the inverter should enter for this slot.
    The DP scheduler in ``pipeline/schedule.py`` picks it directly from per-slot
    physics (``pipeline/slot_physics.simulate_slot``).

    ``spillover_kwh`` is a planned energy like ``expected_soc_after``, defined by
    ``slot_physics.spillover_kwh``; it is reported only and no dispatch code reads it.

    ``stage`` names the planner stage (see ``pipeline/schedule.py``) that chose a
    GridCharge or Discharge slot: 1 overfill, 2 stock-up, 3 house reserve,
    4 buy order, 5 sell bar, 6 profit. ``None`` for every solar-routing slot. It
    is reported only and no dispatch code reads it.
    """
    start: datetime
    end: datetime
    mode: StorageMode          # forward ref — StorageMode is defined later in this file
    power_kw: float              # Energy exchanged in this slot (kWh at 1h resolution)
    expected_soc_after: float    # Predicted battery SoC at end of slot
    expected_profit_eur: float   # Profit (negative = cost) from this action
    reason: str                  # Human-readable explanation
    spillover_kwh: float = 0.0   # Solar kWh the plan cannot store or sell for money (>=0)
    stage: int | None = None     # Planner stage that chose a grid slot; None for solar routing


@dataclass(frozen=True)
class TerminalValuation:
    """How the DP valued battery charge left at the end of the horizon.

    Storage kWh above the planning floor are worth ``reserve_eur_kwh`` each up
    to ``reserve_kwh`` (the load reserve — house load the next days' solar will
    not cover), ``precharge_eur_kwh`` each up to ``precharge_kwh`` (what the
    plain plan ends with plus the energy still missing to the precharge target)
    and ``flat_eur_kwh`` each above both. Where the reserves overlap the higher price applies.
    Both sizes 0 is the single flat value the planner always used.

    ``hold_kwh`` / ``hold_eur_kwh`` is a third tier used only by the overfill and
    profit stages' own DPs (never reported): the energy the plan so far ends with,
    priced above any sell so the stage may trade it in the middle of the horizon
    but not leave it short at the end.
    """
    reserve_kwh: float       # storage-side kWh valued at reserve_eur_kwh
    reserve_eur_kwh: float   # EUR per storage kWh inside the reserve
    flat_eur_kwh: float      # EUR per storage kWh above the reserves
    precharge_kwh: float = 0.0       # storage-side kWh valued at precharge_eur_kwh
    precharge_eur_kwh: float = 0.0   # EUR per storage kWh inside the precharge
    hold_kwh: float = 0.0            # storage-side kWh valued at hold_eur_kwh
    hold_eur_kwh: float = 0.0        # EUR per storage kWh inside the hold


@dataclass(frozen=True)
class RunningSellAverage:
    """Persisted primary: the running sell-price average, as of one local day.

    Each local day it moves to ``0.9 × previous + 0.1 × yesterday's realized
    sell price`` — the kWh-weighted mean sell price of the slots the battery
    really discharged to the grid in
    (``pipeline.discharge_gate.fold_running``). ``day`` is the watermark
    that makes the update happen once per day however often the cycle runs.
    """
    value_eur_kwh: float
    day: date


@dataclass(frozen=True)
class DischargeGate:
    """What the discharge gate did to a plan (``SchedulePolicy.discharge_gate_enabled``).

    ``average`` is carried even while the gate is off, because it is the value
    the coordinator persists. ``active`` says the gate shaped this plan.
    ``overfill_gain_eur`` is what stage 1 (overfill) added (0 when no overfill was
    expected or no sale made room for it): stored energy sold in the best-priced
    slots, even under the bar, because the sun refills it. ``round_trip_gain_eur``
    is what stage 6 (profit) added on top of the plan before it (0 when it found
    nothing): buy→sell and sell→buy pairs inside the known prices that the
    Discharge bar alone had ruled out.
    """
    average: RunningSellAverage | None = None
    active: bool = False
    round_trip_gain_eur: float = 0.0
    overfill_gain_eur: float = 0.0


@dataclass(frozen=True)
class FeedInFloor:
    """What the feed-in floor did to a plan (``SchedulePolicy.feed_in_floor_enabled``).

    ``floor_eur_kwh`` is the sell price below which FeedIn is not offered
    (``None`` while there is no running average or FeedIn is not in the action
    set). ``active`` says the floor shaped this plan; ``overfill`` says it was
    armed but the plan with the floor would have filled the battery, so the plain
    plan was kept — exporting is then what the surplus has to do anyway.
    """
    floor_eur_kwh: float | None = None
    active: bool = False
    overfill: bool = False


@dataclass(frozen=True)
class HouseReserve:
    """What stage 3 (house reserve) did to a plan (``SchedulePolicy.load_reserve_enabled``).

    ``reserve_kwh`` is the storage kWh the next days' house load needs beyond the
    horizon and ``house_kwh`` the grid kWh the house would buy for the same hours.
    ``saving_ratio`` is their quotient: the grid kWh one stored kWh saves later,
    learned per install (the round-trip efficiency when nothing is learned).
    ``value_eur_kwh`` is the price a stored kWh of the reserve is worth from this
    stage on. ``end_kwh_before`` is the energy above the floor the plan so far
    ends with (``None`` when the stage did not look at a plan: grid charging not
    allowed, or no plan to compare); ``remainder_kwh`` is what that leaves of
    the reserve. ``active`` says the stage solved a plan that buys the remainder.
    """
    reserve_kwh: float
    house_kwh: float
    saving_ratio: float
    value_eur_kwh: float
    end_kwh_before: float | None = None
    remainder_kwh: float = 0.0
    active: bool = False


@dataclass(frozen=True)
class BuyOrder:
    """Persisted primary: the stakeholder's buy order (stage 4), one record.

    ``placed_kwh`` is the energy ordered and ``remaining_kwh`` what is still to
    buy: it counts down from the energy the battery really charged from the grid
    in ``(placed_at, counted_until]`` and drops to 0 at ``deadline``. The deadline
    is fixed when the order is placed (placing time + hours) and moves only when
    the hours are changed. An order with ``remaining_kwh`` of 0 is spent or
    cancelled; cancelling stores one with ``placed_kwh`` 0.
    """
    placed_kwh: float
    placed_at: datetime
    deadline: datetime
    remaining_kwh: float
    counted_until: datetime


@dataclass(frozen=True)
class BuyOrderPlan:
    """What stage 4 (buy order) did to a plan.

    ``remaining_kwh`` and ``deadline`` are the order as the plan saw it.
    ``boundary`` is the last slot end at or before the deadline (the end of the
    plan when the deadline is later), where the order's energy is due; ``None``
    when the deadline lies before the first slot's end. ``price_eur_kwh`` is the
    price a stored kWh is worth at ``boundary``, set above the dearest buy in the
    window so the cheapest slots fill first. ``planned_kwh`` is the storage kWh
    the stage's GridCharge slots charge. ``active`` says the stage solved a plan
    (the window holds a slot and GridCharge is allowed).
    """
    remaining_kwh: float
    deadline: datetime
    boundary: datetime | None = None
    price_eur_kwh: float = 0.0
    planned_kwh: float = 0.0
    active: bool = False


@dataclass(frozen=True)
class RunningBuyAverage:
    """Persisted primary: the running buy-price average, as of one local day.

    The buy-side twin of :class:`RunningSellAverage` — the same ``0.9 × previous
    + 0.1 × yesterday's realized`` fold over the slots the battery really charged
    from the grid in, once per local day
    (``pipeline.discharge_gate.fold_running``).
    """
    value_eur_kwh: float
    day: date


@dataclass(frozen=True)
class Precharge:
    """What the precharge did to a plan (``SchedulePolicy.precharge_enabled``).

    ``average`` is carried even while the feature is off, because it is the
    value the coordinator persists. From ``plan_precharge`` ``active`` means
    *armed* — the sun-only walk peaks under ``target_soc`` and a confirmed slot
    buys below the average; ``optimize_schedule`` then keeps it only if the plain
    plan's own peak is under the target too, and re-plans with the shortfall
    valued at the horizon end. ``peak_soc`` is the highest SoC reached without
    the precharge (walk and plain plan) and ``shortfall_kwh`` its gap to the
    target, for display. ``haircut`` is the fraction the forecast sun is assumed
    to run high by: the walk and stage 2's (stock-up) DP both plan on
    ``solar × (1 − haircut)``.
    """
    average: RunningBuyAverage | None = None
    active: bool = False
    haircut: float = 0.0                    # fraction taken off the forecast sun
    target_soc: float = 0.0                 # fraction
    peak_soc: float | None = None           # highest SoC of the sun-only walk
    shortfall_kwh: float = 0.0              # storage-side kWh the walk misses


@dataclass
class Schedule:
    """Complete battery optimization result."""
    slots: list[ScheduleSlot]
    total_expected_profit_eur: float
    degradation_cost_per_kwh: float
    computed_at: datetime
    # None on the degenerate paths (no slots, no SoC envelope) where no
    # terminal value was applied.
    terminal: TerminalValuation | None = None
    # Always set by ``optimize_schedule`` (even for an empty plan) so the
    # coordinator can persist the running average; None only for hand-built
    # schedules.
    gate: DischargeGate | None = None
    # Same contract as ``gate``: always set by ``optimize_schedule``, carrying
    # the buy-price average the coordinator persists.
    precharge: Precharge | None = None
    # None unless the feed-in floor is switched on (and the plan got past the
    # degenerate early returns).
    feed_in_floor: FeedInFloor | None = None
    # None while Load Reserve is off.
    house_reserve: HouseReserve | None = None
    # None while there is no buy order to fill.
    buy_order: BuyOrderPlan | None = None


@dataclass(frozen=True)
class SchedulePolicy:
    """User-tunable flags + numeric knobs constraining the DP scheduler.

    Action-set toggles:
        ``use_standby`` — when False, StandBy is removed from the DP action set
            so the planner falls back to SelfUse at night and the battery stays
            available to cover load. When True, StandBy (the inverter's
            power-off) is offered in slots with the sun below the horizon, at any
            SoC, and taken only where it beats keeping the inverter on; without
            ``power_off_available`` there is no StandBy.
        ``allow_grid_charging`` — when False, GridCharge is removed; the planner
            never force-charges the battery from the grid no matter how cheap
            import becomes.
        ``allow_feed_in`` — when False, FeedIn-priority is removed; export still
            happens through SelfUse when there is over-cap solar surplus.
        ``allow_discharge_to_grid`` — when False, the explicit Discharge-to-grid
            mode is removed; battery can still discharge to cover local load.

    Numeric knobs:
        ``mode_change_penalty_eur_per_kwh`` — EUR per storage-side kWh moved by
            the battery whenever the chosen mode differs from the previous
            slot's. Discourages flapping.
        ``profitability_tilt_alpha`` — strength of the profitability-score bias
            on end-SoC valuation; 0 disables the bias.
        ``terminal_value_discount`` — multiplier applied to the in-horizon
            median sell price when valuing end-of-horizon SoC; 0 disables
            terminal valuation entirely.
        ``export_limit_kw`` — deployment-wide export cap threaded to the DP's
            slot physics so the planner reserves battery headroom for over-cap
            solar instead of planning exports the inverter cannot deliver.
            ``None`` = uncapped (legacy behaviour, and the fallback for a bare
            ``SchedulePolicy()`` in ``ScheduleNode``).
        ``load_reserve_enabled`` — when True, end-of-horizon charge up to the
            next days' household load that forecast solar will not cover is
            valued at the price of buying that load instead of the flat
            sell-side terminal value. Can only make the planner hold more.
        ``load_reserve_days`` — how many days after the horizon end the reserve
            covers. Read only while ``load_reserve_enabled``.
        ``discharge_gate_enabled`` — when True, Discharge-to-grid is offered only
            in slots selling at or above the running sell-price average, and the
            planner assumes a stronger sun than forecast so it leaves room for
            the surplus. ``overfill_boost`` is the fraction added to every
            future slot's solar for that (0.2 = +20 %).
        ``feed_in_floor_enabled`` — when True, FeedIn is offered only in slots
            selling at or above ``running average × efficiency − 2 × wear`` (what a
            kWh stored now fetches when sold at the average), so surplus solar is
            stored rather than exported cheaply. Falls back to the plain plan when
            the battery would fill anyway.
        ``precharge_enabled`` — when True, the next ``precharge_days`` days of
            forecast solar alone would not lift the battery to
            ``precharge_target_soc`` (a fraction), the plain plan's own peak SoC
            falls short too, and a confirmed price slot buys below the running
            buy-price average, the planner buys the deficit (target minus that
            peak) in the cheapest unused slots, as long as they are under the
            average. Can only make the planner hold more. ``precharge_haircut``
            is the fraction the forecast sun is assumed to run high by (0.1 =
            plan on 90 %) for the walk and that purchase.
        ``max_battery_charge_kw`` / ``max_battery_discharge_kw`` — the battery
            legs' live ceilings from ``InverterCapability``, already reduced
            against ``BatteryConfig``. ``ScheduleNode`` substitutes them into the
            config's power limits so the per-slot energy envelope in
            ``slot_physics`` reflects what the hardware accepts rather than what
            was configured. ``None`` = leave ``BatteryConfig`` untouched.
    """
    use_standby: bool = DEFAULT_SCHEDULE_USE_STANDBY
    allow_grid_charging: bool = DEFAULT_SCHEDULE_ALLOW_GRID_CHARGING
    allow_feed_in: bool = DEFAULT_SCHEDULE_ALLOW_FEED_IN
    allow_discharge_to_grid: bool = DEFAULT_SCHEDULE_ALLOW_DISCHARGE_TO_GRID
    mode_change_penalty_eur_per_kwh: float = DEFAULT_SCHEDULE_MODE_CHANGE_PENALTY_EUR_PER_KWH
    profitability_tilt_alpha: float = DEFAULT_SCHEDULE_PROFITABILITY_TILT_ALPHA
    terminal_value_discount: float = DEFAULT_SCHEDULE_TERMINAL_VALUE_DISCOUNT
    max_discharge_to_grid_kw: float | None = None  # None → hardware max
    export_limit_kw: float | None = None  # None → uncapped
    max_battery_charge_kw: float | None = None     # None → use BatteryConfig
    max_battery_discharge_kw: float | None = None  # None → use BatteryConfig
    # Whether the driver can power the inverter off for StandBy, from
    # InverterCapability; never written by an entity. False → no StandBy.
    power_off_available: bool = False
    # Value the next days' uncovered house load at buy price at the horizon end
    # (see pipeline.schedule.load_reserve_kwh). Off → the flat terminal value.
    load_reserve_enabled: bool = DEFAULT_SCHEDULE_LOAD_RESERVE
    load_reserve_days: int = DEFAULT_SCHEDULE_LOAD_RESERVE_DAYS   # days after the horizon end covered
    discharge_gate_enabled: bool = DEFAULT_SCHEDULE_DISCHARGE_GATE
    # Fraction added to the forecast when planning (the knob is in percent).
    overfill_boost: float = DEFAULT_SCHEDULE_OVERFILL_BOOST_PCT / 100.0
    feed_in_floor_enabled: bool = DEFAULT_SCHEDULE_FEED_IN_FLOOR
    precharge_enabled: bool = DEFAULT_SCHEDULE_PRECHARGE
    precharge_days: int = DEFAULT_SCHEDULE_PRECHARGE_DAYS   # days of forecast solar looked at
    # Fraction held at the horizon end, and fraction taken off the forecast sun.
    precharge_target_soc: float = DEFAULT_SCHEDULE_PRECHARGE_TARGET_SOC_PCT / 100.0
    precharge_haircut: float = DEFAULT_SCHEDULE_PRECHARGE_HAIRCUT_PCT / 100.0


@dataclass(frozen=True)
class CapacityObservation:
    """One charge/discharge observation for capacity learning."""
    timestamp: datetime
    soc_start: float
    soc_end: float
    energy_kwh: float   # Measured energy throughput
    direction: str      # "charge" or "discharge"


# ---------------------------------------------------------------------------
# Pipeline stage data contracts (Pricing → Forecast → Calculator → Schedule)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PriceSlot:
    """Effective buy/sell prices for one time slot.

    A slot with ``priced=False`` carries no known market price: it exists only
    so the slot grid keeps spanning the full yesterday→tomorrow window when the
    feed has no data for it.

    Such a slot comes in two kinds, and the difference decides who may act on
    it:

    * ``forecast=False`` — a bare placeholder holding a filler zero. Nothing
      may read its prices at all.
    * ``forecast=True`` — filled from the price-forecast engine's own predicted
      curve for that day (see :mod:`pipeline.price_fill`). Its buy/sell/spot
      are the engine's best estimate, passed through the same tariff formula as
      a real slot, so the *planner* may optimise over it — a predicted price is
      a far better basis for tomorrow's plan than a fabricated 0.00 €/kWh.

    The split by consumer is therefore:

    * ``plannable_slots`` (priced **or** forecast-filled) — calculation and
      schedule, which only ever produce a *plan* that the next cycle revises.
    * ``priced_slots`` (real market prices only) — anything that books a fact:
      monthly bill, price level, profitability, and the price forecast's own
      settled-day statistics. None of these may ever see an estimate.
    * ``slots`` (everything) — consumers that need the grid, not the money:
      the generation and observed series resampling onto it, and the panel.
    """
    start: datetime
    end: datetime
    buy_eur_kwh: float    # effective buy price (spot + fees + tax)
    sell_eur_kwh: float   # effective sell price — can be NEGATIVE
    spot_eur_kwh: float   # raw import/spot price, kept for provenance
    sources: tuple[str, ...]  # (price_source, "tariff") — for diagnostics
    export_eur_kwh: float | None = None  # raw separate export feed (feed mode)
    priced: bool = True  # False = placeholder; never trade or bill on it
    forecast: bool = False  # True = placeholder filled from the forecast engine


@dataclass(frozen=True)
class PriceSeries:
    """Normalised price stream for all known slots.

    The series always spans the full yesterday→tomorrow grid so the generation
    and observed series have somewhere to land; slots the feed had no price for
    are present but carry ``priced=False``.
    """
    slots: tuple[PriceSlot, ...]
    resolution: timedelta
    computed_at: datetime

    @property
    def priced_slots(self) -> tuple[PriceSlot, ...]:
        """Return only the slots carrying a real market price.

        Returns:
            The subset of ``slots`` with ``priced=True`` — what every
            money-deciding consumer should iterate instead of ``slots``.
        """
        return tuple(s for s in self.slots if s.priced)

    @property
    def plannable_slots(self) -> tuple[PriceSlot, ...]:
        """Return the slots a *plan* may be built over.

        Real prices plus the placeholders the forecast engine has filled in —
        see :class:`PriceSlot` for why the planner may use an estimate where
        the billing path may not.

        Returns:
            The subset of ``slots`` with ``priced=True`` or ``forecast=True``.
        """
        return tuple(s for s in self.slots if s.priced or s.forecast)

    def slot_at(self, t: datetime) -> PriceSlot | None:
        """Return the slot covering time t, or None if outside the series.

        Args:
            t: Timezone-aware datetime to look up.

        Returns:
            Matching PriceSlot, or None.
        """
        return next((s for s in self.slots if s.start <= t < s.end), None)

    def window(self, t1: datetime, t2: datetime) -> tuple[PriceSlot, ...]:
        """Return all slots that overlap the half-open interval [t1, t2).

        Args:
            t1: Start of the query window (inclusive).
            t2: End of the query window (exclusive).

        Returns:
            Tuple of overlapping PriceSlots, may be empty.
        """
        return tuple(s for s in self.slots if s.end > t1 and s.start < t2)


class PriceLevel(Enum):
    """How a slot's buy price compares with the rest of its local day."""
    CHEAP = "cheap"
    NORMAL = "normal"
    EXPENSIVE = "expensive"


class EnergyAlert(Enum):
    """A state that outranks the price class on ``sensor.sunsale_price_level``.

    Order is precedence: ``EMERGENCY`` over ``EXCESS`` (see ``pipeline/energy_alert.py``).
    """
    EXCESS = "excess"
    EMERGENCY = "emergency"


class ExcessReason(Enum):
    """Which rule put the sensor in ``EnergyAlert.EXCESS``."""
    SPILLOVER = "spillover"        # battery at or above the mark, solar the plan cannot store or sell
    NEGATIVE_BUY = "negative_buy"  # a negative buy price in view and the plan never reaches min SoC before it


@dataclass(frozen=True)
class ExcessTrigger:
    """The plan slot that triggered ``EnergyAlert.EXCESS``.

    ``start_soc`` is the planned SoC (0-1) at the start of ``slot_start``'s slot.
    """
    reason: ExcessReason
    slot_start: datetime
    start_soc: float


@dataclass(frozen=True)
class EnergyAlertStatus:
    """The verdict of ``pipeline.energy_alert.energy_alert`` and the figures it rested on.

    Every field is ``None`` when its inputs were missing. ``alert`` is what the
    sensor publishes instead of the price class (``None`` = publish the class).
    ``runtime_minutes`` is the household-only runtime to the minimum SoC on the
    learned capacity, ``None`` when it outlasts ``horizon_hours``.
    """
    alert: EnergyAlert | None = None
    excess: ExcessTrigger | None = None
    grid_available: bool | None = None
    min_soc: float | None = None
    remaining_kwh_usable: float | None = None
    runtime_minutes: float | None = None
    emergency_limit_hours: float | None = None
    horizon_hours: int | None = None
    computed_at: datetime | None = None


@dataclass(frozen=True)
class PriceLevelConfig:
    """How slots are classed cheap / expensive (see ``pipeline/price_level.py``).

    ``cheap_share`` / ``expensive_share`` are the fractions (0–1) of each local
    day's slots, by buy-price rank, that count as cheap / expensive. The
    optional absolute limits override the rank: a buy price at or below
    ``cheap_below`` is always cheap, at or above ``expensive_above`` always
    expensive.

    ``excess_mark_soc`` (fraction 0-1) and ``emergency_hours`` are the settings of
    the excess and emergency states (``pipeline/energy_alert.py``); they do not
    touch the price class.
    """
    cheap_share: float = 0.25
    expensive_share: float = 0.25
    cheap_below: float | None = None
    expensive_above: float | None = None
    excess_mark_soc: float = 0.5
    emergency_hours: float = 24.0


@dataclass(frozen=True)
class PriceLevelDay:
    """One local day's rank thresholds.

    ``cheap_threshold`` is the highest buy price still inside the cheap share,
    ``expensive_threshold`` the lowest inside the expensive share; ``None``
    when that share is 0.
    """
    date: date
    slot_count: int
    cheap_threshold: float | None
    expensive_threshold: float | None


@dataclass(frozen=True)
class PriceLevelSlot:
    """One price slot's level.

    ``day`` is the local date the slot was ranked in; ``rank`` is 0 for that
    day's cheapest slot and 1 for its dearest.
    """
    start: datetime
    end: datetime
    day: date
    buy_eur_kwh: float
    level: PriceLevel
    rank: float


@dataclass(frozen=True)
class PriceLevelSeries:
    """Every price slot classed cheap / normal / expensive, for HA to consume."""
    slots: tuple[PriceLevelSlot, ...]
    days: tuple[PriceLevelDay, ...]
    config: PriceLevelConfig
    computed_at: datetime

    def slot_at(self, t: datetime) -> PriceLevelSlot | None:
        """Return the slot covering ``t``, or None when outside the series."""
        return next((s for s in self.slots if s.start <= t < s.end), None)

    def day(self, d: date) -> PriceLevelDay | None:
        """Return the thresholds for local date ``d``, or None when not covered."""
        return next((x for x in self.days if x.date == d), None)

    def next_change(self, t: datetime) -> PriceLevelSlot | None:
        """Return the first slot after ``t`` whose level differs from the current one.

        Args:
            t: Timezone-aware lookup time.

        Returns:
            The slot where the level next changes, or None when the current
            level lasts to the end of the known prices (or ``t`` is uncovered).
        """
        current = self.slot_at(t)
        if current is None:
            return None
        return next((s for s in self.slots if s.start >= current.end and s.level is not current.level), None)


@dataclass(frozen=True)
class GenerationSlot:
    """One price-grid-aligned forecast slot.

    start/end mirror the pricing grid (1h or 15-min). expected_kwh is overlap-weighted
    when the raw forecast resolution differs from the grid.
    """
    start: datetime
    end: datetime
    expected_kwh: float


@dataclass(frozen=True)
class SolarEntry:
    """Solar generation for one time slot, any source."""
    start: datetime
    end: datetime
    expected_kwh: float
    source: str


@dataclass(frozen=True)
class GenerationSeries:
    """Output of the forecast stage. Deliverables:

    - slots: price-grid-aligned GenerationSlots covering yesterday 00:00 → tomorrow 23:59,
      one per pricing slot. Consumed by calculation (energy_between, per-slot expected solar
      for the schedule).
    - today_remaining_kwh: sum of expected_kwh for today's slots with start >= now.
    - total_yesterday_kwh, total_today_kwh, total_tomorrow_kwh: full-day sums over the slot
      grid, sensor attributes only.
    - total_d2_kwh … total_d6_kwh: daily totals for days 2–6 ahead, summed directly from raw
      HA entity watts (outside the price grid, no per-slot data). Sensor attributes only.
    """
    slots: tuple[GenerationSlot, ...]
    total_yesterday_kwh: float = 0.0
    total_today_kwh: float = 0.0
    total_tomorrow_kwh: float = 0.0
    today_remaining_kwh: float = 0.0
    total_d2_kwh: float = 0.0
    total_d3_kwh: float = 0.0
    total_d4_kwh: float = 0.0
    total_d5_kwh: float = 0.0
    total_d6_kwh: float = 0.0

    def daily_totals_kwh(self, ndigits: int = 4) -> dict[str, float]:
        """Return the per-day generation totals keyed for serialization.

        Centralises the ``total_<day>_kwh`` dict built by the forecast
        diagnostic sensor and the debug view, so the day set is declared once.

        Args:
            ndigits: Decimal places to round each total to.

        Returns:
            Dict mapping ``total_yesterday_kwh`` / ``total_today_kwh`` /
            ``total_tomorrow_kwh`` / ``total_d2_kwh`` … ``total_d6_kwh`` to the
            rounded daily kWh totals.
        """
        return {
            "total_yesterday_kwh": round(self.total_yesterday_kwh, ndigits),
            "total_today_kwh": round(self.total_today_kwh, ndigits),
            "total_tomorrow_kwh": round(self.total_tomorrow_kwh, ndigits),
            "total_d2_kwh": round(self.total_d2_kwh, ndigits),
            "total_d3_kwh": round(self.total_d3_kwh, ndigits),
            "total_d4_kwh": round(self.total_d4_kwh, ndigits),
            "total_d5_kwh": round(self.total_d5_kwh, ndigits),
            "total_d6_kwh": round(self.total_d6_kwh, ndigits),
        }

    def energy_between(self, t1: datetime, t2: datetime) -> float:
        """Return expected kWh between t1 and t2 via proportional overlap.

        Args:
            t1: Start of query window (tz-aware).
            t2: End of query window (tz-aware).

        Returns:
            Sum of pro-rated expected_kwh across all overlapping slots.
        """
        total = 0.0
        for s in self.slots:
            overlap_start = max(s.start, t1)
            overlap_end = min(s.end, t2)
            if overlap_start >= overlap_end:
                continue
            slot_secs = (s.end - s.start).total_seconds()
            overlap_secs = (overlap_end - overlap_start).total_seconds()
            total += s.expected_kwh * (overlap_secs / slot_secs)
        return total


@dataclass(frozen=True)
class ObservedGenerationSlot:
    """Observed (measured) solar generation for one time slot."""
    start: datetime
    end: datetime
    generated_kwh: float
    source: str           # "inverter"


@dataclass(frozen=True)
class ObservedGenerationSeries:
    """Per-slot observed generation aligned to PriceSeries resolution.

    Covers yesterday 00:00 → now. Slots whose start is in the future of the
    last sample are simply absent (or zero where partial overlap occurs).
    """
    slots: tuple[ObservedGenerationSlot, ...]
    computed_at: datetime
    total_yesterday_kwh: float = 0.0
    total_today_so_far_kwh: float = 0.0


@dataclass(frozen=True)
class ForecastErrorSlot:
    """Per-slot forecast vs. observed solar generation delta.

    `error_kwh = observed_kwh - forecast_kwh`. Positive means the forecast
    under-predicted (actual generation exceeded the forecast); negative means
    it over-predicted. `relative_error` is `error_kwh / forecast_kwh` when
    the forecast is non-zero; None when the forecast was zero (relative error
    is undefined and would otherwise blow up the series-level MAPE).

    `censored` flags a slot whose observation is untrustworthy as a measure of
    *potential* generation because a no-export inverter regime was active and
    the slot under-generated — i.e. the panels were almost certainly curtailed
    (clipped) rather than the forecast being wrong. Censored slots keep their
    observed/error values for the chart but are excluded from the series-level
    statistics. See `forecast_error.py`.
    """
    start: datetime
    end: datetime
    forecast_kwh: float
    observed_kwh: float
    error_kwh: float
    relative_error: float | None
    censored: bool = False


@dataclass(frozen=True)
class ForecastErrorSeries:
    """Aligned forecast/observed error series over the overlap window.

    ``slots`` spans the whole forecast window, so it includes future slots that
    have no observation yet, and the slot still running (its observation is
    partial); those carry the ``-1.0`` sentinel in every observed-side field so
    a chart can draw "no data yet". **The aggregate
    statistics below are computed over the matched slots only.** That makes
    ``len(slots)`` and the statistics describe different populations — summing
    ``observed_kwh`` across ``slots`` yields nonsense (a 72 h window that is
    half in the future sums to a large negative number). ``matched_slot_count``
    is the denominator the statistics actually used; prefer it over
    ``len(slots)`` whenever dividing.
    """
    slots: tuple[ForecastErrorSlot, ...]
    total_forecast_kwh: float
    total_observed_kwh: float
    total_error_kwh: float           # sum of signed errors
    mean_absolute_error_kwh: float    # MAE per slot (mean of |error_kwh|)
    bias_kwh: float                    # mean signed error per slot
    mean_absolute_percentage_error: float | None    # MAPE (forecast-weighted); None when total_forecast_kwh == 0
    computed_at: datetime
    matched_slot_count: int = 0       # slots with a real observation (stats denominator)


@dataclass(frozen=True)
class SlotDecision:
    """Per-slot output of the Calculator stage: the solar expected in one plannable slot."""
    start: datetime
    end: datetime
    expected_solar_kwh: float       # expected generation this slot


@dataclass(frozen=True)
class CalculationResult:
    """Output of the Calculator stage: one SlotDecision per plannable price slot."""
    slots: tuple[SlotDecision, ...]
    computed_at: datetime


# ---------------------------------------------------------------------------
# Translation-layer primary types (HA state → domain, produced by translators)
# ---------------------------------------------------------------------------

@dataclass
class PriceFeedData:
    """Primary data: market prices for today + tomorrow from any price source.

    Source-agnostic output of every price-feed translator (Nordpool, ENTSO-e,
    Octopus, Amber, synthetic TOU). Entries carry the import price and an
    optional separate export price; resolution is detected from the data (or
    fixed by synthetic sources).
    """
    entries: list[PriceEntry]    # sorted by start; auto-detected resolution
    resolution: timedelta        # 15min or 1h, detected from data


# Back-compat alias: the DAG and persistence historically keyed on NordpoolData.
# Keeping it as the same class object means existing ``consumes`` declarations
# and stored payloads keep resolving with no migration.
NordpoolData = PriceFeedData


@dataclass(frozen=True)
class YesterdayPrices:
    """Primary data: yesterday's Nordpool prices loaded from persistent storage.

    Combined with NordpoolData by inbound/pricing to form the 72h PriceSeries.
    """
    entries: tuple[PriceEntry, ...]  # sorted by start; empty on first cycle


@dataclass
class SolarData:
    """Primary data: unified solar forecast for yesterday + today + tomorrow."""
    entries: list[SolarEntry]        # sorted by start, all panels combined


@dataclass(frozen=True)
class BatteryReading:
    """Primary data: raw inverter telemetry for one cycle.

    The two daily-resetting energy counters are optional: present on inverters
    that expose them (e.g. Solis ``today_battery_charge/discharge_energy``) and
    used by the capacity estimator to integrate cycle energy from the inverter's
    own authoritative totals instead of a noisy power integral. ``None`` when the
    inverter does not publish them — the estimator then simply does not learn and
    falls back to nominal capacity.
    """
    soc: float                  # 0.0–1.0
    power_kw: float             # positive = charging, negative = discharging
    grid_power_kw: float        # positive = importing
    household_load_kw: float    # current load in kW (0.2 kW default if unavailable)
    charge_energy_today_kwh: float | None = None     # daily cumulative AC charge energy
    discharge_energy_today_kwh: float | None = None  # daily cumulative AC discharge energy


@dataclass(frozen=True)
class PvPowerReading:
    """Primary data: one snapshot of instantaneous PV power in watts."""
    power_w: float
    timestamp: datetime


@dataclass(frozen=True)
class PvPowerHistory:
    """Primary data: ordered snapshots of instantaneous PV power.

    Coordinator appends each cycle's `PvPowerReading` and persists the
    rolling list (2 days) so per-slot kWh can be averaged over yesterday
    and today.
    """
    samples: tuple[PvPowerReading, ...]   # sorted by timestamp ascending


@dataclass(frozen=True)
class GenerationReading:
    """Primary data: one snapshot of the inverter's today-total kWh counter.

    The counter is cumulative and resets at local midnight. Used as the
    authoritative total for end-of-day correction of power-averaged slots.
    """
    today_total_kwh: float
    timestamp: datetime


@dataclass(frozen=True)
class EstimatedCapacity:
    """Primary data: current CapacityEstimator result, set by coordinator pre-DAG."""
    value_kwh: float


@dataclass(frozen=True)
class ConsumptionDayRecord:
    """One local-date's hour-bucket house-drain and house-load totals.

    Built once per local day from the day's derived-power samples — each
    ``hour_kwh[h]`` is the time-weighted mean house drain (consumption plus
    inverter losses) of local hour ``h`` (each sample held until the next)
    times one hour, and ``hour_load_kwh[h]`` the mean consumption alone (what
    the grid supplies when the battery does not) over the same samples. Samples
    of a grid trade and of an idle inverter with the house on the grid are left
    out of both. ``hour_completeness[h]`` is the share of that hour the held
    samples cover, so the baseload builder can drop hours where the inverter was
    offline or mostly left out.
    """
    local_date: date
    hour_kwh: tuple[float, ...]                 # length 24, drain kWh by local hour 0..23
    hour_load_kwh: tuple[float, ...]            # length 24, house load kWh by local hour 0..23
    hour_completeness: tuple[float, ...]        # length 24, fraction in 0..1
    finalised_at: datetime                       # UTC timestamp when the record was written


@dataclass(frozen=True)
class ConsumptionDailyBuckets:
    """Primary data: rolling history of finalised per-day hour-bucket rollups.

    Coordinator appends one record per local date after the day ends and
    trims to ``CONSUMPTION_DAILY_WINDOW_DAYS``. Consumed by
    ``BaseLoadProfileNode`` to compute the per-hour mean house load.
    """
    records: tuple[ConsumptionDayRecord, ...]   # sorted by local_date ascending


class DayClass(Enum):
    """Bucket for daily peak prices, ordered cheapest → most expensive on average."""
    WEEKEND = "weekend"     # Sat/Sun (and any holiday falling on these)
    HOLIDAY = "holiday"     # weekday public holiday
    WEEKDAY = "weekday"     # normal working day


@dataclass(frozen=True)
class DailyPeak:
    """One day's peak Nordpool spot price + its day-class bucket."""
    day: date
    peak_eur_kwh: float
    day_class: DayClass


@dataclass(frozen=True)
class PriceHistory:
    """Primary data: rolling history of daily peaks (≤ ~90 days)."""
    peaks: tuple[DailyPeak, ...]    # sorted by day ascending


@dataclass(frozen=True)
class ProfitabilityScore:
    """Secondary data: today's profitability relative to recent history.

    `score` is None when history is too sparse to be meaningful
    (< MIN_HISTORY_DAYS days in the rolling window).
    """
    score: float | None             # 0.0–1.0, percentile rank; None when sparse
    today_peak_eur_kwh: float
    today_class: DayClass
    class_medians: dict             # DayClass → median peak in long window
    window_days: int                # days actually used for percentile rank
    computed_at: datetime


# ---------------------------------------------------------------------------
# Week-ahead price forecast
# ---------------------------------------------------------------------------

# Forecast provenance, weakest → strongest evidence.
PRICE_STAT_SOURCE_MODEL = "model"              # weather-anomaly model
PRICE_STAT_SOURCE_ACTUAL = "actual"            # settled day-ahead auction


@dataclass(frozen=True)
class WeatherDaily:
    """Primary data: one day of daily-resolution weather for a forecast day.

    Sourced from any Home Assistant ``weather`` entity's daily forecast, so the
    integration stays region-agnostic and adds no cloud dependency. Fields are
    optional because coverage differs per weather integration.
    """
    day: date
    wind_speed_kmh: float | None = None
    temperature_c: float | None = None
    cloud_coverage_pct: float | None = None


@dataclass(frozen=True)
class WeatherForecastData:
    """Primary data: daily weather forecast covering roughly the next week."""
    days: tuple[WeatherDaily, ...] = ()   # sorted by day ascending
    source_entity: str = ""               # provenance; "" when unavailable

    def by_day(self) -> dict[date, WeatherDaily]:
        """Return the daily entries keyed by local date."""
        return {d.day: d for d in self.days}


@dataclass(frozen=True)
class PriceDayRecord:
    """One settled local day: its hourly price curve and the weather that day.

    Persisted rolling history the online shape engine trains on. A day is its
    ``curve``; everything else describes the inputs the engine was served.
    """
    day: date
    wind_speed_kmh: float | None = None
    temperature_c: float | None = None
    # The day's settled prices as 24 hourly means in local clock order. The
    # online shape engine trains on these. A day whose slots do not cover every
    # hour carries None and is skipped rather than interpolated.
    curve: tuple[float, ...] | None = None
    # What the engine said this day would look like, frozen a day ahead. Kept
    # beside the settled curve so the two can be drawn against each other.
    predicted_curve: tuple[float, ...] | None = None
    # Daily weather as it was forecast a day ahead, frozen at capture time so
    # the engine trains on the kind of input it is served.
    cloud_coverage_pct: float | None = None


@dataclass(frozen=True)
class DayFeatureVintage:
    """Model features for one day, captured at a fixed forecast lead time.

    Stored *before* the day settles so the model can be trained on the same
    kind of input it will have at inference. Training on the day's realised
    weather instead would flatter the fit and degrade in production, because
    forecast error at the serving horizon is a large part of the real
    uncertainty.
    """
    day: date
    lead_days: int
    wind_speed_kmh: float | None = None
    temperature_c: float | None = None
    cloud_coverage_pct: float | None = None


@dataclass(frozen=True)
class PredictedDay:
    """A prediction frozen at issue time, waiting for its day to settle.

    Captured once per target day so the error published afterwards is what the
    forecast actually said at the time, not a hindsight re-run.
    """
    day: date
    lead_days: int
    curve: tuple[float, ...] = ()


@dataclass(frozen=True)
class OnlineShapeState:
    """Learned state of the online shape forecaster.

    Small enough to persist every cycle — under 400 floats — and meaningless
    without :mod:`pipeline.online_shape`, which defines what each position
    means. ``bucket_days`` counts the settled days behind each day-type
    average, so a bucket that has never seen a day of its own can borrow
    another's instead of publishing zeroes.
    """
    levels: tuple[float, ...] = ()                       # one per day-type bucket
    silhouettes: tuple[tuple[float, ...], ...] = ()      # bucket → 24 hourly offsets
    bucket_days: tuple[int, ...] = ()                    # settled days per bucket
    weights: tuple[tuple[tuple[float, ...], ...], ...] = ()   # effector → knot → 24
    days_seen: int = 0


@dataclass(frozen=True)
class PriceCurveHistory:
    """Primary data: rolling settled-day price curves plus pending feature vintages, predictions and errors."""
    records: tuple[PriceDayRecord, ...] = ()      # sorted by day ascending
    vintages: tuple[DayFeatureVintage, ...] = ()  # captured, not yet settled
    # Predictions frozen at issue time, consumed when their day settles.
    predictions: tuple[PredictedDay, ...] = ()
    # Learned state of the online shape engine. Kept beside the records rather
    # than recomputed each start: the records are what it was trained on, and
    # replaying them is only needed when this is absent.
    shape_state: OnlineShapeState | None = None
    # Hourly forecast-vs-actual error, banked the moment the real prices
    # overrode a forecast-filled day rather than at next midnight when the day
    # settles. Sorted by hour ascending, pruned to the display window.
    errors: tuple[PriceErrorPoint, ...] = ()

    def prediction_by_day(self) -> dict[date, PredictedDay]:
        """Return the frozen predictions keyed by target local date."""
        return {p.day: p for p in self.predictions}

    def error_days(self) -> set[date]:
        """Return the local dates the banked error already covers."""
        return {e.start.date() for e in self.errors}

    def by_day(self) -> dict[date, PriceDayRecord]:
        """Return the records keyed by local date."""
        return {r.day: r for r in self.records}

    def vintage_by_day(self) -> dict[date, DayFeatureVintage]:
        """Return the captured feature vintages keyed by target local date."""
        return {v.day: v for v in self.vintages}


@dataclass(frozen=True)
class PriceDayStats:
    """Week-ahead price statistics for one local day.

    ``source`` distinguishes a settled auction day from a modelled one, so
    consumers can weight them differently; ``confidence`` is 1.0 for settled
    days and decays with horizon and model skill otherwise.
    """
    day: date
    horizon_days: int                     # 0 = today, 1 = tomorrow, …
    source: str                           # one of the PRICE_STAT_SOURCE_* values
    peak_1h_eur_kwh: float
    peak_4h_eur_kwh: float | None         # None on a modelled day until 4 h history exists
    trough_1h_eur_kwh: float
    trough_4h_eur_kwh: float | None
    confidence: float = 1.0               # 0.0–1.0

    @property
    def spread_4h_eur_kwh(self) -> float | None:
        """Return the 4 h peak-to-trough spread — the per-kWh arbitrage margin."""
        if self.peak_4h_eur_kwh is None or self.trough_4h_eur_kwh is None:
            return None
        return self.peak_4h_eur_kwh - self.trough_4h_eur_kwh

    def as_dict(self, ndigits: int = 4) -> dict:
        """Return the day's statistics keyed for serialization.

        Args:
            ndigits: Decimal places for the price and energy fields.

        Returns:
            Dict of plain JSON-safe values.
        """
        def _opt(value: float | None) -> float | None:
            """Round an optional figure, keeping None."""
            return round(value, ndigits) if value is not None else None

        return {
            "day": self.day.isoformat(),
            "horizon_days": self.horizon_days,
            "source": self.source,
            "peak_1h_eur_kwh": round(self.peak_1h_eur_kwh, ndigits),
            "peak_4h_eur_kwh": _opt(self.peak_4h_eur_kwh),
            "trough_1h_eur_kwh": round(self.trough_1h_eur_kwh, ndigits),
            "trough_4h_eur_kwh": _opt(self.trough_4h_eur_kwh),
            "spread_4h_eur_kwh": _opt(self.spread_4h_eur_kwh),
            "confidence": round(self.confidence, 3),
        }


@dataclass(frozen=True)
class PriceCurvePoint:
    """One hour of predicted price, for drawing beside the settled ones.

    Carries the tariff-applied buy and sell alongside the raw spot so the
    dashboard can continue its own buy/sell lines past the auction edge
    without re-deriving the formula.
    """
    start: datetime
    spot_eur_kwh: float
    buy_eur_kwh: float
    sell_eur_kwh: float


@dataclass(frozen=True)
class PriceErrorPoint:
    """One hour of settled price against what was predicted for it.

    ``error_eur_kwh`` is ``actual − forecast``, the same sign convention the
    generation forecast error uses: positive means the day came in dearer than
    the forecast said.
    """
    start: datetime
    forecast_eur_kwh: float
    actual_eur_kwh: float
    error_eur_kwh: float


@dataclass(frozen=True)
class PriceForecast:
    """Secondary data: week-ahead price statistics, one entry per local day.

    Days already covered by the settled day-ahead auction are reported as
    ``actual``; the remainder come from the online shape engine, and
    ``shape_days`` says how many settled days it has learned from.
    """
    days: tuple[PriceDayStats, ...] = ()   # sorted by day ascending
    computed_at: datetime | None = None
    history_days: int = 0                  # settled days available for fitting
    shape_days: int = 0                    # settled days the shape engine has learned from
    # Hourly predicted prices for the days the auction has not settled, and the
    # hourly error for recent days it has. Published for the dashboard only —
    # nothing in the pipeline reads either.
    predicted_slots: tuple[PriceCurvePoint, ...] = ()
    error_slots: tuple[PriceErrorPoint, ...] = ()

    def by_day(self) -> dict[date, PriceDayStats]:
        """Return the per-day statistics keyed by local date."""
        return {d.day: d for d in self.days}

    def daily_price_stats(self, ndigits: int = 4) -> dict:
        """Return the per-day statistics keyed like the generation day totals.

        Mirrors :meth:`GenerationSeries.daily_totals_kwh` so the week-ahead
        price view can sit directly alongside the week-ahead generation view
        in sensor attributes and the debug API.

        Args:
            ndigits: Decimal places for the price and energy fields.

        Returns:
            Dict mapping ``price_today`` / ``price_tomorrow`` / ``price_d2`` …
            ``price_d6`` to that day's statistics dict.
        """
        labels = {0: "price_today", 1: "price_tomorrow"}
        out: dict = {}
        for stat in self.days:
            label = labels.get(stat.horizon_days, f"price_d{stat.horizon_days}")
            out[label] = stat.as_dict(ndigits)
        return out


# ---------------------------------------------------------------------------
# DAG secondary output wrapper types
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class DegradationCost:
    """Cost per kWh of cycling the battery (secondary output of DegradationNode)."""
    value_kwh: float


@dataclass(frozen=True)
class BaseLoadSlot:
    """Per-hour mean house drain (and house load) for one local hour-of-day bucket.

    `baseload_kw` is the drain: the storage the battery spends supplying the
    house, inverter overhead included. `house_load_kw` is the house's own load,
    what the grid supplies when the battery does not; ``None`` means unknown
    (it then equals the drain).

    `is_fallback` is True when the bucket had fewer than MIN_BUCKET_SAMPLES
    observations and the value came from the profile's cross-bucket fallback.
    """
    hour: int                    # 0..23 in local time
    baseload_kw: float
    sample_count: int
    is_fallback: bool
    house_load_kw: float | None = None


@dataclass(frozen=True)
class BaseLoadProfile:
    """24-hour (local time) profile of the estimated mean house drain.

    Indexed by local hour 0..23. `slots` is always length 24 — sparse buckets
    receive `fallback_kw` so callers never have to handle None. `confidence`
    is None when total history covers fewer than MIN_HISTORY_DAYS local days.
    """
    slots: tuple[BaseLoadSlot, ...]    # length 24, indexed by hour
    fallback_kw: float                  # used for sparse buckets and as a stub
    overall_p10_kw: float               # diagnostic: P10 of all samples
    overall_median_kw: float            # diagnostic
    confidence: float | None            # 0..1, distinct_days / window_days; None when sparse
    sample_count: int                   # total samples in window
    distinct_days: int                  # distinct local-date days in window
    computed_at: datetime

    def at(self, t: datetime, local_tz: tzinfo) -> float:
        """Return the mean house-drain kW for the local hour containing t.

        Args:
            t: Any tz-aware datetime.
            local_tz: Timezone used to map t to a local hour-of-day bucket.

        Returns:
            Estimated mean house drain in kW for that hour.
        """
        return self.slots[t.astimezone(local_tz).hour].baseload_kw

    def house_load_at(self, t: datetime, local_tz: tzinfo) -> float:
        """Return the mean house-load kW (what the grid supplies) for the local hour of t.

        Args:
            t: Any tz-aware datetime.
            local_tz: Timezone used to map t to a local hour-of-day bucket.

        Returns:
            The learned house load, or the house drain when none is learned.
        """
        slot = self.slots[t.astimezone(local_tz).hour]
        return slot.baseload_kw if slot.house_load_kw is None else slot.house_load_kw

    def cover_efficiency_at(self, t: datetime, local_tz: tzinfo, eff: float) -> float:
        """Return the AC house load delivered per storage kWh drained in the hour of t.

        The battery spends the drain D of storage to supply the house load H,
        so a storage kWh covers ``H / D`` kWh of house load, never more than the
        round-trip efficiency ``eff``. Without a learned load, or with either
        figure at zero, it is ``eff``.

        Args:
            t: Any tz-aware datetime.
            local_tz: Timezone used to map t to a local hour-of-day bucket.
            eff: Round-trip efficiency (0..1).

        Returns:
            ``min(eff, H / D)`` when both are positive, else ``eff``.
        """
        drain_kw = self.at(t, local_tz)
        load_kw = self.house_load_at(t, local_tz)
        if drain_kw > 0.0 and load_kw > 0.0:
            return min(eff, load_kw / drain_kw)
        return eff


@dataclass(frozen=True)
class BatteryRuntimeEstimate:
    """How long the battery can sustain household baseload before hitting min_soc.

    Forward-simulates the baseload drain from `now` over `horizon_hours`, ignoring
    forecast solar. Intentionally does NOT account for the schedule node's
    scheduled discharge/charge — the output is a "baseload-only reserve".
    `runtime_minutes` and `until` are None when the battery never drains
    within the horizon (e.g. forecast solar covers baseload).
    """
    remaining_kwh_usable: float         # max(0, (soc − min_soc) * total_capacity)
    avg_drain_kw_next_hour: float       # mean net_drain over the first simulated hour
    runtime_minutes: float | None
    until: datetime | None              # now + runtime_minutes, tz-aware
    horizon_hours: int
    computed_at: datetime


# ---------------------------------------------------------------------------
# Structured integration config (used by DAG engine and nodes)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SunSaleConfig:
    """All user configuration, structured for DAG nodes.

    `local_tz` defaults to UTC for tests / installs without HA's timezone
    set; the coordinator populates it from `hass.config.time_zone` at setup.

    `latitude` / `longitude` come from `hass.config` and drive the solar-position
    geometry behind the modelled solar profile of the price forecast. They are
    optional because HA allows an unset home location; consumers must degrade
    gracefully rather than assume a site.
    """
    tariff: TariffConfig
    battery: BatteryConfig
    local_tz: tzinfo = field(default=UTC)
    price_source: str = "nordpool"  # provenance tag for PriceSlot.sources
    currency: str = "EUR"           # display-only currency code (UI labels/panel)
    latitude: float | None = None
    longitude: float | None = None
    # ISO 3166-1 alpha-2 country from `hass.config.country`; picks the public-
    # holiday calendar behind the profitability day classes. None → no holidays.
    holiday_country: str | None = None
    # Cheap / expensive classification published to HA as the price level.
    price_levels: PriceLevelConfig = field(default_factory=PriceLevelConfig)


@dataclass(frozen=True)
class GridImportPowerReading:
    """Primary data: instantaneous grid-import power magnitude (kW, ≥ 0).

    Produced by ``GridImportPowerObserver``. At any real-world moment only
    one of import / export power is non-zero — grid flow is one-way.
    """
    power_kw: float
    timestamp: datetime


@dataclass(frozen=True)
class GridExportPowerReading:
    """Primary data: instantaneous grid-export power magnitude (kW, ≥ 0).

    Produced by ``GridExportPowerObserver``. Mirror of
    ``GridImportPowerReading``.
    """
    power_kw: float
    timestamp: datetime


@dataclass(frozen=True)
class GridImportPowerHistory:
    """Primary data: rolling samples of grid-import power (kW, ≥ 0).

    Coordinator appends each cycle's ``GridImportPowerReading`` and persists
    the rolling list (2 days). Feeds the ``grid_import`` side of the
    observed-series engine directly — no sign-split required.
    """
    samples: tuple[GridImportPowerReading, ...]


@dataclass(frozen=True)
class GridExportPowerHistory:
    """Primary data: rolling samples of grid-export power (kW, ≥ 0).

    Mirror of ``GridImportPowerHistory`` for the export direction.
    """
    samples: tuple[GridExportPowerReading, ...]


@dataclass(frozen=True)
class GridImportTodayReading:
    """Primary data: one snapshot of the inverter's today-total imported-kWh counter.

    Cumulative kWh imported from the grid since local midnight; resets at
    local midnight. Used as the authoritative daily total for end-of-day
    correction of power-derived import slots.
    """
    today_total_kwh: float
    timestamp: datetime


@dataclass(frozen=True)
class GridExportTodayReading:
    """Primary data: one snapshot of the inverter's today-total exported-kWh counter.

    Cumulative kWh exported to the grid since local midnight; resets at
    local midnight. Used as the authoritative daily total for end-of-day
    correction of power-derived export slots.
    """
    today_total_kwh: float
    timestamp: datetime


@dataclass(frozen=True)
class ObservedGridSlot:
    """Observed (measured) grid flow for one price-grid-aligned time slot.

    `imported_kwh` and `exported_kwh` are gross flows: positive grid-power
    samples accumulate into `imported_kwh`, negative samples into
    `exported_kwh`. Both are non-negative; a slot that imported 30 min and
    exported 30 min reports non-zero values on both sides.
    """
    start: datetime
    end: datetime
    imported_kwh: float
    exported_kwh: float
    source: str           # "inverter"


@dataclass(frozen=True)
class ObservedGridSeries:
    """Per-slot observed grid import/export aligned to PriceSeries resolution.

    Covers two LOCAL days back through now (day-before-yesterday 00:00 →
    now). The extra day beyond "yesterday" is required by `MonthlyBillNode`
    so its day-rollover bake-in window stays inside the series. Today's
    slots are scaled at end-of-day so their sums match the inverter's
    today-total import/export counters (when present). Yesterday and the
    older day are left unscaled; `total_yesterday_*` and `total_today_*`
    aggregate those two days specifically — older slots are present in
    `slots` but not summed.
    """
    slots: tuple[ObservedGridSlot, ...]
    computed_at: datetime
    total_yesterday_imported_kwh: float = 0.0
    total_yesterday_exported_kwh: float = 0.0
    total_today_imported_kwh: float = 0.0
    total_today_exported_kwh: float = 0.0


# ---------------------------------------------------------------------------
# Observed-series engine contracts (bake-in + snapshot persistence)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SlotKwh:
    """Single side's non-negative kWh for one price-grid slot.

    Used as both the raw per-cycle engine output (today) and the persisted
    baked output (yesterday and older). The wrapping record carries the side
    identity and provenance; this dataclass is identity-free per slot.
    """
    start: datetime
    end: datetime
    kwh: float


@dataclass(frozen=True)
class BakedDayRecord:
    """Per-day, per-side outcome of the once-per-day bake-in operation.

    Captures both the inputs and outputs of the bake so integration checks can
    surface divergence: `counter_total_used` is the inverter-side authoritative
    total we baked against, `baked_sum` is the sum of `baked_slots`. When
    `source_kind == "failed_no_source"` the slots equal the raw averaged
    values and `counter_total_used` is 0.0 (no comparison is possible).
    """
    date_str: str               # local ISO date "YYYY-MM-DD" the slots cover
    side_id: str                # matches Side.id in the engine
    counter_total_used: float    # authoritative daily total used for bake
    source_kind: str            # "dedicated_sensor" | "snapshot" | "failed_no_source"
    baked_slots: tuple[SlotKwh, ...]
    baked_sum: float            # sum of baked_slots kwh, after rounding
    baked_at: datetime          # UTC timestamp when this record was written


@dataclass(frozen=True)
class BakedObservedHistory:
    """All baked day records across all sides, sorted by (date_str, side_id).

    Coordinator persists the whole tuple under a single storage key and trims
    older records on each save according to retention policy.
    """
    records: tuple[BakedDayRecord, ...]


@dataclass(frozen=True)
class CounterSnapshotRecord:
    """One pre-rollover snapshot of a single side's today-total counter.

    Captured within the rollover window (configurable, typically last 30 min
    of the local day) so the next-day bake-in has an authoritative value when
    no dedicated yesterday-total sensor is configured for the side.
    """
    side_id: str
    captured_at: datetime       # UTC timestamp of capture
    today_total_kwh: float


@dataclass(frozen=True)
class CounterSnapshotHistory:
    """Rolling history of pre-rollover counter snapshots across all sides.

    Coordinator appends within the rollover window each cycle and trims older
    snapshots on save.
    """
    records: tuple[CounterSnapshotRecord, ...]


# ---------------------------------------------------------------------------
# Derived-power observers — consumption (home load) and inverter losses
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class AcPortPowerReading:
    """Primary data: instantaneous AC grid-port power (kW, signed).

    Sign convention: **positive = inverter→grid** (matches the raw Solis
    ``ac_grid_port_power`` register). Distinct from the sunSale-convention
    signed grid_power_net (positive = import) — these two should be roughly
    mirror images when no battery activity is happening.
    """
    power_kw: float          # signed; positive = inverter→grid
    timestamp: datetime


@dataclass(frozen=True)
class BackupPowerReading:
    """Primary data: instantaneous backup-port output power (kW, ≥ 0).

    Always non-negative — backup port only sources power (it cannot sink).
    Reads ~0 whenever the grid is up; non-zero only when the inverter is
    bridging backup-protected loads during an outage.
    """
    power_kw: float          # ≥ 0
    timestamp: datetime


@dataclass(frozen=True)
class DerivedPowerSample:
    """One synchronised cross-stream snapshot feeding the derived observers.

    Captured each coordinator cycle by composing the cycle's individual
    primary readings into a single tuple-typed sample. Persisted as a rolling
    history so the engine can average the derived-power formulas per slot
    independently of when individual primaries become available later.

    All fields are in kW. Sign conventions follow the codebase:

      * ``ac_port_kw_signed`` — positive = inverter→grid (raw Solis convention).
      * ``backup_kw`` — magnitude ≥ 0.
      * ``grid_net_kw_signed`` — positive = import (sunSale convention).
      * ``solar_kw`` — magnitude ≥ 0.
      * ``battery_kw_signed`` — positive = charging (sunSale convention).

    The derived formulas (clamped ≥ 0) are:

      * consumption_kw = backup + ac_port_signed + grid_net_signed
      * losses_kw      = solar  − battery_signed − ac_port_signed − backup
    """
    timestamp: datetime
    ac_port_kw_signed: float
    backup_kw: float
    grid_net_kw_signed: float
    solar_kw: float
    battery_kw_signed: float


@dataclass(frozen=True)
class DerivedPowerHistory:
    """Rolling history of cross-stream derived-power samples.

    Coordinator appends each cycle (only when *all* component readings are
    present this cycle — partial samples are skipped to avoid biasing the
    slot mean with incomplete data) and persists ~2 days.
    """
    samples: tuple[DerivedPowerSample, ...]   # sorted by timestamp ascending


@dataclass(frozen=True)
class ObservedConsumptionSlot:
    """Observed (derived) household-consumption for one price-grid slot."""
    start: datetime
    end: datetime
    consumed_kwh: float
    source: str           # "inverter_derived"


@dataclass(frozen=True)
class ObservedConsumptionSeries:
    """Per-slot derived household-consumption aligned to PriceSeries resolution.

    Covers yesterday 00:00 local → now. Today's slots are raw averages of the
    cycle-derived consumption formula; yesterday's slots come from
    ``BakedObservedHistory`` when a record exists (no bake-in is wired for this
    side, so yesterday currently stays raw too).
    """
    slots: tuple[ObservedConsumptionSlot, ...]
    computed_at: datetime
    total_yesterday_kwh: float = 0.0
    total_today_so_far_kwh: float = 0.0


@dataclass(frozen=True)
class ObservedLossesSlot:
    """Observed (derived) inverter conversion losses for one price-grid slot."""
    start: datetime
    end: datetime
    losses_kwh: float
    source: str           # "inverter_derived"


@dataclass(frozen=True)
class ObservedLossesSeries:
    """Per-slot derived inverter losses aligned to PriceSeries resolution.

    Covers yesterday 00:00 local → now. No bake-in source exists for losses
    (the inverter doesn't expose a "losses today total" counter), so slots
    stay raw indefinitely — comparison against an authoritative total is not
    possible.
    """
    slots: tuple[ObservedLossesSlot, ...]
    computed_at: datetime
    total_yesterday_kwh: float = 0.0
    total_today_so_far_kwh: float = 0.0


@dataclass(frozen=True)
class MonthlyBillState:
    """Persistent per-day finalized-cost ledger for the monthly electricity bill.

    ``finalized_days`` maps a completed local date ("YYYY-MM-DD") to that day's
    net electricity cost in EUR. A day's entry is (re)computed every cycle while
    the day is still inside the live ``PriceSeries`` window — i.e. while it is
    "yesterday" — so the value converges onto the bake-in-corrected total before
    being frozen. Once the price window rolls past the day, the entry is no
    longer recomputed and stays frozen at its last value.

    The carry (month-start → live-window start) and the previous-month total are
    *derived* from this ledger each cycle rather than accumulated once, which
    makes both self-healing across restarts and transient empty cycles. Entries
    older than the previous calendar month are pruned.

    Stored as a tuple of ``(date_str, cost)`` pairs to keep the state hashable
    and immutable, matching the frozen-dataclass convention used elsewhere.
    """
    finalized_days: tuple[tuple[str, float], ...] = ()


@dataclass(frozen=True)
class BillSlot:
    """Per-pricing-slot electricity cost breakdown.

    net_cost_eur = imported_kwh * buy_eur_kwh - exported_kwh * sell_eur_kwh.
    No floor is applied to sell_eur_kwh — negative sell prices charge the
    exporter, matching real-market behaviour. Positive net_cost_eur means
    net cost; negative means net revenue.
    """
    start: datetime
    end: datetime
    imported_kwh: float    # net energy bought from grid this slot
    exported_kwh: float    # net energy sold to grid this slot
    buy_eur_kwh: float     # effective buy price
    sell_eur_kwh: float    # effective sell price (may be negative)
    net_cost_eur: float    # cost to the household this slot


@dataclass(frozen=True)
class MonthlyBillResult:
    """Net electricity bill accumulated for the current calendar month.

    Covers from month_start to now, split into a carry (the completed days from
    month_start up to the live-window start, summed from the per-day ledger in
    MonthlyBillState) and a live portion derived from grid power history + price
    series. Slots span the live window only — they never include data attributed
    to a previous month. previous_month_eur is the sum of the previous calendar
    month's ledger entries so the UI can keep showing it after rollover.

    today_cost_eur and yesterday_cost_eur are convenience daily breakdowns
    computed directly over [today_start, now) and [yday_start, today_start)
    respectively — independent of the month-carry split, so they stay correct
    across a month boundary (e.g. on the 1st, yesterday_cost_eur still reports
    the previous month's last day). They drive the daily-cost sensors.
    """
    slots: tuple[BillSlot, ...]      # live-window slots (yday_start or month_start → now)
    carry_eur: float                  # bill from month_start to start of yesterday
    yday_to_now_eur: float           # sum of slot net_cost_eur (live-window total)
    total_month_eur: float           # carry_eur + yday_to_now_eur
    month_str: str                    # current month "YYYY-MM"
    previous_month_str: str           # finalized prior month, "" before first rollover
    previous_month_eur: float         # bill total for previous_month_str
    updated_state: MonthlyBillState  # coordinator persists this after each cycle
    computed_at: datetime
    today_cost_eur: float = 0.0       # net cost for today so far (today_start → now)
    yesterday_cost_eur: float = 0.0   # net cost for the full previous local day


# ---------------------------------------------------------------------------
# Inverter mode control — Solis storage-mode state machine
# (target taxonomy defined in docs/solis_control.md §3)
# ---------------------------------------------------------------------------


class StorageMode(Enum):
    """Semantic operating states the scheduler and operator reason about.

    Platform-neutral: each mode is materialised into concrete hardware targets
    by the inverter driver (Solis: ``outbound/storage_mode_specs.py``), not here.
    UNKNOWN is reserved for observed states that map to no planned mode. The
    inline ``43110=…`` notes below are the Solis encoding, for reference only.
    """
    FeedIn     = "feed_in"      # 43110=64 — surplus above export cap → charge
    SelfUse    = "self_use"     # 43110=1  — charge first, capped export of surplus
    NoExport   = "no_export"    # 43110=1  (SelfUse) — export prohibited
    Discharge  = "discharge"    # 43110=64 (FeedIn) — force discharge, export at deployment cap
    GridCharge = "grid_charge"  # 43110=33 (SelfUse|GridCharge) — force grid charge
    StandBy    = "stand_by"     # inverter power-off (Solis 43007) — planned only at night, at any SoC
    TRACK      = "track"        # real-time VPP setpoint follower (future hook)
    UNKNOWN    = "unknown"      # observed bitmask does not map to any named mode


# The canonical set of modes the system actively dispatches, in a fixed order.
# This is the single source of truth shared by the DP planner's action set
# (``pipeline/schedule.py``) and the operator override options
# (``select.py``) — keeping them in lockstep so a new mode can't be added to
# one surface while the other silently diverges.
#
# Excluded from the set, by design:
#   - UNKNOWN : observed-only label, never a target.
#   - TRACK   : needs per-cycle setpoint plumbing not yet exposed.
DISPATCHABLE_MODES: tuple[StorageMode, ...] = (
    StorageMode.SelfUse,
    StorageMode.NoExport,
    StorageMode.StandBy,
    StorageMode.GridCharge,
    StorageMode.Discharge,
    StorageMode.FeedIn,
)


class InverterPlatform(Enum):
    """Supported HA inverter integrations.

    ``SOLIS`` has the original register-level write path (``InverterController``
    + ``SolisDriver``). ``HUAWEI_SOLAR``, ``SOLAX``, ``SUNGROW``, ``GOODWE`` and
    ``DEYE`` have entity-driven control drivers built on
    ``outbound/entity_control.py`` — implemented but **untested against
    hardware** (see each ``*_driver.py`` module's observations). ``FRONIUS``,
    ``SMA`` and ``KOSTAL`` are stubs carrying implementation notes only (their
    HA integrations are read-only or need raw-Modbus plumbing the driver layer
    does not yet have). The remaining values expose telemetry with a no-op
    ``apply_mode``.
    """

    HUAWEI_SOLAR = "huawei_solar"
    SOLAREDGE = "solaredge"
    GOODWE = "goodwe"
    SOLIS = "solis_modbus"
    SOLAX = "solax_modbus"
    SUNGROW = "sungrow"
    DEYE = "deye"
    FRONIUS = "fronius"
    SMA = "sma"
    KOSTAL = "kostal_plenticore"
    GENERIC = "generic"


# NOTE: the concrete per-mode register targets (formerly ``StorageModeSpec``)
# live in ``outbound/storage_mode_specs.py`` — Solis hardware detail kept out of
# this platform-neutral contract. The scheduler reasons in ``StorageMode``; only
# the inverter driver materialises a spec.


@dataclass(frozen=True)
class InverterModeReading:
    """Primary data: one-cycle snapshot of observed inverter state.

    All hardware-derived fields are nullable so the driver's ``observe`` stays
    resilient to entity-unavailability. ``mode`` is decoded by the inverter
    driver; it falls back to ``StorageMode.UNKNOWN`` when the raw state cannot
    be read or maps to no known mode.

    ``raw_state`` is a platform-defined integer code for the observed raw mode
    state — the value the driver decodes ``mode`` from (Solis: the register
    43110 bitmask). It is surfaced for diagnostics and used as the "raw state is
    readable" sentinel (``None`` ⇒ unavailable, history is not appended). Its
    encoding is the driver's concern, not the consumer's.

    ``backflow_power_w`` is the configured export-power cap. It is the
    discriminator between SelfUse (cap > 0) and NoExport (cap = 0) under the
    shared SelfUse state — Solis Cloud EMS suppresses export by toggling this
    single value, and sunSale's ``apply_mode`` writes it the same way, so it is
    the authoritative observable signal.

    ``rc_engaged`` is whether the RC active-power selector is engaged at the AC
    grid port. It separates Discharge from FeedIn under the shared FeedIn state:
    the RC setpoint register holds its last value in RAM after the function
    expires, so the selector — not the stale setpoint — is the authoritative
    "is RC actually acting" signal. ``None`` when unmapped or unreadable.
    """
    timestamp: datetime
    raw_state: int | None
    mode: StorageMode
    charge_a: float | None
    discharge_a: float | None
    rc_setpoint_w: int | None
    backflow_power_w: int | None = None
    rc_engaged: bool | None = None


@dataclass(frozen=True)
class InverterModeChange:
    """One persisted entry in the inverter-mode history.

    Appended only when the decoded mode differs from the previous entry; the
    timestamp is the moment the change was first observed by the coordinator.
    ``raw_state`` is the platform-defined raw mode-state code at that instant
    (see :class:`InverterModeReading`).
    """
    timestamp: datetime
    mode: StorageMode
    raw_state: int


@dataclass(frozen=True)
class InverterModeHistory:
    """Primary data: rolling history of mode-change events.

    Samples cover ``local_midnight(yesterday) → now``; older entries are
    pruned at each cycle. Strictly mode-change events — no consecutive entries
    share the same ``mode``.
    """
    samples: tuple[InverterModeChange, ...]   # sorted ascending by timestamp
