"""Tests for SolisDriver — the extracted Solis control surface / decoder."""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.sun_sale.contract.models import UNKNOWN_LIMIT, InverterPlatform, StorageMode
from custom_components.sun_sale.outbound.driver import (
    InverterControlDriver,
    InverterDriver,
)
from custom_components.sun_sale.outbound.driver_factory import make_inverter_driver
from custom_components.sun_sale.outbound.entity_control import InverterContext
from custom_components.sun_sale.outbound.inverter import RC_ADJUSTMENT_AC_PORT_VALUE
from custom_components.sun_sale.outbound.solis_driver import (
    _RC_KEEPALIVE_INTERVAL,
    SolisDriver,
)
from tests.conftest import default_battery_config


def _inverter() -> MagicMock:
    """Return a mock inverter whose readbacks all default to None."""
    inv = MagicMock()
    inv.apply_mode = AsyncMock()
    inv.refresh_rc = AsyncMock()
    # No power-off control by default; tests of StandBy's power-off wire it.
    inv.has_power_control = MagicMock(return_value=False)
    inv.get_power_state = MagicMock(return_value=None)
    inv.restore_power = AsyncMock(return_value=True)
    for getter in (
        "get_storage_control_word", "get_charge_current_a",
        "get_discharge_current_a", "get_backflow_power_w",
        "get_rc_setpoint_w", "get_rc_adjustment_value",
    ):
        setattr(inv, getter, MagicMock(return_value=None))
    inv.is_rc_engaged = MagicMock(return_value=None)
    inv.get_battery_charge_limit_a = MagicMock(return_value=None)
    inv.get_battery_discharge_limit_a = MagicMock(return_value=None)
    # No advertised bounds: ``effective_spec`` must leave the composed spec
    # untouched. A bare MagicMock here would turn every reduced target into a
    # stray mock — including ``rc_setpoint_w``, making even a passive mode
    # look RC-backed.
    inv.limit_for = MagicMock(return_value=UNKNOWN_LIMIT)
    return inv


def _driver(inv: MagicMock | None = None) -> SolisDriver:
    return SolisDriver(inv or _inverter(), default_battery_config(), 10_000, 10_000)


def test_conforms_to_control_driver_protocol():
    assert isinstance(_driver(), InverterControlDriver)


def test_base_driver_interface_is_platform_neutral():
    # A new platform must satisfy InverterDriver with ONLY the neutral surface —
    # no Solis register readbacks. Guards against re-leaking the protocol.
    class _MinimalNeutralDriver:
        async def apply_mode(self, mode, spec, force=False): ...
        async def hold(self, mode, spec): ...
        async def wake(self, fresh: bool = False) -> bool: return True
        def shutdown(self) -> None: ...
        def get_grid_power(self) -> float: return 0.0
        def grid_available(self) -> bool | None: return None
        def grid_status_entities(self) -> tuple[str, ...]: return ()

    assert isinstance(_MinimalNeutralDriver(), InverterDriver)
    for solis_only in (
        "get_charge_current_a", "get_discharge_current_a", "get_rc_setpoint_w",
        "get_backflow_power_w", "get_rc_adjustment_value", "is_rc_engaged",
        "get_storage_control_word",
    ):
        assert not hasattr(InverterDriver, solis_only), (
            f"{solis_only} leaked back onto the platform-neutral InverterDriver"
        )


def test_factory_returns_control_driver_for_solis():
    inv = _inverter()
    context = InverterContext(
        hass=MagicMock(), entity_ids={}, get_grid_power=inv.get_grid_power,
    )
    d = make_inverter_driver(
        inv, context, InverterPlatform.SOLIS, default_battery_config(), 10_000, 10_000,
    )
    assert isinstance(d, InverterControlDriver)


def test_spec_table_built_for_dispatchable_modes():
    d = _driver()
    for mode in (StorageMode.SelfUse, StorageMode.GridCharge, StorageMode.Discharge):
        assert d.spec_for(mode) is not None
    assert d.spec_for(StorageMode.UNKNOWN) is None


