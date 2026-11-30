"""Schedule stage: SoC-bucketed DP over the price horizon → per-slot StorageMode.

Pure Python — no Home Assistant imports.

Algorithm: backward dynamic programming on (slot_index, soc_bucket) cells with
the action set {SelfUse, NoExport, StandBy, GridCharge, Discharge, FeedIn}. Per-slot
physics is delegated to ``pipeline.slot_physics.simulate_slot`` so the planner
and any diagnostics see identical energy flows for the same (mode, slot) pair.

StandBy is the inverter's own power-off, so it is offered only at night: in slots
whose start and end have the sun below the horizon at the home location
(``_night_slots``), at any SoC, and never by the solar forecast. It has the lowest
priority: it is taken only where it beats every other choice by more than
``_STANDBY_WIN_EUR``, so a tie keeps the inverter on. At the minimum SoC the
battery gives the house nothing either way, so a night slot there ties and the
tie goes to StandBy. With Use Standby off, a driver that cannot power
off, or no home location, StandBy is not offered at all.

GridCharge only buys: it is offered only where it can charge — below the top
SoC bucket and with a charge leg above 0; a slot pinned to it falls back to
the free choices where it cannot (see ``_run_dp``).

Scope:
  - per-slot house load and its cover efficiency (H / D, capped at the round-trip
    efficiency) from BaseLoadProfile (local-hour buckets).
  - terminal value tilted by ProfitabilityScore; mode-change penalty scaled by
    battery throughput; state augmented to (t, soc, prev_mode).
  - stages (opt-in): the features below are numbered *stages* of one
    ``optimize_schedule`` — each one solves the DP again and appends to the plan
    before it. A stage pins the grid-trading slots (GridCharge, Discharge) the
    earlier stages chose and may only fill the free ones; the solar-routing modes
    (SelfUse, FeedIn, ...) are re-picked around the pins every time. Every
    GridCharge / Discharge slot of the result carries the number of the stage
    that chose it (``ScheduleSlot.stage``). In order:
      1. Overfill (discharge gate). Target: make room for the sun surplus that
         would otherwise be exported cheaply. The policy is built on every future
         slot's solar × (1 + the overfill boost) and stored energy is sold in the
         best-priced slots — under the running sell average too — as long as the
         sun brings it back by the horizon end: the stage's plan is kept only when,
         on the boosted sun, it stores the energy it sells as PV the plan before
         it does not store, short by at most one SoC bucket and never by more than
         that PV. A sale with no refill is never kept, so with no overfill this
         stage sells nothing.
      2. Stock-up (the Precharge switch, see ``pipeline.precharge``). Target: buy
         what is cheap now to sell beyond the horizon, up to the precharge
         target. When the plan so far (and the sun beyond it, less the forecast
         haircut) falls short of the target, the missing energy is valued at the
         horizon end, so the cheapest slots under the running buy average fill up.
      3. House reserve (the Load Reserve switch). Target: the house load of the
         next days does not run on expensive power. The load the next days' sun
         will not cover is held at the price it saves the house later: the grid
         kWh it spares, learned per install, times the median buy, less wear.
         When the plan so far ends under that reserve, the cheapest slots that
         price under that value buy the rest (the DP, with the earlier stages'
         slots pinned, never forced slots). From here on the reserve keeps that
         price; stages 1 and 2 keep the capped price of the refill. A GridCharge
         the solve adds in a slot dearer than that price is a trade inside the
         horizon, not the reserve's, and is tagged 6.
      4. Buy order. Target: the stakeholder's X kWh bought within N hours. On
         top of what the window reaches without buying (storing the most sun
         the window brings, on the same actions, StandBy closed), X kWh more are
         due at the last slot boundary before the deadline; the cheapest slots in
         that window buy them (the DP, with a value on the energy held at that
         boundary, the earlier stages' slots pinned and StandBy closed in the
         window; never forced slots). Nothing is valued past the boundary: what
         was bought is ordinary stored energy that stages 5 and 6 may sell, and
         they plan without the boundary's value.
         The cheapest new slots up to X kWh are tagged 4; a further new GridCharge
         is a trade inside the horizon and is tagged 6.
      5. Sell bar (discharge gate). Target: sell stored energy only at good
         prices. Discharge is offered in the slots selling at or above the
         running sell average, down to what the DP and the reserves keep.
      6. Profit. Target: round trips inside the known prices without ending
         emptier. Buy→sell and sell→buy pairs: Discharge opens down to the cycle
         cost and the plan's end SoC is held at a price above any sell, so the
         pairs may trade it but not leave it short. With the gate off this is
         the whole plan, solved plain.
  - feed-in floor (opt-in): FeedIn is offered only in slots selling at or above
    what a stored kWh would fetch at the running sell average (after round-trip
    loss and wear); SelfUse then stores the surplus first and exports only what
    does not fit. When the stages' final plan would fill the battery anyway, they
    run again without the floor (see ``_feed_in_floor_per_kwh``).

The DP recurrence:

    V[T][s]   = 0
    V[t][s]   = max_a  reward(s, a, slot_t) + V[t+1][bucket(soc_after(s, a))]
    choice[t][s] = argmax_a of the same expression

Forward-roll from the current (non-snapped) SoC picks the per-slot mode by
looking up ``choice[t][bucket(current_soc)]`` and re-running ``simulate_slot``
at the exact SoC to keep rewards and projected SoC continuous.
"""
from __future__ import annotations

import math
from array import array
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, tzinfo
from enum import IntEnum
from statistics import median
from typing import NamedTuple

from ..contract.const import (
    DEFAULT_SCHEDULE_LOAD_RESERVE_DAYS,
    DEFAULT_SCHEDULE_MODE_CHANGE_PENALTY_EUR_PER_KWH,
    DEFAULT_SCHEDULE_OVERFILL_BOOST_PCT,
    DEFAULT_SCHEDULE_PROFITABILITY_TILT_ALPHA,
    DEFAULT_SCHEDULE_TERMINAL_VALUE_DISCOUNT,
)
from ..contract.models import (
    DISPATCHABLE_MODES,
    BaseLoadProfile,
    BatteryConfig,
    BatteryState,
    BuyOrder,
    BuyOrderPlan,
    CalculationResult,
    DischargeGate,
    FeedInFloor,
    GenerationSeries,
    HouseReserve,
    Precharge,
    PriceSeries,
    PriceSlot,
    ProfitabilityScore,
    RunningSellAverage,
    Schedule,
    ScheduleSlot,
    StorageMode,
    TerminalValuation,
)
from .discharge_gate import PRICE_EPS
from .slot_physics import SlotOutcome, simulate_slot, spillover_kwh
from .solar_geometry import solar_elevation_deg

# Action set the DP may pick — the canonical dispatchable-mode tuple shared
# with the operator override (see contract.models.DISPATCHABLE_MODES). The
# inverter control module dispatches whichever mode the DP picks.
_ACTIONS: tuple[StorageMode, ...] = DISPATCHABLE_MODES

# SoC discretization. 51 buckets across [min_soc, max_soc] gives ~1.7% steps
# on the default 0.10..0.95 envelope — about 170 Wh per bucket on a 10 kWh
# pack. One solve is O(T × B × |A|²) with the mode-change penalty; with T≈288
# (72 h @ 15-min) and |A|=6 it measured ≈ 0.2 s of CPU (2026-11), and each stage
# of the gate / precharge / floor adds one more solve.
_SOC_BUCKETS = 51

# Fraction added to every future slot's solar when the discharge gate plans, so
# the plan leaves room for a stronger sun than forecast (user-tunable via
# SchedulePolicy).
DEFAULT_OVERFILL_BOOST = DEFAULT_SCHEDULE_OVERFILL_BOOST_PCT / 100.0

# Modes that deliberately send energy to the grid. Neither is offered while the
# battery is below min_soc, and Discharge is not offered below the cycle cost.
_EXPORT_MODES: frozenset[StorageMode] = frozenset({
    StorageMode.Discharge, StorageMode.FeedIn,
})

# Tolerance for "SoC below min_soc" — keeps a battery sitting exactly on the
# floor from being treated as over-discharged by float noise.
_SOC_EPS = 1e-9

# The overfill and profit stages replace the plan before them only when they are
# worth more than this, so a gain inside the SoC bucketing noise cannot flip the
# plan between cycles.
_STAGE_MIN_GAIN_EUR = 0.01

# Stage 4 values the ordered energy this much above the dearest buy in its window
# (plus the wear of the charge leg the DP charges anyway), so every slot of the
# window qualifies and the DP fills the cheapest ones first.
_BUY_ORDER_PRICE_MARGIN_EUR_KWH = 0.01

# The two modes in which the battery trades with the grid. A stage pins the slots
# an earlier stage gave them; every other mode is solar routing, which the DP
# re-picks around the pins.
_GRID_MODES: frozenset[StorageMode] = frozenset({
    StorageMode.GridCharge, StorageMode.Discharge,
})

# StandBy switches the inverter off, which the model prices only as "no PV, the
# battery untouched, the house on the grid": it is taken in a night slot only
# when its total beats every other choice by more than this (EUR), so a tie
# leaves the inverter on.
_STANDBY_WIN_EUR = 1e-9

# A plan whose peak SoC is within this of max_soc counts as filling the battery.
# The DP's SoC buckets are ~2 % apart, so the forward roll can stop just short of
# the cap even when the surplus had nowhere left to go.
_FULL_SOC_EPS = 0.01


def _cycle_cost_per_kwh(deg_cost: float, eff: float) -> float:
    """Return the sell price below which discharging to grid cannot pay for itself.

    Every kWh sold from the battery was charged and discharged once — two legs
    of wear — and needed ``1 / eff`` storage kWh to deliver. This is the floor
    independent of what the charge cost, so it holds even when the planner
    expects a free solar refill.

    Args:
        deg_cost: Wear cost per storage kWh per leg (EUR/kWh).
        eff: Round-trip efficiency (storage → AC).

    Returns:
        Minimum sell price (EUR/kWh) at which Discharge may be scheduled.
    """
    return 2.0 * deg_cost / eff if eff > 0 else 2.0 * deg_cost


def _feed_in_floor_per_kwh(average: float, eff: float, deg_cost: float) -> float:
    """Return the sell price below which solar is better stored than fed in.

    A kWh of surplus PV that goes into the battery and is later sold at the
    running sell average comes back as ``eff × average`` (the round trip loses
    the rest) minus the wear of its two legs. Exporting it now is only worth it
    at or above that.

    Args:
        average: Running sell-price average (EUR/kWh).
        eff: Round-trip efficiency (storage → AC).
        deg_cost: Wear cost per storage kWh per leg (EUR/kWh).

    Returns:
        Minimum sell price (EUR/kWh) at which FeedIn may be scheduled.
    """
    return eff * average - 2.0 * deg_cost


def _refill_mode(price: PriceSlot, actions: tuple[StorageMode, ...]) -> StorageMode:
    """Return the mode to run instead of an export mode while below min_soc.

    Self-use puts solar into the battery first; at a negative sell price
    NoExport is preferred so the surplus the battery cannot absorb is curtailed
    rather than paid away.

    Args:
        price: The slot's prices.
        actions: The DP action set (policy-filtered).

    Returns:
        NoExport at a negative sell price when allowed, otherwise SelfUse
        (always in the action set).
    """
    if price.sell_eur_kwh < 0 and StorageMode.NoExport in actions:
        return StorageMode.NoExport
    return StorageMode.SelfUse


class _Plan(NamedTuple):
    """One stage's DP policy and that policy rolled forward on the real forecast."""

    choice: list[list[list[StorageMode]]]
    schedule: Schedule


