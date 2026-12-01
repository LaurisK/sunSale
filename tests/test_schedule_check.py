"""Tests for tools/integration_check.check_schedule — schedule_policy mirror."""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

# tools/ is a sibling of tests/, not a package — add to sys.path explicitly.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from custom_components.sun_sale.contract.models import PriceSeries, Schedule  # noqa: E402
from tests.test_schedule import (  # noqa: E402
    _assert_the_order_pin_fell_back,
    _plan_where_the_order_pin_finds_the_battery_full,
)
from tools.integration_check import (  # noqa: E402
    Snapshot,
    check_schedule,
)


def _snap(schedule_policy: dict | None) -> Snapshot:
    """Build a snapshot with a minimal one-slot schedule and the given policy."""
    pipeline: dict = {}
    if schedule_policy is not None:
        pipeline["schedule_policy"] = schedule_policy
    return Snapshot(
        entry_id="test",
        debug={
            "pipeline": pipeline,
            "outputs": {
                "schedule": {
                    "slots": [{
                        "start": "2024-01-15T00:00:00+00:00",
                        "end": "2024-01-15T01:00:00+00:00",
                        "mode": "Self-Use",
                        "power_kw": 0.0,
                        "expected_soc_after": 0.5,
                        "expected_profit_eur": 0.0,
                        "reason": "",
                    }],
                    "total_expected_profit_eur": 0.0,
                },
            },
        },
    )


def test_export_limit_recorded_from_policy() -> None:
    """The policy's export_limit_kw lands on the result and passes when >= 0."""
    result = check_schedule(_snap({"export_limit_kw": 10.0}))
    assert result.export_limit_kw == 10.0
    assert result.overall_ok is True


def test_export_limit_absent_stays_none() -> None:
    """No schedule_policy block → export_limit_kw stays None, check passes."""
    result = check_schedule(_snap(None))
    assert result.export_limit_kw is None
    assert result.overall_ok is True


def test_negative_export_limit_flagged() -> None:
    """A negative cap is nonsensical and must fail the check."""
    result = check_schedule(_snap({"export_limit_kw": -1.0}))
    assert result.export_limit_kw == -1.0
    assert result.overall_ok is False
    assert "export_limit_kw" in result.mismatches


# ---------------------------------------------------------------------------
# Terminal valuation recompute (load reserve)
# ---------------------------------------------------------------------------


def _terminal_snap(terminal: dict, *, enabled: bool = True) -> Snapshot:
    """Snapshot whose inputs make the terminal figures hand-computable.

    Plannable sells 0.1/0.2/0.3 (+ one negative) → median 0.2; flat =
    0.2 × 0.9 × (1 + 0.5 × 0.5) × 0.5 = 0.1125. Buys median 0.25 → 0.225,
    capped by grid charging at 0.10 + 0.04 = 0.14. Every day has a (tiny)
    forecast total but no slot shape, so no hour is covered; a flat 0.5 kW
    baseload → reserve = 72 h × 0.5 / 0.9 = 40 kWh.
    """
    snap = _snap({
        "allow_grid_charging": True,
        "load_reserve_days": 3 if enabled else 0,
        "terminal_value_discount": 0.5,
        "profitability_tilt_alpha": 0.5,
    })
    snap.debug["config"] = {"time_zone": "UTC", "round_trip_efficiency": 0.9}
    snap.debug["pipeline"].update({
        "pricing": {"slots": [
            {"buy": b, "sell": s, "priced": p, "forecast": f}
            for b, s, p, f in (
                (0.20, 0.10, True, False), (0.30, 0.20, True, False),
                (0.40, 0.30, False, True), (0.10, -0.05, True, False),
                (9.99, 9.99, False, False),  # placeholder — never plannable
            )
        ]},
        "profitability_score": {"score": 0.5},
        "degradation_cost_per_kwh": 0.04,
        "forecast": {"slots": [], **{
            k: 1.0 for k in (
                "total_today_kwh", "total_tomorrow_kwh", "total_d2_kwh",
                "total_d3_kwh", "total_d4_kwh", "total_d5_kwh", "total_d6_kwh",
            )
        }},
        "base_load_profile": {"slots": [
            {"hour": h, "baseload_kw": 0.5} for h in range(24)
        ]},
    })
    schedule = snap.debug["outputs"]["schedule"]
    schedule["computed_at"] = "2024-01-15T00:00:00+00:00"
    schedule["terminal"] = terminal
    return snap


# With a reserve to hold the reserve is priced at what it saves the house later
# (0.9 x median buy 0.25 - wear 0.04 = 0.185), not at the capped refill price (0.14).
_GOOD_TERMINAL = {"flat_eur_kwh": 0.1125, "reserve_eur_kwh": 0.185, "reserve_kwh": 40.0}


def test_terminal_recompute_passes() -> None:
    """Declared figures matching the independent recompute pass."""
    result = check_schedule(_terminal_snap(dict(_GOOD_TERMINAL)))
    assert result.terminal is not None
    assert result.terminal.computed_flat_eur_kwh == pytest.approx(0.1125)
    assert result.terminal.computed_reserve_eur_kwh == pytest.approx(0.185)
    assert result.terminal.computed_reserve_kwh == pytest.approx(40.0)
    assert result.overall_ok is True


def test_terminal_price_mismatch_flagged() -> None:
    """A wrong reserve price fails the check."""
    result = check_schedule(_terminal_snap({**_GOOD_TERMINAL, "reserve_eur_kwh": 0.14}))
    assert result.overall_ok is False
    assert "terminal" in result.mismatches


def test_terminal_reserve_size_mismatch_flagged() -> None:
    """A wrong reserve size fails the check."""
    result = check_schedule(_terminal_snap({**_GOOD_TERMINAL, "reserve_kwh": 20.0}))
    assert result.overall_ok is False


