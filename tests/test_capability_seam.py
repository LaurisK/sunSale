"""Tests for the capability seam — see ``docs/capability_seam.md``.

The seam exists because sunSale used to model only *what I want* (the composed
``StorageModeSpec``) and *what I see* (the readback), with no representation of
*what the hardware will accept*. That gap produced four failures that all trace
to the same missing abstraction. The regressions pinned here are, concretely:

  * ``apply_mode`` wrote a target clamped into the entity's advertised range
    while ``control_surface`` compared the readback against the *unclamped*
    composition, so a spec above an upstream bound could never verify. Observed
    live on 2026-08-03: ``mismatched=[('charge_a', 292.96875, 200.0)]``, wedged
    since solis_modbus v4.2.0 began honouring the 0–200 A ceiling on 43117/43118.
  * An *unreadable* control point was reported as ``match=False``, i.e. as drift,
    which pinned ``_registers_drifted()`` True for as long as an entity stayed
    unavailable and starved the stale-verdict self-heal.
  * The DP planned against configured caps that the dispatcher then clamped, so
    planned and achievable export silently diverged.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.sun_sale.contract.models import (
    UNKNOWN_LIMIT,
    BatteryConfig,
    InverterCapability,
    Limit,
    StorageMode,
)
from custom_components.sun_sale.orchestration.cycle_steps import ScheduleKnobs
from custom_components.sun_sale.outbound.entity_control import EntityActuator
from custom_components.sun_sale.outbound.solis_driver import SolisDriver

NOW = datetime(2026, 8, 3, 12, 0, tzinfo=UTC)

# The reference install's geometry, so the numbers in these tests are the ones
# actually observed on hardware rather than the shared 48 V / 5 kW fixture.
_BUS_V = 51.2
_BATTERY_KW = 15.0
# 15 kW at 51.2 V — the composed battery-current target.
_COMPOSED_A = 292.96875
# 200 A at 51.2 V — what the advertised ceiling projects back to.
_CEILING_KW = 10.24


def _battery_config() -> BatteryConfig:
    """Return the reference install's battery config (51.2 V bus, 15 kW legs)."""
    return BatteryConfig(
        nominal_capacity_kwh=42.0,
        purchase_price_eur=5000.0,
        rated_cycle_life=6000,
        max_charge_power_kw=_BATTERY_KW,
        max_discharge_power_kw=_BATTERY_KW,
        min_soc=0.10,
        max_soc=0.95,
        round_trip_efficiency=0.90,
        nominal_voltage_v=_BUS_V,
    )


class _State:
    """Minimal HA state stub carrying arbitrary attributes."""

    def __init__(self, value: str, **attributes: object) -> None:
        self.state = value
        self.attributes: dict = dict(attributes)


class _Hass:
    """Hass stub with per-entity state lookup."""

    def __init__(self, states: dict[str, _State] | None = None) -> None:
        self._states: dict[str, _State] = states or {}
        self.services = MagicMock()
        self.services.async_call = AsyncMock()
        self.states = MagicMock()
        self.states.get = self._states.get


_ROLES = {
    "battery_max_charge_current": "number.solis_battery_max_charge_current",
    "battery_max_discharge_current": "number.solis_battery_max_discharge_current",
    "backflow_power": "number.solis_backflow_power",
    "rc_setpoint": "number.solis_rc_active_power",
}


def _actuator(states: dict[str, _State] | None = None) -> EntityActuator:
    """Return an actuator over the stub hass."""
    return EntityActuator(_Hass(states), _ROLES)


def _driver(
    limits: dict[str, Limit] | None = None, **bms_amps: float | None,
) -> tuple[SolisDriver, MagicMock]:
    """Return a SolisDriver whose inverter advertises ``limits`` per role.

    ``bms_amps`` (``charge=`` / ``discharge=``) is what the BMS current limitation
    sensors read; absent means the sensor is unmapped or unavailable (``None``).
    """
    inv = MagicMock()
    inv.apply_mode = AsyncMock()
    inv.refresh_rc = AsyncMock()
    # A fully mapped power-off control by default, so ``degraded`` in the tests
    # below names only the bounds under test; the standby-floor tests re-wire it.
    inv.has_power_control = MagicMock(return_value=True)
    inv.get_power_state = MagicMock(return_value=190)
    inv.restore_power = AsyncMock(return_value=True)
    resolved = limits or {}
    inv.limit_for = MagicMock(side_effect=lambda role: resolved.get(role, UNKNOWN_LIMIT))
    inv.get_battery_charge_limit_a = MagicMock(return_value=bms_amps.get("charge"))
    inv.get_battery_discharge_limit_a = MagicMock(return_value=bms_amps.get("discharge"))
    # Readbacks default to None (unreadable) unless a test wires them.
    for getter in (
        "get_storage_control_word", "get_charge_current_a", "get_discharge_current_a",
        "get_backflow_power_w", "get_rc_setpoint_w", "get_rc_adjustment_value",
    ):
        setattr(inv, getter, MagicMock(return_value=None))
    return SolisDriver(inv, _battery_config(), 10_000, 10_000), inv