class LoadReserve(NamedTuple):
    """What the house will need from the battery after the horizon.

    ``storage_kwh`` is the storage the battery spends covering the load the
    next days' sun does not cover (the house load over the cover efficiency);
    ``house_kwh`` is the grid energy the house would buy for the same hours.
    Their quotient is the grid kWh a stored kWh saves.
    """

    storage_kwh: float
    house_kwh: float


class _Stage(IntEnum):
    """The numbered planner stages that can choose a grid slot."""

    OVERFILL = 1
    STOCK_UP = 2
    HOUSE_RESERVE = 3
    BUY_ORDER = 4
    SELL_BAR = 5
    PROFIT = 6


class _Waypoint(NamedTuple):
    """Stage 4's value on the energy held at one slot boundary, and the window it opens.

    The energy above the planning floor at the start of slot ``boundary_index`` is worth
    ``eur_kwh`` for each kWh, up to ``size_kwh``.
    The slots before ``boundary_index`` are the order's window: StandBy is closed in them
    (idling the battery is not a purchase) and GridCharge is closed after them.
    """

    boundary_index: int
    size_kwh: float
    eur_kwh: float


@dataclass(frozen=True)
class _StageState:
    """What the stages produced so far: the hand-over from one stage to the next."""

    plan: _Plan | None
    terminal: TerminalValuation
    precharge: Precharge | None
    overfill_gain: float
    round_trip_gain: float
    stage_of: tuple[int | None, ...]
    house_reserve: HouseReserve | None
    buy_order: BuyOrderPlan | None


@dataclass(frozen=True)
class _Stages:
    """What running the stages produced, before the feed-in floor's overfill check."""

    schedule: Schedule
    terminal: TerminalValuation
    precharge: Precharge | None
    overfill_gain: float
    round_trip_gain: float
    house_reserve: HouseReserve | None
    buy_order: BuyOrderPlan | None


def _adopt(
    state: _StageState, plan: _Plan, stage: _Stage,
    claims: Callable[[int], bool] = lambda _index: True,
) -> _StageState:
    """Return ``state`` with ``plan`` as the plan so far, tagging its new grid slots.

    A slot keeps the tag of the first stage whose plan gave it a grid mode; a slot
    an earlier stage tagged is pinned in ``plan`` and keeps its tag while it keeps
    its mode. A pinned GridCharge that can no longer charge falls back (see
    ``_run_dp``), and the mode it takes is tagged as this stage's. A solve with
    GridCharge open also trades inside the horizon, which is the profit stage's
    business, so a stage whose target is a quantity claims only the slots that
    serve it: ``claims`` says per slot index, and a new GridCharge slot it does
    not claim is tagged ``_Stage.PROFIT``.

    Args:
        state: The stages' hand-over before this stage.
        plan: The plan this stage chose.
        stage: The stage that solved ``plan``.
        claims: Whether the stage's target is what put a new GridCharge in slot ``index``.

    Returns:
        The state with ``plan`` and the updated per-slot tags.
    """

    def tag_of(index: int, slot: ScheduleSlot) -> int | None:
        if slot.mode not in _GRID_MODES:
            return None
        if slot.mode is StorageMode.GridCharge and not claims(index):
            return int(_Stage.PROFIT)
        return int(stage)

    before = (
        [slot.mode for slot in state.plan.schedule.slots] if state.plan is not None
        else [None] * len(plan.schedule.slots)
    )
    stage_of = tuple(
        old if old is not None and mode_before is slot.mode else tag_of(index, slot)
        for index, (old, mode_before, slot) in enumerate(
            zip(state.stage_of, before, plan.schedule.slots, strict=True),
        )
    )
    return replace(state, plan=plan, stage_of=stage_of)


def _tagged(schedule: Schedule, stage_of: tuple[int | None, ...]) -> Schedule:
    """Return ``schedule`` with each grid slot carrying the stage that chose it.

    Args:
        schedule: The final plan, one slot per future price slot.
        stage_of: Per slot, the first stage that gave it a grid mode.

    Returns:
        The plan with ``stage`` set on GridCharge / Discharge slots, ``None`` elsewhere.
    """
    return replace(schedule, slots=[
        replace(slot, stage=tag if slot.mode in _GRID_MODES else None)
        for slot, tag in zip(schedule.slots, stage_of, strict=True)
    ])


def _pins_of(schedule: Schedule) -> list[StorageMode | None]:
    """Return, per slot, the grid-trading mode the plan gave it (else ``None``).

    Args:
        schedule: The plan so far, one slot per future price slot.

    Returns:
        The pins the next stage's DP must keep.
    """
    return [slot.mode if slot.mode in _GRID_MODES else None for slot in schedule.slots]