def test_reserve_held_with_switch_off_flagged() -> None:
    """The switch off must mean no reserve at all."""
    result = check_schedule(_terminal_snap(dict(_GOOD_TERMINAL), enabled=False))
    assert result.overall_ok is False


def test_switch_off_zero_reserve_passes() -> None:
    """Switch off, reserve 0: prices still checked, size not recomputed."""
    result = check_schedule(
        _terminal_snap(
            {**_GOOD_TERMINAL, "reserve_kwh": 0.0, "reserve_eur_kwh": 0.14}, enabled=False,
        ),
    )
    assert result.overall_ok is True
    assert result.terminal.computed_reserve_kwh is None


def test_terminal_recompute_honours_days() -> None:
    """The policy's reserve days feed the reserve recompute."""
    snap = _terminal_snap({**_GOOD_TERMINAL, "reserve_kwh": 5 * 24 * 0.5 / 0.9})
    snap.debug["pipeline"]["schedule_policy"].update({"load_reserve_days": 5})
    result = check_schedule(snap)
    assert result.terminal.computed_reserve_kwh == pytest.approx(60.0 / 0.9)
    assert result.overall_ok is True


def test_terminal_recompute_spends_the_drain_per_house_load_kwh() -> None:
    """House load 0.3 kW over drain 0.5 kW: 72 h x 0.3 kWh at 0.6 per storage kWh = 36 storage kWh.

    At ratio 0.6 the house value (0.6 x 0.25 - 0.04 = 0.11) is under the flat value
    0.1125, which is the floor, and the capped refill price 0.14 does not apply.
    """
    snap = _terminal_snap({**_GOOD_TERMINAL, "reserve_kwh": 36.0, "reserve_eur_kwh": 0.1125})
    for slot in snap.debug["pipeline"]["base_load_profile"]["slots"]:
        slot["house_load_kw"] = 0.3
    result = check_schedule(snap)
    assert result.terminal.computed_reserve_kwh == pytest.approx(36.0)
    assert result.overall_ok is True


def test_terminal_recompute_flags_a_reserve_sized_on_the_house_load_alone() -> None:
    """A reserve that ignores the inverter overhead (72 x 0.3 / 0.9 = 24) fails the check."""
    snap = _terminal_snap({**_GOOD_TERMINAL, "reserve_kwh": 24.0})
    for slot in snap.debug["pipeline"]["base_load_profile"]["slots"]:
        slot["house_load_kw"] = 0.3
    assert check_schedule(snap).overall_ok is False


def test_terminal_recompute_skips_days_without_forecast() -> None:
    """Days the forecast has no total for add nothing, as in the pipeline.

    Window 2024-01-15 01:00 → 01-18 01:00. With tomorrow (01-16) and d2
    (01-17) zeroed, only today's 23 h and d3's first hour count.
    """
    expected = 24 * 0.5 / 0.9
    snap = _terminal_snap({**_GOOD_TERMINAL, "reserve_kwh": expected})
    forecast = snap.debug["pipeline"]["forecast"]
    forecast["total_tomorrow_kwh"] = 0.0
    forecast["total_d2_kwh"] = 0.0
    result = check_schedule(snap)
    assert result.terminal.computed_reserve_kwh == pytest.approx(expected)
    assert result.overall_ok is True


# ---------------------------------------------------------------------------
# House reserve (stage 3)
# ---------------------------------------------------------------------------

# _terminal_snap's inputs: 72 h x 0.5 kW house load = 36 grid kWh for 40 storage kWh
# (ratio 0.9), median buy 0.25, wear 0.04 -> value 0.9 x 0.25 - 0.04 = 0.185.
_GOOD_HOUSE_RESERVE = {
    "active": True, "reserve_kwh": 40.0, "house_kwh": 36.0, "saving_ratio": 0.9,
    "value_eur_kwh": 0.185, "end_kwh_before": 10.0, "remainder_kwh": 30.0,
}


def _house_reserve_snap(block: dict | None, *, buy_of_stage_3_slot: float = 0.10,
                        enabled: bool = True) -> Snapshot:
    """Terminal snapshot whose one schedule slot is a stage-3 GridCharge priced ``buy_of_stage_3_slot``.

    The slot buys 2 kW: a GridCharge slot that buys nothing is not a plan the planner makes.
    """
    snap = _terminal_snap(dict(_GOOD_TERMINAL), enabled=enabled)
    schedule = snap.debug["outputs"]["schedule"]
    slot = schedule["slots"][0]
    slot.update({"mode": "grid_charge", "stage": 3, "power_kw": 2.0})
    schedule["house_reserve"] = block
    snap.debug["pipeline"]["pricing"]["slots"][3].update(
        {"start": slot["start"], "buy": buy_of_stage_3_slot},
    )
    return snap


def test_house_reserve_recompute_passes() -> None:
    result = check_schedule(_house_reserve_snap(dict(_GOOD_HOUSE_RESERVE)))
    assert result.house_reserve is not None
    assert result.house_reserve.computed_house_kwh == pytest.approx(36.0)
    assert result.house_reserve.computed_saving_ratio == pytest.approx(0.9)
    assert result.house_reserve.computed_value_eur_kwh == pytest.approx(0.185)
    assert result.overall_ok is True


@pytest.mark.parametrize(
    ("field", "wrong"),
    [("house_kwh", 20.0), ("saving_ratio", 0.5), ("value_eur_kwh", 0.30),
     ("remainder_kwh", 5.0)],
)
def test_house_reserve_figure_mismatch_flagged(field, wrong) -> None:
    result = check_schedule(_house_reserve_snap({**_GOOD_HOUSE_RESERVE, field: wrong}))
    assert result.overall_ok is False
    assert "house_reserve" in result.mismatches


