"""Tests for the capability integration check (``tools/checks/capability.py``).

The check's job is to catch the planner-side half of the capability seam
regressing: that the DP received ``min(configured, capable)`` per leg, and that
the composed discharge-to-grid ceiling is really the binding one of its legs.
"""
from __future__ import annotations

import copy

from tools.integration_check import check_capability

# Reference-install geometry: battery 200 A x 51.2 V = 10.24 kW, RC +/-10 kW,
# export 20 kW. RC binds, so a configured 15 kW must reach the DP as 10 kW.
_EFFECTIVE = {
    "max_battery_charge_kw": 10.24,
    "max_battery_discharge_kw": 10.24,
    "max_export_kw": 20.0,
    "max_grid_discharge_kw": 10.0,
    "resolved_at": "2026-08-03T12:00:00+00:00",
    "degraded": [],
    "planned_max_discharge_to_grid_kw": 10.0,
    "planned_export_limit_kw": 20.0,
}
_POLICY = {
    "max_discharge_to_grid_kw": 15.0,
    "export_limit_kw": 20.0,
    "effective": _EFFECTIVE,
}


class _Snap:
    """Minimal snapshot stub exposing only ``pipeline``."""

    def __init__(self, policy: dict | None) -> None:
        self.entry_id = "entry"
        self.outputs: dict = {}
        self.pipeline: dict = {"schedule_policy": policy} if policy is not None else {}


def _policy(**overrides) -> dict:
    """Return the reference policy with ``effective`` keys overridden."""
    policy = copy.deepcopy(_POLICY)
    policy["effective"].update(overrides)
    return policy


def test_passes_on_correctly_reduced_caps() -> None:
    result = check_capability(_Snap(_policy()))
    assert result.overall_ok
    assert result.mismatches == []
    assert result.max_grid_discharge_kw == 10.0


def test_skips_when_policy_absent() -> None:
    result = check_capability(_Snap(None))
    assert result.skipped
    assert "schedule_policy" in result.skip_reason


def test_skips_when_effective_block_absent() -> None:
    """A pre-v0.2.0 snapshot (or an unresolvable driver) must skip, not fail."""
    result = check_capability(_Snap({
        "max_discharge_to_grid_kw": 15.0, "export_limit_kw": 20.0, "effective": None,
    }))
    assert result.skipped
    assert "effective" in result.skip_reason


def test_fails_when_planner_cap_not_reduced() -> None:
    """The pre-fix bug: DP handed 15 kW while the hardware caps at 10 kW."""
    result = check_capability(_Snap(
        _policy(planned_max_discharge_to_grid_kw=15.0),
    ))
    assert not result.overall_ok
    assert "planned_max_discharge_to_grid_kw" in result.mismatches


def test_fails_when_export_cap_not_reduced() -> None:
    policy = _policy(max_export_kw=8.0)
    # planned stays 20.0 although capability says 8.0
    result = check_capability(_Snap(policy))
    assert not result.overall_ok
    assert "planned_export_limit_kw" in result.mismatches


def test_fails_when_composition_exceeds_a_leg() -> None:
    """Discharge-to-grid can never exceed the battery or export leg."""
    result = check_capability(_Snap(_policy(
        max_grid_discharge_kw=30.0, planned_max_discharge_to_grid_kw=15.0,
    )))
    assert not result.overall_ok
    assert "grid_discharge_exceeds_battery_discharge" in result.mismatches
    assert "grid_discharge_exceeds_export" in result.mismatches


def test_fails_on_negative_leg() -> None:
    result = check_capability(_Snap(_policy(max_battery_charge_kw=-1.0)))
    assert not result.overall_ok
    assert "negative_max_battery_charge_kw" in result.mismatches