def optimize_schedule(
    price_series: PriceSeries,
    calc: CalculationResult,
    battery_config: BatteryConfig,
    battery_state: BatteryState,
    degradation_cost: float,
    now: datetime,
    base_load_profile: BaseLoadProfile | None = None,
    local_tz: tzinfo | None = None,
    export_limit_kw: float | None = None,
    profitability_score: ProfitabilityScore | None = None,
    current_mode: StorageMode | None = None,
    mode_change_penalty: float = DEFAULT_SCHEDULE_MODE_CHANGE_PENALTY_EUR_PER_KWH,
    use_standby: bool = True,
    power_off_available: bool = False,
    latitude: float | None = None,
    longitude: float | None = None,
    allow_grid_charging: bool = True,
    allow_feed_in: bool = True,
    allow_discharge_to_grid: bool = True,
    profitability_tilt_alpha: float = DEFAULT_SCHEDULE_PROFITABILITY_TILT_ALPHA,
    terminal_value_discount: float = DEFAULT_SCHEDULE_TERMINAL_VALUE_DISCOUNT,
    max_discharge_to_grid_kw: float | None = None,
    load_reserve: LoadReserve | None = None,
    running_average: RunningSellAverage | None = None,
    discharge_gate_enabled: bool = False,
    overfill_boost: float = DEFAULT_OVERFILL_BOOST,
    precharge: Precharge | None = None,
    feed_in_floor_enabled: bool = False,
    buy_order: BuyOrder | None = None,
) -> Schedule:
    """Compute a future StorageMode schedule via SoC-bucketed dynamic programming.

    Args:
        price_series: Full price series; only slots ending after ``now`` are scheduled.
        calc: CalculationResult providing per-slot expected solar generation.
        battery_config: Battery limits (capacity, power, SoC bounds, efficiency).
        battery_state: Current SoC and estimated usable capacity.
        degradation_cost: EUR/kWh cycle wear cost from DegradationNode.
        now: Cycle timestamp; slots whose ``end <= now`` are skipped.
        base_load_profile: 24-bucket household baseload profile (local hour);
            when ``None`` baseload is treated as 0 for every slot.
        local_tz: Local timezone used to map slot timestamps to baseload-profile
            buckets; required when ``base_load_profile`` is provided.
        export_limit_kw: Deployment-wide export cap in kW; ``None`` for uncapped.
        profitability_score: Today's day-class-normalised peak percentile; tilts
            the terminal value of end-of-horizon SoC. ``None`` (cold start)
            collapses to a neutral 0.5.
        current_mode: The inverter's mode at the start of the forward roll.
            Used to charge the first-slot mode-change penalty so the schedule
            doesn't flap on every cycle. ``None`` skips the first-slot charge.
        mode_change_penalty: EUR per storage-side kWh moved by the battery
            when the chosen mode differs from the previous slot's mode.
        use_standby: When False, StandBy is removed from the DP action set so the
            planner picks SelfUse at night (battery stays available to cover load
            instead of sitting idle). When True, StandBy (the inverter's
            power-off) is offered in night slots (sun below the horizon at both
            ends, at ``latitude`` / ``longitude``) at any SoC, and taken only
            where it beats every other choice by more than ``_STANDBY_WIN_EUR``;
            in a night slot at the minimum SoC a tie goes to StandBy (every other
            choice stays open). It is closed in daylight.
        power_off_available: Whether the driver can power the inverter off (see
            ``InverterCapability.power_off_available``); ``False`` offers no
            StandBy.
        latitude: Home latitude in degrees (``None`` offers no StandBy).
        longitude: Home longitude in degrees (``None`` offers no StandBy).
        allow_grid_charging: When False, GridCharge is removed from the DP action
            set so the planner never force-charges the battery from grid.
        allow_feed_in: When False, FeedIn is removed; export to the grid still
            happens through SelfUse when over-cap solar exists, but the
            explicit feed-in-priority mode is not selected.
        allow_discharge_to_grid: When False, the explicit Discharge mode is
            removed; the battery may still discharge to cover local load via
            SelfUse / NoExport.
        profitability_tilt_alpha: Strength of the profitability-score bias on
            end-of-horizon SoC valuation. 0 disables the bias.
        terminal_value_discount: Multiplier applied to the in-horizon median
            sell price when valuing end-of-horizon SoC. 0 disables terminal
            valuation entirely (matches phase-2/3 behaviour).
        max_discharge_to_grid_kw: Optional AC-power cap applied only to the
            Discharge-to-grid mode; ``None`` means use hardware max. Does not
            affect discharge in SelfUse/NoExport (load cover).
        load_reserve: The house load after the horizon (see
            :func:`estimate_load_reserve_kwh`); ``None`` while Load Reserve is
            off. Its storage kWh of end-of-horizon charge is valued at the
            load-reserve price (what buying that house load would cost) instead
            of the flat terminal value — capped at the refill cost in stages 1
            and 2, at what the reserve saves the house from stage 3 on — and
            stage 3 buys what the plan so far leaves short of it. 0 kWh keeps
            the single flat value. Reported on ``Schedule.house_reserve``.
        running_average: The running sell-price average for today (see
            :mod:`pipeline.discharge_gate`). Carried into ``Schedule.gate``
            whether or not the gate is on, so the caller can persist it.
        discharge_gate_enabled: When True (and an average and the Discharge mode
            are available) stages 1 (overfill), 5 (sell bar) and 6 (profit) run: stored
            energy is sold to the grid in the slots at or above the average, in
            any slot where the sun refills it (overfill) and in any slot where it
            is bought back cheaper (profit). When False Discharge is limited
            only by the cycle cost.
        overfill_boost: Fraction added to every future slot's solar for the
            stage 1's DP (0.2 = +20 %). The reported SoC trajectory and
            rewards still use the real forecast. Read only with the gate on.
        precharge: The precharge trigger from :func:`pipeline.precharge.plan_precharge`.
            When ``active`` (the sun will not reach the target and a confirmed
            cheap slot is ahead) and grid charging is allowed, the plan so far is
            checked on ``solar × (1 − haircut)``: if its peak SoC is under
            ``target_soc`` stage 2 (stock-up) runs with the shortfall valued at
            the buy-price average at the horizon end. Carried into
            ``Schedule.precharge`` whether or not it fires, so the caller can
            persist the average.
        feed_in_floor_enabled: When True (and a running average and the FeedIn
            mode are available) FeedIn is offered only in slots selling at or
            above :func:`_feed_in_floor_per_kwh`, so surplus solar is stored
            instead of exported cheaply. If the stages' final plan would fill the
            battery, the surplus has to be exported anyway and they run again
            without the floor. Reported on ``Schedule.feed_in_floor``.
        buy_order: The stakeholder's buy order. While it has energy remaining
            and a deadline ahead, and grid charging is allowed, stage 4 buys
            ``remaining_kwh`` on top of what the plan so far holds at the last
            slot boundary before the deadline. ``None`` runs no stage 4.
            Reported on ``Schedule.buy_order``.

    Two export guards apply regardless of policy: Discharge is never scheduled
    in a slot selling below the battery cycle cost (``2 × deg / eff``), and
    while the battery sits below ``min_soc`` (an inverter over-discharge) the
    forward roll replaces Discharge / FeedIn with a refilling mode and reports
    the SoC as measured rather than lifted to the floor.

    Returns:
        Schedule with one ScheduleSlot per future price slot.
    """
    idle_gate = DischargeGate(average=running_average)
    idle_precharge = replace(precharge, active=False) if precharge is not None else None
    if not price_series.slots:
        return replace(
            _empty_schedule(degradation_cost, now),
            gate=idle_gate, precharge=idle_precharge,
        )

    decision_by_start = {d.start: d for d in calc.slots}
    future_slots: list[PriceSlot] = [
        p for p in price_series.slots
        if p.end > now and p.start in decision_by_start
    ]
    if not future_slots:
        return replace(
            _empty_schedule(degradation_cost, now),
            gate=idle_gate, precharge=idle_precharge,
        )

    cap_kwh = battery_state.estimated_capacity_kwh
    slot_hours = price_series.resolution.total_seconds() / 3600.0

    solar_kwh = [
        decision_by_start[p.start].expected_solar_kwh for p in future_slots
    ]
    baseload_kwh = _baseload_per_slot(
        future_slots, base_load_profile, local_tz, slot_hours,
    )
    cover_eff = _cover_efficiency_per_slot(
        future_slots, base_load_profile, local_tz, battery_config.round_trip_efficiency,
    )

    bucketer = _Bucketer(battery_config.min_soc, battery_config.max_soc, _SOC_BUCKETS)

    actions = _filter_actions(
        _ACTIONS,
        use_standby=(
            use_standby and power_off_available
            and latitude is not None and longitude is not None
        ),
        allow_grid_charging=allow_grid_charging,
        allow_feed_in=allow_feed_in,
        allow_discharge_to_grid=allow_discharge_to_grid,
    )
    night_slots = (
        _night_slots(future_slots, latitude, longitude)
        if StorageMode.StandBy in actions and latitude is not None and longitude is not None
        else None
    )

    # Degenerate envelope (min_soc == max_soc) — no usable battery; StandBy at
    # night (the envelope is one SoC), SelfUse elsewhere.
    if not bucketer.has_envelope:
        return replace(_standby_only_schedule(
            future_slots, baseload_kwh, cover_eff, solar_kwh, slot_hours,
            battery_config, cap_kwh, degradation_cost, export_limit_kw, now,
            night_slots if night_slots is not None else [False] * len(future_slots),
        ), gate=idle_gate, precharge=idle_precharge)

    flat_per_kwh = _terminal_value_per_storage_kwh(
        price_series, battery_config.round_trip_efficiency,
        profitability_score, profitability_tilt_alpha,
        terminal_value_discount,
    )
    reserve_kwh = max(0.0, load_reserve.storage_kwh) if load_reserve is not None else 0.0
    terminal = TerminalValuation(
        reserve_kwh=reserve_kwh,
        reserve_eur_kwh=_load_reserve_value_per_kwh(
            price_series, battery_config.round_trip_efficiency,
            degradation_cost, allow_grid_charging, flat_per_kwh,
        ),
        flat_eur_kwh=flat_per_kwh,
    )
    # What a stored kWh of the reserve saves the house from stage 3 on: the grid
    # kWh it spares times a typical buy, less the wear of the discharge leg the
    # DP does not charge beyond the horizon.
    house_reserve_start: HouseReserve | None = None
    if load_reserve is not None:
        saving_ratio = _saving_ratio(
            load_reserve, battery_config.round_trip_efficiency,
        )
        house_reserve_start = HouseReserve(
            reserve_kwh=reserve_kwh, house_kwh=max(0.0, load_reserve.house_kwh),
            saving_ratio=saving_ratio,
            value_eur_kwh=_house_reserve_value_per_kwh(
                price_series, saving_ratio, degradation_cost, flat_per_kwh,
            ),
        )
    # Battery energy sold below the wear of cycling it loses money on every kWh,
    # whatever the forecast says about refilling for free — so Discharge is not
    # offered in such slots at all. Feed-in is unaffected: it exports solar.
    cycle_cost = _cycle_cost_per_kwh(
        degradation_cost, battery_config.round_trip_efficiency,
    )
    cost_blocked = [p.sell_eur_kwh < cycle_cost for p in future_slots]

    # Discharge gate: stored energy is offered to the grid only in slots selling
    # at or above the running average. Without Discharge in the action set there
    # is nothing to gate.
    gate_average = (
        running_average
        if discharge_gate_enabled and StorageMode.Discharge in actions else None
    )
    gate_active = gate_average is not None
    discharge_blocked = cost_blocked
    if gate_average is not None:
        bar = gate_average.value_eur_kwh - PRICE_EPS
        discharge_blocked = [
            blocked or p.sell_eur_kwh < bar
            for blocked, p in zip(cost_blocked, future_slots, strict=True)
        ]

    # Two bets on the forecast besides the real one, each owned by one stage: the
    # overfill stage plans for a stronger sun (so it makes room for the surplus),
    # the stock-up stage for a weaker one (so it buys against a forecast that
    # runs high). Only the DP's policy sees them; every plan is rolled forward on
    # the real forecast for what is reported.
    boosted_solar_kwh = [kwh * (1.0 + max(0.0, overfill_boost)) for kwh in solar_kwh]
    haircut = min(max(precharge.haircut, 0.0), 1.0) if precharge is not None else 0.0
    haircut_solar_kwh = (
        [kwh * (1.0 - haircut) for kwh in solar_kwh] if haircut > 0 else solar_kwh
    )

    # Feed-in floor: FeedIn is offered only where it pays at least what the same
    # kWh would fetch stored and sold at the running average. SelfUse is always
    # available and stores first, so the surplus the battery cannot hold is still
    # exported — which is why a plan that fills the battery is not held to it.
    floor_per_kwh = (
        _feed_in_floor_per_kwh(
            running_average.value_eur_kwh, battery_config.round_trip_efficiency,
            degradation_cost,
        )
        if feed_in_floor_enabled and running_average is not None
        and StorageMode.FeedIn in actions else None
    )
    feed_in_blocked: list[bool] | None = (
        None if floor_per_kwh is None else [
            p.sell_eur_kwh < floor_per_kwh - PRICE_EPS for p in future_slots
        ]
    )

    def roll(choice: list[list[list[StorageMode]]], solar: list[float]) -> Schedule:
        """Walk ``choice`` forward from the real SoC on the given solar figures."""
        return _forward_roll(
            future_slots, baseload_kwh, cover_eff, solar, slot_hours,
            battery_config, battery_state, cap_kwh, degradation_cost,
            export_limit_kw, bucketer, choice, now,
            current_mode, mode_change_penalty, actions,
            max_discharge_to_grid_kw,
        )

    # One table per distinct solar vector (real, boosted, haircut) — see _OutcomeTable.
    outcome_tables: dict[tuple[float, ...], _OutcomeTable] = {}

    def plan(
        valuation: TerminalValuation, solar: list[float], pins: list[StorageMode | None] | None,
        closed: frozenset[StorageMode], discharge_mask: list[bool],
        feed_in_mask: list[bool] | None, waypoint: _Waypoint | None = None,
    ) -> _Plan:
        """Run one stage's DP and roll its policy forward on the real forecast."""
        outcomes = outcome_tables.setdefault(
            tuple(solar), _OutcomeTable(len(future_slots) * bucketer.n_buckets * len(actions)),
        )
        choice = _run_dp(
            future_slots, baseload_kwh, cover_eff, solar, slot_hours,
            battery_config, cap_kwh, degradation_cost, export_limit_kw,
            bucketer, valuation, mode_change_penalty, actions,
            max_discharge_to_grid_kw, discharge_mask,
            feed_in_mask, pins, closed, outcomes, waypoint, night_slots,
        )
        return _Plan(choice, roll(choice, solar_kwh))

    def holding(valuation: TerminalValuation, end_soc: float) -> TerminalValuation:
        """Hold ``end_soc`` at a price above any sell: tradable mid-horizon, not at the end."""
        return replace(
            valuation,
            hold_kwh=max(0.0, end_soc - battery_config.min_soc) * cap_kwh,
            hold_eur_kwh=max(
                flat_per_kwh, max(p.sell_eur_kwh for p in future_slots),
            ),
        )

    # Stage 4's window: the slots that end by the order's deadline.
    order_window = (
        0 if buy_order is None
        else sum(1 for p in future_slots if p.end <= buy_order.deadline)
    )

    def run_stages(feed_in_mask: list[bool] | None) -> _Stages:
        """Run the numbered stages in order, each one appending to the plan before it.

        A stage never takes back what an earlier one chose: its GridCharge and
        Discharge slots are pinned in the next stage's DP, which only fills the
        slots left free (and re-picks the solar-routing modes around them). Every
        grid slot is tagged with the stage that chose it.
        """
        armed = (
            precharge is not None and precharge.active
            and StorageMode.GridCharge in actions
        )

        def stage_1_overfill(state: _StageState) -> _StageState:
            """Stage 1, overfill. Target: make room for the sun surplus that would otherwise be exported cheaply.

            Runs with the gate on. Stored energy is sold in the best-priced
            slots, under the bar included, against the energy the boosted sun
            brings back by the horizon end.
            """
            if not gate_active or state.plan is None:
                return state
            # No test for "the plan fills the battery" first: a plan that exports
            # the surplus instead of storing it never peaks at max_soc, yet the
            # room is just as worth making. The hold protects only the energy the
            # plan ends with, not what it spends inside the horizon (the house
            # overnight), so the refill test below is what keeps a sale to the
            # energy the boosted sun brings back.
            planned = roll(state.plan.choice, boosted_solar_kwh)
            hold = holding(state.terminal, planned.slots[-1].expected_soc_after)
            room = plan(
                hold, boosted_solar_kwh, None, frozenset({StorageMode.GridCharge}),
                cost_blocked, feed_in_mask,
            )
            room_boosted = roll(room.choice, boosted_solar_kwh)
            gain = (
                _plan_value(room_boosted, battery_config.min_soc, cap_kwh, hold)
                - _plan_value(planned, battery_config.min_soc, cap_kwh, hold)
            )
            # GridCharge is closed in both plans, so every rise outside a
            # Discharge slot is stored PV. One SoC bucket is the DP's resolution;
            # the tolerance never exceeds the refill, so a sale with none is
            # never kept.
            start_soc = _roll_start_soc(battery_config, battery_state)
            refill_kwh = (
                _stored_kwh(room_boosted, start_soc, cap_kwh)
                - _stored_kwh(planned, start_soc, cap_kwh)
            )
            sold_kwh = _sold_kwh(room_boosted, start_soc, cap_kwh)
            refilled = refill_kwh >= sold_kwh - min(bucketer.step_soc * cap_kwh, refill_kwh)
            if gain > _STAGE_MIN_GAIN_EUR and refilled:
                return _adopt(
                    replace(state, overfill_gain=gain), room, _Stage.OVERFILL,
                )
            return state

        def stage_2_stock_up(state: _StageState) -> _StageState:
            """Stage 2, stock-up. Target: buy what is cheap now to sell beyond the horizon, up to the precharge target.

            Runs when the precharge is armed. The cheapest slots under the buy
            average fill the shortfall between the plan so far and the target.
            """
            if not armed or precharge is None or state.plan is None:
                return state
            walked = state.plan.schedule if haircut <= 0 else roll(
                state.plan.choice, haircut_solar_kwh,
            )
            peak = max(
                precharge.peak_soc or 0.0, battery_state.soc,
                *(slot.expected_soc_after for slot in walked.slots),
            )
            if peak >= precharge.target_soc:
                return replace(state, precharge=replace(
                    precharge, active=False, peak_soc=peak, shortfall_kwh=0.0,
                ))
            # The tier is measured from the floor, so it covers what the plan
            # so far ends with plus the energy still missing to the target.
            end_soc = walked.slots[-1].expected_soc_after
            tiered = replace(
                state.terminal,
                precharge_kwh=(
                    max(0.0, end_soc - battery_config.min_soc) + precharge.target_soc - peak
                ) * cap_kwh,
                precharge_eur_kwh=_precharge_value_per_kwh(
                    precharge, degradation_cost, flat_per_kwh,
                ),
            )
            stocked = plan(
                tiered, haircut_solar_kwh, _pins_of(state.plan.schedule),
                frozenset({StorageMode.Discharge}), cost_blocked, feed_in_mask,
            )
            return _adopt(replace(
                state, terminal=tiered, precharge=replace(
                    precharge, active=True, peak_soc=peak,
                    shortfall_kwh=(precharge.target_soc - peak) * cap_kwh,
                ),
            ), stocked, _Stage.STOCK_UP)

        def stage_3_house_reserve(state: _StageState) -> _StageState:
            """Stage 3, house reserve. Target: the house load of the next days does not run on expensive power.

            Runs with Load Reserve on and a reserve to hold. From here on the
            reserve is priced at what it saves the house, whether or not this
            stage buys. When the plan so far ends under the reserve and
            GridCharge is allowed, the cheapest slots priced under that value
            buy the rest.
            """
            report = house_reserve_start
            if report is None or reserve_kwh <= 0:
                return replace(state, house_reserve=report)
            repriced = replace(state.terminal, reserve_eur_kwh=report.value_eur_kwh)
            state = replace(state, terminal=repriced, house_reserve=report)
            if state.plan is None or StorageMode.GridCharge not in actions:
                return state
            end_kwh = max(
                0.0, state.plan.schedule.slots[-1].expected_soc_after - battery_config.min_soc,
            ) * cap_kwh
            remainder = max(0.0, reserve_kwh - end_kwh)
            report = replace(report, end_kwh_before=end_kwh, remainder_kwh=remainder)
            if remainder <= 0:
                return replace(state, house_reserve=report)
            bought = plan(
                repriced, solar_kwh, _pins_of(state.plan.schedule),
                frozenset({StorageMode.Discharge}), cost_blocked, feed_in_mask,
            )
            # The DP buys for the reserve only where the slot's buy price is under
            # what a stored kWh is worth less the wear of the charge leg; a dearer
            # slot is a trade inside the horizon and is not the reserve's.
            reserve_bar = report.value_eur_kwh - degradation_cost
            return _adopt(
                replace(state, house_reserve=replace(report, active=True)),
                bought, _Stage.HOUSE_RESERVE,
                claims=lambda index: future_slots[index].buy_eur_kwh < reserve_bar,
            )

        def stage_4_buy_order(state: _StageState) -> _StageState:
            """Stage 4, buy order. Target: the stakeholder's X kWh bought within N hours.

            Runs while the order has energy remaining and a deadline ahead. The
            energy held at the last slot boundary before the deadline is worth
            more than the dearest buy in the window, up to what the window
            reaches without buying plus the remaining kWh, so the stored sun
            comes first and the cheapest window slots buy the rest. StandBy is
            closed in the window, so idling the battery cannot stand in for a
            purchase the counter would never see, and the baseline is solved
            under the same closure. Nothing is valued after the boundary, and
            stages 5 and 6 plan without it.
            """
            if buy_order is None or buy_order.remaining_kwh <= 0:
                return state
            report = BuyOrderPlan(
                remaining_kwh=buy_order.remaining_kwh, deadline=buy_order.deadline,
            )
            if state.plan is None or order_window <= 0:
                return replace(state, buy_order=report)
            boundary = future_slots[order_window - 1].end
            report = replace(report, boundary=boundary)
            if StorageMode.GridCharge not in actions:
                return replace(state, buy_order=report)
            price = max(
                max(p.buy_eur_kwh for p in future_slots[:order_window])
                + degradation_cost + _BUY_ORDER_PRICE_MARGIN_EUR_KWH,
                flat_per_kwh,
            )
            pins = _pins_of(state.plan.schedule)
            # What the window reaches without a purchase: the same action set and
            # waypoint with GridCharge closed, so the PV the window can store is
            # in it and so is the drain of the slots StandBy no longer idles.
            unbought = plan(
                state.terminal, solar_kwh, pins,
                frozenset({StorageMode.Discharge, StorageMode.GridCharge}), cost_blocked,
                feed_in_mask, _Waypoint(order_window, cap_kwh, price),
            )
            baseline_kwh = max(
                0.0,
                unbought.schedule.slots[order_window - 1].expected_soc_after
                - battery_config.min_soc,
            ) * cap_kwh
            ordered = plan(
                state.terminal, solar_kwh, pins,
                frozenset({StorageMode.Discharge}), cost_blocked, feed_in_mask,
                _Waypoint(order_window, baseline_kwh + buy_order.remaining_kwh, price),
            )
            # The order claims the cheapest new slots until they hold its kWh; a
            # slot beyond that is the profit stage's trade, not the order's.
            fresh = sorted(
                (
                    index for index, slot in enumerate(ordered.schedule.slots)
                    if slot.mode is StorageMode.GridCharge and state.stage_of[index] is None
                ),
                key=lambda index: future_slots[index].buy_eur_kwh,
            )
            claimed: set[int] = set()
            claimed_kwh = 0.0
            for index in fresh:
                if claimed_kwh >= buy_order.remaining_kwh:
                    break
                claimed.add(index)
                claimed_kwh += ordered.schedule.slots[index].power_kw * slot_hours
            state = _adopt(state, ordered, _Stage.BUY_ORDER, claims=claimed.__contains__)
            return replace(state, buy_order=replace(
                report, price_eur_kwh=price, planned_kwh=claimed_kwh, active=True,
            ))

        def stage_5_sell_bar(state: _StageState) -> _StageState:
            """Stage 5, sell bar. Target: sell stored energy only at good prices.

            Runs with the gate on. Discharge is offered in the slots at or above
            the running sell average, GridCharge closed.
            """
            if not gate_active or state.plan is None:
                return state
            return _adopt(state, plan(
                state.terminal, solar_kwh, _pins_of(state.plan.schedule),
                frozenset({StorageMode.GridCharge}), discharge_blocked, feed_in_mask,
            ), _Stage.SELL_BAR)

        def stage_6_profit(state: _StageState) -> _StageState:
            """Stage 6, profit. Target: round trips inside the known prices without ending emptier.

            With the gate on and GridCharge allowed, buy→sell and sell→buy pairs
            are added around the plan so far. With the gate off this is the
            whole plan, solved plain.
            """
            pins = None if state.plan is None else _pins_of(state.plan.schedule)
            if not gate_active:
                return _adopt(state, plan(
                    state.terminal, solar_kwh, pins, frozenset(), cost_blocked, feed_in_mask,
                ), _Stage.PROFIT)
            if state.plan is None or StorageMode.GridCharge not in actions:
                return state
            # The bar keeps stored energy out of cheap slots, but a pair of
            # legs inside the known prices returns what it sells, so there is
            # nothing to protect: Discharge opens down to the cycle cost, and
            # the energy the plan ends with is held above any sell so the
            # pairs may trade it but not leave it short. Both plans are
            # priced under that hold, so a sale of stock cannot pass as a
            # round trip.
            hold = holding(state.terminal, state.plan.schedule.slots[-1].expected_soc_after)
            profit = plan(
                hold, solar_kwh, pins, frozenset(), cost_blocked, feed_in_mask,
            )
            gain = (
                _plan_value(profit.schedule, battery_config.min_soc, cap_kwh, hold)
                - _plan_value(state.plan.schedule, battery_config.min_soc, cap_kwh, hold)
            )
            if gain > _STAGE_MIN_GAIN_EUR:
                return _adopt(
                    replace(state, round_trip_gain=gain), profit, _Stage.PROFIT,
                )
            return state

        steps = (
            stage_1_overfill, stage_2_stock_up, stage_3_house_reserve,
            stage_4_buy_order, stage_5_sell_bar, stage_6_profit,
        )

        # Stages 3 and 4 compare against the plan so far, which exists only once
        # some stage asks for one; a reserve or an order with GridCharge open is
        # such a stage.
        house_reserve_armed = reserve_kwh > 0 and StorageMode.GridCharge in actions
        buy_order_armed = (
            buy_order is not None and buy_order.remaining_kwh > 0 and order_window > 0
            and StorageMode.GridCharge in actions
        )
        base: _Plan | None = None
        if gate_active or armed or house_reserve_armed or buy_order_armed:
            base = plan(
                terminal, solar_kwh, None, _GRID_MODES, cost_blocked, feed_in_mask,
            )
        state = _StageState(
            plan=base, terminal=terminal, precharge=idle_precharge,
            overfill_gain=0.0, round_trip_gain=0.0,
            stage_of=(None,) * len(future_slots), house_reserve=None, buy_order=None,
        )
        for step in steps:
            state = step(state)
        assert state.plan is not None
        return _Stages(
            _tagged(state.plan.schedule, state.stage_of), state.terminal,
            state.precharge, state.overfill_gain, state.round_trip_gain,
            state.house_reserve, state.buy_order,
        )

    stages = run_stages(feed_in_blocked)
    floor_overfilled = False
    if feed_in_blocked is not None:
        floor_overfilled = max(
            slot.expected_soc_after for slot in stages.schedule.slots
        ) >= battery_config.max_soc - _FULL_SOC_EPS
        if floor_overfilled:
            feed_in_blocked = None
            stages = run_stages(None)
    floor_out = FeedInFloor(
        floor_eur_kwh=floor_per_kwh, active=feed_in_blocked is not None,
        overfill=floor_overfilled,
    ) if feed_in_floor_enabled else None

    return replace(
        stages.schedule, terminal=stages.terminal,
        gate=replace(
            idle_gate, active=gate_active,
            overfill_gain_eur=stages.overfill_gain,
            round_trip_gain_eur=stages.round_trip_gain,
        ),
        precharge=stages.precharge, feed_in_floor=floor_out,
        house_reserve=stages.house_reserve, buy_order=stages.buy_order,
    )