# --- Limit ------------------------------------------------------------------ #


def test_limit_clamp_and_constrains() -> None:
    assert Limit(0.0, 200.0, True).clamp(292.96875) == 200.0
    assert Limit(0.0, 200.0, True).clamp(150.0) == 150.0
    assert Limit(-10_000.0, 10_000.0, True).clamp(15_000.0) == 10_000.0
    assert Limit(-10_000.0, 10_000.0, True).clamp(-15_000.0) == -10_000.0
    # One-sided bounds only constrain their own side.
    assert Limit(None, 200.0, True).clamp(-5.0) == -5.0
    assert Limit(0.0, None, True).clamp(1e9) == 1e9
    assert Limit(0.0, 200.0, True).constrains is True
    assert Limit(None, None, True).constrains is False


def test_unknown_limit_never_clamps() -> None:
    """An unresolvable bound must pass the target through untouched.

    Silently reducing a target because we *could not read* a bound would be the
    same category of error as the seam fixes — inventing a fact from an absence.
    """
    assert UNKNOWN_LIMIT.known is False
    assert UNKNOWN_LIMIT.clamp(292.96875) == 292.96875
    assert UNKNOWN_LIMIT.constrains is False


# --- EntityActuator.limit_for ---------------------------------------------- #


def test_limit_for_reads_advertised_bounds() -> None:
    act = _actuator({
        _ROLES["battery_max_charge_current"]: _State("0.0", min=0, max=200),
    })
    limit = act.limit_for("battery_max_charge_current")
    assert (limit.low, limit.high, limit.known) == (0.0, 200.0, True)


def test_limit_for_unmapped_or_absent_role_is_unknown() -> None:
    act = _actuator()  # role maps to an entity that isn't in the state machine
    assert act.limit_for("battery_max_charge_current") == UNKNOWN_LIMIT
    assert act.limit_for("no_such_role") == UNKNOWN_LIMIT


def test_limit_for_tolerates_unparseable_and_missing_bounds() -> None:
    act = _actuator({
        _ROLES["battery_max_charge_current"]: _State("0.0", min=0, max="not-a-number"),
        _ROLES["rc_setpoint"]: _State("0", min=None, max=None),
    })
    assert act.limit_for("battery_max_charge_current") == UNKNOWN_LIMIT
    # Present entity advertising no bounds is *known* but unconstraining — it is
    # a real answer ("no ceiling declared"), unlike an absent entity.
    rc = act.limit_for("rc_setpoint")
    assert rc.known is True
    assert rc.constrains is False


def test_limit_for_is_resolved_live_not_cached() -> None:
    """A bound that moves between calls must be re-read.

    solis_modbus v4.2.2 resolves these from BMS mirror registers via a live
    property, so caching would pin sunSale to a stale ceiling.
    """
    state = _State("0.0", min=0, max=200)
    act = _actuator({_ROLES["battery_max_charge_current"]: state})
    assert act.limit_for("battery_max_charge_current").high == 200.0
    state.attributes["max"] = 112.0  # BMS mirror arrives, reports a lower limit
    assert act.limit_for("battery_max_charge_current").high == 112.0


# --- effective_spec -------------------------------------------------------- #


def test_effective_spec_reduces_currents_to_advertised_ceiling() -> None:
    driver, _ = _driver({
        "battery_max_charge_current": Limit(0.0, 200.0, True),
        "battery_max_discharge_current": Limit(0.0, 200.0, True),
    })
    declared = driver.declared_spec(StorageMode.SelfUse)
    effective = driver.effective_spec(StorageMode.SelfUse)
    assert declared.charge_a == pytest.approx(_COMPOSED_A)
    assert effective.charge_a == 200.0
    assert effective.discharge_a == 200.0
    # Untouched fields survive the reduction.
    assert effective.reg_43110_value == declared.reg_43110_value