def test_a_stage_3_slot_buying_above_value_minus_wear_fails() -> None:
    """Value 0.185 - wear 0.04 = 0.145: a slot at 0.20 is over the bar."""
    result = check_schedule(_house_reserve_snap(dict(_GOOD_HOUSE_RESERVE), buy_of_stage_3_slot=0.20))
    assert result.overall_ok is False
    assert result.house_reserve.buys_above_value == 1


def test_a_stage_3_slot_at_the_bar_passes() -> None:
    result = check_schedule(_house_reserve_snap(dict(_GOOD_HOUSE_RESERVE), buy_of_stage_3_slot=0.145))
    assert result.overall_ok is True


def test_a_trade_priced_over_the_bar_and_tagged_6_passes() -> None:
    """Only slots tagged 3 are held to the bar: an in-horizon trade is tagged 6."""
    snap = _house_reserve_snap(dict(_GOOD_HOUSE_RESERVE), buy_of_stage_3_slot=0.20)
    snap.debug["outputs"]["schedule"]["slots"][0]["stage"] = 6
    assert check_schedule(snap).overall_ok is True


def test_a_stage_3_slot_while_the_stage_is_inactive_fails() -> None:
    result = check_schedule(_house_reserve_snap({**_GOOD_HOUSE_RESERVE, "active": False}))
    assert result.overall_ok is False


def test_a_stage_3_slot_without_a_report_fails() -> None:
    result = check_schedule(_house_reserve_snap(None))
    assert result.overall_ok is False
    assert "house_reserve" in result.mismatches


def test_a_house_reserve_report_with_load_reserve_off_fails() -> None:
    snap = _house_reserve_snap(
        {**_GOOD_HOUSE_RESERVE, "active": False}, enabled=False,
    )
    snap.debug["outputs"]["schedule"]["slots"][0].pop("stage")
    snap.debug["outputs"]["schedule"]["slots"][0]["mode"] = "Self-Use"
    snap.debug["outputs"]["schedule"]["terminal"] = {
        **_GOOD_TERMINAL, "reserve_kwh": 0.0, "reserve_eur_kwh": 0.14,
    }
    assert check_schedule(snap).overall_ok is False


# ---------------------------------------------------------------------------
# Buy order (stage 4)
# ---------------------------------------------------------------------------

_DAY = "2024-01-15"
_GOOD_BUY_ORDER = {
    "active": True, "remaining_kwh": 3.0, "deadline": f"{_DAY}T08:00:00+00:00",
    "boundary": f"{_DAY}T08:00:00+00:00", "price_eur_kwh": 0.30, "planned_kwh": 1.0,
}


def _buy_order_snap(block: dict | None, *, stage_4_hours=(0,), order_remaining: float = 3.0,
                    history_from: str = "2024-01-14T23:00:00+00:00") -> Snapshot:
    """Snapshot with a 1 kWh stage-4 GridCharge in each of ``stage_4_hours`` and a bought-energy history.

    The order was placed at 23:00 for 5 kWh and counted up to 00:00; the battery charged
    from the grid at 2 kW over that hour (2 kWh), so 3 kWh remain. Window prices are
    0.20-0.28 (hours 0-7); hour 9, after the deadline, is 9.0.
    """
    snap = _snap({"allow_grid_charging": True})
    schedule = snap.debug["outputs"]["schedule"]
    template = schedule["slots"][0]
    schedule["slots"] = [
        {
            **template, "start": f"{_DAY}T{h:02d}:00:00+00:00", "end": f"{_DAY}T{h + 1:02d}:00:00+00:00",
            "mode": "grid_charge", "stage": 4, "power_kw": 1.0,
        }
        for h in stage_4_hours
    ]
    schedule["buy_order"] = block
    snap.debug["pipeline"]["pricing"] = {"resolution_s": 3600, "slots": [
        {"start": f"{_DAY}T{h:02d}:00:00+00:00", "buy": buy, "priced": True}
        for h, buy in ((0, 0.20), (1, 0.25), (7, 0.28), (9, 9.0))
    ]}
    start = datetime.fromisoformat(history_from)
    snap.debug["inputs"] = {
        "buy_order": {
            "placed_kwh": 5.0, "placed_at": "2024-01-14T23:00:00+00:00",
            "deadline": f"{_DAY}T08:00:00+00:00", "remaining_kwh": order_remaining,
            "counted_until": f"{_DAY}T00:00:00+00:00",
        },
        "derived_power_history": {"samples": [
            {
                "timestamp": (start + timedelta(minutes=5 * i)).isoformat(),
                "battery_kw_signed": 2.0, "grid_net_kw_signed": 2.0,
            }
            for i in range(13)
        ]},
    }
    return snap


def test_a_consistent_buy_order_passes_and_recomputes_the_remaining_kwh() -> None:
    result = check_schedule(_buy_order_snap(dict(_GOOD_BUY_ORDER)))
    assert result.buy_order is not None
    assert result.buy_order.computed_remaining_kwh == pytest.approx(3.0)
    assert result.overall_ok is True


def test_a_remaining_kwh_that_is_not_the_order_less_the_energy_bought_fails() -> None:
    result = check_schedule(_buy_order_snap(dict(_GOOD_BUY_ORDER), order_remaining=4.0))
    assert result.overall_ok is False
    assert "buy_order" in result.mismatches


def test_a_remaining_kwh_within_the_tolerance_of_the_recompute_passes() -> None:
    result = check_schedule(_buy_order_snap(dict(_GOOD_BUY_ORDER), order_remaining=3.04))
    assert result.overall_ok is True


def test_a_stage_4_slot_that_ends_after_the_deadline_fails() -> None:
    block = {**_GOOD_BUY_ORDER, "deadline": f"{_DAY}T00:30:00+00:00"}
    result = check_schedule(_buy_order_snap(block))
    assert result.overall_ok is False
    assert any("after the deadline" in p for p in result.buy_order.problems)