def test_control_surface_no_command_yields_no_target_rows():
    rows = {r.name: r for r in _driver().control_surface(None)}
    assert rows["reg_43110"].desired is None
    assert rows["reg_43110"].match is None          # no target → neutral
    assert "rc_enable" not in rows                   # RC row only for RC modes


def test_control_surface_pairs_target_with_observed_on_match():
    inv = _inverter()
    d = _driver(inv)
    spec = d.spec_for(StorageMode.GridCharge)
    inv.get_storage_control_word = MagicMock(return_value=spec.reg_43110_value)
    inv.get_charge_current_a = MagicMock(return_value=spec.charge_a)
    inv.get_discharge_current_a = MagicMock(return_value=spec.discharge_a)
    inv.get_backflow_power_w = MagicMock(return_value=spec.export_limit_w)
    inv.get_rc_setpoint_w = MagicMock(return_value=spec.rc_setpoint_w)
    inv.get_rc_adjustment_value = MagicMock(return_value=RC_ADJUSTMENT_AC_PORT_VALUE)
    rows = {r.name: r for r in d.control_surface(StorageMode.GridCharge)}
    assert rows["reg_43110"].desired == spec.reg_43110_value
    assert rows["reg_43110"].match is True
    assert rows["rc_enable"].match is True


def test_decode_observed_delegates_to_readbacks():
    inv = _inverter()
    d = _driver(inv)
    spec = d.spec_for(StorageMode.GridCharge)
    inv.get_storage_control_word = MagicMock(return_value=spec.reg_43110_value)
    inv.get_charge_current_a = MagicMock(return_value=spec.charge_a)
    inv.get_discharge_current_a = MagicMock(return_value=spec.discharge_a)
    inv.get_backflow_power_w = MagicMock(return_value=spec.export_limit_w)
    inv.get_rc_setpoint_w = MagicMock(return_value=spec.rc_setpoint_w)
    inv.is_rc_engaged = MagicMock(return_value=True)
    assert d.decode_observed() is StorageMode.GridCharge
    # Unreadable bitmask decodes to UNKNOWN.
    inv.get_storage_control_word = MagicMock(return_value=None)
    assert d.decode_observed() is StorageMode.UNKNOWN


# ---------------------------------------------------------------------------
# Driver-owned RC liveness
#
# The keep-alive lives here, not in the control module: the ~5-min RC expiry is
# a Solis property, and the neutral driver protocol says only "still holding".
# ---------------------------------------------------------------------------


class _TrackedInterval:
    """Captures ``async_track_time_interval`` so a beat can be fired by hand."""

    def __init__(self) -> None:
        self.calls: list[tuple[timedelta, object]] = []
        self.cancels: int = 0

    def __call__(self, _hass, action, interval, *args, **kwargs):
        self.calls.append((interval, action))

        def _cancel() -> None:
            self.cancels += 1

        return _cancel

    @property
    def interval(self) -> timedelta:
        return self.calls[-1][0]

    @property
    def action(self):
        return self.calls[-1][1]


@pytest.fixture
def track_interval(monkeypatch):
    """Patch ``async_track_time_interval`` where the Heartbeat imports it."""
    tracked = _TrackedInterval()
    monkeypatch.setattr(
        "custom_components.sun_sale.outbound.heartbeat.async_track_time_interval",
        tracked,
    )
    return tracked


def _driver_with_hass(inv: MagicMock) -> SolisDriver:
    """Build a driver with a hass handle so its heartbeat actually arms."""
    return SolisDriver(
        inv, default_battery_config(), 10_000, 10_000, hass=MagicMock(),
    )


@pytest.mark.asyncio
async def test_rc_mode_arms_heartbeat_and_beat_re_arms(track_interval) -> None:
    inv = _inverter()
    drv = _driver_with_hass(inv)
    spec = drv.spec_for(StorageMode.Discharge)
    await drv.apply_mode(StorageMode.Discharge, spec)
    assert track_interval.interval == _RC_KEEPALIVE_INTERVAL
    assert inv.refresh_rc.await_count == 0  # the apply wrote a full RC window
    await track_interval.action(None)
    assert inv.refresh_rc.await_count == 1
    assert inv.refresh_rc.await_args.args[0] == spec