def test_effective_spec_reduces_rc_setpoint() -> None:
    """The RC leg is bounded by a declared ±10 kW literal upstream."""
    driver, _ = _driver({"rc_setpoint": Limit(-10_000.0, 10_000.0, True)})
    driver_15kw, _ = _driver({"rc_setpoint": Limit(-10_000.0, 10_000.0, True)})
    driver_15kw._specs[StorageMode.Discharge] = type(
        driver_15kw._specs[StorageMode.Discharge],
    )(
        reg_43110_value=64, export_limit_w=10_000, charge_a=0.0,
        discharge_a=200.0, rc_setpoint_w=15_000,
    )
    assert driver.effective_spec(StorageMode.Discharge).rc_setpoint_w == 10_000
    assert driver_15kw.effective_spec(StorageMode.Discharge).rc_setpoint_w == 10_000


def test_effective_spec_is_identity_without_bounds() -> None:
    """No advertised bounds ⇒ the composed spec passes through unchanged."""
    driver, _ = _driver()
    for mode in (StorageMode.SelfUse, StorageMode.Discharge, StorageMode.GridCharge):
        assert driver.effective_spec(mode) == driver.declared_spec(mode)


def test_spec_for_returns_effective_not_declared() -> None:
    """The control module gets the reduced spec — that is the contract."""
    driver, _ = _driver({"battery_max_charge_current": Limit(0.0, 200.0, True)})
    assert driver.spec_for(StorageMode.SelfUse).charge_a == 200.0
    assert driver.declared_spec(StorageMode.SelfUse).charge_a == pytest.approx(_COMPOSED_A)


def test_effective_spec_unsupported_mode_is_none() -> None:
    driver, _ = _driver()
    assert driver.effective_spec(StorageMode.UNKNOWN) is None
    assert driver.declared_spec(StorageMode.UNKNOWN) is None


# --- control_surface: the regression that wedged verify --------------------- #


def test_control_surface_matches_when_readback_equals_clamped_target() -> None:
    """The core regression: a clamped write must verify against the clamped value.

    Composed 292.97 A, entity ceiling 200 A, inverter reports 200 A. Before the
    seam this row compared 200.0 against 292.96875 and reported ``mismatch``
    forever, which is exactly what parked the live control loop.
    """
    driver, inv = _driver({
        "battery_max_charge_current": Limit(0.0, 200.0, True),
        "battery_max_discharge_current": Limit(0.0, 200.0, True),
    })
    inv.get_storage_control_word = MagicMock(return_value=1)
    inv.get_charge_current_a = MagicMock(return_value=200.0)
    inv.get_discharge_current_a = MagicMock(return_value=200.0)
    inv.get_backflow_power_w = MagicMock(return_value=10_000)
    inv.get_rc_setpoint_w = MagicMock(return_value=0)

    rows = {r.name: r for r in driver.control_surface(StorageMode.SelfUse)}
    assert rows["charge_a"].status == "match"
    assert rows["charge_a"].desired == 200.0
    assert rows["discharge_a"].status == "match"


def test_control_surface_unreadable_row_is_unknown_not_mismatch() -> None:
    driver, inv = _driver()
    inv.get_storage_control_word = MagicMock(return_value=1)
    inv.get_backflow_power_w = MagicMock(return_value=0)
    inv.get_rc_setpoint_w = MagicMock(return_value=0)
    # charge/discharge readbacks stay None — the live 2026-08-03 outage.
    rows = {r.name: r for r in driver.control_surface(StorageMode.StandBy)}
    assert rows["charge_a"].status == "unknown"
    assert rows["charge_a"].match is False  # legacy flag stays falsy
    assert rows["charge_a"].readable is False
    assert rows["reg_43110"].status == "match"


def test_control_surface_genuine_disagreement_is_mismatch() -> None:
    driver, inv = _driver()
    inv.get_storage_control_word = MagicMock(return_value=64)  # wanted 1
    inv.get_charge_current_a = MagicMock(return_value=_COMPOSED_A)
    inv.get_discharge_current_a = MagicMock(return_value=_COMPOSED_A)
    inv.get_backflow_power_w = MagicMock(return_value=10_000)
    inv.get_rc_setpoint_w = MagicMock(return_value=0)
    rows = {r.name: r for r in driver.control_surface(StorageMode.SelfUse)}
    assert rows["reg_43110"].status == "mismatch"
    assert rows["reg_43110"].match is False


def test_control_row_no_target_keeps_none_match() -> None:
    """A no-target row must stay ``match=None`` so the panel renders it neutral."""
    driver, inv = _driver()
    inv.get_storage_control_word = MagicMock(return_value=1)
    rows = {r.name: r for r in driver.control_surface(StorageMode.TRACK)}
    assert rows["export_limit_w"].status == "no_target"
    assert rows["export_limit_w"].match is None


def test_control_row_as_dict_carries_both_status_and_legacy_match() -> None:
    driver, inv = _driver()
    inv.get_storage_control_word = MagicMock(return_value=1)
    row = next(r for r in driver.control_surface(StorageMode.StandBy)
               if r.name == "reg_43110")
    d = row.as_dict()
    assert d["status"] == "match"
    assert d["match"] is True
    assert set(d) == {"name", "label", "desired", "observed", "match", "status"}