def test_stage_4_slots_charging_more_than_the_remaining_kwh_plus_one_slot_fail() -> None:
    block = {**_GOOD_BUY_ORDER, "remaining_kwh": 1.0}
    result = check_schedule(_buy_order_snap(block, stage_4_hours=(0, 1, 2, 3), order_remaining=1.0))
    assert result.overall_ok is False
    assert any("over the remaining" in p for p in result.buy_order.problems)


def test_stage_4_slots_charging_the_remaining_kwh_plus_one_slot_pass() -> None:
    block = {**_GOOD_BUY_ORDER, "remaining_kwh": 1.0}
    result = check_schedule(_buy_order_snap(block, stage_4_hours=(0, 1), order_remaining=1.0))
    assert not any("over the remaining" in p for p in result.buy_order.problems)


def test_a_price_under_the_dearest_buy_of_the_window_fails_and_the_dearer_slot_after_it_does_not_count() -> None:
    low = check_schedule(_buy_order_snap({**_GOOD_BUY_ORDER, "price_eur_kwh": 0.27}))
    assert low.overall_ok is False
    assert any("dearest window buy" in p for p in low.buy_order.problems)
    just_enough = check_schedule(_buy_order_snap({**_GOOD_BUY_ORDER, "price_eur_kwh": 0.28}))
    assert just_enough.overall_ok is True


def test_a_stage_4_slot_without_a_buy_order_report_fails() -> None:
    result = check_schedule(_buy_order_snap(None))
    assert result.overall_ok is False
    assert "buy_order" in result.mismatches


def test_a_stage_4_slot_while_the_stage_is_inactive_fails() -> None:
    result = check_schedule(_buy_order_snap({**_GOOD_BUY_ORDER, "active": False}))
    assert result.overall_ok is False


def test_an_inactive_order_with_no_stage_4_slot_passes() -> None:
    result = check_schedule(_buy_order_snap({**_GOOD_BUY_ORDER, "active": False}, stage_4_hours=()))
    assert result.overall_ok is True


def test_the_remaining_kwh_is_not_recomputed_when_the_history_starts_after_the_order() -> None:
    snap = _buy_order_snap(dict(_GOOD_BUY_ORDER), order_remaining=4.5, history_from="2024-01-14T23:30:00+00:00")
    result = check_schedule(snap)
    assert result.buy_order.computed_remaining_kwh is None
    assert result.overall_ok is True


def test_a_spent_order_is_not_recomputed() -> None:
    result = check_schedule(_buy_order_snap(dict(_GOOD_BUY_ORDER), order_remaining=0.0))
    assert result.buy_order.computed_remaining_kwh is None


# ---------------------------------------------------------------------------
# Discharge gate invariants
# ---------------------------------------------------------------------------


def _gate_snap(gate: dict, *, enabled: bool = True, discharge_hours=(18,), sells=None) -> Snapshot:
    """Snapshot with one Discharge slot per hour in ``discharge_hours``.

    ``sells`` maps hour -> sell price in the pricing block (default 0.50).
    """
    snap = _snap({"discharge_gate_enabled": enabled, "allow_discharge_to_grid": True})
    snap.debug["config"] = {"time_zone": "UTC"}
    schedule = snap.debug["outputs"]["schedule"]
    schedule["computed_at"] = "2024-01-15T00:00:00+00:00"
    schedule["slots"] = [
        {
            "start": f"2024-01-15T{h:02d}:00:00+00:00",
            "end": f"2024-01-15T{h + 1:02d}:00:00+00:00",
            "mode": "discharge", "power_kw": 5.0, "expected_soc_after": 0.5,
            "expected_profit_eur": 0.0, "reason": "", "stage": 5,
        }
        for h in discharge_hours
    ]
    schedule["gate"] = gate
    snap.debug["pipeline"]["pricing"] = {"slots": [
        {"start": f"2024-01-15T{h:02d}:00:00+00:00", "sell": (sells or {}).get(h, 0.50)}
        for h in range(24)
    ]}
    return snap


_GOOD_GATE = {
    "active": True, "average_eur_kwh": 0.30, "average_day": "2024-01-15",
}


def test_gate_check_passes_when_every_discharge_is_above_the_average() -> None:
    result = check_schedule(_gate_snap(dict(_GOOD_GATE)))
    assert result.gate is not None and result.gate.ok
    assert result.overall_ok is True


def test_gate_check_flags_a_discharge_below_the_average() -> None:
    result = check_schedule(_gate_snap(dict(_GOOD_GATE), sells={18: 0.10}))
    assert result.gate.below_average_discharges == 1
    assert "gate" in result.mismatches and result.overall_ok is False


def test_gate_check_allows_a_below_average_discharge_the_profit_pass_paid_for() -> None:
    gate = {**_GOOD_GATE, "round_trip_gain_eur": 0.25}
    result = check_schedule(_gate_snap(gate, sells={18: 0.10}))
    assert result.gate.below_average_discharges == 1
    assert result.gate.round_trip_gain_eur == 0.25
    assert result.gate.ok and result.overall_ok is True


def test_gate_check_allows_a_below_average_discharge_the_overfill_pass_paid_for() -> None:
    gate = {**_GOOD_GATE, "overfill_gain_eur": 0.40}
    result = check_schedule(_gate_snap(gate, sells={18: 0.10}))
    assert result.gate.below_average_discharges == 1
    assert result.gate.overfill_gain_eur == 0.40
    assert result.gate.ok and result.overall_ok is True


def test_gate_check_flags_a_below_average_discharge_without_a_pass_gain() -> None:
    gate = {**_GOOD_GATE, "round_trip_gain_eur": 0.0, "overfill_gain_eur": 0.0}
    result = check_schedule(_gate_snap(gate, sells={18: 0.10}))
    assert not result.gate.ok


