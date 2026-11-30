"""Tests for the entity-driven inverter drivers (Huawei/SolaX/Sungrow/GoodWe/Deye).

These platforms are untested against hardware, so the tests pin the *contract*:
protocol conformance, full dispatchable-mode coverage, idempotent + forced
writes through the shared actuator, the platform-neutral control surface the
verify loop relies on, and observed-mode decoding. The exact option strings /
role names are deliberately not asserted beyond what the drivers themselves
declare (hardware would be needed to validate those).
"""
from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.sun_sale.contract.models import (
    DISPATCHABLE_MODES,
    StorageMode,
)
from custom_components.sun_sale.outbound.deye_driver import make_deye_driver
from custom_components.sun_sale.outbound.driver import InverterControlDriver
from custom_components.sun_sale.outbound.entity_control import (
    EntityActuator,
    EntityControlDriver,
    EntityWrite,
    InverterContext,
)
from custom_components.sun_sale.outbound.goodwe_driver import make_goodwe_driver
from custom_components.sun_sale.outbound.huawei_driver import make_huawei_driver
from custom_components.sun_sale.outbound.solax_driver import make_solax_driver
from custom_components.sun_sale.outbound.sungrow_driver import make_sungrow_driver
from tests.conftest import default_battery_config

# --- Fakes ------------------------------------------------------------------ #


class _State:
    """Minimal HA state stub."""

    def __init__(self, value: str) -> None:
        self.state = value
        self.attributes: dict = {}


class _Hass:
    """Hass stub with per-entity state lookup + AsyncMock service tracking."""

    def __init__(self) -> None:
        self._states: dict[str, _State] = {}
        self.services = MagicMock()
        self.services.async_call = AsyncMock()
        self.states = MagicMock()
        self.states.get = self._states.get

    def set_state(self, entity_id: str, value: str) -> None:
        self._states[entity_id] = _State(value)


def _fake_context(hass: _Hass, entity_ids: dict[str, str]) -> InverterContext:
    """Return an InverterContext over the stub hass + entity map (grid power = 1.5 kW)."""
    return InverterContext(
        hass=hass,
        entity_ids=entity_ids,
        get_grid_power=MagicMock(return_value=1.5),
    )


# Every driver's full role surface, mapped to dummy entity ids so the actuator
# resolves and writes rather than skipping. Roles are the union the plans touch;
# unused-per-driver roles are harmless.
_ROLES = {
    "work_mode_select": "select.x_work_mode",
    "use_mode_select": "select.x_use_mode",
    "manual_mode_select": "select.x_manual_mode",
    "ems_mode_select": "select.x_ems_mode",
    "forced_cmd_select": "select.x_forced_cmd",
    "operation_mode_select": "select.x_operation_mode",
    "charge_from_grid_switch": "switch.x_charge_from_grid",
    "grid_charge_switch": "switch.x_grid_charge",
    "max_feed_grid_power": "number.x_max_feed",
    "export_limit": "number.x_export_limit",
    "export_power": "number.x_export_power",
    "forced_power": "number.x_forced_power",
    "eco_power": "number.x_eco_power",
    "max_sell_power": "number.x_max_sell",
    "battery_device": "device-123",
    "off_grid_status": "sensor.x_off_grid_status",
    "grid_status": "sensor.x_grid_status",
    "run_mode": "sensor.x_run_mode",
    "grid_mode": "sensor.x_grid_mode",
    "inverter_state": "sensor.x_inverter_state",
    "grid_connected": "binary_sensor.x_grid",
}

_FACTORIES = {
    "huawei": make_huawei_driver,
    "solax": make_solax_driver,
    "sungrow": make_sungrow_driver,
    "goodwe": make_goodwe_driver,
    "deye": make_deye_driver,
}


def _driver(name: str) -> tuple[EntityControlDriver, _Hass]:
    hass = _Hass()
    ctx = _fake_context(hass, dict(_ROLES))
    drv = _FACTORIES[name](ctx, default_battery_config(), 6000, 10000)
    return drv, hass