def _plan_value(
    schedule: Schedule, floor_soc: float, cap_kwh: float, terminal: TerminalValuation,
) -> float:
    """Return a plan's profit plus the worth of the charge it ends with.

    Plans that end at different SoC are only comparable once the leftover energy
    is priced, and both must be priced by the same valuation.

    Args:
        schedule: A rolled-forward plan.
        floor_soc: Planning floor the energy is measured from.
        cap_kwh: Estimated usable capacity.
        terminal: The valuation to price the end SoC with.

    Returns:
        Expected profit in EUR plus the terminal value of the final SoC.
    """
    return schedule.total_expected_profit_eur + _terminal_value(
        schedule.slots[-1].expected_soc_after, floor_soc, cap_kwh, terminal,
    )


def _roll_start_soc(battery_config: BatteryConfig, battery_state: BatteryState) -> float:
    """Return the SoC a forward roll starts from: the measured one, clamped to max_soc.

    Start from the measured SoC even when it sits below min_soc (an inverter
    over-discharge). Lifting it to the floor made the planner believe in energy
    the battery does not hold; only the upper bound is clamped.
    """
    return max(0.0, min(battery_config.max_soc, battery_state.soc))


def _stored_kwh(schedule: Schedule, start_soc: float, cap_kwh: float) -> float:
    """Return the storage kWh a plan adds outside its Discharge slots.

    Args:
        schedule: A rolled-forward plan.
        start_soc: SoC the roll started from.
        cap_kwh: Estimated usable capacity.

    Returns:
        The sum of the SoC rises in the slots that are not Discharge, in kWh.
    """
    rise_soc = 0.0
    before_soc = start_soc
    for slot in schedule.slots:
        if StorageMode.Discharge is not slot.mode:
            rise_soc += max(0.0, slot.expected_soc_after - before_soc)
        before_soc = slot.expected_soc_after
    return rise_soc * cap_kwh