def test_gate_check_flags_a_negative_pass_gain() -> None:
    for key in ("round_trip_gain_eur", "overfill_gain_eur"):
        result = check_schedule(_gate_snap({**_GOOD_GATE, key: -0.05}))
        assert not result.gate.ok, key


def test_gate_check_flags_a_pass_discharge_under_the_cycle_cost() -> None:
    # wear 0.05, efficiency 0.9 -> the planner never offers Discharge under 0.111
    gate = {**_GOOD_GATE, "round_trip_gain_eur": 0.25}
    snap = _gate_snap(gate, sells={18: 0.05})
    snap.debug["config"]["round_trip_efficiency"] = 0.9
    snap.debug["pipeline"]["degradation_cost_per_kwh"] = 0.05
    result = check_schedule(snap)
    assert result.gate.below_cost_discharges == 1
    assert not result.gate.ok


def test_gate_check_flags_a_pass_gain_reported_while_the_gate_is_off() -> None:
    for key in ("round_trip_gain_eur", "overfill_gain_eur"):
        gate = {**_GOOD_GATE, "active": False, key: 0.25}
        result = check_schedule(_gate_snap(gate, enabled=False))
        assert not result.gate.ok, key


def test_gate_check_flags_a_stale_average() -> None:
    gate = {**_GOOD_GATE, "average_day": "2024-01-13"}
    result = check_schedule(_gate_snap(gate))
    assert not result.gate.ok


def test_gate_check_flags_a_gate_that_shaped_the_plan_while_off() -> None:
    result = check_schedule(_gate_snap(dict(_GOOD_GATE), enabled=False))
    assert not result.gate.ok


def test_gate_check_off_and_inactive_is_fine() -> None:
    gate = {**_GOOD_GATE, "active": False}
    result = check_schedule(_gate_snap(gate, enabled=False, sells={18: 0.01}))
    assert result.gate.ok


def test_gate_check_without_an_average_is_skipped_not_failed() -> None:
    gate = {**_GOOD_GATE, "active": False, "average_eur_kwh": None, "average_day": None}
    result = check_schedule(_gate_snap(gate))
    assert result.gate.ok and result.gate.skip_reason


# ---------------------------------------------------------------------------
# Feed-in floor invariants
# ---------------------------------------------------------------------------


def _floor_snap(floor: dict, *, enabled: bool = True, feed_in_hours=(12,), sells=None) -> Snapshot:
    """Snapshot with one FeedIn slot per hour in ``feed_in_hours``.

    Average 0.30, efficiency 0.9 and wear 0.01 imply a floor of 0.25; ``sells``
    maps hour -> sell price in the pricing block (default 0.40).
    """
    snap = _snap({"feed_in_floor_enabled": enabled, "allow_feed_in": True})
    snap.debug["config"] = {"time_zone": "UTC", "round_trip_efficiency": 0.9}
    snap.debug["pipeline"]["degradation_cost_per_kwh"] = 0.01
    schedule = snap.debug["outputs"]["schedule"]
    schedule["slots"] = [
        {
            "start": f"2024-01-15T{h:02d}:00:00+00:00",
            "end": f"2024-01-15T{h + 1:02d}:00:00+00:00",
            "mode": "feed_in", "power_kw": 0.0, "expected_soc_after": 0.5,
            "expected_profit_eur": 0.0, "reason": "",
        }
        for h in feed_in_hours
    ]
    schedule["gate"] = {"active": False, "average_eur_kwh": 0.30, "average_day": "2024-01-15"}
    schedule["feed_in_floor"] = floor
    snap.debug["pipeline"]["pricing"] = {"slots": [
        {"start": f"2024-01-15T{h:02d}:00:00+00:00", "sell": (sells or {}).get(h, 0.40)}
        for h in range(24)
    ]}
    return snap


_GOOD_FLOOR = {"active": True, "overfill": False, "floor_eur_kwh": 0.25}


def test_floor_check_passes_when_every_feed_in_is_above_the_floor() -> None:
    result = check_schedule(_floor_snap(dict(_GOOD_FLOOR)))
    assert result.feed_in_floor is not None and result.feed_in_floor.ok
    assert result.overall_ok is True


def test_floor_check_flags_a_feed_in_below_the_floor() -> None:
    result = check_schedule(_floor_snap(dict(_GOOD_FLOOR), sells={12: 0.10}))
    assert result.feed_in_floor.below_floor_feed_ins == 1
    assert "feed_in_floor" in result.mismatches and result.overall_ok is False


def test_floor_check_ignores_feed_in_prices_when_the_plan_kept_the_plain_plan() -> None:
    floor = {**_GOOD_FLOOR, "active": False, "overfill": True}
    result = check_schedule(_floor_snap(floor, sells={12: 0.10}))
    assert result.feed_in_floor.ok


def test_floor_check_flags_a_floor_that_is_not_average_times_efficiency_less_wear() -> None:
    floor = {**_GOOD_FLOOR, "floor_eur_kwh": 0.10}
    result = check_schedule(_floor_snap(floor))
    assert not result.feed_in_floor.ok


def test_floor_check_flags_active_and_overfill_together() -> None:
    floor = {**_GOOD_FLOOR, "overfill": True}
    assert not check_schedule(_floor_snap(floor)).feed_in_floor.ok


def test_floor_check_flags_a_floor_reported_while_switched_off() -> None:
    assert not check_schedule(_floor_snap(dict(_GOOD_FLOOR), enabled=False)).feed_in_floor.ok


def test_floor_check_without_a_floor_is_skipped_not_failed() -> None:
    floor = {"active": False, "overfill": False, "floor_eur_kwh": None}
    result = check_schedule(_floor_snap(floor))
    assert result.feed_in_floor.ok and result.feed_in_floor.skip_reason