# --- capability ------------------------------------------------------------- #


def test_capability_projects_amps_to_kw_at_bus_voltage() -> None:
    driver, _ = _driver({
        "battery_max_charge_current": Limit(0.0, 200.0, True),
        "battery_max_discharge_current": Limit(0.0, 200.0, True),
    })
    cap = driver.capability(NOW)
    # 200 A x 51.2 V = 10.24 kW
    assert cap.max_battery_charge_kw == pytest.approx(_CEILING_KW)
    assert cap.max_battery_discharge_kw == pytest.approx(_CEILING_KW)
    assert cap.resolved_at == NOW


def test_capability_grid_discharge_takes_the_binding_leg() -> None:
    """Three legs bound discharge-to-grid; the smallest wins.

    The reference install's numbers: battery 200 A x 51.2 V = 10.24 kW, RC
    ±10 kW, export 20 kW. RC binds at 10.0 — which is why lifting only the
    200 A current ceiling would have changed nothing.
    """
    driver, _ = _driver({
        "battery_max_discharge_current": Limit(0.0, 200.0, True),
        "rc_setpoint": Limit(-10_000.0, 10_000.0, True),
        "backflow_power": Limit(0.0, 20_000.0, True),
    })
    cap = driver.capability(NOW)
    assert cap.max_battery_discharge_kw == pytest.approx(_CEILING_KW)
    assert cap.max_export_kw == pytest.approx(20.0)
    assert cap.max_grid_discharge_kw == pytest.approx(10.0)


def test_capability_reports_degraded_roles() -> None:
    driver, _ = _driver({"backflow_power": Limit(0.0, 20_000.0, True)})
    cap = driver.capability(NOW)
    assert set(cap.degraded) == {
        "battery_max_charge_current", "battery_max_discharge_current", "rc_setpoint",
    }
    assert cap.max_export_kw == pytest.approx(20.0)
    # Unresolved legs are None — "unknown", not "unlimited" and not "zero".
    assert cap.max_battery_charge_kw is None
    assert cap.max_grid_discharge_kw == pytest.approx(20.0)


def test_capability_all_unknown_is_all_none() -> None:
    driver, _ = _driver()
    cap = driver.capability(NOW)
    assert cap.max_battery_charge_kw is None
    assert cap.max_battery_discharge_kw is None
    assert cap.max_export_kw is None
    assert cap.max_grid_discharge_kw is None
    assert len(cap.degraded) == 4


# --- InverterCapability.reduce --------------------------------------------- #


def test_reduce_only_lowers_never_raises() -> None:
    assert InverterCapability.reduce(15.0, 10.0) == 10.0
    assert InverterCapability.reduce(5.0, 10.0) == 5.0
    # A configured cap of 30 kW cannot buy capability the hardware lacks.
    assert InverterCapability.reduce(30.0, 10.0) == 10.0


def test_reduce_passes_through_when_either_side_is_none() -> None:
    assert InverterCapability.reduce(None, 10.0) == 10.0
    assert InverterCapability.reduce(10.0, None) == 10.0
    assert InverterCapability.reduce(None, None) is None


# --- Coordinator reduction -------------------------------------------------- #
#
# The planner-facing half: the DP must receive min(configured, capable) per leg,
# recomputed each cycle. Exercised through the real ``read_schedule_knobs`` with
# a stub driver, since that method is where the reduction lives.


class _KnobCoordinator:
    """Minimal stand-in exposing just what ``read_schedule_knobs`` reads."""

    def __init__(self, driver, max_discharge_to_grid_kw, export_limit_w) -> None:
        self._inverter_driver = driver
        self.knobs = ScheduleKnobs(max_discharge_to_grid_kw=max_discharge_to_grid_kw)
        self._export_limit_w = export_limit_w

    # Bind the real implementations under test.
    from custom_components.sun_sale.orchestration.coordinator import (  # noqa: PLC0415
        SunSaleCoordinator as _C,
    )
    read_schedule_knobs = _C.read_schedule_knobs
    _current_capability = _C._current_capability


def _knobs(limits, max_discharge_to_grid_kw=15.0, export_limit_w=20_000):
    """Return the ScheduleKnobs the DP would receive for ``limits``."""
    driver, _ = _driver(limits)
    return _KnobCoordinator(driver, max_discharge_to_grid_kw, export_limit_w
                            ).read_schedule_knobs()