def _sold_kwh(schedule: Schedule, start_soc: float, cap_kwh: float) -> float:
    """Return the storage kWh a plan drains in its Discharge slots.

    Args:
        schedule: A rolled-forward plan.
        start_soc: SoC the roll started from.
        cap_kwh: Estimated usable capacity.

    Returns:
        The sum of the SoC drops in the Discharge slots, in kWh.
    """
    drop_soc = 0.0
    before_soc = start_soc
    for slot in schedule.slots:
        if StorageMode.Discharge is slot.mode:
            drop_soc += max(0.0, before_soc - slot.expected_soc_after)
        before_soc = slot.expected_soc_after
    return drop_soc * cap_kwh


def _night_slots(
    future_slots: list[PriceSlot], latitude: float, longitude: float,
) -> list[bool]:
    """Return which slots are night: the sun is below the horizon at the start and the end.

    Args:
        future_slots: Slots to schedule (chronological, timezone-aware).
        latitude: Home latitude in degrees, positive north.
        longitude: Home longitude in degrees, positive east.

    Returns:
        One flag per slot, ``True`` where ``solar_elevation_deg`` is below zero at
        both ends of the slot.
    """
    return [
        solar_elevation_deg(p.start, latitude, longitude) < 0.0
        and solar_elevation_deg(p.end, latitude, longitude) < 0.0
        for p in future_slots
    ]


def _filter_actions(
    actions: tuple[StorageMode, ...],
    *,
    use_standby: bool,
    allow_grid_charging: bool,
    allow_feed_in: bool,
    allow_discharge_to_grid: bool,
) -> tuple[StorageMode, ...]:
    """Drop disabled modes from the action set per the user-toggled policy.

    Args:
        actions: Full DP action tuple.
        use_standby: Keep StandBy when True.
        allow_grid_charging: Keep GridCharge when True.
        allow_feed_in: Keep FeedIn when True.
        allow_discharge_to_grid: Keep Discharge when True.

    Returns:
        Filtered action tuple, preserving original order. SelfUse has no flag
        and is therefore always retained, so the DP always has a mode.
    """
    excluded: set[StorageMode] = set()
    if not use_standby:
        excluded.add(StorageMode.StandBy)
    if not allow_grid_charging:
        excluded.add(StorageMode.GridCharge)
    if not allow_feed_in:
        excluded.add(StorageMode.FeedIn)
    if not allow_discharge_to_grid:
        excluded.add(StorageMode.Discharge)
    if not excluded:
        return actions
    return tuple(a for a in actions if a not in excluded)


# ---------------------------------------------------------------------------
# Terminal value
# ---------------------------------------------------------------------------


def _terminal_value_per_storage_kwh(
    price_series: PriceSeries,
    eff: float,
    profitability_score: ProfitabilityScore | None,
    tilt_alpha: float,
    horizon_discount: float,
) -> float:
    """Per storage-side kWh worth of end-of-horizon SoC, tilted by profitability.

    The base figure is the median positive sell price across the horizon,
    discounted by the round-trip efficiency: a storage kWh sells for
    ``eff × sell``. The profitability tilt multiplies that base by
    ``1 + α·(1 − score)`` — when today is unusually cheap (score → 0) end-SoC
    is worth more; when today is at the high end (score → 1) end-SoC gets no
    boost. A missing score is treated as the neutral 0.5. The horizon
    discount caps the optimism: a real next-horizon sell at the in-horizon
    median is not guaranteed.

    Args:
        price_series: Full price series used to estimate "typical" future sell.
        eff: Round-trip efficiency (storage → AC).
        profitability_score: Day-class-normalised peak percentile, or ``None``.
        tilt_alpha: Strength of the tilt; 0.5 = ±50% range across the score.
        horizon_discount: Multiplier applied to the final terminal value;
            0 disables the terminal valuation entirely (matches phase-2/3
            behaviour and lets tests opt out of the look-ahead).

    Returns:
        EUR worth per kWh of storage-side energy held at end-of-horizon.
        Returns 0 when no positive sell price exists in the horizon or when
        the discount collapses it.
    """
    if horizon_discount <= 0:
        return 0.0
    positive_sells = [
        s.sell_eur_kwh for s in price_series.plannable_slots if s.sell_eur_kwh > 0
    ]
    if not positive_sells:
        return 0.0
    base = median(positive_sells) * eff
    score = (
        profitability_score.score
        if profitability_score is not None and profitability_score.score is not None
        else 0.5
    )
    tilt = 1.0 + tilt_alpha * (1.0 - score)
    return base * tilt * horizon_discount


def _load_reserve_value_per_kwh(
    price_series: PriceSeries,
    eff: float,
    deg_cost: float,
    allow_grid_charging: bool,
    flat_per_kwh: float,
) -> float:
    """Per storage-side kWh worth of charge held for the next days' house load.

    A storage kWh held for the house saves buying ``eff`` kWh at a typical buy
    price. When the planner may grid-charge, that saving is capped by what a
    refill costs — a kWh that can be bought back cheaply tonight is only worth
    the refill, so an evening sale followed by a cheap night charge still
    happens. Both figures read the same ``plannable_slots`` window as the flat
    value; the cap's minimum is a proxy for "a cheap refill exists", and a
    negative buy in it only drags the cap below the flat value, where the final
    guard takes over.

    Args:
        price_series: Full price series (the plannable window).
        eff: Round-trip efficiency (storage → AC).
        deg_cost: Wear cost per storage kWh per leg (EUR/kWh).
        allow_grid_charging: Whether the planner may refill from the grid.
        flat_per_kwh: The flat terminal value (:func:`_terminal_value_per_storage_kwh`).

    Returns:
        EUR per storage kWh inside the reserve — never below ``flat_per_kwh``,
        so the reserve can only make the planner keep more charge.
    """
    buys = [s.buy_eur_kwh for s in price_series.plannable_slots]
    if not buys:
        return flat_per_kwh
    value = eff * median(buys)
    if allow_grid_charging:
        value = min(value, min(buys) + deg_cost)
    return max(value, flat_per_kwh)


def _saving_ratio(reserve: LoadReserve, eff: float) -> float:
    """Return the grid kWh one stored kWh of the reserve saves the house later.

    Args:
        reserve: The reserve's storage kWh and the grid kWh for the same hours.
        eff: Round-trip efficiency; the ratio when there is no reserve to learn it from.

    Returns:
        ``house_kwh / storage_kwh``, or ``eff`` when the reserve has no storage kWh.
    """
    if reserve.storage_kwh <= 0:
        return eff
    return max(0.0, reserve.house_kwh) / reserve.storage_kwh


def _house_reserve_value_per_kwh(
    price_series: PriceSeries, saving_ratio: float, deg_cost: float, flat_per_kwh: float,
) -> float:
    """Per storage-side kWh worth of charge held for the next days' house load, from stage 3 on.

    A stored kWh saves ``saving_ratio`` kWh of a later house buy at a typical buy
    price, less the wear of the discharge leg the DP does not charge beyond the
    horizon. The DP charges every bought storage kWh its price plus the wear of
    the charge leg, so a slot is bought exactly when its buy price plus twice
    the wear is under ``saving_ratio × median buy``.

    Args:
        price_series: Full price series (the plannable window, as the flat value).
        saving_ratio: Grid kWh saved per stored kWh (:func:`_saving_ratio`).
        deg_cost: Wear cost per storage kWh per leg (EUR/kWh).
        flat_per_kwh: The flat terminal value.

    Returns:
        EUR per storage kWh inside the reserve — never below ``flat_per_kwh``.
    """
    buys = [s.buy_eur_kwh for s in price_series.plannable_slots]
    if not buys:
        return flat_per_kwh
    return max(saving_ratio * median(buys) - deg_cost, flat_per_kwh)


def _precharge_value_per_kwh(
    precharge: Precharge, deg_cost: float, flat_per_kwh: float,
) -> float:
    """Per storage kWh worth of charge held up to the precharge target.

    The planner already charges every bought kWh its wear (charging is
    loss-free on the storage side), so the tier carries that wear on top of the
    buy average: a slot is then worth buying exactly when it is priced under the
    average, and the tier's size caps how much.

    Args:
        precharge: The active precharge decision (carries the buy average).
        deg_cost: Wear cost per storage kWh moved (EUR/kWh).
        flat_per_kwh: The flat terminal value.

    Returns:
        EUR per storage kWh inside the precharge — never below ``flat_per_kwh``,
        so it can only make the planner keep more charge.
    """
    average = precharge.average.value_eur_kwh if precharge.average is not None else 0.0
    return max(average + deg_cost, flat_per_kwh)


def _waypoint_value(
    waypoint: _Waypoint, soc: float, floor_soc: float, cap_kwh: float,
) -> float:
    """Return the EUR stage 4's waypoint adds for holding ``soc`` at its boundary.

    Args:
        waypoint: The order's value on the energy held at the boundary.
        soc: State of charge at the boundary (fraction).
        floor_soc: Planning floor the energy is measured from.
        cap_kwh: Estimated usable capacity.

    Returns:
        ``eur_kwh`` for each kWh up to ``size_kwh`` kWh.
    """
    energy = max(0.0, soc - floor_soc) * cap_kwh
    return waypoint.eur_kwh * min(energy, waypoint.size_kwh)


def _terminal_value(soc: float, floor_soc: float, cap_kwh: float,
                    terminal: TerminalValuation) -> float:
    """Return the EUR worth of holding ``soc`` at the end of the horizon.

    Each storage kWh above the floor is worth the highest price among the
    reserves that still cover it (the load reserve up to ``reserve_kwh``, the
    precharge up to ``precharge_kwh``, a stage's hold up to ``hold_kwh``), else
    the flat price. Every reserve price
    is never below the flat one, and the covering set only shrinks with height,
    so the function is concave in ``soc``.

    Args:
        soc: End-of-horizon state of charge (fraction).
        floor_soc: Planning floor the energy is measured from.
        cap_kwh: Estimated usable capacity.
        terminal: The valuation.

    Returns:
        Terminal value in EUR (0 at or below the floor).
    """
    energy = max(0.0, soc - floor_soc) * cap_kwh
    tiers = (
        (terminal.reserve_kwh, terminal.reserve_eur_kwh),
        (terminal.precharge_kwh, terminal.precharge_eur_kwh),
        (terminal.hold_kwh, terminal.hold_eur_kwh),
    )
    value = 0.0
    done = 0.0
    for edge in sorted({size for size, _ in tiers if size > 0}):
        top = min(energy, edge)
        if top > done:
            value += max(price for size, price in tiers if size >= edge) * (top - done)
            done = top
    return value + terminal.flat_eur_kwh * (energy - done)


# ---------------------------------------------------------------------------
# Load reserve size
# ---------------------------------------------------------------------------