# ---------------------------------------------------------------------------
# Precharge invariants
# ---------------------------------------------------------------------------


def _precharge_snap(
    precharge: dict, *, enabled: bool = True, terminal: dict | None = None,
    buys: dict[int, float] | None = None, forecast_hours: frozenset[int] = frozenset(),
) -> Snapshot:
    """Snapshot with a precharge block, its terminal tier and hourly buy prices.

    ``buys`` maps hour -> buy price (default 0.30); hours in ``forecast_hours``
    are forecast-filled rows instead of confirmed ones.
    """
    snap = _snap({"precharge_enabled": enabled, "allow_grid_charging": True})
    snap.debug["config"] = {"time_zone": "UTC"}
    schedule = snap.debug["outputs"]["schedule"]
    schedule["computed_at"] = "2024-01-15T00:00:00+00:00"
    schedule["precharge"] = precharge
    schedule["terminal"] = terminal if terminal is not None else {
        "reserve_kwh": 0.0, "reserve_eur_kwh": 0.0, "flat_eur_kwh": 0.05,
        "precharge_kwh": 7.0, "precharge_eur_kwh": 0.15,
    }
    snap.debug["pipeline"]["pricing"] = {"resolution_s": 3600, "slots": [
        {
            "start": f"2024-01-15T{h:02d}:00:00+00:00", "buy": (buys or {}).get(h, 0.30),
            "priced": h not in forecast_hours, "forecast": h in forecast_hours,
        }
        for h in range(24)
    ]}
    return snap


_GOOD_PRECHARGE = {
    "active": True, "target_soc": 0.8, "peak_soc": 0.3, "shortfall_kwh": 5.0,
    "average_eur_kwh": 0.15, "average_day": "2024-01-15",
}


def test_precharge_check_passes_for_a_consistent_active_plan() -> None:
    result = check_schedule(_precharge_snap(dict(_GOOD_PRECHARGE), buys={3: 0.10}))
    assert result.precharge is not None and result.precharge.ok
    assert result.overall_ok is True


def test_precharge_check_flags_the_sun_reaching_the_target() -> None:
    pre = {**_GOOD_PRECHARGE, "peak_soc": 0.85}
    result = check_schedule(_precharge_snap(pre, buys={3: 0.10}))
    assert not result.precharge.ok and "precharge" in result.mismatches


def test_precharge_check_flags_an_estimated_price_as_the_only_trigger() -> None:
    snap = _precharge_snap(dict(_GOOD_PRECHARGE), buys={3: 0.10}, forecast_hours=frozenset({3}))
    assert not check_schedule(snap).precharge.ok


def test_precharge_check_flags_no_cheap_slot_ahead() -> None:
    assert not check_schedule(_precharge_snap(dict(_GOOD_PRECHARGE))).precharge.ok


def test_precharge_check_flags_a_tier_not_priced_at_the_average() -> None:
    terminal = {
        "reserve_kwh": 0.0, "reserve_eur_kwh": 0.0, "flat_eur_kwh": 0.05,
        "precharge_kwh": 7.0, "precharge_eur_kwh": 0.40,
    }
    result = check_schedule(_precharge_snap(dict(_GOOD_PRECHARGE), terminal=terminal, buys={3: 0.10}))
    assert not result.precharge.ok


def test_precharge_check_flags_a_stale_average() -> None:
    pre = {**_GOOD_PRECHARGE, "average_day": "2024-01-13"}
    assert not check_schedule(_precharge_snap(pre, buys={3: 0.10})).precharge.ok


def test_precharge_check_flags_a_plan_shaped_while_switched_off() -> None:
    result = check_schedule(_precharge_snap(dict(_GOOD_PRECHARGE), enabled=False, buys={3: 0.10}))
    assert not result.precharge.ok


def test_precharge_check_inactive_with_a_held_tier_is_a_problem() -> None:
    pre = {**_GOOD_PRECHARGE, "active": False}
    assert not check_schedule(_precharge_snap(pre, enabled=False)).precharge.ok


def test_precharge_check_inactive_and_no_tier_is_fine() -> None:
    pre = {**_GOOD_PRECHARGE, "active": False}
    terminal = {
        "reserve_kwh": 0.0, "reserve_eur_kwh": 0.0, "flat_eur_kwh": 0.05,
        "precharge_kwh": 0.0, "precharge_eur_kwh": 0.0,
    }
    assert check_schedule(_precharge_snap(pre, enabled=False, terminal=terminal)).precharge.ok


# ---------------------------------------------------------------------------
# Spillover bounds
# ---------------------------------------------------------------------------


def _spillover_snap(spillover: float | None, *, solar_kwh: float | None = 2.0) -> Snapshot:
    """One-slot schedule carrying ``spillover``; the calculation holds ``solar_kwh``."""
    slot: dict = {
        "start": "2024-01-15T00:00:00+00:00",
        "end": "2024-01-15T01:00:00+00:00",
        "mode": "Self-Use",
        "power_kw": 0.0,
        "expected_soc_after": 0.5,
        "expected_profit_eur": 0.0,
        "reason": "",
    }
    if spillover is not None:
        slot["spillover_kwh"] = spillover
    pipeline: dict = {}
    if solar_kwh is not None:
        pipeline["calculation"] = {"slots": [{
            "start": "2024-01-15T00:00:00+00:00", "expected_solar_kwh": solar_kwh,
        }]}
    return Snapshot(
        entry_id="test",
        debug={
            "pipeline": pipeline,
            "outputs": {"schedule": {"slots": [slot], "total_expected_profit_eur": 0.0}},
        },
    )


def test_spillover_within_the_slot_solar_passes() -> None:
    assert check_schedule(_spillover_snap(2.0)).overall_ok is True