@pytest.mark.parametrize("name", list(_FACTORIES))
def test_conforms_to_control_driver_protocol(name: str) -> None:
    drv, _ = _driver(name)
    assert isinstance(drv, InverterControlDriver)


@pytest.mark.parametrize("name", list(_FACTORIES))
def test_capability_exposes_no_live_battery_limit(name: str) -> None:
    """No entity platform maps a BMS limit: the planner stays on configured power."""
    drv, _ = _driver(name)
    cap = drv.capability(datetime(2026, 11, 28, 12, 0, tzinfo=UTC))
    assert cap.battery_charge_limit_kw is None
    assert cap.battery_discharge_limit_kw is None


@pytest.mark.parametrize("name", list(_FACTORIES))
def test_covers_every_dispatchable_mode(name: str) -> None:
    drv, _ = _driver(name)
    for mode in DISPATCHABLE_MODES:
        assert drv.spec_for(mode) is not None, f"{name} missing plan for {mode}"


@pytest.mark.parametrize("name", list(_FACTORIES))
def test_grid_power_passthrough(name: str) -> None:
    drv, _ = _driver(name)
    assert drv.get_grid_power() == 1.5


_PERSISTENT_MODES = [
    m for m in DISPATCHABLE_MODES
    if m not in (StorageMode.GridCharge, StorageMode.Discharge)
]


@pytest.mark.parametrize("name", list(_FACTORIES))
@pytest.mark.asyncio
async def test_persistent_modes_hold_without_re_issuing(name: str) -> None:
    # SelfUse / FeedIn / NoExport / StandBy hold in non-volatile config on every
    # platform — holding one must cost nothing on the wire.
    drv, hass = _driver(name)
    for mode in _PERSISTENT_MODES:
        spec = drv.spec_for(mode)
        assert spec is not None
        assert spec.keepalive is False
        await drv.hold(mode, spec)
    assert hass.services.async_call.await_count == 0


@pytest.mark.parametrize("mode", [StorageMode.GridCharge, StorageMode.Discharge])
def test_huawei_forced_modes_are_flagged_keepalive(mode: StorageMode) -> None:
    # Huawei's forcible_charge/discharge are timed commands that lapse — the
    # plan must be flagged so the driver re-arms it on hold and on its beat.
    drv, _ = _driver("huawei")
    spec = drv.spec_for(mode)
    assert spec is not None
    assert spec.keepalive is True


@pytest.mark.asyncio
async def test_huawei_hold_reissues_forcible_service() -> None:
    # Holding a timed mode re-issues the forcible service (the volatile command
    # being re-armed) — the cycle-boundary half of the driver's liveness.
    drv, hass = _driver("huawei")
    spec = drv.spec_for(StorageMode.GridCharge)
    assert spec is not None
    await drv.hold(StorageMode.GridCharge, spec)
    calls = [c.args for c in hass.services.async_call.await_args_list]
    assert any(
        domain == "huawei_solar" and service == "forcible_charge"
        for domain, service, *_ in calls
    )


@pytest.mark.parametrize("name", list(_FACTORIES))
@pytest.mark.asyncio
async def test_apply_mode_issues_writes(name: str) -> None:
    drv, hass = _driver(name)
    spec = drv.spec_for(StorageMode.GridCharge)
    assert spec is not None
    await drv.apply_mode(StorageMode.GridCharge, spec, force=True)
    # At least one service call was issued for a force-charge realisation.
    assert hass.services.async_call.await_count >= 1


@pytest.mark.parametrize("name", list(_FACTORIES))
@pytest.mark.asyncio
async def test_apply_mode_is_idempotent_when_readback_matches(name: str) -> None:
    drv, hass = _driver(name)
    spec = drv.spec_for(StorageMode.SelfUse)
    assert spec is not None
    # Pre-seed every targeted entity with its desired value so an unforced
    # apply should skip all writes.
    for write in spec.writes:
        if write.kind == "number":
            hass.set_state(_ROLES[write.role], str(float(write.value)))
        elif write.kind == "switch":
            hass.set_state(_ROLES[write.role], "on" if write.value else "off")
        else:
            hass.set_state(_ROLES[write.role], str(write.value))
    await drv.apply_mode(StorageMode.SelfUse, spec, force=False)
    assert hass.services.async_call.await_count == 0