def estimate_load_reserve_kwh(
    generation: GenerationSeries,
    base_load_profile: BaseLoadProfile,
    horizon_end: datetime,
    now: datetime,
    local_tz: tzinfo,
    eff: float,
    days: int = DEFAULT_SCHEDULE_LOAD_RESERVE_DAYS,
) -> LoadReserve:
    """Estimate what the house will need from the battery after the horizon.

    Walks the ``days × 24`` hours after ``horizon_end`` and sums the household
    house load each hour that same-hour forecast solar will not cover, at the
    storage the battery spends per kWh of it (the house load over the house drain,
    ``BaseLoadProfile.cover_efficiency_at``). Per-slot
    solar only reaches tomorrow 24:00, so each hour's solar is the day's
    forecast total spread over the hourly shape of the last day that has slot
    data (tomorrow, else today). Daytime surplus refilling the battery is
    deliberately ignored — the flat terminal tier above the reserve prices it.

    A day the forecast has no total for is skipped rather than guessed:
    providers with a short horizon leave ``total_d2_kwh`` onwards at their 0
    default (indistinguishable from "no data" — a real array never forecasts a
    flat 0 for a whole day), and days past d6 carry no total at all. Treating
    them as dark would reserve full days of load all summer, and borrowing a
    neighbour's total would invent a forecast; neither is reserved for.

    Args:
        generation: Forecast series (slots to tomorrow 24:00, daily totals to d6).
        base_load_profile: House drain and house load per local hour (kW).
        horizon_end: End of the last scheduled slot.
        now: Cycle timestamp — anchors "today" for the daily totals.
        local_tz: HA local timezone.
        eff: Round-trip efficiency; caps the house load's cover efficiency.
        days: Days after ``horizon_end`` to reserve for.

    Returns:
        The storage kWh the battery spends covering it and the grid kWh the
        house would buy for the same hours (both ≥ 0).
    """
    today = now.astimezone(local_tz).date()
    totals = _daily_solar_totals(generation, today)
    shape = _hourly_solar_shape(generation, local_tz, today)

    shortfall_storage_kwh = 0.0
    shortfall_house_kwh = 0.0
    for i in range(days * 24):
        t = horizon_end + timedelta(hours=i)
        local = t.astimezone(local_tz)
        total = totals.get(local.date(), 0.0)
        if total <= 0:
            continue  # no forecast for this day — don't invent one
        solar = shape[local.hour] * total
        cover_eff = base_load_profile.cover_efficiency_at(t, local_tz, eff)
        uncovered_ac = max(0.0, base_load_profile.house_load_at(t, local_tz) - solar)
        shortfall_storage_kwh += uncovered_ac / cover_eff if cover_eff > 0 else uncovered_ac
        shortfall_house_kwh += uncovered_ac
    return LoadReserve(storage_kwh=shortfall_storage_kwh, house_kwh=shortfall_house_kwh)


def sun_only_peak_soc(
    generation: GenerationSeries,
    base_load_profile: BaseLoadProfile,
    battery_config: BatteryConfig,
    battery_state: BatteryState,
    now: datetime,
    local_tz: tzinfo,
    days: int,
    haircut: float = 0.0,
) -> float | None:
    """Return the highest SoC the forecast sun alone would lift the battery to.

    Walks the next ``days × 24`` hours from the current one with no grid
    charging and no export planning: each hour's forecast solar (the day's
    total over the hourly shape, as in :func:`estimate_load_reserve_kwh`) feeds
    the house load first, the surplus charges (through the √efficiency charge
    leg) and the shortfall discharges (``shortfall / cover efficiency`` of
    storage, ``BaseLoadProfile.cover_efficiency_at``), the SoC held inside the
    battery's envelope. The walk stops at the first day the forecast has no
    total for — a missing forecast is not a dark day.

    Args:
        generation: Forecast series (slots to tomorrow 24:00, daily totals to d6).
        base_load_profile: House drain and house load per local hour (kW).
        battery_config: Battery limits (SoC envelope, round-trip efficiency).
        battery_state: Current SoC and estimated usable capacity.
        now: Cycle timestamp — the walk starts at the hour containing it.
        local_tz: HA local timezone.
        days: Days to look ahead.
        haircut: Fraction of every day's forecast total to leave out, for a
            forecast that runs high (0.1 walks on 90 % of it).

    Returns:
        The peak SoC fraction (never below the current one), or ``None`` when the
        forecast gives no basis for even the first hour.
    """
    cap_kwh = battery_state.estimated_capacity_kwh
    if cap_kwh <= 0:
        return None
    today = now.astimezone(local_tz).date()
    totals = _daily_solar_totals(generation, today)
    shape = _hourly_solar_shape(generation, local_tz, today)
    leg = math.sqrt(max(battery_config.round_trip_efficiency, 0.0)) or 1.0
    soc = min(max(battery_state.soc, battery_config.min_soc), battery_config.max_soc)
    peak = soc
    start = now.replace(minute=0, second=0, microsecond=0)
    walked = 0
    for i in range(days * 24):
        t = start + timedelta(hours=i)
        local = t.astimezone(local_tz)
        total = totals.get(local.date(), 0.0)
        if total <= 0:
            break
        net_ac = (
            shape[local.hour] * total * (1.0 - haircut)
            - base_load_profile.house_load_at(t, local_tz)
        )
        if net_ac >= 0:
            stored = net_ac * leg
        else:
            cover_eff = base_load_profile.cover_efficiency_at(
                t, local_tz, battery_config.round_trip_efficiency,
            )
            stored = net_ac / cover_eff if cover_eff > 0 else net_ac
        soc = min(
            max(soc + stored / cap_kwh, battery_config.min_soc), battery_config.max_soc,
        )
        peak = max(peak, soc)
        walked += 1
    return peak if walked else None


def _daily_solar_totals(generation: GenerationSeries, today: date) -> dict[date, float]:
    """Map local dates today … today + 6 to the forecast's daily solar kWh.

    Args:
        generation: Forecast series carrying the daily totals.
        today: Local date the totals are relative to.

    Returns:
        Daily kWh keyed by local date.
    """
    by_offset = (
        generation.total_today_kwh, generation.total_tomorrow_kwh,
        generation.total_d2_kwh, generation.total_d3_kwh, generation.total_d4_kwh,
        generation.total_d5_kwh, generation.total_d6_kwh,
    )
    return {today + timedelta(days=i): v for i, v in enumerate(by_offset)}


def _hourly_solar_shape(
    generation: GenerationSeries, local_tz: tzinfo, today: date,
) -> list[float]:
    """Return the normalised 24-hour solar profile of the latest day with slot data.

    Args:
        generation: Forecast series whose slots cover up to tomorrow.
        local_tz: HA local timezone.
        today: Local date of the cycle.

    Returns:
        24 weights summing to 1 — tomorrow's shape, else today's — or all
        zeros when neither day carries any forecast energy.
    """
    for day in (today + timedelta(days=1), today):
        hourly = [0.0] * 24
        for slot in generation.slots:
            local = slot.start.astimezone(local_tz)
            if local.date() == day:
                hourly[local.hour] += slot.expected_kwh
        total = sum(hourly)
        if total > 0:
            return [h / total for h in hourly]
    return [0.0] * 24


# ---------------------------------------------------------------------------
# Baseload lookup
# ---------------------------------------------------------------------------


def _baseload_per_slot(
    future_slots: list[PriceSlot],
    base_load_profile: BaseLoadProfile | None,
    local_tz: tzinfo | None,
    slot_hours: float,
) -> list[float]:
    """Build the per-slot expected house-load kWh series (what the grid supplies).

    Slot kWh = profile.house_load_at(slot.start) × slot_hours. When the profile
    is absent (or the local timezone wasn't supplied) we fall back to zero so
    the DP still produces a valid (if optimistic) schedule.

    Args:
        future_slots: Slots to schedule.
        base_load_profile: Per-hour baseload profile, or ``None``.
        local_tz: Local timezone used by ``BaseLoadProfile.house_load_at``.
        slot_hours: Slot duration in hours.

    Returns:
        List of expected house-load kWh aligned with ``future_slots``.
    """
    if base_load_profile is None or local_tz is None:
        return [0.0] * len(future_slots)
    return [
        base_load_profile.house_load_at(p.start, local_tz) * slot_hours
        for p in future_slots
    ]


def _cover_efficiency_per_slot(
    future_slots: list[PriceSlot],
    base_load_profile: BaseLoadProfile | None,
    local_tz: tzinfo | None,
    eff: float,
) -> list[float]:
    """Build the per-slot AC house load delivered per storage kWh drained.

    Args:
        future_slots: Slots to schedule.
        base_load_profile: Per-hour baseload profile, or ``None``.
        local_tz: Local timezone used by ``BaseLoadProfile.cover_efficiency_at``.
        eff: Round-trip efficiency; the value when the profile has no learned load.

    Returns:
        List of cover efficiencies aligned with ``future_slots``.
    """
    if base_load_profile is None or local_tz is None:
        return [eff] * len(future_slots)
    return [
        base_load_profile.cover_efficiency_at(p.start, local_tz, eff)
        for p in future_slots
    ]


# ---------------------------------------------------------------------------
# DP internals
# ---------------------------------------------------------------------------


class _Bucketer:
    """Maps between continuous SoC and discrete bucket indices.

    Buckets are evenly spaced from min_soc to max_soc, inclusive. Bucket 0
    is min_soc; bucket N-1 is max_soc. ``has_envelope`` is False when the
    SoC envelope collapses to a point — the DP must fall back to a fixed plan.
    """

    def __init__(self, min_soc: float, max_soc: float, n_buckets: int) -> None:
        """Set up the bucketing for the given SoC envelope.

        Args:
            min_soc: Minimum permitted SoC (0..1).
            max_soc: Maximum permitted SoC (0..1).
            n_buckets: Number of discrete buckets.
        """
        self._min = min_soc
        self._max = max_soc
        self._n = n_buckets
        self._span = max_soc - min_soc
        self.has_envelope = self._span > 0 and n_buckets > 1
        self._step = self._span / (n_buckets - 1) if self.has_envelope else 0.0

    @property
    def n_buckets(self) -> int:
        """Number of buckets in the discretization."""
        return self._n

    @property
    def step_soc(self) -> float:
        """SoC between two adjacent buckets (0 without an envelope)."""
        return self._step

    def to_index(self, soc: float) -> int:
        """Snap a continuous SoC to its nearest bucket index, clamped to range.

        Args:
            soc: Continuous SoC value.

        Returns:
            Bucket index in [0, n_buckets-1].
        """
        if self._step == 0:
            return 0
        idx = int(round((soc - self._min) / self._step))
        if idx < 0:
            return 0
        if idx >= self._n:
            return self._n - 1
        return idx

    def to_soc(self, index: int) -> float:
        """Convert a bucket index back to its representative SoC.

        Args:
            index: Bucket index.

        Returns:
            Continuous SoC of the bucket node (``min + index × step``).
        """
        return self._min + index * self._step

    def to_interp(self, soc: float) -> tuple[int, int, float]:
        """Locate ``soc`` between two adjacent buckets for value interpolation.

        Returns the pair of bucket indices that bracket ``soc`` plus the
        fractional position toward the upper one. Callers compute an
        interpolated value as ``(1 - frac) * v[lo] + frac * v[hi]``. When
        ``soc`` falls outside the envelope, ``lo == hi`` and ``frac == 0``
        so the lookup degenerates to the boundary bucket. Without this
        interpolation the DP's value lookup snaps to a single bucket and
        loses sub-bucket SoC gains — e.g. a small solar surplus stored
        each slot looks identical to feeding in, so the planner picks the
        immediate revenue and burns through prime storage opportunities.

        Args:
            soc: Continuous SoC value.

        Returns:
            ``(lo_index, hi_index, frac_to_hi)``.
        """
        if self._step == 0:
            return 0, 0, 0.0
        raw = (soc - self._min) / self._step
        if raw <= 0:
            return 0, 0, 0.0
        if raw >= self._n - 1:
            return self._n - 1, self._n - 1, 0.0
        lo = int(raw)
        return lo, lo + 1, raw - lo


class _OutcomeTable:
    """Per-cell ``simulate_slot`` results for one solar vector, filled on demand.

    A cell is (slot, SoC bucket, action). Its outcome depends on nothing a stage
    changes (masks, pins, terminal tiers) — only on the solar vector the stage
    plans on — so stages that plan on the same solar share one table instead of
    simulating the same cells again. Flat arrays: ~25 bytes per cell.
    """

    __slots__ = ("frac", "hi", "known", "lo", "reward", "throughput")

    def __init__(self, n_cells: int) -> None:
        """Allocate an all-unknown table of ``n_cells`` cells."""
        self.known = bytearray(n_cells)
        self.reward = array("d", bytes(8 * n_cells))
        self.frac = array("d", bytes(8 * n_cells))
        self.throughput = array("d", bytes(8 * n_cells))
        self.lo = array("H", bytes(2 * n_cells))
        self.hi = array("H", bytes(2 * n_cells))