def test_planner_caps_reduced_to_binding_capability() -> None:
    """The DP must not be handed 15 kW when the RC leg caps export at 10 kW."""
    knobs = _knobs({
        "battery_max_discharge_current": Limit(0.0, 200.0, True),
        "rc_setpoint": Limit(-10_000.0, 10_000.0, True),
        "backflow_power": Limit(0.0, 20_000.0, True),
    })
    assert knobs.max_discharge_to_grid_kw == pytest.approx(10.0)
    assert knobs.export_limit_kw == pytest.approx(20.0)


def test_planner_caps_untouched_when_capability_unresolved() -> None:
    """No advertised bounds ⇒ pre-seam behaviour (configured caps reach the DP)."""
    knobs = _knobs({})
    assert knobs.max_discharge_to_grid_kw == pytest.approx(15.0)
    assert knobs.export_limit_kw == pytest.approx(20.0)


def test_planner_cap_below_capability_is_respected() -> None:
    """A deliberately conservative operator cap must not be raised to capability."""
    knobs = _knobs(
        {"rc_setpoint": Limit(-10_000.0, 10_000.0, True)},
        max_discharge_to_grid_kw=3.0,
    )
    assert knobs.max_discharge_to_grid_kw == pytest.approx(3.0)


def test_planner_caps_survive_a_raising_driver() -> None:
    """A driver that raises must leave the DP on configured caps, not crash."""
    broken = MagicMock()
    broken.capability = MagicMock(side_effect=RuntimeError("modbus down"))
    knobs = _KnobCoordinator(broken, 15.0, 20_000).read_schedule_knobs()
    assert knobs.max_discharge_to_grid_kw == pytest.approx(15.0)
    assert knobs.export_limit_kw == pytest.approx(20.0)


def test_planner_caps_track_a_moving_bound() -> None:
    """Re-resolved per cycle: a BMS mirror arriving mid-run must reach the DP."""
    state = _State("0.0", min=0, max=20_000)
    hass = _Hass({_ROLES["rc_setpoint"]: state})
    inv = MagicMock()
    inv.limit_for = EntityActuator(hass, _ROLES).limit_for
    inv.get_battery_charge_limit_a = MagicMock(return_value=None)
    inv.get_battery_discharge_limit_a = MagicMock(return_value=None)
    inv.has_power_control = MagicMock(return_value=False)
    driver = SolisDriver(inv, _battery_config(), 10_000, 10_000)
    coord = _KnobCoordinator(driver, 15.0, 20_000)

    assert coord.read_schedule_knobs().max_discharge_to_grid_kw == pytest.approx(15.0)
    state.attributes["max"] = 10_000  # upstream tightens the RC ceiling
    assert coord.read_schedule_knobs().max_discharge_to_grid_kw == pytest.approx(10.0)


# --- Protocol conformance --------------------------------------------------- #


def test_both_drivers_satisfy_the_extended_control_driver_protocol() -> None:
    """Every driver must implement the seam's additions, not just Solis.

    ``spec_for`` returning an *effective* spec is part of the
    ``InverterControlDriver`` contract, so a driver that forgot the reduction
    would silently reintroduce the verify wedge on its platform.
    """
    from custom_components.sun_sale.outbound.entity_control import EntityControlDriver

    required = (
        "spec_for", "declared_spec", "effective_spec", "capability",
        "control_surface", "decode_observed", "observe",
        "observed_raw_state", "apply_mode", "hold", "shutdown", "get_grid_power",
    )
    for cls in (SolisDriver, EntityControlDriver):
        missing = [m for m in required if not hasattr(cls, m)]
        assert not missing, f"{cls.__name__} missing {missing}"


def test_entity_driver_capability_is_unresolved_not_zero() -> None:
    """Entity platforms report ``None`` per leg, which must leave caps untouched.

    Reporting 0.0 would silently forbid all transfer on six platforms; reporting
    ``None`` keeps them on their configured caps exactly as before the seam.
    """
    from custom_components.sun_sale.outbound.entity_control import EntityControlDriver

    cap = EntityControlDriver.capability(MagicMock(), NOW)
    assert cap.max_battery_charge_kw is None
    assert cap.max_battery_discharge_kw is None
    assert cap.max_export_kw is None
    assert cap.max_grid_discharge_kw is None
    assert InverterCapability.reduce(15.0, cap.max_grid_discharge_kw) == 15.0


# --- Battery envelope reaches the DP ---------------------------------------- #