@pytest.mark.parametrize("name", list(_FACTORIES))
def test_control_surface_matches_when_readback_equals_target(name: str) -> None:
    drv, hass = _driver(name)
    spec = drv.spec_for(StorageMode.SelfUse)
    assert spec is not None
    for write in spec.writes:
        if write.kind == "number":
            hass.set_state(_ROLES[write.role], str(float(write.value)))
        elif write.kind == "switch":
            hass.set_state(_ROLES[write.role], "on" if write.value else "off")
        else:
            hass.set_state(_ROLES[write.role], str(write.value))
    rows = drv.control_surface(StorageMode.SelfUse)
    assert rows and all(r.match for r in rows)


@pytest.mark.parametrize("name", list(_FACTORIES))
def test_control_surface_mismatch_when_unread(name: str) -> None:
    drv, _ = _driver(name)
    rows = drv.control_surface(StorageMode.SelfUse)
    # Nothing seeded → every number/select row is unread → not matching.
    assert rows and not all(r.match for r in rows)


@pytest.mark.parametrize("name", list(_FACTORIES))
def test_decode_observed_roundtrips_self_use(name: str) -> None:
    drv, hass = _driver(name)
    spec = drv.spec_for(StorageMode.SelfUse)
    assert spec is not None
    mode_write = spec.writes[0]  # the mode select is always written first
    hass.set_state(_ROLES[mode_write.role], str(mode_write.value))
    assert drv.decode_observed() == StorageMode.SelfUse


@pytest.mark.parametrize("name", list(_FACTORIES))
def test_observe_packs_decoded_mode(name: str) -> None:
    drv, hass = _driver(name)
    spec = drv.spec_for(StorageMode.SelfUse)
    assert spec is not None
    mode_write = spec.writes[0]
    hass.set_state(_ROLES[mode_write.role], str(mode_write.value))
    now = datetime(2026, 6, 27, 12, tzinfo=UTC)
    reading = drv.observe(now)
    assert reading.timestamp == now
    assert reading.mode == StorageMode.SelfUse
    assert reading.raw_state is None


@pytest.mark.parametrize("name", list(_FACTORIES))
def test_decode_unknown_when_unmapped(name: str) -> None:
    drv, _ = _driver(name)
    assert drv.decode_observed() == StorageMode.UNKNOWN


# Platforms whose forced modes live under an umbrella primary-mode value and are
# disambiguated by a secondary select (see each driver's _SUB_DECODE).
@pytest.mark.parametrize("name", ["solax", "sungrow"])
@pytest.mark.parametrize("mode", [StorageMode.GridCharge, StorageMode.Discharge])
def test_forced_sub_state_decode_roundtrips(name: str, mode: StorageMode) -> None:
    # Seed the live entities from the commanded plan's selects, then confirm the
    # secondary decode recovers the forced direction (not just UNKNOWN/base).
    drv, hass = _driver(name)
    spec = drv.spec_for(mode)
    assert spec is not None
    for write in spec.writes:
        if write.kind == "select":
            hass.set_state(_ROLES[write.role], str(write.value))
    assert drv.decode_observed() == mode


@pytest.mark.parametrize("name", ["solax", "sungrow"])
def test_sub_state_ignored_when_primary_mode_is_named(name: str) -> None:
    # A stale forced sub-select must NOT manufacture a forced mode while the
    # primary select reads a known (self-use) mode.
    drv, hass = _driver(name)
    self_use = drv.spec_for(StorageMode.SelfUse)
    grid_charge = drv.spec_for(StorageMode.GridCharge)
    assert self_use is not None and grid_charge is not None
    # Primary = self-use; sub-select left pointing at a forced-charge value.
    primary = self_use.writes[0]
    sub = next(w for w in grid_charge.writes if w.kind == "select" and w is not grid_charge.writes[0])
    hass.set_state(_ROLES[primary.role], str(primary.value))
    hass.set_state(_ROLES[sub.role], str(sub.value))
    assert drv.decode_observed() == StorageMode.SelfUse


