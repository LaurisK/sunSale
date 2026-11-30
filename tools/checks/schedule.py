"""Schedule deep check, SoC sparkline, and schedule TUI widgets."""
from __future__ import annotations

import importlib.util
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from statistics import median
from zoneinfo import ZoneInfo

from rich.text import Text
from textual.app import ComposeResult
from textual.widgets import Collapsible, DataTable, Sparkline, Static

from .snapshot import Snapshot

# Debug-view figures are rounded to 4 decimals; 1 Wh absorbs the rounding.
_SPILLOVER_TOL_KWH = 1e-3

# The modes in which the battery trades with the grid, and the planner stages
# that may choose them (1 overfill, 2 stock-up, 3 house reserve, 4 buy order,
# 5 sell bar, 6 profit).
_GRID_MODE_VALUES = frozenset({"grid_charge", "discharge"})
_STAGES = frozenset({1, 2, 3, 4, 5, 6})
_HOUSE_RESERVE_STAGE = 3
_BUY_ORDER_STAGE = 4

# GridCharge only buys: the planner offers it only where it can charge, with no
# exception, so a planned GridCharge slot always charges. 1 W separates a real
# charge, even a sub-bucket top-up, from the 0 kW hold.
_BUY_MIN_POWER_KW = 1e-3

# StandBy (the inverter's power-off) is planned only in slots with the sun below
# the horizon at both ends. A night slot that starts at the minimum SoC must idle
# as StandBy (or buy), within this SoC tolerance of the floor.
_FLOOR_SOC_TOL = 0.001