def test_capped_battery_reduces_slot_energy_envelope() -> None:
    """The DP's per-slot battery envelope must follow capability, not config.

    ``slot_physics`` sizes each slot from ``battery_cfg.max_charge_power_kw``, so
    leaving it at the configured 15 kW while the hardware accepts 10.24 kW lets
    the DP budget 3.75 kWh of charge in a 15-min slot against an achievable
    2.56 kWh. This was the charge-side half of the over-planning bug.
    """
    from custom_components.sun_sale.contract.models import SchedulePolicy
    from custom_components.sun_sale.pipeline.nodes.tier4 import _capped_battery

    cfg = _battery_config()
    assert cfg.max_charge_power_kw == 15.0

    capped = _capped_battery(cfg, SchedulePolicy(
        max_battery_charge_kw=_CEILING_KW, max_battery_discharge_kw=_CEILING_KW,
    ))
    assert capped.max_charge_power_kw == pytest.approx(_CEILING_KW)
    assert capped.max_discharge_power_kw == pytest.approx(_CEILING_KW)
    # Everything else is preserved.
    assert capped.nominal_voltage_v == cfg.nominal_voltage_v
    assert capped.round_trip_efficiency == cfg.round_trip_efficiency


def test_capped_battery_is_identity_without_capability() -> None:
    """A bare policy leaves BatteryConfig untouched (pre-seam behaviour)."""
    from custom_components.sun_sale.contract.models import SchedulePolicy
    from custom_components.sun_sale.pipeline.nodes.tier4 import _capped_battery

    cfg = _battery_config()
    assert _capped_battery(cfg, SchedulePolicy()) is cfg


def test_capped_battery_never_raises_a_lower_configured_limit() -> None:
    """Capability may only reduce: a 5 kW config stays 5 kW against a 10 kW ceiling."""
    from custom_components.sun_sale.contract.models import SchedulePolicy
    from custom_components.sun_sale.pipeline.nodes.tier4 import _capped_battery

    cfg = replace(_battery_config(), max_charge_power_kw=5.0, max_discharge_power_kw=5.0)
    capped = _capped_battery(cfg, SchedulePolicy(
        max_battery_charge_kw=_CEILING_KW, max_battery_discharge_kw=_CEILING_KW,
    ))
    assert capped.max_charge_power_kw == 5.0
    assert capped.max_discharge_power_kw == 5.0


# --- The battery's live acceptance (BMS current limitation) ----------------- #
#
# The BMS limits are a planner-only bound: ``capability()`` reports them in kW,
# ``read_schedule_knobs`` folds them into the battery legs, and the commanded
# target (``spec_for``) never sees them.

_REGISTER_LEGS = {
    "battery_max_charge_current": Limit(0.0, 200.0, True),
    "battery_max_discharge_current": Limit(0.0, 200.0, True),
}


def test_bms_charge_limit_is_amps_times_bus_voltage_and_leaves_the_register_leg_alone() -> None:
    driver, _ = _driver(_REGISTER_LEGS, charge=60.0)
    cap = driver.capability(NOW)
    # 60 A x 51.2 V = 3.072 kW
    assert cap.battery_charge_limit_kw == pytest.approx(3.072)
    assert cap.max_battery_charge_kw == pytest.approx(_CEILING_KW)


def test_bms_limit_never_changes_the_commanded_charge_current() -> None:
    limited, _ = _driver(_REGISTER_LEGS, charge=60.0)
    unlimited, _ = _driver(_REGISTER_LEGS)
    assert (
        limited.spec_for(StorageMode.GridCharge).charge_a
        == unlimited.spec_for(StorageMode.GridCharge).charge_a
    )


def test_bms_limits_are_none_when_unreadable_and_never_degrade_a_control_point() -> None:
    driver, _ = _driver(_REGISTER_LEGS | {
        "rc_setpoint": Limit(-10_000.0, 10_000.0, True),
        "backflow_power": Limit(0.0, 20_000.0, True),
    })
    cap = driver.capability(NOW)
    assert cap.battery_charge_limit_kw is None
    assert cap.battery_discharge_limit_kw is None
    assert cap.degraded == ()


def test_a_zero_amp_bms_limit_is_zero_kw_not_unknown() -> None:
    driver, _ = _driver(_REGISTER_LEGS, discharge=0.0)
    cap = driver.capability(NOW)
    assert cap.battery_discharge_limit_kw == 0.0


def test_the_bms_limit_is_reported_on_the_remote_dispatch_path_too() -> None:
    from custom_components.sun_sale.outbound.solis_dispatch_driver import SolisDispatchDriver

    base, _ = _driver(_REGISTER_LEGS, charge=60.0, discharge=100.0)
    cap = SolisDispatchDriver(base, MagicMock(), {}, 0).capability(NOW)
    assert cap.battery_charge_limit_kw == pytest.approx(3.072)
    assert cap.battery_discharge_limit_kw == pytest.approx(5.12)