def test_reports_degraded_roles_without_failing() -> None:
    """Unreadable bounds are surfaced but are not themselves a failure.

    A bound sunSale cannot read is an upstream outage, not a sunSale defect —
    the same distinction the seam draws everywhere else.
    """
    result = check_capability(_Snap(_policy(
        max_battery_charge_kw=None,
        degraded=["battery_max_charge_current"],
    )))
    assert result.overall_ok
    assert result.degraded == ["battery_max_charge_current"]


def test_unreduced_configured_cap_below_capability_passes() -> None:
    """A conservative operator cap must be preserved, not raised to capability."""
    policy = copy.deepcopy(_POLICY)
    policy["max_discharge_to_grid_kw"] = 3.0
    policy["effective"]["planned_max_discharge_to_grid_kw"] = 3.0
    result = check_capability(_Snap(policy))
    assert result.overall_ok


def test_fails_when_planned_battery_leg_exceeds_capability() -> None:
    """The DP must not budget 15 kW of battery transfer against a 10.24 kW ceiling.

    This is the charge-side half of the original over-planning bug: the export
    cap was reduced but ``BatteryConfig``'s power limits were not, so the DP's
    per-slot energy envelope stayed at the configured value.
    """
    result = check_capability(_Snap(_policy(
        planned_max_battery_charge_kw=15.0,
        planned_max_battery_discharge_kw=15.0,
    )))
    assert not result.overall_ok
    assert "planned_battery_charge_exceeds_capability" in result.mismatches
    assert "planned_battery_discharge_exceeds_capability" in result.mismatches


def test_passes_when_planned_battery_leg_below_capability() -> None:
    """A configured limit under the hardware ceiling is legitimate."""
    result = check_capability(_Snap(_policy(
        planned_max_battery_charge_kw=5.0,
        planned_max_battery_discharge_kw=5.0,
    )))
    assert result.overall_ok


# --- Live BMS limits -------------------------------------------------------- #

_BMS_EFFECTIVE = {
    "battery_charge_limit_kw": 3.072,
    "battery_discharge_limit_kw": 5.12,
    "battery_charge_limit_entity": "sensor.inv_charge_limit",
    "battery_discharge_limit_entity": "sensor.inv_discharge_limit",
    "battery_nominal_voltage_v": 51.2,
    "planned_max_battery_charge_kw": 3.072,
    "planned_max_battery_discharge_kw": 5.12,
    "planned_at": "2026-08-03T11:55:00+00:00",
}


class _RawSnap(_Snap):
    """Snapshot stub that also carries the raw BMS entity states."""

    def __init__(self, policy: dict, raw_entities: dict) -> None:
        super().__init__(policy)
        self.raw_entities = raw_entities


def test_passes_on_a_consistent_bms_snapshot() -> None:
    raw = {
        "sensor.inv_charge_limit": {"state": "60", "last_updated": "2026-08-03T11:59:00+00:00"},
        "sensor.inv_discharge_limit": {"state": "100", "last_updated": "2026-08-03T11:59:00+00:00"},
    }
    result = check_capability(_RawSnap(_policy(**_BMS_EFFECTIVE), raw))
    assert result.overall_ok, result.mismatches


def test_fails_when_the_planned_charge_leg_exceeds_the_bms_leg() -> None:
    result = check_capability(_Snap(_policy(
        **{**_BMS_EFFECTIVE, "planned_max_battery_charge_kw": 5.0},
    )))
    assert not result.overall_ok
    assert "planned_battery_charge_exceeds_bms_limit" in result.mismatches


def test_passes_when_the_bms_entity_dropped_after_the_plan_was_made() -> None:
    """The plan used 5 kW; the BMS then cut its limit to 3.072 kW: not a defect."""
    raw = {
        "sensor.inv_charge_limit": {"state": "60", "last_updated": "2026-08-03T11:58:00+00:00"},
        "sensor.inv_discharge_limit": {"state": "100", "last_updated": "2026-08-03T11:54:00+00:00"},
    }
    result = check_capability(_RawSnap(
        _policy(**{**_BMS_EFFECTIVE, "planned_max_battery_charge_kw": 5.0}), raw,
    ))
    assert result.overall_ok, result.mismatches