@pytest.mark.asyncio
async def test_passive_mode_stops_the_heartbeat(track_interval) -> None:
    """Applying a non-RC mode releases the function, so no beat may re-arm it."""
    inv = _inverter()
    drv = _driver_with_hass(inv)
    await drv.apply_mode(StorageMode.Discharge, drv.spec_for(StorageMode.Discharge))
    stale_beat = track_interval.action
    await drv.apply_mode(StorageMode.SelfUse, drv.spec_for(StorageMode.SelfUse))
    assert track_interval.cancels == 1
    # Even a beat queued behind the mode change re-arms nothing: the driver
    # re-reads what it is actually holding.
    await stale_beat(None)
    assert inv.refresh_rc.await_count == 0


@pytest.mark.asyncio
async def test_shutdown_stops_the_heartbeat(track_interval) -> None:
    inv = _inverter()
    drv = _driver_with_hass(inv)
    await drv.apply_mode(StorageMode.Discharge, drv.spec_for(StorageMode.Discharge))
    drv.shutdown()
    assert track_interval.cancels == 1


@pytest.mark.asyncio
async def test_hold_re_asserts_rc_regardless_of_anything(track_interval) -> None:
    """``hold`` is unconditional — the module states intent, the driver acts.

    Nothing about the control module's verify verdict reaches here, which is the
    point: gating the deadman on a confirmation verdict about unrelated
    registers is what let a commanded Discharge expire while every register
    still read "engaged".
    """
    inv = _inverter()
    drv = _driver_with_hass(inv)
    spec = drv.spec_for(StorageMode.Discharge)
    await drv.hold(StorageMode.Discharge, spec)
    assert inv.refresh_rc.await_count == 1


@pytest.mark.asyncio
async def test_beat_survives_a_failing_re_arm(track_interval) -> None:
    """One failed beat must not kill the timer — the next one still fires."""
    inv = _inverter()
    inv.refresh_rc = AsyncMock(side_effect=RuntimeError("modbus down"))
    drv = _driver_with_hass(inv)
    await drv.apply_mode(StorageMode.Discharge, drv.spec_for(StorageMode.Discharge))
    await track_interval.action(None)  # must not raise
    assert inv.refresh_rc.await_count == 1
    await track_interval.action(None)
    assert inv.refresh_rc.await_count == 2


@pytest.mark.asyncio
async def test_no_hass_degrades_to_hold_only() -> None:
    """Without a hass handle the timer never arms, but ``hold`` still works."""
    inv = _inverter()
    drv = _driver(inv)  # hass=None
    spec = drv.spec_for(StorageMode.Discharge)
    await drv.apply_mode(StorageMode.Discharge, spec)
    await drv.hold(StorageMode.Discharge, spec)
    assert inv.refresh_rc.await_count == 1


def test_grid_status_is_the_controllers():
    inv = _inverter()
    inv.get_grid_available = MagicMock(return_value=False)
    inv.grid_status_entities = MagicMock(return_value=("sensor.solis_grid_fault_status_bits",))
    drv = _driver(inv)
    assert drv.grid_available() is False
    assert drv.grid_status_entities() == ("sensor.solis_grid_fault_status_bits",)


def test_telemetry_only_platform_reports_no_grid_status():
    # Generic / SolarEdge / Fronius / SMA / Kostal resolve to this wrapper over a
    # controller with no grid-fault role: unknown, never an outage.
    from custom_components.sun_sale.outbound.inverter import InverterController

    for platform in (
        InverterPlatform.GENERIC, InverterPlatform.SOLAREDGE, InverterPlatform.FRONIUS,
        InverterPlatform.SMA, InverterPlatform.KOSTAL,
    ):
        controller = InverterController(MagicMock(), platform, {"battery_soc": "sensor.soc"})
        context = InverterContext(hass=MagicMock(), entity_ids={}, get_grid_power=lambda: 0.0)
        drv = make_inverter_driver(
            controller, context, platform, default_battery_config(), 6000, 10000,
        )
        assert drv.grid_available() is None, platform
        assert drv.grid_status_entities() == (), platform