def test_planner_battery_legs_are_the_smaller_of_register_and_bms_leg() -> None:
    driver, _ = _driver(_REGISTER_LEGS, charge=60.0, discharge=500.0)
    knobs = _KnobCoordinator(driver, 15.0, 20_000).read_schedule_knobs()
    assert knobs.max_battery_charge_kw == pytest.approx(3.072)
    # 500 A x 51.2 V = 25.6 kW is above the 10.24 kW register leg: register binds.
    assert knobs.max_battery_discharge_kw == pytest.approx(_CEILING_KW)


def test_planner_battery_legs_are_the_register_leg_when_the_bms_sensor_is_unavailable() -> None:
    driver, _ = _driver(_REGISTER_LEGS)
    knobs = _KnobCoordinator(driver, 15.0, 20_000).read_schedule_knobs()
    assert knobs.max_battery_charge_kw == pytest.approx(_CEILING_KW)
    assert knobs.max_battery_discharge_kw == pytest.approx(_CEILING_KW)


def test_planner_battery_legs_follow_the_bms_limit_with_no_register_leg() -> None:
    driver, _ = _driver({}, charge=60.0)
    knobs = _KnobCoordinator(driver, 15.0, 20_000).read_schedule_knobs()
    assert knobs.max_battery_charge_kw == pytest.approx(3.072)
    assert knobs.max_battery_discharge_kw is None


def test_planner_battery_legs_move_with_the_bms_limit_between_cycles() -> None:
    driver, inv = _driver(_REGISTER_LEGS, charge=60.0)
    coord = _KnobCoordinator(driver, 15.0, 20_000)
    assert coord.read_schedule_knobs().max_battery_charge_kw == pytest.approx(3.072)
    inv.get_battery_charge_limit_a = MagicMock(return_value=100.0)
    assert coord.read_schedule_knobs().max_battery_charge_kw == pytest.approx(5.12)


# --- End to end: the plan honours the legs the knobs carry ------------------ #

_PLAN_NOW = datetime(2024, 1, 15, 0, 0, tzinfo=UTC)


def _plan_with_policy(
    policy, *, soc: float, latitude: float | None = None, longitude: float | None = None,
):
    """Run ``ScheduleNode`` over a cheap-night, dear-evening horizon under ``policy``."""
    import asyncio
    from types import SimpleNamespace

    from custom_components.sun_sale.contract.models import (
        BaseLoadProfile,
        BaseLoadSlot,
        BatteryState,
        CalculationResult,
        DegradationCost,
        GenerationSeries,
        PriceSeries,
    )
    from custom_components.sun_sale.inbound.pricing import build_price_series
    from custom_components.sun_sale.pipeline.battery import degradation_cost_per_kwh
    from custom_components.sun_sale.pipeline.calculation import calculate
    from custom_components.sun_sale.pipeline.dag_engine import NodeContext
    from custom_components.sun_sale.pipeline.nodes.tier4 import ScheduleNode
    from tests.conftest import (
        default_battery_config,
        default_battery_state,
        default_tariff_config,
        make_price,
    )

    cheap_hours = range(0, 6)
    dear_hours = range(17, 21)
    spots = {h: 0.02 for h in cheap_hours} | {h: 0.40 for h in dear_hours}
    rows = [make_price(h, spots.get(h, 0.12), _PLAN_NOW) for h in range(24)]
    series = build_price_series(rows, default_tariff_config(), now=_PLAN_NOW)
    config_battery = replace(
        default_battery_config(),
        max_charge_power_kw=10.0, max_discharge_power_kw=10.0, nominal_capacity_kwh=20.0,
    )
    state = BatteryState(soc=soc, estimated_capacity_kwh=20.0)
    generation = GenerationSeries(slots=())
    primary = {
        PriceSeries: series,
        CalculationResult: calculate(series, generation, _PLAN_NOW),
        BatteryState: state,
        DegradationCost: DegradationCost(
            value_kwh=degradation_cost_per_kwh(config_battery, default_battery_state(soc)),
        ),
        BaseLoadProfile: BaseLoadProfile(
            slots=tuple(
                BaseLoadSlot(hour=h, baseload_kw=0.3, sample_count=0, is_fallback=True)
                for h in range(24)
            ),
            fallback_kw=0.3, overall_p10_kw=0.3, overall_median_kw=0.3,
            confidence=None, sample_count=0, distinct_days=0, computed_at=_PLAN_NOW,
        ),
        GenerationSeries: generation,
        type(policy): policy,
    }
    config = SimpleNamespace(
        local_tz=UTC, battery=config_battery, latitude=latitude, longitude=longitude,
    )
    ctx = NodeContext(primary=primary, secondary={}, config=config, now=_PLAN_NOW)
    return asyncio.run(ScheduleNode()._compute(ctx))