# --- Actuator degradation --------------------------------------------------- #


@pytest.mark.asyncio
async def test_actuator_skips_unmapped_role() -> None:
    hass = _Hass()
    act = EntityActuator(hass, {})  # no roles mapped
    await act.apply_write(EntityWrite("missing", "number", 1.0, "x"), force=True)
    assert hass.services.async_call.await_count == 0


@pytest.mark.asyncio
async def test_apply_mode_degrades_on_empty_entity_map() -> None:
    hass = _Hass()
    ctx = _fake_context(hass, {})  # nothing resolved
    drv = make_huawei_driver(ctx, default_battery_config(), 6000, 10000)
    spec = drv.spec_for(StorageMode.Discharge)
    assert spec is not None
    await drv.apply_mode(StorageMode.Discharge, spec, force=True)
    # Every write + service is skipped (role unmapped) — no crash, no calls.
    assert hass.services.async_call.await_count == 0


def test_control_surface_observed_only_without_command() -> None:
    drv, hass = _driver("sungrow")
    rows = drv.control_surface(None)
    assert len(rows) == 1
    assert rows[0].desired is None
    assert rows[0].match is None


# --- Grid status ------------------------------------------------------------ #
#
# (driver, {role: state}, expected grid_available). States are the labels each
# brand's integration documents; an entity that is absent from the state machine
# is the same as one reading ``unavailable``.

_GRID_CASES = [
    ("huawei", {"off_grid_status": "On-grid"}, True),
    ("huawei", {"off_grid_status": "Off-grid"}, False),
    ("huawei", {"off_grid_status": "unavailable"}, None),
    ("huawei", {"off_grid_status": "unknown"}, None),
    ("huawei", {"off_grid_status": "something else"}, None),
    ("huawei", {}, None),
    ("solax", {"grid_status": "OnGrid"}, True),
    ("solax", {"grid_status": "OffGrid"}, False),
    ("solax", {"grid_status": "unavailable"}, None),
    # Grid Status is off by default and Gen2/3 have none: run_mode answers instead.
    ("solax", {"run_mode": "Normal Mode"}, True),
    ("solax", {"run_mode": "EPS Mode"}, False),
    ("solax", {"run_mode": "Off-Grid"}, False),
    ("solax", {"run_mode": "Off-Grid Waiting"}, False),
    ("solax", {"run_mode": "EPS Check Mode"}, False),
    # A run mode that does not name the grid says nothing about it.
    ("solax", {"run_mode": "Standby"}, None),
    ("solax", {"run_mode": "Fault"}, None),
    ("solax", {"run_mode": "unavailable"}, None),
    # Grid Status unreadable while on battery: run_mode still tells.
    ("solax", {"grid_status": "unavailable", "run_mode": "EPS Mode"}, False),
    # ... and so does a Grid Status state that names neither on- nor off-grid.
    ("solax", {"grid_status": "Fault", "run_mode": "EPS Mode"}, False),
    # Grid Status wins where it has a verdict.
    ("solax", {"grid_status": "OnGrid", "run_mode": "EPS Mode"}, True),
    ("goodwe", {"grid_mode": "Connected to grid"}, True),
    ("goodwe", {"grid_mode": "Not connected to grid"}, False),
    ("goodwe", {"grid_mode": "Fault"}, None),
    ("goodwe", {"grid_mode": "unavailable"}, None),
    ("sungrow", {"inverter_state": "Running"}, True),
    ("sungrow", {"inverter_state": "Running (off-grid)"}, False),
    ("sungrow", {"inverter_state": "Off-grid Charge"}, False),
    ("sungrow", {"inverter_state": "Standby"}, None),
    ("sungrow", {"inverter_state": "Fault"}, None),
    ("sungrow", {"inverter_state": "unavailable"}, None),
    ("deye", {"grid_connected": "on"}, True),
    ("deye", {"grid_connected": "off"}, False),
    ("deye", {"grid_connected": "unavailable"}, None),
    ("deye", {"grid_connected": "unknown"}, None),
]