# --- Power-off control: StandBy powers the inverter down ------------------- #

# The Solis driver over a real controller, so the order of the service calls the
# inverter integration receives is what is asserted.
from datetime import UTC, datetime  # noqa: E402

from tests.test_inverter_solis import (  # noqa: E402
    POWER_ENTITY_IDS,
    POWER_SWITCH,
    SOLIS_ENTITY_IDS,
    _call_targets,
    _State,
    make_battery_config,
    make_controller,
)

_NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


class _Clock:
    """A settable controller clock."""

    def __init__(self) -> None:
        self.now = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


def _stack(power: str | None, clock: _Clock | None = None, **extra: _State):
    """Return (driver, hass) over a real controller with the power roles mapped."""
    states = {POWER_ENTITY_IDS["storage_control_readback"]: _State("64"), **extra}
    if power is not None:
        states[POWER_ENTITY_IDS["power_state"]] = _State(
            power, last_reported=datetime(2099, 1, 1, tzinfo=UTC),
        )
    controller, hass = make_controller(
        state_map=states, entity_ids=POWER_ENTITY_IDS,
        battery_config=make_battery_config(), clock=clock,
    )
    return SolisDriver(controller, make_battery_config(), 10_000, 10_000), hass


def _mock_power(state: int | None, mapped: bool = True) -> tuple[SolisDriver, MagicMock]:
    """Return a driver over a mock inverter whose power readback is ``state``."""
    inv = _inverter()
    inv.has_power_control = MagicMock(return_value=mapped)
    inv.get_power_state = MagicMock(return_value=state)
    return _driver(inv), inv


@pytest.mark.asyncio
async def test_wake_is_true_once_the_inverter_is_on_or_commanded_on():
    drv, inv = _mock_power(222)
    assert await drv.wake() is True
    inv.restore_power.assert_awaited_once()


@pytest.mark.asyncio
async def test_wake_is_false_when_the_power_state_is_unknown():
    drv, inv = _mock_power(None)
    inv.restore_power = AsyncMock(return_value=None)
    assert await drv.wake() is False


@pytest.mark.asyncio
async def test_wake_never_touches_the_power_switch_on_an_unknown_state():
    drv, hass = _stack("unavailable")
    assert await drv.wake() is False
    assert not [c for c in _call_targets(hass) if c[1] == POWER_SWITCH]


@pytest.mark.asyncio
async def test_wake_boots_an_inverter_sunsale_powered_down():
    drv, hass = _stack("190")
    await drv.apply_mode(StorageMode.StandBy, drv.effective_spec(StorageMode.StandBy))
    hass._states[POWER_ENTITY_IDS["power_state"]] = _State(
        "222", last_reported=datetime(2099, 1, 1, tzinfo=UTC),
    )
    hass.services.async_call.reset_mock()
    assert await drv.wake() is True
    assert _call_targets(hass) == [("turn_on", POWER_SWITCH)]


@pytest.mark.asyncio
async def test_wake_leaves_an_inverter_somebody_else_powered_down_alone():
    drv, hass = _stack("222")
    assert await drv.wake() is True
    assert _call_targets(hass) == []


@pytest.mark.asyncio
async def test_wake_with_adopt_boots_an_inverter_somebody_else_powered_down():
    drv, hass = _stack("222")
    assert await drv.wake(adopt=True) is True
    assert _call_targets(hass) == [("turn_on", POWER_SWITCH)]


@pytest.mark.parametrize(("mode", "desired"), [
    (StorageMode.StandBy, 222),
    (StorageMode.SelfUse, 190),
    (StorageMode.Discharge, 190),
    (StorageMode.GridCharge, 190),
])
def test_power_row_targets_222_for_standby_and_190_otherwise(mode, desired):
    drv, _ = _mock_power(190)
    row = {r.name: r for r in drv.control_surface(mode)}["power_state"]
    assert row.desired == desired
    assert row.observed == 190
    assert row.status == ("match" if desired == 190 else "mismatch")