def _run_dp(
    future_slots: list[PriceSlot],
    baseload_kwh: list[float],
    cover_eff: list[float],
    solar_kwh: list[float],
    slot_hours: float,
    battery_config: BatteryConfig,
    cap_kwh: float,
    deg_cost: float,
    export_limit_kw: float | None,
    bucketer: _Bucketer,
    terminal: TerminalValuation,
    mode_change_penalty: float,
    actions: tuple[StorageMode, ...],
    max_discharge_to_grid_kw: float | None = None,
    discharge_blocked: list[bool] | None = None,
    feed_in_blocked: list[bool] | None = None,
    pinned: list[StorageMode | None] | None = None,
    closed: frozenset[StorageMode] = frozenset(),
    outcomes: _OutcomeTable | None = None,
    waypoint: _Waypoint | None = None,
    night_slots: list[bool] | None = None,
) -> list[list[list[StorageMode]]]:
    """Backward DP — compute the optimal mode for every (slot, soc_bucket, prev_mode) cell.

    State is augmented with ``prev_mode`` so the mode-change penalty can be
    charged correctly during recursion. The terminal value (see
    :func:`_terminal_value`) rewards keeping charge in the battery at
    end-of-horizon in tiers — the load reserve, the precharge target and the
    stage hold each at their own price, the rest at the flat price, into which
    the profitability tilt is already baked.

    GridCharge only buys: it is offered only in a cell where it can charge —
    below the full bucket (``max_soc``) and with a charge leg above 0
    (``battery_config.max_charge_power_kw``). Elsewhere it charges nothing and
    only holds the battery idle while the grid feeds the house; offering that
    hold made filling up early worth more than buying in the cheapest slot.

    Args:
        future_slots: Slots to schedule (chronological).
        baseload_kwh: Expected house load per slot (length matches ``future_slots``).
        cover_eff: AC house load delivered per storage kWh drained, per slot.
        solar_kwh: Expected solar per slot (length matches ``future_slots``).
        slot_hours: Slot duration in hours.
        battery_config: Battery limits.
        cap_kwh: Estimated usable capacity.
        deg_cost: Degradation cost EUR/kWh.
        export_limit_kw: Deployment export cap.
        bucketer: SoC bucketization helper.
        terminal: Worth of storage-side kWh held at end-of-horizon, in tiers
            (load reserve, precharge, hold, flat).
        mode_change_penalty: EUR per storage-kWh moved when mode changes.
        actions: Modes the DP may pick from (possibly filtered by policy).
        max_discharge_to_grid_kw: AC-power cap for Discharge mode; ``None``
            means hardware max.
        discharge_blocked: Per-slot flags; ``True`` removes Discharge from that
            slot's choices (its sell price is below the battery cycle cost, or
            below the discharge gate's running average). ``None`` blocks nothing.
        feed_in_blocked: Per-slot flags; ``True`` removes FeedIn from that slot's
            choices (its sell price is below the feed-in floor). ``None`` blocks
            nothing.
        pinned: Per-slot fixed modes; a slot with one has that mode as its only
            choice, whatever the masks and ``closed`` say (a stage keeps what an
            earlier stage gave the slot) — except a pinned GridCharge in a cell
            where it cannot charge, which takes the choices the slot would have
            there unpinned, without GridCharge. ``None`` pins nothing.
        closed: Modes removed from the choices of every slot that is not pinned
            (e.g. GridCharge while a stage may only sell).
        outcomes: Table sized ``n_slots × n_buckets × len(actions)`` holding the
            simulation results of earlier solves on this same ``solar_kwh`` (and
            everything else but the masks, pins and ``terminal``); read from and
            filled in. ``None`` simulates every cell afresh.
        waypoint: Stage 4's value on the energy held at one slot boundary (see
            :class:`_Waypoint`), added to the value layer of that boundary. It
            also closes StandBy in the slots before the boundary and GridCharge
            from it on. ``None`` adds nothing.
        night_slots: Per-slot flags from :func:`_night_slots`. StandBy is closed
            in a slot flagged ``False``; in a night slot it competes with the other
            choices and wins only by more than ``_STANDBY_WIN_EUR``, except in the
            bottom SoC bucket (``min_soc``), where a tie goes to StandBy (every
            other choice stays open, so forecast PV keeps its value). A pinned
            slot keeps its pin and StandBy is never pinned. ``None`` applies no
            gate.

    Returns:
        ``choice[t][b][m]`` — the optimal StorageMode for slot ``t`` when the
        current SoC bucket is ``b`` and the previous slot's mode was index
        ``m`` (or ``len(actions)`` for "no previous mode" at slot 0).
    """
    n_slots = len(future_slots)
    n_buckets = bucketer.n_buckets
    full_bucket = n_buckets - 1
    can_charge = battery_config.max_charge_power_kw > 0
    n_modes = len(actions)
    # Slot t's "previous mode" index ranges over 0..n_modes (with n_modes meaning
    # "no previous", used at the very first decision when the inverter mode is
    # unknown). We size every layer the same for symmetry; the extra column
    # costs negligible memory.
    n_prev = n_modes + 1
    sentinel_prev = n_modes
    fallback_mode = actions[0]

    # value[t][b][m] — best total reward from slot t through T given soc b and
    # previous mode index m. value[n_slots] holds the terminal valuation per
    # bucket, identical across all prev_mode columns.
    value: list[list[list[float]]] = [
        [[0.0] * n_prev for _ in range(n_buckets)]
        for _ in range(n_slots + 1)
    ]
    for b in range(n_buckets):
        v_term = _terminal_value(
            bucketer.to_soc(b), battery_config.min_soc, cap_kwh, terminal,
        )
        for m in range(n_prev):
            value[n_slots][b][m] = v_term

    def add_waypoint(layer: list[list[float]]) -> None:
        """Add the waypoint's value of each bucket's energy to one value layer."""
        if waypoint is None:
            return
        for b, per_prev in enumerate(layer):
            gain = _waypoint_value(
                waypoint, bucketer.to_soc(b), battery_config.min_soc, cap_kwh,
            )
            for m in range(n_prev):
                per_prev[m] += gain

    if waypoint is not None and waypoint.boundary_index == n_slots:
        add_waypoint(value[n_slots])

    choice: list[list[list[StorageMode]]] = [
        [[fallback_mode] * n_prev for _ in range(n_buckets)]
        for _ in range(n_slots)
    ]

    for t in range(n_slots - 1, -1, -1):
        price = future_slots[t]
        next_layer = value[t + 1]
        barred = closed | frozenset(
            mode for mode, mask in (
                (StorageMode.Discharge, discharge_blocked),
                (StorageMode.FeedIn, feed_in_blocked),
            ) if mask is not None and mask[t]
        )
        if waypoint is not None:
            barred |= (
                {StorageMode.StandBy} if t < waypoint.boundary_index else {StorageMode.GridCharge}
            )
        pin = None if pinned is None or pinned[t] not in actions else pinned[t]
        # The choices of the slot were it free (a pinned GridCharge that cannot
        # charge falls back to them). StandBy is never pinned and never offered by
        # day: a night slot lets it compete (``standby_open``), and a tie at its
        # bottom bucket goes to StandBy.
        free_outside = [action not in barred for action in actions]
        standby_open = (
            StorageMode.StandBy in actions and StorageMode.StandBy not in barred
            and (night_slots is None or night_slots[t])
        )
        if night_slots is not None and not standby_open:
            free_outside = [
                ok and action != StorageMode.StandBy
                for ok, action in zip(free_outside, actions, strict=True)
            ]
        pin_only = None if pin is None else [action == pin for action in actions]
        falls_back = pin is None or pin is StorageMode.GridCharge
        for b in range(n_buckets):
            # Rule F is a tie-break, not a closure: every allowed action stays open
            # at the floor, so a night slot with forecast PV still values it.
            at_floor = standby_open and night_slots is not None and b == 0
            allowed = free_outside if pin_only is None else pin_only
            if falls_back and (b == full_bucket or not can_charge):
                # GridCharge only buys: where it cannot charge it would hold
                # the battery idle while the grid feeds the house, and that
                # hold made filling up early worth more than buying in the
                # cheapest slot. A pinned GridCharge takes the free choices.
                allowed = [
                    ok and action != StorageMode.GridCharge
                    for ok, action in zip(free_outside, actions, strict=True)
                ]
            soc_in = bucketer.to_soc(b)
            # Per-action outcome is independent of prev_mode (only the penalty
            # depends on it), so compute outcomes once per (b, action) and
            # reuse across prev_mode columns. The next-layer value is read
            # via linear interpolation between the two buckets bracketing
            # the resulting SoC — snap-to-bucket loses sub-bucket gains
            # (e.g. storing a small solar surplus every slot), which makes
            # the DP miss long arbitrage chains built out of tiny per-slot
            # SoC moves.
            per_action: list[tuple[float, int, int, float, float] | None] = []
            for action_idx, action in enumerate(actions):
                if not allowed[action_idx]:
                    per_action.append(None)
                    continue
                cell = (t * n_buckets + b) * n_modes + action_idx
                if outcomes is not None and outcomes.known[cell]:
                    per_action.append((
                        outcomes.reward[cell], outcomes.lo[cell], outcomes.hi[cell],
                        outcomes.frac[cell], outcomes.throughput[cell],
                    ))
                    continue
                outcome = simulate_slot(
                    soc_in=soc_in,
                    mode=action,
                    solar_kwh=solar_kwh[t],
                    baseload_kwh=baseload_kwh[t],
                    buy_eur_kwh=price.buy_eur_kwh,
                    sell_eur_kwh=price.sell_eur_kwh,
                    slot_hours=slot_hours,
                    battery_cfg=battery_config,
                    est_capacity_kwh=cap_kwh,
                    deg_cost_eur_kwh=deg_cost,
                    export_limit_kw=export_limit_kw,
                    max_discharge_to_grid_kw=max_discharge_to_grid_kw,
                    load_cover_eff=cover_eff[t],
                )
                lo, hi, frac = bucketer.to_interp(outcome.soc_out)
                throughput = _storage_throughput(outcome)
                per_action.append((outcome.reward_eur, lo, hi, frac, throughput))
                if outcomes is not None:
                    outcomes.known[cell] = 1
                    outcomes.reward[cell] = outcome.reward_eur
                    outcomes.lo[cell] = lo
                    outcomes.hi[cell] = hi
                    outcomes.frac[cell] = frac
                    outcomes.throughput[cell] = throughput

            for prev_m in range(n_prev):
                best_total = float("-inf")
                best_mode = fallback_mode
                standby_total = float("-inf")
                for action_idx, action in enumerate(actions):
                    entry = per_action[action_idx]
                    if entry is None:
                        continue
                    reward, lo, hi, frac, throughput = entry
                    # Penalty applies only when the chosen action differs from
                    # the previous mode and the battery actually moves energy.
                    if prev_m == sentinel_prev or prev_m == action_idx:
                        penalty = 0.0
                    else:
                        penalty = mode_change_penalty * throughput
                    v_next = (
                        next_layer[lo][action_idx]
                        + frac * (next_layer[hi][action_idx] - next_layer[lo][action_idx])
                    )
                    total = reward - penalty + v_next
                    if action == StorageMode.StandBy:
                        standby_total = total
                        continue
                    if total > best_total:
                        best_total = total
                        best_mode = action
                # Lowest priority: StandBy wins only by more than the margin, so a
                # tie keeps the powered mode. At the bottom bucket of a night slot
                # the battery gives the house nothing either way, so a tie goes to
                # StandBy: they look equally good, power off.
                if standby_total > float("-inf") and (
                    standby_total >= best_total if at_floor
                    else standby_total > best_total + _STANDBY_WIN_EUR
                ):
                    best_total = standby_total
                    best_mode = StorageMode.StandBy
                value[t][b][prev_m] = best_total
                choice[t][b][prev_m] = best_mode
        if waypoint is not None and waypoint.boundary_index == t:
            add_waypoint(value[t])

    return choice