def test_spillover_above_the_slot_solar_fails() -> None:
    result = check_schedule(_spillover_snap(2.5))
    assert result.overall_ok is False
    assert any(m.startswith("spillover") for m in result.mismatches)


def test_negative_spillover_fails() -> None:
    result = check_schedule(_spillover_snap(-0.1))
    assert result.overall_ok is False
    assert any(m.startswith("spillover") for m in result.mismatches)


def test_spillover_without_a_calculation_slot_is_only_sign_checked() -> None:
    assert check_schedule(_spillover_snap(5.0, solar_kwh=None)).overall_ok is True


def test_snapshot_without_spillover_field_still_passes() -> None:
    assert check_schedule(_spillover_snap(None)).overall_ok is True


# ---------------------------------------------------------------------------
# Stage tag on grid slots
# ---------------------------------------------------------------------------


def _stage_snap(stage) -> Snapshot:
    """Snapshot with one Discharge slot whose ``stage`` is ``stage`` (absent when ``...``)."""
    snap = _gate_snap(dict(_GOOD_GATE), enabled=False)
    slot = snap.debug["outputs"]["schedule"]["slots"][0]
    if stage is ...:
        del slot["stage"]
    else:
        slot["stage"] = stage
    snap.debug["outputs"]["schedule"]["gate"] = {"active": False}
    return snap


@pytest.mark.parametrize("stage", [1, 2, 5, 6])
def test_a_grid_slot_tagged_with_a_built_stage_passes(stage) -> None:
    result = check_schedule(_stage_snap(stage))
    assert result.overall_ok is True


@pytest.mark.parametrize("stage", [..., None, 0, 7])
def test_a_grid_slot_without_a_built_stage_fails(stage) -> None:
    result = check_schedule(_stage_snap(stage))
    assert result.overall_ok is False
    assert any(m.startswith("stage ") for m in result.mismatches)


def test_a_solar_routing_slot_needs_no_stage() -> None:
    result = check_schedule(_snap({"export_limit_kw": 10.0}))
    assert result.overall_ok is True


# ---------------------------------------------------------------------------
# StandBy gate: only at night (sun below the horizon at both ends), only with Use
# Standby on and a driver that can power off; a night slot at min SoC powers off
# ---------------------------------------------------------------------------

_LAT, _LON = 54.7, 25.3  # on 2024-01-15 the sun is up 06:10-14:20 UTC


def _standby_snap(
    *, hour: int, soc_before: float = 0.5, mode: str = "stand_by", use_standby: bool = True,
    power_off_available: bool = True, latitude: float | None = _LAT, min_soc: float = 0.10,
    stage: int | None = None, buy_order_boundary: str | None = None,
) -> Snapshot:
    """Snapshot with one hourly slot starting at ``hour`` UTC, 2024-01-15."""
    effective = {
        "power_off_available": power_off_available,
        "latitude": latitude, "longitude": _LON, "min_soc": min_soc,
    }
    start = f"2024-01-15T{hour:02d}:00:00+00:00"
    end = f"2024-01-15T{hour + 1:02d}:00:00+00:00"
    return Snapshot(
        entry_id="test",
        debug={
            "pipeline": {
                "schedule_policy": {"use_standby": use_standby, "effective": effective},
                "calculation": {"slots": [{"start": start, "expected_solar_kwh": 0.0}]},
            },
            "inputs": {"battery": {"soc": soc_before}},
            "outputs": {"schedule": {
                "slots": [{
                    "start": start, "end": end, "mode": mode,
                    "power_kw": 3.0 if mode == "grid_charge" else 0.0,
                    "expected_soc_after": soc_before, "expected_profit_eur": 0.0,
                    "reason": "test",
                    "stage": stage if stage is not None else 6 if mode == "grid_charge" else None,
                }],
                "total_expected_profit_eur": 0.0,
                **({"buy_order": {"boundary": buy_order_boundary}} if buy_order_boundary else {}),
            }},
        },
    )


def test_a_night_standby_slot_at_any_soc_passes() -> None:
    assert check_schedule(_standby_snap(hour=2, soc_before=0.6)).overall_ok is True


def test_a_standby_slot_in_daylight_is_flagged() -> None:
    result = check_schedule(_standby_snap(hour=10))
    assert result.overall_ok is False
    assert any(m.startswith("stand_by ") and "sun above" in m for m in result.mismatches)


def test_a_standby_slot_that_ends_after_sunrise_is_flagged() -> None:
    """06:00-07:00 UTC: the sun is below the horizon at 06:00 and above it at 07:00."""
    assert check_schedule(_standby_snap(hour=6)).overall_ok is False


def test_standby_with_use_standby_off_is_flagged() -> None:
    assert check_schedule(_standby_snap(hour=2, use_standby=False)).overall_ok is False


def test_standby_with_no_power_off_available_is_flagged() -> None:
    assert check_schedule(_standby_snap(hour=2, power_off_available=False)).overall_ok is False


def test_standby_with_no_home_location_is_flagged() -> None:
    assert check_schedule(_standby_snap(hour=2, latitude=None)).overall_ok is False


def test_a_night_slot_at_the_minimum_soc_that_does_not_idle_as_standby_is_flagged() -> None:
    result = check_schedule(_standby_snap(hour=2, soc_before=0.10, mode="self_use"))
    assert result.overall_ok is False
    assert any("minimum SoC" in m for m in result.mismatches)


def test_a_night_slot_at_the_minimum_soc_that_buys_passes() -> None:
    assert check_schedule(_standby_snap(hour=2, soc_before=0.10, mode="grid_charge")).overall_ok is True


def test_a_daylight_slot_at_the_minimum_soc_is_not_flagged_for_not_idling() -> None:
    assert check_schedule(_standby_snap(hour=10, soc_before=0.10, mode="self_use")).overall_ok is True


def _not_idling_flags(result) -> list[str]:
    return [m for m in result.mismatches if "minimum SoC" in m]