@pytest.mark.parametrize(("name", "states", "expected"), _GRID_CASES)
def test_grid_available_reads_each_brands_status_labels(name, states, expected) -> None:
    drv, hass = _driver(name)
    for role, value in states.items():
        hass.set_state(_ROLES[role], value)
    assert drv.grid_available() is expected


@pytest.mark.parametrize("name", list(_FACTORIES))
def test_grid_available_is_unknown_when_the_role_is_unresolved(name: str) -> None:
    hass = _Hass()
    drv = _FACTORIES[name](_fake_context(hass, {}), default_battery_config(), 6000, 10000)
    assert drv.grid_available() is None
    assert drv.grid_status_entities() == ()


@pytest.mark.parametrize(("name", "role"), [
    ("huawei", "off_grid_status"), ("goodwe", "grid_mode"),
    ("sungrow", "inverter_state"), ("deye", "grid_connected"),
])
def test_grid_status_entities_name_the_mapped_entity(name: str, role: str) -> None:
    drv, _ = _driver(name)
    assert drv.grid_status_entities() == (_ROLES[role],)


def test_solax_grid_status_entities_fall_back_to_run_mode_when_grid_status_is_unmapped() -> None:
    hass = _Hass()
    ids = {"run_mode": _ROLES["run_mode"]}
    drv = make_solax_driver(_fake_context(hass, ids), default_battery_config(), 6000, 10000)
    assert drv.grid_status_entities() == (_ROLES["run_mode"],)


def test_solax_grid_status_entities_name_every_mapped_source_in_preference_order() -> None:
    # grid_status can go unknown in EPS while run_mode keeps answering, so both are followed.
    hass = _Hass()
    ids = {"grid_status": _ROLES["grid_status"], "run_mode": _ROLES["run_mode"]}
    drv = make_solax_driver(_fake_context(hass, ids), default_battery_config(), 6000, 10000)
    assert drv.grid_status_entities() == (_ROLES["grid_status"], _ROLES["run_mode"])


@pytest.mark.parametrize("name", list(_FACTORIES))
def test_a_driver_with_a_grid_status_reads_no_frequency_or_voltage(name: str) -> None:
    # A frequency of 0 or an unavailable sensor must never turn into "grid down":
    # the only thing that can say False is the brand's own status entity.
    drv, hass = _driver(name)
    hass.set_state("sensor.x_grid_frequency", "0")
    hass.set_state("sensor.x_grid_voltage", "0")
    assert drv.grid_available() is None


# --- StandBy: no entity platform powers the inverter down ------------------ #


@pytest.mark.asyncio
@pytest.mark.parametrize("name", list(_FACTORIES))
async def test_wake_is_true_and_calls_nothing(name: str) -> None:
    drv, hass = _driver(name)
    assert await drv.wake() is True
    assert await drv.wake(fresh=True, adopt=True) is True
    hass.services.async_call.assert_not_awaited()


@pytest.mark.parametrize("name", list(_FACTORIES))
def test_no_power_off_so_the_planner_never_offers_standby(name: str) -> None:
    drv, _ = _driver(name)
    cap = drv.capability(datetime(2026, 11, 29, 12, 0, tzinfo=UTC))
    assert cap.power_off_available is False


@pytest.mark.asyncio
@pytest.mark.parametrize("name", list(_FACTORIES))
async def test_the_manual_standby_override_still_has_its_plan_and_writes_it(name: str) -> None:
    drv, hass = _driver(name)
    plan = drv.spec_for(StorageMode.StandBy)
    assert plan is not None
    await drv.apply_mode(StorageMode.StandBy, plan, force=True)
    expected = len(plan.writes) + len(plan.services)
    assert hass.services.async_call.await_count == expected