def test_fails_when_the_plan_exceeded_a_bms_limit_that_was_set_before_the_plan() -> None:
    raw = {
        "sensor.inv_charge_limit": {"state": "60", "last_updated": "2026-08-03T11:50:00+00:00"},
        "sensor.inv_discharge_limit": {"state": "100", "last_updated": "2026-08-03T11:50:00+00:00"},
    }
    result = check_capability(_RawSnap(
        _policy(**{**_BMS_EFFECTIVE, "planned_max_battery_charge_kw": 5.0}), raw,
    ))
    assert not result.overall_ok
    assert "planned_battery_charge_exceeds_bms_limit" in result.mismatches


def test_fails_when_the_planned_discharge_leg_exceeds_a_zero_bms_leg() -> None:
    result = check_capability(_Snap(_policy(
        **{**_BMS_EFFECTIVE, "battery_discharge_limit_kw": 0.0,
           "planned_max_battery_discharge_kw": 5.12},
    )))
    assert not result.overall_ok
    assert "planned_battery_discharge_exceeds_bms_limit" in result.mismatches


def test_fails_when_the_exposed_bms_limit_disagrees_with_the_entity() -> None:
    raw = {
        "sensor.inv_charge_limit": {"state": "90", "last_updated": "2026-08-03T11:59:00+00:00"},
    }
    result = check_capability(_RawSnap(_policy(**_BMS_EFFECTIVE), raw))
    assert not result.overall_ok
    assert "battery_charge_limit_kw_vs_entity" in result.mismatches


def test_skips_the_entity_cross_check_when_the_entity_moved_after_the_plan() -> None:
    raw = {
        "sensor.inv_charge_limit": {"state": "90", "last_updated": "2026-08-03T12:00:30+00:00"},
    }
    result = check_capability(_RawSnap(_policy(**_BMS_EFFECTIVE), raw))
    assert result.overall_ok, result.mismatches


def test_an_unavailable_bms_entity_agrees_with_an_unexposed_limit() -> None:
    raw = {
        "sensor.inv_charge_limit": {"state": "unavailable", "last_updated": "2026-08-03T11:59:00+00:00"},
    }
    result = check_capability(_RawSnap(
        _policy(**{**_BMS_EFFECTIVE, "battery_charge_limit_kw": None,
                   "planned_max_battery_charge_kw": 10.0}),
        raw,
    ))
    assert result.overall_ok, result.mismatches


def test_fails_on_a_negative_bms_limit() -> None:
    result = check_capability(_Snap(_policy(
        **{**_BMS_EFFECTIVE, "battery_charge_limit_kw": -1.0,
           "planned_max_battery_charge_kw": None},
    )))
    assert "negative_battery_charge_limit_kw" in result.mismatches


def test_a_driver_that_can_power_off_passes() -> None:
    result = check_capability(_Snap(_policy(power_off_available=True)))
    assert result.overall_ok, result.mismatches
    assert result.power_off_available is True


def test_a_driver_with_no_power_off_passes_with_its_control_point_named_degraded() -> None:
    result = check_capability(_Snap(_policy(
        power_off_available=False, degraded=["power_state"],
    )))
    assert result.overall_ok


def test_a_driver_with_no_power_control_at_all_passes() -> None:
    """The entity-driven drivers report no power control and name nothing degraded."""
    result = check_capability(_Snap(_policy(power_off_available=False, degraded=[])))
    assert result.overall_ok


def test_power_off_available_beside_a_degraded_power_state_is_flagged() -> None:
    result = check_capability(_Snap(_policy(
        power_off_available=True, degraded=["power_state"],
    )))
    assert "power_off_available_with_degraded_power_state" in result.mismatches
    assert not result.overall_ok


def test_a_snapshot_without_the_power_off_field_is_not_flagged() -> None:
    assert check_capability(_Snap(_policy())).overall_ok