def test_power_row_without_a_command_is_observed_only():
    drv, _ = _mock_power(222)
    row = {r.name: r for r in drv.control_surface(None)}["power_state"]
    assert (row.desired, row.observed, row.status) == (None, 222, "no_target")


def test_power_row_is_unknown_not_mismatch_when_the_readback_is_missing():
    drv, _ = _mock_power(None)
    row = {r.name: r for r in drv.control_surface(StorageMode.SelfUse)}["power_state"]
    assert row.status == "unknown"


def test_there_is_no_power_row_when_the_role_is_unmapped():
    drv, _ = _mock_power(None, mapped=False)
    assert "power_state" not in {r.name for r in drv.control_surface(StorageMode.StandBy)}


def test_a_powered_down_inverter_decodes_to_standby_whatever_the_registers_say():
    drv, inv = _mock_power(222)
    inv.get_storage_control_word = MagicMock(return_value=1)
    inv.get_discharge_current_a = MagicMock(return_value=100.0)
    inv.get_backflow_power_w = MagicMock(return_value=10_000)
    assert drv.decode_observed() is StorageMode.StandBy
    assert drv.observe(_NOW).mode is StorageMode.StandBy


def test_a_running_inverter_decodes_from_its_registers():
    drv, inv = _mock_power(190)
    inv.get_storage_control_word = MagicMock(return_value=1)
    inv.get_discharge_current_a = MagicMock(return_value=100.0)
    inv.get_backflow_power_w = MagicMock(return_value=10_000)
    assert drv.decode_observed() is StorageMode.SelfUse


@pytest.mark.asyncio
async def test_standby_after_discharge_on_the_rc_path_holds_then_powers_off():
    drv, hass = _stack("190")
    await drv.apply_mode(StorageMode.Discharge, drv.spec_for(StorageMode.Discharge))
    before = len(hass.services.async_call.call_args_list)

    await drv.apply_mode(StorageMode.StandBy, drv.spec_for(StorageMode.StandBy))

    calls = hass.services.async_call.call_args_list[before:]
    assert not [c for c in calls if c.args[0] == "solis_modbus"]  # no dispatch stop on RC
    targets = [(c.args[1], c.args[2]["entity_id"]) for c in calls]
    assert targets[-1] == ("turn_off", POWER_SWITCH)
    writes = {
        c.args[2]["entity_id"]: c.args[2]["value"]
        for c in calls if c.args[0] == "number"
    }
    assert writes[SOLIS_ENTITY_IDS["battery_max_discharge_current"]] == 0.0
    assert writes[SOLIS_ENTITY_IDS["backflow_power"]] == 0.0


@pytest.mark.asyncio
async def test_a_manual_standby_override_powers_off_at_high_soc_with_solar():
    # The operator's stand_by powers the inverter down at any SoC or sun: the
    # driver does not gate it (that is the planner's job, not the override's).
    drv, hass = _stack(
        "190",
        **{
            POWER_ENTITY_IDS["battery_soc"]: _State("80"),
            "sensor.solis_pv_power": _State("3000"),
        },
    )
    await drv.apply_mode(StorageMode.StandBy, drv.spec_for(StorageMode.StandBy))
    assert _call_targets(hass)[-1] == ("turn_off", POWER_SWITCH)


# --- power-off availability (what the planner may offer StandBy on) -------- #


def test_power_off_is_available_with_both_power_roles_mapped():
    drv, _ = _stack("190")
    cap = drv.capability(_NOW)
    assert cap.power_off_available is True
    assert "power_state" not in cap.degraded


def test_power_off_is_not_available_and_degraded_when_the_roles_are_unmapped():
    controller, _ = make_controller()  # no power roles: a manually mapped Solis
    drv = SolisDriver(controller, make_battery_config(), 10_000, 10_000)
    cap = drv.capability(_NOW)
    assert cap.power_off_available is False
    assert "power_state" in cap.degraded


