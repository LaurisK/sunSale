"""Tests for the price-level integration check (``tools/checks/price_level.py``).

The payload is built by the integration's own debug-view serialiser, so a clean
run also proves the check and the debug view agree; each test then corrupts one
exposed claim and asserts the check notices.
"""
from __future__ import annotations

import copy
import math
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from custom_components.sun_sale.contract.models import (
    BaseLoadProfile,
    BaseLoadSlot,
    BatteryConfig,
    BatteryStatus,
    PriceLevelConfig,
    PriceSeries,
    PriceSlot,
    Schedule,
    ScheduleSlot,
    StorageMode,
)
from custom_components.sun_sale.orchestration.debug_view import _energy_alert_block, _price_level_block
from custom_components.sun_sale.pipeline.energy_alert import energy_alert
from custom_components.sun_sale.pipeline.price_level import classify_price_levels
from tools.checks import check_price_level
from tools.checks.snapshot import Snapshot

_TZ = ZoneInfo("Europe/Vilnius")


def _payload() -> dict:
    """Return a debug payload with today + tomorrow's 15-min prices and their levels."""
    start = datetime.combine(datetime.now(_TZ).date(), datetime.min.time(), _TZ).astimezone(UTC)
    step = timedelta(minutes=15)
    slots = tuple(
        PriceSlot(start=start + step * i, end=start + step * (i + 1),
                  buy_eur_kwh=round(0.2 + 0.1 * math.sin(i / 10), 4), sell_eur_kwh=0.0,
                  spot_eur_kwh=0.1, sources=("test",))
        for i in range(192)
    )
    series = PriceSeries(slots=slots, resolution=step, computed_at=start)
    levels = classify_price_levels(series, PriceLevelConfig(cheap_below=0.12), _TZ, start)
    return {
        "config": {"time_zone": "Europe/Vilnius"},
        "pipeline": {
            "pricing": {
                "resolution_s": 900,
                "slots": [{"start": s.start.isoformat(), "buy": s.buy_eur_kwh} for s in slots],
            },
            "price_level": _price_level_block(levels),
        },
    }


def _check(payload: dict):
    """Run the check on a payload."""
    return check_price_level(Snapshot(entry_id="e1", debug=payload))


def test_a_consistent_payload_passes():
    result = _check(_payload())
    assert result.overall_ok, result.mismatches
    assert result.slot_count == 192
    assert result.day_count == 2
    assert sum(result.counts.values()) == 192


def test_skips_without_price_level():
    payload = _payload()
    payload["pipeline"]["price_level"] = None
    assert _check(payload).skipped


def test_flags_a_wrong_slot_level():
    payload = _payload()
    slot = payload["pipeline"]["price_level"]["slots"][40]
    slot["level"] = "expensive" if slot["level"] != "expensive" else "cheap"
    assert not _check(payload).overall_ok


def test_flags_a_wrong_day_threshold():
    payload = _payload()
    payload["pipeline"]["price_level"]["days"][0]["cheap_threshold"] += 0.01
    assert not _check(payload).overall_ok


def test_flags_counts_that_disagree_with_the_slots():
    payload = _payload()
    payload["pipeline"]["price_level"]["counts"]["normal"] += 1
    assert not _check(payload).overall_ok


def test_flags_a_buy_price_that_drifted_from_pricing():
    payload = _payload()
    payload["pipeline"]["pricing"]["slots"][5]["buy"] += 0.05
    assert not _check(payload).overall_ok


def test_flags_a_slot_set_that_differs_from_pricing():
    payload = copy.deepcopy(_payload())
    payload["pipeline"]["price_level"]["slots"].pop()
    assert not _check(payload).overall_ok


def test_flags_a_current_status_that_is_not_the_slot_at_now():
    payload = _payload()
    current = payload["pipeline"]["price_level"]["current"]
    current["level"] = {"cheap": "normal", "normal": "expensive", "expensive": "cheap"}[current["level"]]
    assert not _check(payload).overall_ok


# --- Excess / emergency verdict ------------------------------------------------

_MIN_SOC = 0.10
_BATTERY = BatteryConfig(
    nominal_capacity_kwh=10.0, purchase_price_eur=3000.0, rated_cycle_life=6000,
    max_charge_power_kw=5.0, max_discharge_power_kw=5.0, min_soc=_MIN_SOC, max_soc=1.0,
    round_trip_efficiency=0.9,
)