def test_plan_charges_from_the_grid_faster_than_3_kw_without_a_bms_limit() -> None:
    """Control: the fixture really wants more than 3 kW of grid charge per slot."""
    from custom_components.sun_sale.contract.models import SchedulePolicy

    schedule = _plan_with_policy(SchedulePolicy(), soc=0.2)
    charged = [s.power_kw for s in schedule.slots if s.mode == StorageMode.GridCharge]
    assert charged and max(charged) > 3.0 + 1e-6


def test_plan_never_grid_charges_above_the_bms_charge_limit() -> None:
    from custom_components.sun_sale.contract.models import SchedulePolicy

    limit_kw = 3.0
    schedule = _plan_with_policy(SchedulePolicy(max_battery_charge_kw=limit_kw), soc=0.2)
    slot_hours = 1.0
    charged = [s for s in schedule.slots if s.mode == StorageMode.GridCharge]
    assert charged, "the cheap night should still buy something at 3 kW"
    assert all(s.power_kw <= limit_kw * slot_hours + 1e-6 for s in charged)


def test_plan_has_no_battery_discharge_while_the_bms_reports_zero_discharge() -> None:
    from custom_components.sun_sale.contract.models import SchedulePolicy

    start_soc = 0.9
    control = _plan_with_policy(SchedulePolicy(), soc=start_soc)
    assert any(s.mode == StorageMode.Discharge for s in control.slots), "fixture control"

    schedule = _plan_with_policy(SchedulePolicy(max_battery_discharge_kw=0.0), soc=start_soc)
    assert all(s.mode != StorageMode.Discharge for s in schedule.slots)
    soc_before = start_soc
    for slot in schedule.slots:
        assert slot.expected_soc_after >= soc_before - 1e-9, (
            f"battery discharged in the slot at {slot.start}"
        )
        soc_before = slot.expected_soc_after


def test_plan_has_no_battery_charge_while_the_bms_reports_zero_charge() -> None:
    from custom_components.sun_sale.contract.models import SchedulePolicy

    schedule = _plan_with_policy(SchedulePolicy(max_battery_charge_kw=0.0), soc=0.2)
    soc_before = 0.2
    for slot in schedule.slots:
        assert slot.expected_soc_after <= soc_before + 1e-9
        soc_before = slot.expected_soc_after


# --- Whether the driver can power off reaches the planner -------------------- #


def _capability_with_power_off(available):
    from custom_components.sun_sale.contract.models import InverterCapability

    return InverterCapability(
        max_battery_charge_kw=None, max_battery_discharge_kw=None, max_export_kw=None,
        max_grid_discharge_kw=None, resolved_at=NOW, power_off_available=available,
    )


def test_planner_knobs_carry_whether_the_driver_can_power_off() -> None:
    driver = MagicMock()
    driver.capability = MagicMock(return_value=_capability_with_power_off(True))
    assert _KnobCoordinator(driver, 15.0, 20_000).read_schedule_knobs().power_off_available is True


def test_planner_knobs_say_no_power_off_when_the_driver_reports_none_or_fails() -> None:
    driver = MagicMock()
    driver.capability = MagicMock(return_value=_capability_with_power_off(False))
    assert _KnobCoordinator(driver, 15.0, 20_000).read_schedule_knobs().power_off_available is False

    broken = MagicMock()
    broken.capability = MagicMock(side_effect=RuntimeError("modbus down"))
    assert _KnobCoordinator(broken, 15.0, 20_000).read_schedule_knobs().power_off_available is False


_LAT, _LON = 54.7, 25.3  # on 2024-01-15 the sun is up 06:10-14:20 UTC


def _standby_hours(schedule) -> list[int]:
    return [s.start.hour for s in schedule.slots if s.mode == StorageMode.StandBy]


def test_the_scheduler_plans_standby_only_at_night_and_only_with_a_power_off_and_a_location() -> None:
    from custom_components.sun_sale.contract.models import SchedulePolicy

    night = set(range(0, 6)) | set(range(15, 24))
    capable = _plan_with_policy(
        SchedulePolicy(use_standby=True, power_off_available=True), soc=0.1,
        latitude=_LAT, longitude=_LON,
    )
    no_power_off = _plan_with_policy(
        SchedulePolicy(use_standby=True), soc=0.1, latitude=_LAT, longitude=_LON,
    )
    no_location = _plan_with_policy(
        SchedulePolicy(use_standby=True, power_off_available=True), soc=0.1,
    )

    assert _standby_hours(capable) and set(_standby_hours(capable)) <= night
    assert _standby_hours(no_power_off) == []
    assert _standby_hours(no_location) == []