def _load_solar_elevation_deg():
    """Return ``pipeline.solar_geometry.solar_elevation_deg``, loaded from its file.

    The module is pure standard library; loading it by path keeps this tool from
    importing the integration package, whose ``__init__`` needs Home Assistant.
    """
    path = (
        Path(__file__).resolve().parents[2]
        / "custom_components" / "sun_sale" / "pipeline" / "solar_geometry.py"
    )
    spec = importlib.util.spec_from_file_location("_sunsale_solar_geometry", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.solar_elevation_deg


_solar_elevation_deg = _load_solar_elevation_deg()

# Mirrors ``inbound.observer.battery_trade.BOUGHT_CARRY_LIMIT``: the longest a
# derived-power sample is held across a gap into a counting window.
_BOUGHT_CARRY_LIMIT = timedelta(minutes=15)


def _utc(iso: str) -> datetime | None:
    """Parse an ISO timestamp to UTC, or None when it does not parse."""
    try:
        return datetime.fromisoformat(iso).astimezone(UTC)
    except (ValueError, TypeError):
        return None


@dataclass
class ScheduleCheckResult:
    """Result of the schedule deep-check: slot ordering and profit consistency."""

    skipped: bool = False
    skip_reason: str = ""
    slot_count: int = 0
    total_expected_profit_eur: float = 0.0
    computed_profit_sum: float = 0.0
    export_limit_kw: float | None = None
    slot_rows: list[dict] = field(default_factory=list)
    mismatches: list[str] = field(default_factory=list)
    overall_ok: bool = True
    terminal: TerminalCheck | None = None
    gate: GateCheck | None = None
    precharge: PrechargeCheck | None = None
    feed_in_floor: FeedInFloorCheck | None = None
    house_reserve: HouseReserveCheck | None = None
    buy_order: BuyOrderCheck | None = None


# Tolerances for the terminal recompute. Prices reach the debug view rounded to
# 4 decimals, so a median can drift by ~1e-4; the reserve sums 72 hours of
# baseload rounded to 4 decimals.
_EUR_TOL = 1e-3
_KWH_TOL = 0.05

# Mirrors DEFAULT_SCHEDULE_LOAD_RESERVE_DAYS in contract/const.py — used when the snapshot's
# policy block predates the load_reserve_days knob.
_LOAD_RESERVE_DAYS = 3


@dataclass
class TerminalCheck:
    """Declared vs recomputed end-of-horizon valuation."""

    enabled: bool = False
    declared_flat_eur_kwh: float = 0.0
    computed_flat_eur_kwh: float | None = None
    declared_reserve_eur_kwh: float = 0.0
    computed_reserve_eur_kwh: float | None = None
    declared_reserve_kwh: float = 0.0
    computed_reserve_kwh: float | None = None
    skip_reason: str = ""
    ok: bool = True


@dataclass
class GateCheck:
    """Declared discharge-gate state vs what the schedule and prices imply."""

    enabled: bool = False
    active: bool = False
    average_eur_kwh: float | None = None
    below_average_discharges: int = 0
    round_trip_gain_eur: float = 0.0
    overfill_gain_eur: float = 0.0
    below_cost_discharges: int = 0
    problems: list[str] = field(default_factory=list)
    skip_reason: str = ""
    ok: bool = True


@dataclass
class PrechargeCheck:
    """Declared precharge state vs the prices and terminal valuation it implies."""

    enabled: bool = False
    active: bool = False
    average_eur_kwh: float | None = None
    target_soc: float | None = None
    peak_soc: float | None = None
    problems: list[str] = field(default_factory=list)
    skip_reason: str = ""
    ok: bool = True


@dataclass
class HouseReserveCheck:
    """Declared stage-3 (house reserve) figures vs what the snapshot's inputs imply."""

    enabled: bool = False
    active: bool = False
    declared_house_kwh: float = 0.0
    computed_house_kwh: float | None = None
    declared_saving_ratio: float = 0.0
    computed_saving_ratio: float | None = None
    declared_value_eur_kwh: float = 0.0
    computed_value_eur_kwh: float | None = None
    stage_3_slots: int = 0
    buys_above_value: int = 0
    problems: list[str] = field(default_factory=list)
    skip_reason: str = ""
    ok: bool = True


@dataclass
class BuyOrderCheck:
    """Declared stage-4 (buy order) figures vs the order, the prices and the power history."""

    active: bool = False
    declared_remaining_kwh: float = 0.0
    computed_remaining_kwh: float | None = None
    planned_kwh: float = 0.0
    price_eur_kwh: float = 0.0
    stage_4_slots: int = 0
    stage_4_kwh: float = 0.0
    problems: list[str] = field(default_factory=list)
    skip_reason: str = ""
    ok: bool = True


@dataclass
class FeedInFloorCheck:
    """Declared feed-in-floor state vs the prices and plan it implies."""

    enabled: bool = False
    active: bool = False
    overfill: bool = False
    floor_eur_kwh: float | None = None
    below_floor_feed_ins: int = 0
    problems: list[str] = field(default_factory=list)
    skip_reason: str = ""
    ok: bool = True


def check_schedule(snap: Snapshot) -> ScheduleCheckResult:
    """Validate schedule slot ordering and summed profit matches the declared total.

    Every GridCharge / Discharge slot must name the stage that chose it (1 to 6),
    and every GridCharge slot must charge (more than ``_BUY_MIN_POWER_KW``).

    Args:
        snap: Coordinator snapshot containing outputs.schedule.

    Returns:
        ScheduleCheckResult with per-slot data and overall pass/fail.
    """
    result = ScheduleCheckResult()

    schedule = snap.outputs.get("schedule")
    if not schedule:
        result.skipped = True
        result.skip_reason = "outputs.schedule is null"
        return result

    slots = schedule.get("slots") or []
    result.slot_count = len(slots)
    result.total_expected_profit_eur = schedule.get("total_expected_profit_eur") or 0.0

    policy = snap.pipeline.get("schedule_policy") or {}
    result.export_limit_kw = policy.get("export_limit_kw")
    if result.export_limit_kw is not None and result.export_limit_kw < 0:
        result.mismatches.append("export_limit_kw")
        result.overall_ok = False

    calculation = snap.pipeline.get("calculation") or {}
    solar_by_start = {
        _utc(c["start"]): c.get("expected_solar_kwh") or 0.0
        for c in calculation.get("slots") or []
    }

    now = datetime.now(UTC)
    last_dt: datetime | None = None
    computed_profit = 0.0
    battery = snap.inputs.get("battery") or {}
    soc_before: float | None = battery.get("soc")
    effective = policy.get("effective") or {}
    buy_order_boundary = _utc(((schedule.get("buy_order") or {}).get("boundary")) or "")

    for s in slots:
        start_str = s.get("start", "")
        end_str = s.get("end", start_str)

        try:
            start_dt: datetime | None = datetime.fromisoformat(start_str).astimezone(UTC)
        except (ValueError, AttributeError):
            start_dt = None

        try:
            end_dt: datetime | None = datetime.fromisoformat(end_str).astimezone(UTC)
        except (ValueError, AttributeError):
            end_dt = None

        is_current = (
            start_dt is not None and end_dt is not None and start_dt <= now < end_dt
        )
        ok = last_dt is None or start_dt is None or start_dt >= last_dt
        if not ok:
            result.mismatches.append(start_str)
            result.overall_ok = False

        profit = s.get("expected_profit_eur") or 0.0
        computed_profit += profit

        spillover = s.get("spillover_kwh")
        if spillover is not None:
            solar = solar_by_start.get(_utc(start_str))
            if spillover < 0 or (solar is not None and spillover > solar + _SPILLOVER_TOL_KWH):
                ok = False
                result.mismatches.append(f"spillover {start_str}")
                result.overall_ok = False

        if s.get("mode") in _GRID_MODE_VALUES and s.get("stage") not in _STAGES:
            ok = False
            result.mismatches.append(f"stage {start_str}")
            result.overall_ok = False

        if "grid_charge" == s.get("mode") and (s.get("power_kw") or 0.0) <= _BUY_MIN_POWER_KW:
            ok = False
            result.mismatches.append(f"grid_charge {start_str}: charges nothing (0 kW)")
            result.overall_ok = False

        problem = _standby_problem(
            s, soc_before, effective, policy.get("use_standby"), buy_order_boundary,
        )
        if problem is not None:
            ok = False
            result.mismatches.append(f"{s.get('mode')} {start_str}: {problem}")
            result.overall_ok = False

        raw_soc = s.get("expected_soc_after")
        soc_pct = round(raw_soc * 100.0, 1) if raw_soc is not None else None
        result.slot_rows.append({
            "start": start_str,
            "end": end_str,
            "mode": s.get("mode", ""),
            "power_kw": s.get("power_kw") or 0.0,
            "soc_pct": soc_pct,
            "profit_eur": profit,
            "reason": s.get("reason", "") or "",
            "is_current": is_current,
            "ok": ok,
        })

        if start_dt is not None:
            last_dt = start_dt
        soc_before = raw_soc

    result.computed_profit_sum = computed_profit
    if result.slot_count > 0 and abs(computed_profit - result.total_expected_profit_eur) > 1e-3:
        result.mismatches.append("profit_sum")
        result.overall_ok = False

    terminal = schedule.get("terminal")
    if terminal is not None:
        result.terminal = _check_terminal(snap, terminal, slots, policy)
        if not result.terminal.ok:
            result.mismatches.append("terminal")
            result.overall_ok = False

    gate = schedule.get("gate")
    if gate is not None:
        result.gate = _check_gate(snap, gate, slots, policy)
        if not result.gate.ok:
            result.mismatches.append("gate")
            result.overall_ok = False

    precharge = schedule.get("precharge")
    if precharge is not None:
        result.precharge = _check_precharge(
            snap, precharge, schedule.get("terminal") or {}, policy,
        )
        if not result.precharge.ok:
            result.mismatches.append("precharge")
            result.overall_ok = False

    house_reserve = schedule.get("house_reserve")
    if house_reserve is not None or any(
        row.get("stage") == _HOUSE_RESERVE_STAGE for row in slots
    ):
        result.house_reserve = _check_house_reserve(
            snap, house_reserve or {}, schedule.get("terminal") or {}, slots, policy,
        )
        if not result.house_reserve.ok:
            result.mismatches.append("house_reserve")
            result.overall_ok = False

    buy_order = schedule.get("buy_order")
    if buy_order is not None or any(row.get("stage") == _BUY_ORDER_STAGE for row in slots):
        result.buy_order = _check_buy_order(snap, buy_order or {}, slots)
        if not result.buy_order.ok:
            result.mismatches.append("buy_order")
            result.overall_ok = False

    floor = schedule.get("feed_in_floor")
    if floor is not None:
        result.feed_in_floor = _check_feed_in_floor(
            snap, floor, schedule.get("gate") or {}, slots, policy,
        )
        if not result.feed_in_floor.ok:
            result.mismatches.append("feed_in_floor")
            result.overall_ok = False

    return result


def _standby_problem(
    row: dict, soc_before: float | None, effective: dict, use_standby: bool | None,
    buy_order_boundary: datetime | None = None,
) -> str | None:
    """Return why a slot breaks the StandBy night gate, or ``None`` when it holds.

    The gate: a ``stand_by`` slot needs Use Standby on, a driver that can power
    off, a known home location, and the sun below the horizon at the slot's start
    and end. Rule F: with all of that available, a night slot that starts at the
    minimum SoC powers off or buys (``grid_charge``), never keeps a powered mode,
    unless the plan could not choose StandBy there: a slot ending inside a stage-4
    buy-order window (the waypoint bars StandBy) or one an earlier stage pinned
    (it carries a stage tag) is not held to rule F.

    Args:
        row: The schedule slot.
        soc_before: SoC at the start of the slot (the previous slot's end, or the
            battery's reading for the first), or ``None`` when unknown.
        effective: ``schedule_policy.effective`` (``power_off_available``,
            ``latitude``, ``longitude``, ``min_soc``).
        use_standby: The policy's Use Standby flag, or ``None`` when absent.
        buy_order_boundary: ``outputs.schedule.buy_order.boundary``, the end of the
            order's window, or ``None``.

    Returns:
        A short description of the broken condition, or ``None``.
    """
    mode = row.get("mode")
    gate_open = use_standby is not False and bool(effective.get("power_off_available"))
    latitude, longitude = effective.get("latitude"), effective.get("longitude")
    start, end = _utc(row.get("start", "")), _utc(row.get("end", ""))
    night = (
        latitude is not None and longitude is not None
        and start is not None and end is not None
        and _solar_elevation_deg(start, latitude, longitude) < 0.0
        and _solar_elevation_deg(end, latitude, longitude) < 0.0
    )
    if mode == "stand_by":
        if use_standby is False:
            return "planned with Use Standby off"
        if not effective.get("power_off_available"):
            return "planned with no power-off available"
        if latitude is None or longitude is None:
            return "planned with no home location"
        if start is not None and end is not None and not night:
            return "planned with the sun above the horizon"
        return None
    min_soc = effective.get("min_soc")
    in_buy_window = (
        buy_order_boundary is not None and end is not None and end <= buy_order_boundary
    )
    if (
        gate_open and night and min_soc is not None and soc_before is not None
        and soc_before <= min_soc + _FLOOR_SOC_TOL and mode != "grid_charge"
        and row.get("stage") is None and not in_buy_window
    ):
        return f"night slot at the minimum SoC {soc_before:.3f} not idling as stand_by"
    return None


def _check_feed_in_floor(
    snap: Snapshot, floor: dict, gate: dict, slots: list[dict], policy: dict,
) -> FeedInFloorCheck:
    """Cross-check the feed-in floor's declared state against the plan.

    The invariants are what the floor promises: it equals the running sell
    average × round-trip efficiency − twice the wear, and while it shaped the
    plan (``active``) no FeedIn slot sells below it. ``overfill`` means the plan
    with the floor would have filled the battery, so the plain plan was kept —
    it excludes ``active``. The running average itself is the gate block's
    figure, whose daily update is checked by ``_check_gate``.

    Args:
        snap: Coordinator snapshot.
        floor: ``outputs.schedule.feed_in_floor`` block.
        gate: ``outputs.schedule.gate`` block (carries the running average).
        slots: ``outputs.schedule.slots`` rows.
        policy: ``pipeline.schedule_policy`` block.

    Returns:
        FeedInFloorCheck with the declared figures and any broken invariant.
    """
    fc = FeedInFloorCheck(
        enabled=bool(policy.get("feed_in_floor_enabled"))
        and bool(policy.get("allow_feed_in", True)),
        active=bool(floor.get("active")),
        overfill=bool(floor.get("overfill")),
        floor_eur_kwh=floor.get("floor_eur_kwh"),
    )
    if not fc.enabled:
        fc.problems.append("floor reported while switched off")
    if fc.active and fc.overfill:
        fc.problems.append("both active and overfill")

    average = gate.get("average_eur_kwh")
    if fc.floor_eur_kwh is None:
        fc.skip_reason = "no floor (no running average or FeedIn not offered)"
        if fc.active:
            fc.problems.append("active without a floor")
        fc.ok = not fc.problems
        return fc

    eff = snap.config.get("round_trip_efficiency")
    wear = snap.pipeline.get("degradation_cost_per_kwh")
    if average is not None and eff is not None and wear is not None:
        expected = eff * average - 2.0 * wear
        if abs(fc.floor_eur_kwh - expected) > _EUR_TOL:
            fc.problems.append(
                f"floor {fc.floor_eur_kwh:.4f}, expected average × efficiency "
                f"− 2 × wear {expected:.4f}",
            )

    if fc.active:
        pricing = snap.pipeline.get("pricing") or {}
        sell_at = {
            datetime.fromisoformat(r["start"]).astimezone(UTC): r["sell"]
            for r in pricing.get("slots") or []
            if r.get("start") is not None and r.get("sell") is not None
        }
        for row in slots:
            if row.get("mode") != "feed_in":
                continue
            sell = sell_at.get(datetime.fromisoformat(row["start"]).astimezone(UTC))
            if sell is not None and sell < fc.floor_eur_kwh - _EUR_TOL:
                fc.below_floor_feed_ins += 1
        if fc.below_floor_feed_ins:
            fc.problems.append(
                f"{fc.below_floor_feed_ins} FeedIn slot(s) sell below the floor",
            )
    fc.ok = not fc.problems
    return fc


def _check_precharge(
    snap: Snapshot, precharge: dict, terminal: dict, policy: dict,
) -> PrechargeCheck:
    """Cross-check the precharge's declared state against prices and the terminal tier.

    The invariants are what the feature promises: it holds charge only while the
    sun-only walk peaks under the target *and* a confirmed slot still ahead buys
    below the running buy average, and then prices the deficit tier so that a
    slot under the average (wear included, never below the flat value) clears
    it. The average's own daily update is not recomputable from a snapshot, so
    only its date is checked.

    Args:
        snap: Coordinator snapshot.
        precharge: ``outputs.schedule.precharge`` block.
        terminal: ``outputs.schedule.terminal`` block (may be empty).
        policy: ``pipeline.schedule_policy`` block.

    Returns:
        PrechargeCheck with the declared figures and any broken invariant.
    """
    pc = PrechargeCheck(
        enabled=bool(policy.get("precharge_enabled"))
        and bool(policy.get("allow_grid_charging", True)),
        active=bool(precharge.get("active")),
        average_eur_kwh=precharge.get("average_eur_kwh"),
        target_soc=precharge.get("target_soc"),
        peak_soc=precharge.get("peak_soc"),
    )
    held_kwh = terminal.get("precharge_kwh") or 0.0
    held_eur = terminal.get("precharge_eur_kwh") or 0.0

    if not pc.active:
        if held_kwh > _KWH_TOL:
            pc.problems.append("a precharge tier is held while inactive")
        pc.ok = not pc.problems
        return pc
    if not pc.enabled:
        pc.problems.append("precharge shaped the plan while switched off")
    if pc.average_eur_kwh is None:
        pc.problems.append("active without an average")
        pc.ok = False
        return pc
    if held_kwh <= _KWH_TOL:
        pc.problems.append("active but no precharge tier is held")
    flat = terminal.get("flat_eur_kwh") or 0.0
    wear = snap.pipeline.get("degradation_cost_per_kwh") or 0.0
    expected = max(pc.average_eur_kwh + wear, flat)
    if abs(held_eur - expected) > _EUR_TOL:
        pc.problems.append(
            f"tier valued at {held_eur:.4f}, expected max(average + wear, flat) "
            f"{expected:.4f}",
        )
    if pc.peak_soc is None or pc.target_soc is None or pc.peak_soc >= pc.target_soc:
        pc.problems.append("active although the sun-only walk reaches the target")

    tz = ZoneInfo(snap.config.get("time_zone") or "UTC")
    computed_at = (snap.outputs.get("schedule") or {}).get("computed_at")
    if computed_at and precharge.get("average_day"):
        now = datetime.fromisoformat(computed_at)
        today = now.astimezone(tz).date().isoformat()
        if precharge["average_day"] != today:
            pc.problems.append(f"average is from {precharge['average_day']}, not {today}")
        pricing = snap.pipeline.get("pricing") or {}
        step = timedelta(seconds=pricing.get("resolution_s") or 3600)
        cheap_ahead = any(
            r.get("priced") and not r.get("forecast")
            and datetime.fromisoformat(r["start"]) + step > now
            and r["buy"] < pc.average_eur_kwh - _EUR_TOL
            for r in pricing.get("slots") or []
        )
        if not cheap_ahead:
            pc.problems.append("no confirmed slot ahead buys below the average")
    pc.ok = not pc.problems
    return pc


def _check_gate(
    snap: Snapshot, gate: dict, slots: list[dict], policy: dict,
) -> GateCheck:
    """Cross-check the discharge gate's declared state against the plan.

    The invariant is what the gate promises: with it active, every Discharge slot
    sells at or above the running average — except the slots of the two stages
    that sell below it only for energy the plan gets back: stage 1, overfill
    (``overfill_gain_eur`` > 0, refilled by the sun) and stage 6, profit
    (``round_trip_gain_eur`` > 0, bought back cheaper). A plan neither stage
    changed therefore admits no below-average Discharge slot, and one they did
    change admits them only above the battery cycle cost (``2 × wear /
    efficiency``), the floor the planner never offers Discharge under. The average's own daily update is not
    recomputable from a snapshot — its history is the persisted figure — so only
    its date is checked (it must be today's).

    Args:
        snap: Coordinator snapshot.
        gate: ``outputs.schedule.gate`` block.
        slots: ``outputs.schedule.slots`` rows.
        policy: ``pipeline.schedule_policy`` block.

    Returns:
        GateCheck with the declared figures and any broken invariant.
    """
    gc = GateCheck(
        enabled=bool(policy.get("discharge_gate_enabled"))
        and bool(policy.get("allow_discharge_to_grid", True)),
        active=bool(gate.get("active")),
        average_eur_kwh=gate.get("average_eur_kwh"),
        round_trip_gain_eur=gate.get("round_trip_gain_eur") or 0.0,
        overfill_gain_eur=gate.get("overfill_gain_eur") or 0.0,
    )

    if not gc.enabled:
        if gc.active:
            gc.problems.append("gate shaped the plan while switched off")
        if gc.round_trip_gain_eur or gc.overfill_gain_eur:
            gc.problems.append("a stage gain reported while the gate is off")
        gc.ok = not gc.problems
        return gc
    if gc.average_eur_kwh is None:
        gc.skip_reason = "no running average yet"
        if gc.active:
            gc.problems.append("active without an average")
        gc.ok = not gc.problems
        return gc
    if not gc.active:
        gc.problems.append("enabled with an average but not active")

    tz = ZoneInfo(snap.config.get("time_zone") or "UTC")
    computed_at = (snap.outputs.get("schedule") or {}).get("computed_at")
    if computed_at and gate.get("average_day"):
        today = datetime.fromisoformat(computed_at).astimezone(tz).date().isoformat()
        if gate["average_day"] != today:
            gc.problems.append(f"average is from {gate['average_day']}, not {today}")

    pricing = snap.pipeline.get("pricing") or {}
    sell_at = {
        datetime.fromisoformat(r["start"]).astimezone(UTC): r["sell"]
        for r in pricing.get("slots") or []
        if r.get("start") is not None and r.get("sell") is not None
    }
    for label, gain in (
        ("round-trip", gc.round_trip_gain_eur), ("overfill", gc.overfill_gain_eur),
    ):
        if gain < 0:
            gc.problems.append(f"negative {label} gain {gain:.4f}")
    eff = snap.config.get("round_trip_efficiency")
    wear = snap.pipeline.get("degradation_cost_per_kwh")
    cycle_cost = 2.0 * wear / eff if eff and wear is not None else None
    for row in slots:
        if row.get("mode") != "discharge":
            continue
        start = datetime.fromisoformat(row["start"]).astimezone(UTC)
        sell = sell_at.get(start)
        if sell is None:
            continue
        if sell < gc.average_eur_kwh - _EUR_TOL:
            gc.below_average_discharges += 1
        if cycle_cost is not None and sell < cycle_cost - _EUR_TOL:
            gc.below_cost_discharges += 1
    if gc.below_average_discharges and not (
        gc.round_trip_gain_eur > 0 or gc.overfill_gain_eur > 0
    ):
        gc.problems.append(
            f"{gc.below_average_discharges} Discharge slot(s) below the average",
        )
    if gc.below_cost_discharges:
        gc.problems.append(
            f"{gc.below_cost_discharges} Discharge slot(s) below the cycle cost "
            f"{cycle_cost:.4f}",
        )
    gc.ok = not gc.problems
    return gc


def _check_terminal(
    snap: Snapshot, terminal: dict, slots: list[dict], policy: dict,
) -> TerminalCheck:
    """Recompute the schedule's two-tier terminal valuation from the snapshot.

    Mirrors ``pipeline.schedule`` independently: the flat value is the median
    positive plannable sell × efficiency × profitability tilt × discount; the
    reserve price is efficiency × median plannable buy, capped at cheapest buy
    + wear when grid charging is allowed, never below the flat value (the price
    stages 1 and 2 hold it at); with a reserve to hold, the declared price is
    what the reserve saves the house instead (``_house_reserve_value``,
    stage 3 on); the reserve size is the next
    ``load_reserve_days`` days' house load not covered by same-hour forecast
    solar, at the storage the battery spends per kWh of it.

    Args:
        snap: Coordinator snapshot.
        terminal: ``outputs.schedule.terminal`` block.
        slots: ``outputs.schedule.slots`` rows (horizon end = last slot end).
        policy: ``pipeline.schedule_policy`` block.

    Returns:
        TerminalCheck with declared and recomputed figures.
    """
    tc = TerminalCheck(
        enabled=bool(policy.get("load_reserve_enabled")),
        declared_flat_eur_kwh=terminal.get("flat_eur_kwh") or 0.0,
        declared_reserve_eur_kwh=terminal.get("reserve_eur_kwh") or 0.0,
        declared_reserve_kwh=terminal.get("reserve_kwh") or 0.0,
    )
    if not tc.enabled and tc.declared_reserve_kwh > _KWH_TOL:
        tc.ok = False  # switch off yet a reserve was held
        return tc

    eff = snap.config.get("round_trip_efficiency")
    pricing = snap.pipeline.get("pricing") or {}
    rows = [r for r in pricing.get("slots") or [] if r.get("priced") or r.get("forecast")]
    if eff is None or not rows:
        tc.skip_reason = "no efficiency or plannable prices in snapshot"
        return tc

    discount = policy.get("terminal_value_discount") or 0.0
    alpha = policy.get("profitability_tilt_alpha") or 0.0
    score = (snap.pipeline.get("profitability_score") or {}).get("score")
    score = 0.5 if score is None else score
    sells = [r["sell"] for r in rows if r["sell"] > 0]
    flat = 0.0
    if discount > 0 and sells:
        flat = median(sells) * eff * (1.0 + alpha * (1.0 - score)) * discount
    tc.computed_flat_eur_kwh = flat

    buys = [r["buy"] for r in rows]
    reserve_price = eff * median(buys)
    if policy.get("allow_grid_charging"):
        deg = snap.pipeline.get("degradation_cost_per_kwh") or 0.0
        reserve_price = min(reserve_price, min(buys) + deg)
    tc.computed_reserve_eur_kwh = max(reserve_price, flat)

    reserve_ok = True
    if tc.enabled:
        reserve = _recompute_reserve(
            snap, slots, eff,
            days=int(policy.get("load_reserve_days") or _LOAD_RESERVE_DAYS),
        )
        if reserve is None:
            tc.skip_reason = "reserve size not recomputable (forecast/baseload missing)"
        else:
            tc.computed_reserve_kwh = reserve[0]
            reserve_ok = abs(reserve[0] - tc.declared_reserve_kwh) <= _KWH_TOL
            if reserve[0] > 0:
                tc.computed_reserve_eur_kwh = _house_reserve_value(
                    reserve, eff, buys,
                    snap.pipeline.get("degradation_cost_per_kwh") or 0.0, flat,
                )

    tc.ok = (
        abs(tc.computed_flat_eur_kwh - tc.declared_flat_eur_kwh) <= _EUR_TOL
        and abs(tc.computed_reserve_eur_kwh - tc.declared_reserve_eur_kwh) <= _EUR_TOL
        and reserve_ok
    )
    return tc


def _house_reserve_value(
    reserve: tuple[float, float], eff: float, buys: list[float], wear: float, flat: float,
) -> float:
    """Return what a stored kWh of the reserve is worth from stage 3 on.

    Mirrors ``pipeline.schedule``: the grid kWh a stored kWh saves (house kWh
    over storage kWh, ``eff`` with no reserve) times the median plannable buy,
    less the discharge-leg wear, never below the flat value.

    Args:
        reserve: The reserve's (storage kWh, grid kWh for the same hours).
        eff: Round-trip efficiency.
        buys: Plannable buy prices.
        wear: Wear cost per storage kWh per leg (EUR/kWh).
        flat: The flat terminal value.

    Returns:
        EUR per storage kWh.
    """
    ratio = reserve[1] / reserve[0] if reserve[0] > 0 else eff
    return max(ratio * median(buys) - wear, flat)


def _check_house_reserve(
    snap: Snapshot, house_reserve: dict, terminal: dict, slots: list[dict], policy: dict,
) -> HouseReserveCheck:
    """Cross-check stage 3's declared figures against the snapshot's inputs.

    Recomputes the reserve's grid kWh, the saving ratio (grid kWh per storage
    kWh) and the value ``max(ratio × median plannable buy − wear, flat)`` from
    the base-load profile, the forecast and the prices, and holds the plan to
    what the stage promises: every slot tagged 3 is a GridCharge priced at or
    under ``value − wear`` (the planner tags a GridCharge dearer than that 6, an
    in-horizon trade), and none is tagged 3 unless the stage was active.

    Args:
        snap: Coordinator snapshot.
        house_reserve: ``outputs.schedule.house_reserve`` block (empty when absent).
        terminal: ``outputs.schedule.terminal`` block.
        slots: ``outputs.schedule.slots`` rows.
        policy: ``pipeline.schedule_policy`` block.

    Returns:
        HouseReserveCheck with the declared and recomputed figures and any broken invariant.
    """
    hc = HouseReserveCheck(
        enabled=bool(policy.get("load_reserve_enabled")),
        active=bool(house_reserve.get("active")),
        declared_house_kwh=house_reserve.get("house_kwh") or 0.0,
        declared_saving_ratio=house_reserve.get("saving_ratio") or 0.0,
        declared_value_eur_kwh=house_reserve.get("value_eur_kwh") or 0.0,
    )
    stage_rows = [r for r in slots if r.get("stage") == _HOUSE_RESERVE_STAGE]
    hc.stage_3_slots = len(stage_rows)
    if not house_reserve:
        hc.problems.append(f"{hc.stage_3_slots} stage-3 slot(s) with no house reserve reported")
        hc.ok = False
        return hc
    if not hc.enabled:
        hc.problems.append("house reserve reported while Load Reserve is off")
    if stage_rows and not hc.active:
        hc.problems.append(f"{hc.stage_3_slots} stage-3 slot(s) while the stage is inactive")
    if any(r.get("mode") != "grid_charge" for r in stage_rows):
        hc.problems.append("a stage-3 slot is not a GridCharge")

    reserve_kwh = house_reserve.get("reserve_kwh") or 0.0
    end_before = house_reserve.get("end_kwh_before")
    if end_before is not None and abs(
        (house_reserve.get("remainder_kwh") or 0.0) - max(0.0, reserve_kwh - end_before),
    ) > _KWH_TOL:
        hc.problems.append("remainder is not the reserve less the energy the plan ends with")

    eff = snap.config.get("round_trip_efficiency")
    pricing = snap.pipeline.get("pricing") or {}
    rows = [r for r in pricing.get("slots") or [] if r.get("priced") or r.get("forecast")]
    reserve = (
        _recompute_reserve(
            snap, slots, eff,
            days=int(policy.get("load_reserve_days") or _LOAD_RESERVE_DAYS),
        ) if eff is not None else None
    )
    if reserve is None or eff is None or not rows:
        hc.skip_reason = "reserve not recomputable (efficiency, prices, forecast or base load missing)"
        hc.ok = not hc.problems
        return hc

    wear = snap.pipeline.get("degradation_cost_per_kwh") or 0.0
    hc.computed_house_kwh = reserve[1]
    hc.computed_saving_ratio = reserve[1] / reserve[0] if reserve[0] > 0 else eff
    hc.computed_value_eur_kwh = _house_reserve_value(
        reserve, eff, [r["buy"] for r in rows], wear, terminal.get("flat_eur_kwh") or 0.0,
    )
    if abs(hc.computed_house_kwh - hc.declared_house_kwh) > _KWH_TOL:
        hc.problems.append(
            f"house kWh {hc.declared_house_kwh:.3f}, recomputed {hc.computed_house_kwh:.3f}",
        )
    if abs(hc.computed_saving_ratio - hc.declared_saving_ratio) > _EUR_TOL:
        hc.problems.append(
            f"saving ratio {hc.declared_saving_ratio:.4f}, recomputed "
            f"{hc.computed_saving_ratio:.4f}",
        )
    if abs(hc.computed_value_eur_kwh - hc.declared_value_eur_kwh) > _EUR_TOL:
        hc.problems.append(
            f"value {hc.declared_value_eur_kwh:.4f}, recomputed {hc.computed_value_eur_kwh:.4f}",
        )

    buy_at = {
        _utc(r["start"]): r["buy"] for r in pricing.get("slots") or []
        if r.get("start") is not None and r.get("buy") is not None
    }
    for row in stage_rows:
        buy = buy_at.get(_utc(row["start"]))
        if buy is not None and buy > hc.computed_value_eur_kwh - wear + _EUR_TOL:
            hc.buys_above_value += 1
    if hc.buys_above_value:
        hc.problems.append(
            f"{hc.buys_above_value} stage-3 slot(s) buy above value - wear "
            f"{hc.computed_value_eur_kwh - wear:.4f}",
        )
    hc.ok = not hc.problems
    return hc


def _slot_kwh(row: dict) -> float:
    """Return the storage kWh a schedule slot row moves (its power over its duration)."""
    start, end = _utc(row.get("start", "")), _utc(row.get("end", ""))
    if start is None or end is None:
        return 0.0
    return (row.get("power_kw") or 0.0) * (end - start).total_seconds() / 3600.0


def _bought_kwh(samples: list[dict], start: datetime, end: datetime) -> float | None:
    """Recompute the kWh the battery charged from the grid in ``[start, end)``.

    Mirrors ``battery_trade.bought_kwh_between`` on the debug view's
    derived-power samples: ``max(0, min(battery, grid))`` held from each sample
    to the next, the last one to ``end``.

    Args:
        samples: ``inputs.derived_power_history.samples`` rows.
        start: Window start (UTC); the history must reach back to it.
        end: Window end (UTC).

    Returns:
        The energy, or ``None`` when the history does not cover ``start`` or holds
        a silence longer than the carry limit inside the window.
    """
    points = sorted(
        (t, max(0.0, min(s["battery_kw_signed"], s["grid_net_kw_signed"])))
        for s in samples if (t := _utc(s.get("timestamp", ""))) is not None
    )
    if not points or points[0][0] > start:
        return None
    inside = [(t, kw) for t, kw in points if t < end]
    before = [(t, kw) for t, kw in inside if t <= start]
    held = ([(start, before[-1][1])] if before else []) + [(t, kw) for t, kw in inside if t > start]
    stops = [t for t, _ in held[1:]] + [end]
    if any(stop - t > _BOUGHT_CARRY_LIMIT for (t, _), stop in zip(held, stops, strict=True)):
        return None
    return sum(kw * (stop - t).total_seconds() / 3600.0 for (t, kw), stop in zip(held, stops, strict=True))


def _check_buy_order(snap: Snapshot, buy_order: dict, slots: list[dict]) -> BuyOrderCheck:
    """Cross-check stage 4 against the order, the prices and the derived-power history.

    Holds the plan to what the stage promises: every slot it chose is a
    GridCharge ending inside the order's window, together they charge no more
    than the remaining kWh plus one lump (the largest slot), the stage's price is
    at least the dearest buy in the window, and it chose nothing unless active.
    Recomputes ``remaining_kwh`` as ``placed_kwh`` less the energy bought from
    ``placed_at`` to ``counted_until`` when the history covers ``placed_at``.

    Args:
        snap: Coordinator snapshot.
        buy_order: ``outputs.schedule.buy_order`` block (empty when absent).
        slots: ``outputs.schedule.slots`` rows.

    Returns:
        BuyOrderCheck with the declared and recomputed figures and any broken invariant.
    """
    bc = BuyOrderCheck(
        active=bool(buy_order.get("active")),
        declared_remaining_kwh=buy_order.get("remaining_kwh") or 0.0,
        planned_kwh=buy_order.get("planned_kwh") or 0.0,
        price_eur_kwh=buy_order.get("price_eur_kwh") or 0.0,
    )
    stage_rows = [r for r in slots if r.get("stage") == _BUY_ORDER_STAGE]
    bc.stage_4_slots = len(stage_rows)
    bc.stage_4_kwh = sum(_slot_kwh(r) for r in stage_rows)
    if not buy_order:
        bc.problems.append(f"{bc.stage_4_slots} stage-4 slot(s) with no buy order reported")
        bc.ok = False
        return bc
    if stage_rows and not bc.active:
        bc.problems.append(f"{bc.stage_4_slots} stage-4 slot(s) while the stage is inactive")
    if any(r.get("mode") != "grid_charge" for r in stage_rows):
        bc.problems.append("a stage-4 slot is not a GridCharge")

    deadline = _utc(buy_order.get("deadline") or "")
    pricing = snap.pipeline.get("pricing") or {}
    resolution = timedelta(seconds=pricing.get("resolution_s") or 0)
    window_rows = [
        r for r in pricing.get("slots") or []
        if deadline is not None and (start := _utc(r.get("start", ""))) is not None
        and start + resolution <= deadline and r.get("buy") is not None
        and (r.get("priced") or r.get("forecast"))
    ]
    outside = [r for r in stage_rows if deadline is not None and (
        (end := _utc(r.get("end", ""))) is None or end > deadline
    )]
    if outside:
        bc.problems.append(f"{len(outside)} stage-4 slot(s) end after the deadline")

    lump_kwh = max((_slot_kwh(r) for r in stage_rows), default=0.0)
    if bc.stage_4_kwh > bc.declared_remaining_kwh + lump_kwh + _KWH_TOL:
        bc.problems.append(
            f"stage-4 slots charge {bc.stage_4_kwh:.3f} kWh, over the remaining "
            f"{bc.declared_remaining_kwh:.3f} kWh plus one slot",
        )
    if bc.active and window_rows and bc.price_eur_kwh < max(r["buy"] for r in window_rows) - _EUR_TOL:
        bc.problems.append(
            f"price {bc.price_eur_kwh:.4f} is under the dearest window buy "
            f"{max(r['buy'] for r in window_rows):.4f}",
        )

    order = snap.inputs.get("buy_order")
    history = snap.inputs.get("derived_power_history")
    placed_at = _utc((order or {}).get("placed_at") or "")
    counted_until = _utc((order or {}).get("counted_until") or "")
    if order is None or history is None or placed_at is None or counted_until is None:
        bc.skip_reason = "remaining kWh not recomputable (order or power history missing)"
    elif (order.get("remaining_kwh") or 0.0) <= 0.0:
        bc.skip_reason = "order is spent or cancelled"
    else:
        bought = _bought_kwh(history.get("samples") or [], placed_at, counted_until)
        if bought is None:
            bc.skip_reason = "power history does not cover the order or has a gap"
        else:
            bc.computed_remaining_kwh = max(0.0, (order.get("placed_kwh") or 0.0) - bought)
            if abs(bc.computed_remaining_kwh - (order.get("remaining_kwh") or 0.0)) > _KWH_TOL:
                bc.problems.append(
                    f"remaining {order.get('remaining_kwh'):.3f} kWh, recomputed "
                    f"{bc.computed_remaining_kwh:.3f} kWh",
                )
    bc.ok = not bc.problems
    return bc


def _recompute_reserve(
    snap: Snapshot, slots: list[dict], eff: float, *, days: int,
) -> tuple[float, float] | None:
    """Recompute the load reserve from the snapshot's forecast and base load.

    Args:
        snap: Coordinator snapshot.
        slots: Schedule slot rows; the last one's end is the horizon end.
        eff: Round-trip efficiency.
        days: Days after the horizon end covered (policy knob).

    Returns:
        The storage kWh and the grid kWh the house would buy for the same hours,
        or None when an input is missing.
    """
    forecast = snap.pipeline.get("forecast")
    base_load = snap.pipeline.get("base_load_profile")
    computed_at = (snap.outputs.get("schedule") or {}).get("computed_at")
    if not forecast or not base_load or not slots or not computed_at or eff <= 0:
        return None
    tz = ZoneInfo(snap.config.get("time_zone") or "UTC")
    # Per hour: the house load H and the storage kWh spent per kWh of it, r = min(eff, H / D).
    load_by_hour: dict[int, tuple[float, float]] = {}
    for s in base_load.get("slots") or []:
        drain_kw = s["baseload_kw"]
        load_kw = drain_kw if s.get("house_load_kw") is None else s["house_load_kw"]
        cover = min(eff, load_kw / drain_kw) if drain_kw > 0 and load_kw > 0 else eff
        load_by_hour[s["hour"]] = (load_kw, cover)

    today = datetime.fromisoformat(computed_at).astimezone(tz).date()
    keys = ("total_today_kwh", "total_tomorrow_kwh", "total_d2_kwh", "total_d3_kwh",
            "total_d4_kwh", "total_d5_kwh", "total_d6_kwh")
    totals = {today + timedelta(days=i): forecast.get(k) or 0.0 for i, k in enumerate(keys)}

    shape = [0.0] * 24
    for day in (today + timedelta(days=1), today):
        hourly = [0.0] * 24
        for g in forecast.get("slots") or []:
            local = datetime.fromisoformat(g["start"]).astimezone(tz)
            if local.date() == day:
                hourly[local.hour] += g["expected_kwh"]
        if sum(hourly) > 0:
            shape = [h / sum(hourly) for h in hourly]
            break

    horizon_end = datetime.fromisoformat(slots[-1]["end"])
    shortfall_storage = 0.0
    shortfall_house = 0.0
    for i in range(days * 24):
        local = (horizon_end + timedelta(hours=i)).astimezone(tz)
        total = totals.get(local.date(), 0.0)
        if total <= 0:
            continue  # no forecast for this day — skipped, as in the pipeline
        solar = shape[local.hour] * total
        load_kw, cover = load_by_hour.get(local.hour, (0.0, eff))
        shortfall_storage += max(0.0, load_kw - solar) / cover
        shortfall_house += max(0.0, load_kw - solar)
    return shortfall_storage, shortfall_house


class ScheduleSlotsTable(Static):
    """DataTable: Time | Mode | SoC (%) | Power (kW) | Profit (€) | Reason."""

    DEFAULT_CSS = """
    ScheduleSlotsTable { height: auto; }
    ScheduleSlotsTable DataTable { height: 18; }
    """

    def __init__(self, sc: ScheduleCheckResult) -> None:
        """Initialise with the schedule check result.

        Args:
            sc: Result of check_schedule() containing per-slot mode, SoC, and profit data.
        """
        super().__init__()
        self._sc = sc

    def compose(self) -> ComposeResult:
        """Yield the DataTable placeholder; rows are added in on_mount."""
        yield DataTable(show_cursor=False, zebra_stripes=True)

    def on_mount(self) -> None:
        """Populate the DataTable with one row per schedule slot, date-separated."""
        table = self.query_one(DataTable)
        table.add_columns("Time", "Mode", "SoC (%)", "Power (kW)", "Profit (€)", "Reason", "")
        dim = "dim"
        prev_date = None

        for row in self._sc.slot_rows:
            try:
                dt = datetime.fromisoformat(row["start"]).astimezone(UTC)
                time_str = dt.strftime("%H:%M")
                cur_date = dt.date()
            except (ValueError, AttributeError):
                time_str = row["start"]
                cur_date = None

            if cur_date is not None and cur_date != prev_date:
                if prev_date is not None:
                    table.add_row(*[Text("─", style=dim)] * 7)
                table.add_row(Text(str(cur_date), style="bold"), *[""] * 6)
                prev_date = cur_date

            is_current = row["is_current"]
            ok = row["ok"]
            profit = row["profit_eur"]
            profit_style = "green" if profit > 0 else ("red" if profit < 0 else dim)
            time_style = "bold cyan" if is_current else "cyan"
            prefix = "▶ " if is_current else "  "
            soc = row.get("soc_pct")
            soc_str = f"{soc:.1f}" if soc is not None else "—"

            table.add_row(
                Text(prefix + time_str, style=time_style),
                Text(row["mode"], style="bold" if is_current else ""),
                Text(soc_str, style=dim),
                Text(f"{row['power_kw']:.2f}", style=dim if row["power_kw"] == 0 else ""),
                Text(f"{profit:+.4f}", style=profit_style),
                Text(row["reason"][:40] if row["reason"] else "—", style=dim),
                Text("✗" if not ok else "", style="red"),
            )


class _SocSparkline(Static):
    """Sparkline showing projected battery SoC across all schedule slots."""

    DEFAULT_CSS = """
    _SocSparkline { height: auto; }
    _SocSparkline Sparkline { height: 5; }
    """

    def __init__(self, soc_values: list[float]) -> None:
        """Initialise with a list of per-slot SoC values (0.0–1.0).

        Args:
            soc_values: Projected SoC at end of each schedule slot.
        """
        super().__init__()
        self._soc_values = soc_values

    def compose(self) -> ComposeResult:
        """Yield a labelled Sparkline for the SoC series."""
        if not self._soc_values:
            yield Static("  (no SoC data)")
            return
        low = min(self._soc_values)
        high = max(self._soc_values)
        yield Static(
            f"  SoC trajectory  low={low*100:.1f}%  high={high*100:.1f}%",
            markup=False,
        )
        yield Sparkline(
            self._soc_values,
            summary_function=max,
            min_color="red",
            max_color="green",
        )


class ScheduleCheckWidget(Static):
    """Collapsible schedule deep-check: SoC trajectory chart, per-slot actions, power, and profit."""

    DEFAULT_CSS = "ScheduleCheckWidget { height: auto; }"

    def __init__(self, sc: ScheduleCheckResult) -> None:
        """Initialise with the pre-computed schedule check result.

        Args:
            sc: Result of check_schedule() for one coordinator.
        """
        super().__init__()
        self._sc = sc

    def compose(self) -> ComposeResult:
        """Render SoC chart and Slots sub-Collapsible with schedule data."""
        sc = self._sc

        if sc.skipped:
            yield Static(f"  ⚠  schedule_check   SKIP   {sc.skip_reason}")
            return

        color = "green" if sc.overall_ok else "red"
        mark = "✓" if sc.overall_ok else "✗"
        status = "PASS" if sc.overall_ok else "FAIL"
        profit_str = f"{sc.total_expected_profit_eur:+.4f}"
        cap_str = (
            f"  cap={sc.export_limit_kw:g}kW"
            if sc.export_limit_kw is not None else ""
        )
        title = (
            f"[{color}]{mark}[/{color}]  schedule_check   [{color}]{status}[/{color}]"
            f"   {sc.slot_count} slots  profit={profit_str}€{cap_str}"
        )

        with Collapsible(title=title, collapsed=True):
            profit_match = "profit_sum" not in sc.mismatches
            profit_style = "green" if profit_match else "red"
            yield Static(
                f"  profit: computed [{profit_style}]{sc.computed_profit_sum:+.4f}[/{profit_style}]€"
                f"  declared {sc.total_expected_profit_eur:+.4f}€",
                markup=True,
            )
            soc_values = [
                r["soc_pct"] / 100.0
                for r in sc.slot_rows
                if r.get("soc_pct") is not None
            ]
            tc = sc.terminal
            if tc is not None:
                t_style = "green" if tc.ok else "red"
                reserve = (
                    f"  reserve {tc.declared_reserve_kwh:.2f} kWh"
                    f" @ {tc.declared_reserve_eur_kwh:.4f}€"
                    if tc.enabled else "  load reserve off"
                )
                yield Static(
                    f"  terminal: [{t_style}]flat {tc.declared_flat_eur_kwh:.4f}€"
                    f"{reserve}[/{t_style}]"
                    + (f"  ({tc.skip_reason})" if tc.skip_reason else ""),
                    markup=True,
                )
            gate = sc.gate
            if gate is not None:
                g_style = "green" if gate.ok else "red"
                state = (
                    f"avg {gate.average_eur_kwh:.4f}€"
                    if gate.active else "off"
                )
                if gate.overfill_gain_eur > 0:
                    state += f", overfill +{gate.overfill_gain_eur:.2f}€"
                if gate.round_trip_gain_eur > 0:
                    state += f", round trips +{gate.round_trip_gain_eur:.2f}€"
                yield Static(
                    f"  discharge gate: [{g_style}]{state}[/{g_style}]"
                    + (f"  ({'; '.join(gate.problems)})" if gate.problems else "")
                    + (f"  ({gate.skip_reason})" if gate.skip_reason else ""),
                    markup=True,
                )
            fif = sc.feed_in_floor
            if fif is not None:
                f_style = "green" if fif.ok else "red"
                if fif.floor_eur_kwh is None:
                    f_state = "no floor"
                elif fif.overfill:
                    f_state = f"floor {fif.floor_eur_kwh:.4f}€ (overfill, plain plan)"
                else:
                    f_state = f"floor {fif.floor_eur_kwh:.4f}€"
                yield Static(
                    f"  feed-in floor: [{f_style}]{f_state}[/{f_style}]"
                    + (f"  ({'; '.join(fif.problems)})" if fif.problems else "")
                    + (f"  ({fif.skip_reason})" if fif.skip_reason else ""),
                    markup=True,
                )
            boc = sc.buy_order
            if boc is not None:
                b_style = "green" if boc.ok else "red"
                b_state = (
                    f"{boc.declared_remaining_kwh:.2f} kWh to buy, {boc.stage_4_kwh:.2f} kWh "
                    f"planned @ {boc.price_eur_kwh:.4f}€"
                    if boc.active else "inactive"
                )
                yield Static(
                    f"  buy order: [{b_style}]{b_state}[/{b_style}]"
                    + (f"  ({'; '.join(boc.problems)})" if boc.problems else "")
                    + (f"  ({boc.skip_reason})" if boc.skip_reason else ""),
                    markup=True,
                )
            pre = sc.precharge
            if pre is not None:
                p_style = "green" if pre.ok else "red"
                p_state = (
                    f"avg {pre.average_eur_kwh:.4f}€, target {pre.target_soc:.0%}"
                    if pre.active else "off"
                )
                yield Static(
                    f"  precharge: [{p_style}]{p_state}[/{p_style}]"
                    + (f"  ({'; '.join(pre.problems)})" if pre.problems else "")
                    + (f"  ({pre.skip_reason})" if pre.skip_reason else ""),
                    markup=True,
                )
            hr = sc.house_reserve
            if hr is not None:
                h_style = "green" if hr.ok else "red"
                if not hr.enabled:
                    h_state = "load reserve off"
                elif hr.active:
                    h_state = (
                        f"value {hr.declared_value_eur_kwh:.4f}€, ratio "
                        f"{hr.declared_saving_ratio:.2f}, {hr.stage_3_slots} slot(s) bought"
                    )
                else:
                    h_state = (
                        f"value {hr.declared_value_eur_kwh:.4f}€, ratio "
                        f"{hr.declared_saving_ratio:.2f}, nothing to buy"
                    )
                yield Static(
                    f"  house reserve: [{h_style}]{h_state}[/{h_style}]"
                    + (f"  ({'; '.join(hr.problems)})" if hr.problems else "")
                    + (f"  ({hr.skip_reason})" if hr.skip_reason else ""),
                    markup=True,
                )
            yield _SocSparkline(soc_values)
            with Collapsible(title="Slots", collapsed=False):
                yield ScheduleSlotsTable(sc)