def _alert_payload(
    plan: list[tuple[float, float]], *, soc: float = 0.55, grid: bool | None = True,
    learned_kwh: float = 46.0, base_kw: float = 1.0,
) -> dict:
    """Return ``_payload()`` plus the plan, battery, base load and the integration's own energy-alert block.

    The plan starts at the 12th price slot (3 h into the local day) and ``now`` is a minute into it.
    """
    payload = _payload()
    pricing_slots = payload["pipeline"]["pricing"]["slots"]
    for p in pricing_slots:
        p["priced"] = True
    first = datetime.fromisoformat(pricing_slots[12]["start"])
    now = first + timedelta(minutes=1)
    step = timedelta(minutes=15)
    schedule = Schedule(
        slots=[
            ScheduleSlot(start=first + step * i, end=first + step * (i + 1), mode=StorageMode.SelfUse,
                         power_kw=0.0, expected_soc_after=after, expected_profit_eur=0.0, reason="t",
                         spillover_kwh=spill)
            for i, (after, spill) in enumerate(plan)
        ],
        total_expected_profit_eur=0.0, degradation_cost_per_kwh=0.0, computed_at=first,
    )
    prices = PriceSeries(
        slots=tuple(
            PriceSlot(start=datetime.fromisoformat(p["start"]), end=datetime.fromisoformat(p["start"]) + step,
                      buy_eur_kwh=p["buy"], sell_eur_kwh=0.0, spot_eur_kwh=0.0, sources=("test",))
            for p in pricing_slots
        ),
        resolution=step, computed_at=first,
    )
    profile = BaseLoadProfile(
        slots=tuple(BaseLoadSlot(hour=h, baseload_kw=base_kw, sample_count=9, is_fallback=False) for h in range(24)),
        fallback_kw=base_kw, overall_p10_kw=base_kw, overall_median_kw=base_kw, confidence=1.0,
        sample_count=216, distinct_days=9, computed_at=first,
    )
    status = energy_alert(
        schedule=schedule, price_series=prices,
        battery_status=BatteryStatus(total_capacity_kwh=10.0, max_charge_power_kw=5.0, max_discharge_power_kw=5.0,
                                     soc=soc, remaining_capacity_kwh=soc * 10.0),
        learned_capacity_kwh=learned_kwh, battery_config=_BATTERY, base_load_profile=profile,
        grid_available=grid, config=PriceLevelConfig(cheap_below=0.12), local_tz=_TZ, now=now,
    )
    payload["pipeline"]["price_level"]["config"].update(excess_mark_soc=0.5, emergency_hours=24.0)
    payload["pipeline"]["energy_alert"] = _energy_alert_block(status)
    payload["pipeline"]["base_load_profile"] = {
        "slots": [{"hour": s.hour, "baseload_kw": s.baseload_kw} for s in profile.slots],
    }
    payload["inputs"] = {
        "battery": {"soc": soc, "estimated_capacity_kwh": learned_kwh}, "grid_available": grid,
    }
    payload["outputs"] = {
        "schedule": {"slots": [
            {"start": s.start.isoformat(), "end": s.end.isoformat(),
             "expected_soc_after": s.expected_soc_after,
             "spillover_kwh": round(s.spillover_kwh, 4)}  # the debug view's 4 decimals
            for s in schedule.slots
        ]},
    }
    return payload


_EXCESS_PLAN = [(0.85, 0.0), (0.95, 0.0), (1.00, 2.0)]


def test_a_consistent_excess_verdict_passes():
    payload = _alert_payload(_EXCESS_PLAN)
    assert payload["pipeline"]["energy_alert"]["state"] == "excess"
    result = _check(payload)
    assert result.overall_ok, result.mismatches


def test_rounding_noise_spillover_in_the_plan_is_no_excess_and_the_check_agrees():
    # A slot that fills the battery exactly carries ~9e-16 kWh; the debug view shows 0.0.
    payload = _alert_payload([(0.85, 0.0), (0.95, 8.9e-16), (1.00, 2.0)])
    energy = payload["pipeline"]["energy_alert"]
    assert energy["excess"]["slot_start"] == payload["outputs"]["schedule"]["slots"][2]["start"]
    result = _check(payload)
    assert result.overall_ok, result.mismatches


def test_a_consistent_emergency_verdict_passes_over_a_consistent_excess():
    payload = _alert_payload(_EXCESS_PLAN, grid=False, learned_kwh=20.0)
    assert payload["pipeline"]["energy_alert"]["state"] == "emergency"
    result = _check(payload)
    assert result.overall_ok, result.mismatches


def test_a_consistent_verdict_with_no_alert_passes():
    payload = _alert_payload([(0.85, 0.0), (0.30, 0.0), (1.00, 2.0)])
    assert payload["pipeline"]["energy_alert"]["state"] is None
    assert _check(payload).overall_ok


def test_the_verdict_is_checked_even_without_a_price_level_block():
    payload = _alert_payload(_EXCESS_PLAN, grid=False, learned_kwh=20.0)
    payload["pipeline"]["price_level"] = None
    result = _check(payload)
    assert not result.skipped
    assert result.overall_ok, result.mismatches


def test_flags_an_alert_state_the_inputs_do_not_support():
    payload = _alert_payload([(0.85, 0.0), (0.30, 0.0), (1.00, 2.0)])
    payload["pipeline"]["energy_alert"]["state"] = "excess"
    assert not _check(payload).overall_ok


def test_flags_an_emergency_shown_as_excess():
    payload = _alert_payload(_EXCESS_PLAN, grid=False, learned_kwh=20.0)
    payload["pipeline"]["energy_alert"]["state"] = "excess"
    assert not _check(payload).overall_ok


def test_flags_an_excess_trigger_on_the_wrong_slot():
    payload = _alert_payload(_EXCESS_PLAN)
    payload["pipeline"]["energy_alert"]["excess"]["slot_start"] = payload["outputs"]["schedule"]["slots"][0]["start"]
    assert not _check(payload).overall_ok


def test_flags_a_runtime_that_does_not_follow_the_learned_capacity():
    payload = _alert_payload(_EXCESS_PLAN, grid=False, learned_kwh=20.0)
    payload["pipeline"]["energy_alert"]["emergency"]["runtime_minutes"] += 30.0
    assert not _check(payload).overall_ok


def test_flags_a_runtime_computed_on_a_different_capacity():
    payload = _alert_payload(_EXCESS_PLAN, grid=False, learned_kwh=20.0)
    payload["inputs"]["battery"]["estimated_capacity_kwh"] = 40.0
    assert not _check(payload).overall_ok


def test_flags_a_grid_status_that_differs_from_the_input():
    payload = _alert_payload(_EXCESS_PLAN, grid=False, learned_kwh=20.0)
    payload["inputs"]["grid_available"] = True
    assert not _check(payload).overall_ok


def test_flags_an_emergency_limit_that_differs_from_the_configured_hours():
    payload = _alert_payload(_EXCESS_PLAN, grid=False, learned_kwh=20.0)
    payload["pipeline"]["energy_alert"]["emergency"]["limit_hours"] = 100.0
    assert not _check(payload).overall_ok