def test_a_night_slot_at_the_minimum_soc_inside_a_buy_order_window_is_not_held_to_idling() -> None:
    """The order's waypoint bars StandBy in its window, so the plan could not choose it."""
    result = check_schedule(_standby_snap(
        hour=2, soc_before=0.10, mode="self_use",
        buy_order_boundary="2024-01-15T05:00:00+00:00",
    ))
    assert _not_idling_flags(result) == []


def test_a_night_slot_at_the_minimum_soc_after_a_buy_order_window_is_still_held_to_idling() -> None:
    result = check_schedule(_standby_snap(
        hour=2, soc_before=0.10, mode="self_use",
        buy_order_boundary="2024-01-15T02:00:00+00:00",
    ))
    assert _not_idling_flags(result)


def test_a_stage_tagged_night_slot_at_the_minimum_soc_is_not_held_to_idling() -> None:
    """An earlier stage pinned the slot (Discharge reaching the floor): the plan did not choose it."""
    result = check_schedule(_standby_snap(hour=2, soc_before=0.10, mode="discharge", stage=5))
    assert _not_idling_flags(result) == []


# ---------------------------------------------------------------------------
# GridCharge only buys: a grid charge planned at 0 kW is a defect
# ---------------------------------------------------------------------------


def _grid_charge_snap(*, power_kw: float, soc_after: float) -> Snapshot:
    """Snapshot with one grid_charge hour, tagged with a built stage, planned at ``power_kw``."""
    snap = _snap({"allow_grid_charging": True})
    slot = snap.debug["outputs"]["schedule"]["slots"][0]
    slot.update(
        mode="grid_charge", power_kw=power_kw, expected_soc_after=soc_after,
        reason="Grid charge", stage=6,
    )
    return snap


def test_a_grid_charge_slot_that_buys_energy_passes() -> None:
    result = check_schedule(_grid_charge_snap(power_kw=3.0, soc_after=0.8))
    assert result.overall_ok is True


def test_a_grid_charge_slot_that_tops_up_to_a_full_battery_passes() -> None:
    """A part-slot charge that ends on max SoC still buys energy; only 0 kW is a hold."""
    result = check_schedule(_grid_charge_snap(power_kw=0.2, soc_after=1.0))
    assert result.overall_ok is True


@pytest.mark.parametrize("soc_after", [1.0, 0.5], ids=["full_battery", "half_full_battery"])
def test_a_grid_charge_slot_planned_at_zero_kw_is_flagged(soc_after: float) -> None:
    """A grid-charge slot that buys nothing is a defect at any SoC: the check reads the power."""
    result = check_schedule(_grid_charge_snap(power_kw=0.0, soc_after=soc_after))
    assert result.overall_ok is False
    assert result.mismatches, "a failing check names what failed"


# ---------------------------------------------------------------------------
# A real plan whose buy-order pin found the battery full
# ---------------------------------------------------------------------------


def _snapshot_of_plan(plan: Schedule, series: PriceSeries) -> Snapshot:
    """Snapshot of a planner result, serialised as the debug view publishes its schedule.

    Carries the slots, the gate and the buy-order report and the prices; the
    precharge, terminal and house-reserve blocks are left out, so their checks do not run.
    """
    order = plan.buy_order
    return Snapshot(
        entry_id="test",
        debug={
            "config": {"time_zone": "UTC", "round_trip_efficiency": 0.9},
            "pipeline": {
                "schedule_policy": {
                    "use_standby": True, "allow_grid_charging": True, "allow_discharge_to_grid": True,
                    "discharge_gate_enabled": True, "effective": {"power_off_available": False},
                },
                "pricing": {"slots": [
                    {
                        "start": p.start.isoformat(), "buy": p.buy_eur_kwh, "sell": p.sell_eur_kwh,
                        "priced": p.priced, "forecast": p.forecast,
                    }
                    for p in series.slots
                ]},
            },
            "outputs": {"schedule": {
                "slots": [
                    {
                        "start": s.start.isoformat(), "end": s.end.isoformat(), "mode": s.mode.value,
                        "power_kw": s.power_kw, "expected_soc_after": round(s.expected_soc_after, 4),
                        "expected_profit_eur": s.expected_profit_eur, "spillover_kwh": round(s.spillover_kwh, 4),
                        "stage": s.stage, "reason": s.reason,
                    }
                    for s in plan.slots
                ],
                "total_expected_profit_eur": plan.total_expected_profit_eur,
                "computed_at": plan.computed_at.isoformat(),
                "gate": {
                    "active": plan.gate.active,
                    "average_eur_kwh": plan.gate.average.value_eur_kwh,
                    "average_day": plan.gate.average.day.isoformat(),
                    "round_trip_gain_eur": plan.gate.round_trip_gain_eur,
                    "overfill_gain_eur": plan.gate.overfill_gain_eur,
                },
                "buy_order": {
                    "active": order.active, "remaining_kwh": order.remaining_kwh,
                    "deadline": order.deadline.isoformat(),
                    "boundary": order.boundary.isoformat() if order.boundary is not None else None,
                    "price_eur_kwh": order.price_eur_kwh, "planned_kwh": order.planned_kwh,
                },
            }},
        },
    )


def test_the_deep_check_passes_a_plan_whose_buy_order_pin_fell_back_into_a_discharge() -> None:
    """The order's pin at 05:00 found the battery full and became a sale: the check must not read it as stage 4."""
    plan, series = _plan_where_the_order_pin_finds_the_battery_full()
    _assert_the_order_pin_fell_back(plan)

    result = check_schedule(_snapshot_of_plan(plan, series))

    assert result.buy_order is not None and result.buy_order.problems == []
    assert result.overall_ok is True, f"the deep check fails a valid plan: {result.mismatches}"