def _storage_throughput(outcome: SlotOutcome) -> float:
    """Storage-side throughput in kWh — charge_ac + the storage the discharge drained.

    Args:
        outcome: simulate_slot result.

    Returns:
        Total storage-side energy moved through the battery this slot.
    """
    return outcome.batt_charge_kwh + outcome.storage_drained_kwh


def _forward_roll(
    future_slots: list[PriceSlot],
    baseload_kwh: list[float],
    cover_eff: list[float],
    solar_kwh: list[float],
    slot_hours: float,
    battery_config: BatteryConfig,
    battery_state: BatteryState,
    cap_kwh: float,
    deg_cost: float,
    export_limit_kw: float | None,
    bucketer: _Bucketer,
    choice: list[list[list[StorageMode]]],
    now: datetime,
    current_mode: StorageMode | None,
    mode_change_penalty: float,
    actions: tuple[StorageMode, ...],
    max_discharge_to_grid_kw: float | None = None,
) -> Schedule:
    """Walk the chosen policy forward from the actual current SoC and mode.

    The policy lookup uses the bucket containing the current SoC together with
    the previous slot's mode index, so the mode-change penalty is honoured.
    Per-slot energy flows are re-simulated at the *exact* SoC so the displayed
    SoC trajectory and rewards remain continuous between bucket boundaries.

    Args:
        future_slots: Slots to schedule.
        baseload_kwh: Per-slot house-load kWh.
        cover_eff: AC house load delivered per storage kWh drained, per slot.
        solar_kwh: Per-slot solar kWh.
        slot_hours: Slot duration in hours.
        battery_config: Battery limits.
        battery_state: Current SoC and estimated capacity.
        cap_kwh: Estimated usable capacity.
        deg_cost: Degradation cost EUR/kWh.
        export_limit_kw: Deployment export cap.
        bucketer: SoC bucketization helper.
        choice: DP policy ``choice[t][b][m] -> StorageMode``.
        now: Cycle timestamp.
        current_mode: Mode active on the inverter at start of horizon; used to
            charge the first-slot mode-change penalty. ``None`` skips it.
        mode_change_penalty: EUR per storage-kWh moved on a mode change.
        actions: Modes the DP considered (must match ``_run_dp``).
        max_discharge_to_grid_kw: AC-power cap for Discharge mode; ``None``
            means hardware max.

    Returns:
        Schedule with per-slot StorageMode, projected SoC, reward, and reason.
        Per-slot reward includes any mode-change penalty already deducted.
    """
    soc = _roll_start_soc(battery_config, battery_state)
    schedule_slots: list[ScheduleSlot] = []
    total_profit = 0.0
    sentinel_prev = len(actions)
    prev_idx = _mode_to_index(current_mode, sentinel_prev, actions)

    for t, price in enumerate(future_slots):
        bucket = bucketer.to_index(soc)
        mode = choice[t][bucket][prev_idx]
        refilling = soc < battery_config.min_soc - _SOC_EPS and mode in _EXPORT_MODES
        if refilling:
            # The DP's lowest bucket is min_soc, where an export mode moves no
            # battery energy and looks like "export the solar". Below the floor
            # that solar belongs in the battery, and a forced mode would only
            # hand the inverter an export target it cannot meet from storage.
            mode = _refill_mode(price, actions)
        outcome = simulate_slot(
            soc_in=soc,
            mode=mode,
            solar_kwh=solar_kwh[t],
            baseload_kwh=baseload_kwh[t],
            buy_eur_kwh=price.buy_eur_kwh,
            sell_eur_kwh=price.sell_eur_kwh,
            slot_hours=slot_hours,
            battery_cfg=battery_config,
            est_capacity_kwh=cap_kwh,
            deg_cost_eur_kwh=deg_cost,
            export_limit_kw=export_limit_kw,
            max_discharge_to_grid_kw=max_discharge_to_grid_kw,
            load_cover_eff=cover_eff[t],
        )
        action_idx = actions.index(mode)
        if prev_idx == sentinel_prev or prev_idx == action_idx:
            penalty = 0.0
        else:
            penalty = mode_change_penalty * _storage_throughput(outcome)
        adjusted_reward = outcome.reward_eur - penalty
        schedule_slots.append(_make_schedule_slot(
            price, mode, outcome, slot_hours, adjusted_reward,
            reason=(
                f"Below min SoC — refilling; solar→batt "
                f"{outcome.batt_charge_kwh:.2f} kWh, no export mode"
                if refilling else None
            ),
        ))
        total_profit += adjusted_reward
        soc = outcome.soc_out
        prev_idx = action_idx

    return Schedule(
        slots=schedule_slots,
        total_expected_profit_eur=total_profit,
        degradation_cost_per_kwh=deg_cost,
        computed_at=now,
    )


def _mode_to_index(
    mode: StorageMode | None,
    sentinel: int,
    actions: tuple[StorageMode, ...],
) -> int:
    """Resolve an external StorageMode to its index in the DP action list.

    Modes that are not in the DP action set (TRACK, UNKNOWN, or any mode
    excluded by policy) collapse to the sentinel so the first slot is not
    penalised for "changing away" from them; this matches the convention used
    during DP construction.

    Args:
        mode: Inverter mode at the start of the forward roll, or ``None``.
        sentinel: Value returned for unknown / off-set modes.
        actions: The active DP action tuple.

    Returns:
        Index into ``actions`` or ``sentinel``.
    """
    if mode is None or mode not in actions:
        return sentinel
    return actions.index(mode)


# ---------------------------------------------------------------------------
# Per-slot record construction
# ---------------------------------------------------------------------------


def _make_schedule_slot(
    price_slot: PriceSlot,
    mode: StorageMode,
    outcome: SlotOutcome,
    slot_hours: float,
    expected_profit_eur: float | None = None,
    reason: str | None = None,
) -> ScheduleSlot:
    """Pack a per-slot outcome into the public ScheduleSlot record.

    ``power_kw`` exposes the dominant battery flow (charge or discharge),
    converted from per-slot kWh to kW via the slot duration. Modes that move
    no battery energy (StandBy, NoExport at full battery, FeedIn with no over-cap
    surplus) report 0.

    Args:
        price_slot: Source PriceSlot supplying start/end and prices.
        mode: StorageMode the DP picked for this slot.
        outcome: simulate_slot result for the same (mode, slot) pair.
        slot_hours: Slot duration in hours (for kW conversion).
        expected_profit_eur: Optional override (e.g. when the caller has
            already subtracted a mode-change penalty); when ``None`` the
            raw ``outcome.reward_eur`` is reported.
        reason: Optional override of the dashboard reason (e.g. when the
            forward roll replaced the DP's pick); ``None`` derives it from the
            mode.

    Returns:
        ScheduleSlot ready for downstream consumers.
    """
    flow_kwh = max(outcome.batt_charge_kwh, outcome.batt_discharge_kwh)
    power_kw = (flow_kwh / slot_hours) if slot_hours > 0 else 0.0
    profit = expected_profit_eur if expected_profit_eur is not None else outcome.reward_eur
    return ScheduleSlot(
        start=price_slot.start,
        end=price_slot.end,
        mode=mode,
        power_kw=power_kw,
        expected_soc_after=outcome.soc_out,
        expected_profit_eur=profit,
        reason=reason if reason is not None else _reason_for(mode, price_slot, outcome),
        spillover_kwh=spillover_kwh(
            outcome, mode=mode, sell_eur_kwh=price_slot.sell_eur_kwh,
        ),
    )


def _reason_for(
    mode: StorageMode, price_slot: PriceSlot, outcome: SlotOutcome,
) -> str:
    """Build the human-readable reason field for a ScheduleSlot.

    Args:
        mode: Chosen mode for the slot.
        price_slot: Price context (used for buy/sell prices in the message).
        outcome: simulate_slot result (used for the battery-flow magnitude).

    Returns:
        One-line description suitable for the dashboard.
    """
    if mode == StorageMode.GridCharge:
        return f"Grid-charge at {price_slot.buy_eur_kwh:.4f} EUR/kWh"
    if mode == StorageMode.Discharge:
        return f"Discharge to grid at {price_slot.sell_eur_kwh:.4f} EUR/kWh"
    if mode == StorageMode.FeedIn:
        return f"Feed-in priority at {price_slot.sell_eur_kwh:.4f} EUR/kWh"
    if mode == StorageMode.SelfUse:
        return f"Self-use; solar→batt {outcome.batt_charge_kwh:.2f} kWh"
    if mode == StorageMode.NoExport:
        return f"Self-use, no export; solar→batt {outcome.batt_charge_kwh:.2f} kWh"
    if mode == StorageMode.StandBy:
        return "Inverter powered down"
    return str(mode.value)


# ---------------------------------------------------------------------------
# Degenerate fallbacks
# ---------------------------------------------------------------------------


def _empty_schedule(degradation_cost: float, now: datetime) -> Schedule:
    """Return an empty Schedule with metadata fields populated."""
    return Schedule(
        slots=[],
        total_expected_profit_eur=0.0,
        degradation_cost_per_kwh=degradation_cost,
        computed_at=now,
    )


def _standby_only_schedule(
    future_slots: list[PriceSlot],
    baseload_kwh: list[float],
    cover_eff: list[float],
    solar_kwh: list[float],
    slot_hours: float,
    battery_config: BatteryConfig,
    cap_kwh: float,
    deg_cost: float,
    export_limit_kw: float | None,
    now: datetime,
    standby_slots: list[bool],
) -> Schedule:
    """Emit StandBy in the night slots and SelfUse elsewhere — used when the SoC envelope is degenerate.

    Args:
        future_slots: Slots to schedule.
        baseload_kwh: Per-slot house-load kWh.
        cover_eff: AC house load delivered per storage kWh drained, per slot.
        solar_kwh: Per-slot solar kWh.
        slot_hours: Slot duration in hours.
        battery_config: Battery limits.
        cap_kwh: Estimated usable capacity.
        deg_cost: Degradation cost EUR/kWh.
        export_limit_kw: Deployment export cap.
        now: Cycle timestamp.
        standby_slots: Per slot, whether the StandBy gate allows it (Use Standby
            on, a driver that can power off, a night slot); all False when it never
            does.

    Returns:
        Schedule with StandBy in the allowed slots and SelfUse in the rest.
    """
    soc = battery_config.min_soc
    schedule_slots: list[ScheduleSlot] = []
    total = 0.0
    for t, price in enumerate(future_slots):
        mode = StorageMode.StandBy if standby_slots[t] else StorageMode.SelfUse
        outcome = simulate_slot(
            soc_in=soc,
            mode=mode,
            solar_kwh=solar_kwh[t],
            baseload_kwh=baseload_kwh[t],
            buy_eur_kwh=price.buy_eur_kwh,
            sell_eur_kwh=price.sell_eur_kwh,
            slot_hours=slot_hours,
            battery_cfg=battery_config,
            est_capacity_kwh=cap_kwh,
            deg_cost_eur_kwh=deg_cost,
            export_limit_kw=export_limit_kw,
            load_cover_eff=cover_eff[t],
        )
        schedule_slots.append(_make_schedule_slot(price, mode, outcome, slot_hours))
        total += outcome.reward_eur
        soc = outcome.soc_out
    return Schedule(
        slots=schedule_slots,
        total_expected_profit_eur=total,
        degradation_cost_per_kwh=deg_cost,
        computed_at=now,
    )