@pytest.mark.parametrize("missing", ["power_state_switch", "power_state"])
def test_power_off_is_not_available_with_either_power_role_missing(missing):
    entity_ids = {k: v for k, v in POWER_ENTITY_IDS.items() if k != missing}
    controller, _ = make_controller(
        state_map={POWER_ENTITY_IDS["power_state"]: _State("190")}, entity_ids=entity_ids,
    )
    drv = SolisDriver(controller, make_battery_config(), 10_000, 10_000)
    cap = drv.capability(_NOW)
    assert cap.power_off_available is False
    assert "power_state" in cap.degraded


@pytest.mark.asyncio
async def test_wake_writes_nothing_on_a_power_state_reported_before_the_start():
    # A 222 restored from before sunSale started is not evidence about now.
    drv, hass = _stack("190")
    hass._states[POWER_ENTITY_IDS["power_state"]] = _State(
        "222", last_reported=datetime(2020, 1, 1, tzinfo=UTC),
    )

    assert await drv.wake(fresh=True) is False
    assert await drv.wake(fresh=True) is False  # still pending on the next call
    assert not [c for c in _call_targets(hass) if c[1] == POWER_SWITCH]


async def _stack_after_own_standby_then_selfuse(clock: _Clock):
    """Own StandBy, then SelfUse whose power-on the inverter drops (readback stays 222)."""
    drv, hass = _stack("190", clock=clock)
    await drv.apply_mode(StorageMode.StandBy, drv.effective_spec(StorageMode.StandBy))
    hass._states[POWER_ENTITY_IDS["power_state"]] = _State("222")
    await drv.apply_mode(StorageMode.SelfUse, drv.effective_spec(StorageMode.SelfUse), force=True)
    hass.services.async_call.reset_mock()
    return drv, hass


@pytest.mark.asyncio
async def test_hold_resends_a_dropped_power_on_of_its_own_until_the_inverter_reads_on():
    clock = _Clock()
    drv, hass = await _stack_after_own_standby_then_selfuse(clock)
    spec = drv.effective_spec(StorageMode.SelfUse)

    clock.now += timedelta(minutes=5)
    await drv.hold(StorageMode.SelfUse, spec)
    clock.now += timedelta(minutes=5)
    await drv.hold(StorageMode.SelfUse, spec)
    assert _call_targets(hass).count(("turn_on", POWER_SWITCH)) == 2

    hass._states[POWER_ENTITY_IDS["power_state"]] = _State("190")
    hass.services.async_call.reset_mock()
    await drv.hold(StorageMode.SelfUse, spec)
    await drv.hold(StorageMode.SelfUse, spec)
    assert ("turn_on", POWER_SWITCH) not in _call_targets(hass)


@pytest.mark.asyncio
async def test_hold_does_not_power_on_an_inverter_somebody_else_powered_off():
    drv, hass = _stack("222")
    await drv.hold(StorageMode.SelfUse, drv.effective_spec(StorageMode.SelfUse))
    assert ("turn_on", POWER_SWITCH) not in _call_targets(hass)


@pytest.mark.asyncio
async def test_hold_of_standby_never_powers_on():
    clock = _Clock()
    drv, hass = await _stack_after_own_standby_then_selfuse(clock)
    clock.now += timedelta(minutes=5)
    await drv.hold(StorageMode.StandBy, drv.effective_spec(StorageMode.StandBy))
    assert ("turn_on", POWER_SWITCH) not in _call_targets(hass)


@pytest.mark.asyncio
async def test_hold_does_not_repeat_a_power_on_the_readback_has_not_caught_up_with_yet():
    clock = _Clock()
    drv, hass = _stack("190", clock=clock)
    await drv.apply_mode(StorageMode.StandBy, drv.effective_spec(StorageMode.StandBy))
    hass._states[POWER_ENTITY_IDS["power_state"]] = _State("222")
    await drv.apply_mode(StorageMode.SelfUse, drv.effective_spec(StorageMode.SelfUse), force=True)
    hass.services.async_call.reset_mock()

    clock.now += timedelta(seconds=5)
    await drv.hold(StorageMode.SelfUse, drv.effective_spec(StorageMode.SelfUse))

    assert ("turn_on", POWER_SWITCH) not in _call_targets(hass)
