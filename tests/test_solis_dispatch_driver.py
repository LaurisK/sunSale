"""Tests for SolisDispatchDriver — forced modes via the Remote Dispatch block.

Two concerns are pinned here:

  * the **payload** sunSale sends (`solis_dispatch` / `solis_dispatch_stop`),
    field by field, so an accidental rename or a dropped failsafe is a test
    failure rather than a battery that quietly stops discharging; and
  * the **delegation boundary** — everything that is not a forced mode must
    reach the register driver unchanged, because that path is the one already
    validated against hardware.

The upstream half of the contract (that ``solis_modbus`` still accepts these
service names and fields) is guarded separately in
``test_solis_modbus_contract.py``.
"""
from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.sun_sale.contract.models import UNKNOWN_LIMIT, StorageMode
from custom_components.sun_sale.outbound.driver import InverterControlDriver
from custom_components.sun_sale.outbound.solis_dispatch_driver import (
    _RECONFIRM_DELAY_S as RECONFIRM_DELAY_S,
)
from custom_components.sun_sale.outbound.solis_dispatch_driver import (
    DISPATCH_CAPABLE_MAGIC,
    SERVICE_DISPATCH,
    SERVICE_DISPATCH_STOP,
    SolisDispatchDriver,
    dispatch_supported,
)
from custom_components.sun_sale.outbound.solis_driver import SolisDriver
from tests.conftest import default_battery_config

NOW = datetime(2026, 8, 5, 12, 0, tzinfo=UTC)

_ROLES = {
    "dispatch_capability": "sensor.solis_remote_dispatch_capability",
    "dispatch_active": "sensor.solis_dispatch_active",
    "dispatch_control_mode": "sensor.solis_dispatch_control_mode",
    "dispatch_power_target": "sensor.solis_dispatch_power_target",
    "dispatch_failsafe_interval": "sensor.solis_dispatch_failsafe_interval",
}


class _State:
    def __init__(self, value: str) -> None:
        self.state = value


def _hass(states: dict[str, _State] | None = None) -> MagicMock:
    hass = MagicMock()
    hass.services.async_call = AsyncMock()
    hass.services.has_service = MagicMock(return_value=True)
    hass.states.get = (states or {}).get
    return hass


def _inverter() -> MagicMock:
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
    inv.limit_for = MagicMock(return_value=UNKNOWN_LIMIT)
    return inv


def _capable(states: dict[str, _State] | None = None) -> dict[str, _State]:
    """Return ``states`` with the capability sensor advertising dispatch.

    Support is resolved lazily against live state, so every test that exercises
    the dispatch path has to look like an install that actually has it.
    """
    merged = {_ROLES["dispatch_capability"]: _State(str(DISPATCH_CAPABLE_MAGIC))}
    merged.update(states or {})
    return merged


def _driver(states: dict[str, _State] | None = None):
    """Return (dispatch driver, wrapped inverter mock, hass stub)."""
    inv = _inverter()
    hass = _hass(_capable(states))
    base = SolisDriver(inv, default_battery_config(), 10_000, 10_000)
    return SolisDispatchDriver(base, hass, dict(_ROLES)), inv, hass


class _ScheduledReconfirm:
    """Stands in for ``async_call_later`` so the re-confirm can be fired by hand."""

    def __init__(self) -> None:
        self.calls: list[tuple[float, object]] = []
        self.cancels: int = 0

    def __call__(self, _hass, delay, callback):
        self.calls.append((delay, callback))

        def _cancel() -> None:
            self.cancels += 1

        return _cancel

    async def fire(self) -> None:
        """Run the most recently scheduled callback, if any."""
        if self.calls:
            await self.calls[-1][1](NOW)


@pytest.fixture
def reconfirm(monkeypatch):
    """Patch ``async_call_later`` in the dispatch driver for re-confirm tests."""
    sched = _ScheduledReconfirm()
    monkeypatch.setattr(
        "custom_components.sun_sale.outbound.solis_dispatch_driver."
        "async_call_later",
        sched,
    )
    return sched


def _dispatch_calls(hass: MagicMock) -> list[tuple[str, dict]]:
    """Return ``(service, payload)`` for every solis_modbus service call."""
    return [
        (c.args[1], c.args[2])
        for c in hass.services.async_call.await_args_list
        if c.args[0] == "solis_modbus"
    ]


def test_conforms_to_the_control_driver_protocol() -> None:
    drv, _, _ = _driver()
    assert isinstance(drv, InverterControlDriver)


# --- Forced modes ----------------------------------------------------------- #


@pytest.mark.asyncio
async def test_discharge_dispatches_grid_export_with_failsafe() -> None:
    drv, _, hass = _driver()
    await drv.apply_mode(
        StorageMode.Discharge, drv.spec_for(StorageMode.Discharge),
    )
    service, payload = _dispatch_calls(hass)[0]
    assert service == SERVICE_DISPATCH
    assert payload["mode"] == "grid_export"
    assert payload["power_watts"] == 10_000
    # The failsafe is the deadman — a dispatch without one would revert on the
    # inverter's own default, which is what the RC path already got wrong.
    assert payload["failsafe_minutes"] == 20


@pytest.mark.asyncio
async def test_grid_charge_dispatches_a_battery_power_target() -> None:
    """GridCharge steers the battery, not the meter, so solar is used first.

    A meter-side ``grid_import`` is a fixed import the inverter holds whatever
    the sun does — on sodas (2026-10-06) it shed PV every time it started. A
    ``battery_charge`` target lets the grid balance, which is what puts solar
    ahead of the grid.
    """
    drv, _, hass = _driver()
    await drv.apply_mode(
        StorageMode.GridCharge, drv.spec_for(StorageMode.GridCharge),
    )
    _, payload = _dispatch_calls(hass)[0]
    assert payload["mode"] == "battery_charge"
    assert payload["mode"] != "grid_import"
    # Magnitude is positive; the mode name carries direction.
    assert payload["power_watts"] > 0
    # Charging from the grid is the point of the mode — never leave it to the
    # firmware default or the operator's switch.
    assert payload["allow_grid_charge"] is True


@pytest.mark.asyncio
async def test_forced_mode_still_applies_the_register_composition() -> None:
    """Dispatch steers power *within* a mode; it does not replace the mode."""
    drv, inv, _ = _driver()
    await drv.apply_mode(
        StorageMode.Discharge, drv.spec_for(StorageMode.Discharge),
    )
    inv.apply_mode.assert_awaited_once()


def _driver_with_limits(limits: dict, export_w: int, rating_w: int):
    """Build a dispatch driver over role-specific advertised bounds."""
    inv = _inverter()
    inv.limit_for = MagicMock(side_effect=lambda role: limits[role])
    hass = _hass(_capable())
    base = SolisDriver(inv, default_battery_config(), export_w, rating_w)
    return SolisDispatchDriver(base, hass, dict(_ROLES)), inv, hass


@pytest.mark.asyncio
async def test_dispatch_magnitude_ignores_the_rc_entity_ceiling() -> None:
    """The ±10 kW RC bound is an entity bound; dispatch does not go through it.

    Reducing the commanded magnitude by it would under-drive the inverter for
    no physical reason — the exact ceiling the dispatch path exists to escape.
    Every *other* leg is left generous here so the RC one is isolated.
    """
    from custom_components.sun_sale.contract.models import Limit

    limits = {
        "battery_max_charge_current": Limit(low=0, high=400, known=True),
        "battery_max_discharge_current": Limit(low=0, high=400, known=True),
        "backflow_power": Limit(low=0, high=30_000, known=True),
        "rc_setpoint": Limit(low=-10_000, high=10_000, known=True),
    }
    drv, _, hass = _driver_with_limits(limits, export_w=20_000, rating_w=15_000)
    await drv.apply_mode(
        StorageMode.Discharge, drv.spec_for(StorageMode.Discharge),
    )
    _, payload = _dispatch_calls(hass)[0]
    assert payload["power_watts"] == 15_000  # declared, not the 10 kW RC clamp


@pytest.mark.asyncio
async def test_dispatch_magnitude_respects_the_configured_export_cap() -> None:
    """The export cap is a real limit and dispatch bypasses it inverter-side.

    ``solis_dispatch`` writes 0xFFFF ("no system caps") to 44103/44104, so a PCC
    power target overrides register 43074 rather than being clipped by it — the
    cap has to be applied when composing the target. Live consequence of not
    doing so: 13.7 kW exported against a configured 10 kW cap while every
    register row still read ``match`` (2026-08-05).
    """
    from custom_components.sun_sale.contract.models import Limit

    limits = {
        "battery_max_charge_current": Limit(low=0, high=400, known=True),
        "battery_max_discharge_current": Limit(low=0, high=400, known=True),
        "backflow_power": Limit(low=0, high=20_000, known=True),
        "rc_setpoint": Limit(low=-10_000, high=10_000, known=True),
    }
    # Configured: 15 kW inverter, 10 kW export cap.
    drv, _, hass = _driver_with_limits(limits, export_w=10_000, rating_w=15_000)
    await drv.apply_mode(
        StorageMode.Discharge, drv.spec_for(StorageMode.Discharge),
    )
    _, payload = _dispatch_calls(hass)[0]
    assert payload["power_watts"] == 10_000


@pytest.mark.asyncio
async def test_export_cap_does_not_bound_grid_charge_power() -> None:
    """GridCharge's spec caps export at 0 — that must not zero its charge power."""
    from custom_components.sun_sale.contract.models import Limit

    limits = {
        "battery_max_charge_current": Limit(low=0, high=400, known=True),
        "battery_max_discharge_current": Limit(low=0, high=400, known=True),
        "backflow_power": Limit(low=0, high=20_000, known=True),
        "rc_setpoint": Limit(low=-10_000, high=10_000, known=True),
    }
    drv, _, hass = _driver_with_limits(limits, export_w=10_000, rating_w=15_000)
    await drv.apply_mode(
        StorageMode.GridCharge, drv.spec_for(StorageMode.GridCharge),
    )
    _, payload = _dispatch_calls(hass)[0]
    assert payload["mode"] == "battery_charge"
    assert payload["power_watts"] > 0


# --- Passive modes + release ------------------------------------------------ #


@pytest.mark.asyncio
async def test_passive_mode_releases_dispatch_before_delegating() -> None:
    """A stale power target under a passive mode would fight the register path."""
    drv, inv, hass = _driver()
    await drv.apply_mode(
        StorageMode.Discharge, drv.spec_for(StorageMode.Discharge),
    )
    await drv.apply_mode(StorageMode.SelfUse, drv.spec_for(StorageMode.SelfUse))
    services = [s for s, _ in _dispatch_calls(hass)]
    assert services == [SERVICE_DISPATCH, SERVICE_DISPATCH_STOP]
    assert inv.apply_mode.await_count == 2


@pytest.mark.asyncio
async def test_passive_mode_without_prior_dispatch_does_not_call_stop() -> None:
    """Never dispatched → nothing to release; SolisCloud's hold stays untouched."""
    drv, _, hass = _driver()
    await drv.apply_mode(StorageMode.SelfUse, drv.spec_for(StorageMode.SelfUse))
    assert _dispatch_calls(hass) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [StorageMode.SelfUse, StorageMode.StandBy])
async def test_passive_mode_stops_a_dispatch_running_after_a_restart(mode) -> None:
    """A fresh process still stops a dispatch the inverter reports as running.

    After a restart ``_commanded`` is empty, but the dispatch the previous
    process started keeps running until its failsafe; the readback is the only
    witness of it.
    """
    drv, inv, hass = _driver({_ROLES["dispatch_active"]: _State("1")})
    order: list[str] = []
    inv.apply_mode.side_effect = lambda *a, **k: order.append("register_write")
    hass.services.async_call.side_effect = (
        lambda domain, service, *a, **k: order.append(service)
    )
    await drv.apply_mode(mode, drv.spec_for(mode))
    assert order == [SERVICE_DISPATCH_STOP, "register_write"]


@pytest.mark.asyncio
@pytest.mark.parametrize("readback", ["unknown", "unavailable", "0", None])
async def test_passive_mode_sends_no_stop_when_readback_is_not_running(
    readback,
) -> None:
    """Nothing commanded and no running dispatch seen: SolisCloud's hold is untouched."""
    states = {} if readback is None else {_ROLES["dispatch_active"]: _State(readback)}
    drv, _, hass = _driver(states)
    await drv.apply_mode(StorageMode.SelfUse, drv.spec_for(StorageMode.SelfUse))
    assert _dispatch_calls(hass) == []


@pytest.mark.asyncio
async def test_passive_mode_sends_no_stop_when_dispatch_active_is_unmapped() -> None:
    inv = _inverter()
    hass = _hass(_capable())
    roles = {k: v for k, v in _ROLES.items() if k != "dispatch_active"}
    base = SolisDriver(inv, default_battery_config(), 10_000, 10_000)
    drv = SolisDispatchDriver(base, hass, roles)
    await drv.apply_mode(StorageMode.SelfUse, drv.spec_for(StorageMode.SelfUse))
    assert _dispatch_calls(hass) == []


@pytest.mark.asyncio
async def test_passive_mode_stops_a_commanded_dispatch_even_when_readback_says_off() -> None:
    """The readback may lag a write; what this process commanded is still stopped."""
    drv, _, hass = _driver({_ROLES["dispatch_active"]: _State("0")})
    await drv.apply_mode(
        StorageMode.Discharge, drv.spec_for(StorageMode.Discharge),
    )
    await drv.apply_mode(StorageMode.SelfUse, drv.spec_for(StorageMode.SelfUse))
    services = [s for s, _ in _dispatch_calls(hass)]
    assert services == [SERVICE_DISPATCH, SERVICE_DISPATCH_STOP]


@pytest.mark.asyncio
async def test_hold_re_pushes_the_block_to_refresh_the_failsafe() -> None:
    drv, _, hass = _driver()
    spec = drv.spec_for(StorageMode.Discharge)
    await drv.apply_mode(StorageMode.Discharge, spec)
    await drv.hold(StorageMode.Discharge, spec)
    assert [s for s, _ in _dispatch_calls(hass)] == [SERVICE_DISPATCH] * 2


@pytest.mark.asyncio
async def test_hold_on_a_passive_mode_delegates_to_the_register_driver() -> None:
    drv, inv, hass = _driver()
    spec = drv.spec_for(StorageMode.SelfUse)
    await drv.hold(StorageMode.SelfUse, spec)
    assert _dispatch_calls(hass) == []
    inv.refresh_rc.assert_awaited_once()


# --- Re-confirm (enable-edge race) ------------------------------------------ #


@pytest.mark.asyncio
async def test_commanded_dispatch_arms_a_reconfirm(reconfirm) -> None:
    """The enable edge can eat the mode+target write; a second one must follow."""
    drv, _, hass = _driver()
    await drv.apply_mode(
        StorageMode.Discharge, drv.spec_for(StorageMode.Discharge), force=True,
    )
    assert [s for s, _ in _dispatch_calls(hass)] == [SERVICE_DISPATCH]
    delay, _ = reconfirm.calls[-1]
    assert delay == RECONFIRM_DELAY_S
    await reconfirm.fire()
    services = [s for s, _ in _dispatch_calls(hass)]
    assert services == [SERVICE_DISPATCH] * 2
    # Byte-identical: the repair is the *same* command landing without an
    # enable edge under it, not a different one.
    assert _dispatch_calls(hass)[0][1] == _dispatch_calls(hass)[1][1]


@pytest.mark.asyncio
async def test_a_routine_hold_arms_no_reconfirm(reconfirm) -> None:
    """A hold re-pushes an already-running dispatch — no edge, nothing to race."""
    drv, _, _ = _driver()
    spec = drv.spec_for(StorageMode.Discharge)
    await drv.apply_mode(StorageMode.Discharge, spec, force=True)
    reconfirm.calls.clear()
    await drv.hold(StorageMode.Discharge, spec)
    assert reconfirm.calls == []


@pytest.mark.asyncio
async def test_a_newer_command_supersedes_the_pending_reconfirm(reconfirm) -> None:
    drv, _, hass = _driver()
    await drv.apply_mode(
        StorageMode.Discharge, drv.spec_for(StorageMode.Discharge), force=True,
    )
    await drv.apply_mode(
        StorageMode.GridCharge, drv.spec_for(StorageMode.GridCharge), force=True,
    )
    assert reconfirm.cancels == 1
    await reconfirm.fire()
    # The re-confirm carries the mode commanded last, never the superseded one.
    assert _dispatch_calls(hass)[-1][1]["mode"] == "battery_charge"


@pytest.mark.asyncio
async def test_reconfirm_is_dropped_when_dispatch_was_released(reconfirm) -> None:
    """Re-arming a stood-down mode is the ghost write ``_release`` prevents."""
    drv, _, hass = _driver()
    await drv.apply_mode(
        StorageMode.Discharge, drv.spec_for(StorageMode.Discharge), force=True,
    )
    await drv.apply_mode(StorageMode.SelfUse, drv.spec_for(StorageMode.SelfUse))
    assert reconfirm.cancels == 1
    await reconfirm.fire()
    assert [s for s, _ in _dispatch_calls(hass)] == [
        SERVICE_DISPATCH, SERVICE_DISPATCH_STOP,
    ]


@pytest.mark.asyncio
async def test_shutdown_cancels_a_pending_reconfirm(reconfirm) -> None:
    """A re-confirm firing after unload would write against a torn-down entry."""
    drv, _, _ = _driver()
    await drv.apply_mode(
        StorageMode.Discharge, drv.spec_for(StorageMode.Discharge), force=True,
    )
    drv.shutdown()
    assert reconfirm.cancels == 1


@pytest.mark.asyncio
async def test_a_failed_service_call_is_logged_not_raised() -> None:
    """A rejected call must not abort the rest of the mode's actions."""
    drv, inv, hass = _driver()
    hass.services.async_call = AsyncMock(side_effect=RuntimeError("no controller"))
    await drv.apply_mode(
        StorageMode.Discharge, drv.spec_for(StorageMode.Discharge),
    )
    inv.apply_mode.assert_awaited_once()  # register composition still applied


# --- Control surface -------------------------------------------------------- #


@pytest.mark.asyncio
async def test_control_surface_matches_when_the_inverter_agrees() -> None:
    states = {
        _ROLES["dispatch_active"]: _State("1"),
        _ROLES["dispatch_control_mode"]: _State("3"),
        _ROLES["dispatch_power_target"]: _State("10000"),
        _ROLES["dispatch_failsafe_interval"]: _State("20"),
    }
    drv, _, _ = _driver(states)
    await drv.apply_mode(
        StorageMode.Discharge, drv.spec_for(StorageMode.Discharge),
    )
    rows = {r.name: r for r in drv.control_surface(StorageMode.Discharge)}
    for name in (
        "dispatch_active", "dispatch_control_mode",
        "dispatch_power_target", "dispatch_failsafe",
    ):
        assert rows[name].status == "match", name


@pytest.mark.asyncio
async def test_grid_charge_surface_expects_battery_power_mode_and_a_positive_target() -> None:
    """GridCharge reads back as control mode 2 with a *positive* target.

    The sign differs from the meter-side modes (3/4: + export, − import):
    upstream maps ``battery_charge`` to (2, +1). Getting it wrong would make the
    verify loop call a healthy charge a permanent mismatch and re-command it
    every cycle.
    """
    states = {
        _ROLES["dispatch_active"]: _State("1"),
        _ROLES["dispatch_control_mode"]: _State("2"),
        _ROLES["dispatch_failsafe_interval"]: _State("20"),
    }
    drv, _, hass = _driver(states)
    await drv.apply_mode(
        StorageMode.GridCharge, drv.spec_for(StorageMode.GridCharge),
    )
    # The inverter reads back exactly what the service was asked for, positive.
    sent_w = _dispatch_calls(hass)[0][1]["power_watts"]
    hass.states.get = _capable({
        **states, _ROLES["dispatch_power_target"]: _State(str(sent_w)),
    }).get
    rows = {r.name: r for r in drv.control_surface(StorageMode.GridCharge)}
    assert rows["dispatch_control_mode"].desired == 2
    assert rows["dispatch_power_target"].desired == sent_w > 0
    for name in (
        "dispatch_active", "dispatch_control_mode",
        "dispatch_power_target", "dispatch_failsafe",
    ):
        assert rows[name].status == "match", name


def test_grid_charge_surface_before_any_command_uses_the_same_convention() -> None:
    """The fallback target (no command yet) must agree with the commanded one."""
    drv, _, _ = _driver()
    rows = {r.name: r for r in drv.control_surface(StorageMode.GridCharge)}
    assert rows["dispatch_control_mode"].desired == 2
    assert rows["dispatch_power_target"].desired > 0


@pytest.mark.asyncio
async def test_control_surface_flags_a_foreign_write_as_drift() -> None:
    """SolisCloud stealing the block must surface as drift, not silence."""
    states = {
        _ROLES["dispatch_active"]: _State("1"),
        _ROLES["dispatch_control_mode"]: _State("1"),  # battery_hold, not ours
        _ROLES["dispatch_power_target"]: _State("0"),
        _ROLES["dispatch_failsafe_interval"]: _State("1440"),
    }
    drv, _, _ = _driver(states)
    await drv.apply_mode(
        StorageMode.Discharge, drv.spec_for(StorageMode.Discharge),
    )
    rows = {r.name: r for r in drv.control_surface(StorageMode.Discharge)}
    assert rows["dispatch_control_mode"].status == "mismatch"
    assert rows["dispatch_power_target"].status == "mismatch"


def test_unreadable_dispatch_sensors_are_unknown_not_mismatch() -> None:
    """An unreadable readback is a comms gap, not a control fault."""
    drv, _, _ = _driver()
    rows = {r.name: r for r in drv.control_surface(StorageMode.Discharge)}
    assert rows["dispatch_active"].status == "unknown"


def test_passive_mode_surface_targets_dispatch_off() -> None:
    """A dispatch sunSale failed to release must show as drift."""
    states = {_ROLES["dispatch_active"]: _State("1")}
    drv, _, _ = _driver(states)
    rows = {r.name: r for r in drv.control_surface(StorageMode.SelfUse)}
    assert rows["dispatch_active"].desired == 0
    assert rows["dispatch_active"].status == "mismatch"


def test_no_commanded_mode_adds_no_dispatch_rows() -> None:
    drv, _, _ = _driver()
    names = {r.name for r in drv.control_surface(None)}
    assert not any(n.startswith("dispatch_") for n in names)


# --- Capability ------------------------------------------------------------- #


def test_capability_drops_the_rc_leg() -> None:
    """The RC entity's ±10 kW does not bound a path that bypasses the entity.

    With the RC leg the reference install's grid-discharge cap is pinned at
    10 kW by an entity declaration; without it the binding legs are the real
    ones — battery current (400 A x 48 V = 19.2 kW) and the export cap (20 kW).
    """
    from custom_components.sun_sale.contract.models import Limit

    limits = {
        "battery_max_charge_current": Limit(low=0, high=400, known=True),
        "battery_max_discharge_current": Limit(low=0, high=400, known=True),
        "backflow_power": Limit(low=0, high=20_000, known=True),
        "rc_setpoint": Limit(low=-10_000, high=10_000, known=True),
    }
    inv = _inverter()
    inv.limit_for = MagicMock(side_effect=lambda role: limits[role])
    hass = _hass(_capable())
    base = SolisDriver(inv, default_battery_config(), 20_000, 15_000)
    drv = SolisDispatchDriver(base, hass, dict(_ROLES))
    assert base.capability(NOW).max_grid_discharge_kw == 10.0
    assert drv.capability(NOW).max_grid_discharge_kw == pytest.approx(19.2)
    # The RC leg is not merely ignored — it is not reported as a degraded
    # (unresolvable) control point either, because it is not a leg at all here.
    assert "rc_setpoint" not in drv.capability(NOW).degraded


# --- Capability gate -------------------------------------------------------- #


def test_dispatch_supported_requires_service_and_magic() -> None:
    states = {_ROLES["dispatch_capability"]: _State(str(DISPATCH_CAPABLE_MAGIC))}
    hass = _hass(states)
    assert dispatch_supported(hass, dict(_ROLES)) is True


def test_dispatch_unsupported_without_the_service() -> None:
    states = {_ROLES["dispatch_capability"]: _State(str(DISPATCH_CAPABLE_MAGIC))}
    hass = _hass(states)
    hass.services.has_service = MagicMock(return_value=False)
    assert dispatch_supported(hass, dict(_ROLES)) is False


def test_dispatch_unsupported_when_the_inverter_says_so() -> None:
    hass = _hass({_ROLES["dispatch_capability"]: _State("0")})
    assert dispatch_supported(hass, dict(_ROLES)) is False


def test_dispatch_unsupported_without_the_capability_sensor() -> None:
    assert dispatch_supported(_hass(), {}) is False


# --- RC stand-down (two mechanisms must never drive at once) ---------------- #


@pytest.mark.asyncio
async def test_forced_mode_stands_the_rc_function_down() -> None:
    """Dispatch holds the power target, so RC must not also be engaged.

    Handing the base driver the mode's own spec would engage selector + timeout
    + setpoint *and* arm its 3-minute heartbeat, alongside the dispatch block —
    two controllers fighting, one of which expires after ~5 minutes.
    """
    drv, inv, _ = _driver()
    await drv.apply_mode(
        StorageMode.Discharge, drv.spec_for(StorageMode.Discharge),
    )
    applied = inv.apply_mode.await_args.args[1]
    assert applied.rc_setpoint_w == 0
    # The rest of the composition is untouched — dispatch steers power *within*
    # the mode, it does not replace it.
    declared = drv.spec_for(StorageMode.Discharge)
    assert applied.reg_43110_value == declared.reg_43110_value
    assert applied.export_limit_w == declared.export_limit_w
    assert applied.discharge_a == declared.discharge_a


@pytest.mark.asyncio
async def test_rc_rows_are_compared_against_what_was_written() -> None:
    """The stood-down RC rows must not report a mismatch nothing can resolve."""
    inv = _inverter()
    inv.get_rc_setpoint_w = MagicMock(return_value=0)
    inv.get_rc_adjustment_value = MagicMock(return_value=0)
    hass = _hass(_capable())
    base = SolisDriver(inv, default_battery_config(), 10_000, 10_000)
    drv = SolisDispatchDriver(base, hass, dict(_ROLES))
    await drv.apply_mode(
        StorageMode.Discharge, drv.spec_for(StorageMode.Discharge),
    )
    rows = {r.name: r for r in drv.control_surface(StorageMode.Discharge)}
    assert rows["rc_setpoint_w"].status == "match"
    # The selector row only exists for an RC-backed spec; standing RC down
    # removes it from the surface entirely.
    assert "rc_enable" not in rows


# --- Lazy support resolution (the cold-boot race) --------------------------- #


@pytest.mark.asyncio
async def test_support_is_resolved_lazily_not_at_construction() -> None:
    """A capable install must not be pinned to RC by losing a startup race.

    HA sets custom integrations up concurrently, so ``solis_modbus`` may not
    have registered ``solis_dispatch`` when sunSale's entry loads. Deciding once
    at construction produced exactly this on the reference install (2026-08-04):
    register 34502 read 0xAA55 throughout, every dispatch role resolved, and
    ``control_path`` still came up ``rc`` until the next restart.
    """
    inv = _inverter()
    hass = _hass(_capable())
    hass.services.has_service = MagicMock(return_value=False)  # not up yet
    base = SolisDriver(inv, default_battery_config(), 10_000, 10_000)
    drv = SolisDispatchDriver(base, hass, dict(_ROLES))
    assert drv.control_path == "rc"

    # solis_modbus finishes starting.
    hass.services.has_service = MagicMock(return_value=True)
    assert drv.control_path == "dispatch"
    await drv.apply_mode(
        StorageMode.Discharge, drv.spec_for(StorageMode.Discharge),
    )
    assert [s for s, _ in _dispatch_calls(hass)] == [SERVICE_DISPATCH]


@pytest.mark.asyncio
async def test_unsupported_install_falls_back_to_the_rc_path() -> None:
    """No dispatch → the forced mode is driven by the register path, RC intact."""
    inv = _inverter()
    hass = _hass()  # no capability sensor state
    base = SolisDriver(inv, default_battery_config(), 10_000, 10_000)
    drv = SolisDispatchDriver(base, hass, dict(_ROLES))
    spec = drv.spec_for(StorageMode.Discharge)
    await drv.apply_mode(StorageMode.Discharge, spec)
    assert _dispatch_calls(hass) == []
    # The RC setpoint must NOT be stood down here — it is what drives the mode.
    assert inv.apply_mode.await_args.args[1].rc_setpoint_w == spec.rc_setpoint_w
    assert drv.control_path == "rc"
    # And the surface is the register driver's, with no dispatch rows.
    names = {r.name for r in drv.control_surface(StorageMode.Discharge)}
    assert not any(n.startswith("dispatch_") for n in names)


def test_capability_keeps_the_rc_leg_until_dispatch_is_confirmed() -> None:
    """Reporting a lifted envelope the RC fallback cannot deliver would over-plan."""
    from custom_components.sun_sale.contract.models import Limit

    limits = {
        "battery_max_charge_current": Limit(low=0, high=400, known=True),
        "battery_max_discharge_current": Limit(low=0, high=400, known=True),
        "backflow_power": Limit(low=0, high=20_000, known=True),
        "rc_setpoint": Limit(low=-10_000, high=10_000, known=True),
    }
    inv = _inverter()
    inv.limit_for = MagicMock(side_effect=lambda role: limits[role])
    hass = _hass()  # unsupported
    base = SolisDriver(inv, default_battery_config(), 20_000, 15_000)
    drv = SolisDispatchDriver(base, hass, dict(_ROLES))
    assert drv.capability(NOW).max_grid_discharge_kw == 10.0


# --- Inverter addressing ---------------------------------------------------- #


def _addressed(entry_data: dict) -> tuple:
    """Return (driver, hass) whose capability sensor belongs to ``entry_data``.

    Stubs the two lookups :meth:`SolisDispatchDriver._service_target` walks:
    entity registry → config entry id → that entry's data.
    """
    inv = _inverter()
    hass = _hass(_capable())
    config_entry = MagicMock()
    config_entry.data = entry_data
    config_entry.options = {}
    hass.config_entries.async_get_entry = MagicMock(return_value=config_entry)
    base = SolisDriver(inv, default_battery_config(), 10_000, 10_000)
    return SolisDispatchDriver(base, hass, dict(_ROLES)), hass


@pytest.fixture
def registry(monkeypatch):
    """Point the driver's registry lookup at a stub entry with a config entry id."""
    registry_entry = MagicMock()
    registry_entry.config_entry_id = "solis_entry"
    monkeypatch.setattr(
        "custom_components.sun_sale.outbound.solis_dispatch_driver.er.async_get",
        lambda _hass: MagicMock(async_get=MagicMock(return_value=registry_entry)),
    )
    return registry_entry


@pytest.mark.asyncio
async def test_dispatch_names_the_inverter_it_is_for(registry) -> None:
    # solis_modbus rejects an unaddressed call outright once a second inverter
    # is configured, and sunSale swallows the error — so a missing host is a
    # silent no-write, not a loud failure (live: 2026-09-22, both installs).
    drv, hass = _addressed({"host": "192.168.1.101", "port": 502, "slave": 1})
    await drv.apply_mode(StorageMode.Discharge, drv.spec_for(StorageMode.Discharge))
    _, payload = _dispatch_calls(hass)[0]
    assert payload["host"] == "192.168.1.101"
    assert payload["slave"] == 1


@pytest.mark.asyncio
async def test_release_is_addressed_too(registry) -> None:
    drv, hass = _addressed({"host": "192.168.1.101", "slave": 3})
    await drv.apply_mode(StorageMode.Discharge, drv.spec_for(StorageMode.Discharge))
    await drv.apply_mode(StorageMode.SelfUse, drv.spec_for(StorageMode.SelfUse))
    service, payload = _dispatch_calls(hass)[-1]
    assert service == SERVICE_DISPATCH_STOP
    assert payload == {"host": "192.168.1.101", "slave": 3}


@pytest.mark.asyncio
async def test_a_serial_inverter_is_addressed_by_its_port(registry) -> None:
    # solis_modbus's controller uses the serial port as its ``host``, but the
    # config entry stores it under ``serial_port``.
    drv, hass = _addressed({"connection_type": "serial", "serial_port": "/dev/ttyUSB0"})
    await drv.apply_mode(StorageMode.Discharge, drv.spec_for(StorageMode.Discharge))
    _, payload = _dispatch_calls(hass)[0]
    assert payload["host"] == "/dev/ttyUSB0"
    assert payload["slave"] == 1


@pytest.mark.asyncio
async def test_an_unresolvable_entry_still_calls_unaddressed(registry) -> None:
    # The single-inverter install the service accepts without a host: degrade
    # to the old behaviour rather than refusing to dispatch at all.
    drv, hass = _addressed({})
    await drv.apply_mode(StorageMode.Discharge, drv.spec_for(StorageMode.Discharge))
    _, payload = _dispatch_calls(hass)[0]
    assert "host" not in payload


def test_grid_status_is_delegated_to_the_register_driver():
    inv = _inverter()
    inv.get_grid_available = MagicMock(return_value=False)
    inv.grid_status_entities = MagicMock(return_value=("sensor.solis_grid_fault_status_bits",))
    base = SolisDriver(inv, default_battery_config(), 10_000, 10_000)
    drv = SolisDispatchDriver(base, _hass(), dict(_ROLES), soc_min_pct=10)
    assert drv.grid_available() is False
    assert drv.grid_status_entities() == ("sensor.solis_grid_fault_status_bits",)


# --- Power-off control: StandBy powers the inverter down ------------------- #

from tests.test_inverter_solis import (  # noqa: E402
    POWER_ENTITY_IDS,
    POWER_SWITCH,
    SOLIS_ENTITY_IDS,
    make_battery_config,
    make_controller,
)
from tests.test_inverter_solis import _State as _InvState  # noqa: E402


def _power_stack(power: str | None, active: str = "0"):
    """Return (dispatch driver, hass) over a real controller sharing one hass.

    Every service call the inverter integration would see lands, in order, on
    ``hass.services.async_call``.
    """
    entity_ids = {**POWER_ENTITY_IDS, **_ROLES}
    states = {
        entity_ids["storage_control_readback"]: _InvState("64"),
        _ROLES["dispatch_capability"]: _InvState(str(DISPATCH_CAPABLE_MAGIC)),
        _ROLES["dispatch_active"]: _InvState(active),
    }
    if power is not None:
        states[entity_ids["power_state"]] = _InvState(power)
    controller, hass = make_controller(
        state_map=states, entity_ids=entity_ids, battery_config=make_battery_config(),
    )
    hass.services.has_service = MagicMock(return_value=True)
    hass.config_entries = MagicMock()
    hass.config_entries.async_get_entry = MagicMock(return_value=None)  # unaddressed calls
    base = SolisDriver(controller, make_battery_config(), 10_000, 10_000)
    return SolisDispatchDriver(base, hass, entity_ids), hass


def _trace(hass: MagicMock, start: int = 0) -> list[str]:
    """Return one label per service call after index ``start``, in order."""
    out = []
    for c in hass.services.async_call.call_args_list[start:]:
        domain, service, data = c.args[0], c.args[1], c.args[2]
        out.append(service if domain == "solis_modbus" else f"{service}:{data['entity_id']}")
    return out


async def _stack_after_own_standby():
    """Return a stack whose inverter sunSale itself powered off (readback 222)."""
    drv, hass = _power_stack("190")
    await drv.apply_mode(StorageMode.StandBy, drv.spec_for(StorageMode.StandBy))
    hass._states[POWER_ENTITY_IDS["power_state"]] = _InvState("222")
    hass.services.async_call.reset_mock()
    return drv, hass


@pytest.mark.asyncio
async def test_standby_after_discharge_stops_dispatch_holds_the_registers_then_powers_off():
    drv, hass = _power_stack("190")
    await drv.apply_mode(StorageMode.Discharge, drv.spec_for(StorageMode.Discharge))
    before = len(hass.services.async_call.call_args_list)

    await drv.apply_mode(StorageMode.StandBy, drv.spec_for(StorageMode.StandBy))

    trace = _trace(hass, before)
    assert trace[0] == SERVICE_DISPATCH_STOP
    assert trace[-1] == f"turn_off:{POWER_SWITCH}"
    hold_writes = [
        t for t in trace
        if t.startswith("set_value:") or t.startswith("turn_")
    ]
    discharge_current = f"set_value:{SOLIS_ENTITY_IDS['battery_max_discharge_current']}"
    export_cap = f"set_value:{SOLIS_ENTITY_IDS['backflow_power']}"
    assert discharge_current in hold_writes
    assert export_cap in hold_writes
    assert trace.index(SERVICE_DISPATCH_STOP) < trace.index(discharge_current)
    assert trace.index(discharge_current) < len(trace) - 1
    assert trace.index(export_cap) < len(trace) - 1


@pytest.mark.asyncio
async def test_grid_charge_powers_the_inverter_on_before_the_dispatch_block():
    drv, hass = await _stack_after_own_standby()
    await drv.apply_mode(StorageMode.GridCharge, drv.spec_for(StorageMode.GridCharge))

    trace = _trace(hass)
    assert trace[0] == f"turn_on:{POWER_SWITCH}"
    assert trace.index(f"turn_on:{POWER_SWITCH}") < trace.index(SERVICE_DISPATCH)


@pytest.mark.asyncio
async def test_discharge_powers_the_inverter_on_before_the_dispatch_block():
    drv, hass = await _stack_after_own_standby()
    await drv.apply_mode(StorageMode.Discharge, drv.spec_for(StorageMode.Discharge))
    assert _trace(hass)[0] == f"turn_on:{POWER_SWITCH}"


@pytest.mark.asyncio
async def test_passive_mode_after_standby_powers_on_before_any_register_write():
    drv, hass = await _stack_after_own_standby()
    await drv.apply_mode(StorageMode.SelfUse, drv.spec_for(StorageMode.SelfUse))
    assert _trace(hass)[0] == f"turn_on:{POWER_SWITCH}"


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ["unknown", "unavailable", None])
@pytest.mark.parametrize("mode", [StorageMode.GridCharge, StorageMode.Discharge, StorageMode.StandBy])
async def test_an_unknown_power_state_gets_no_power_write_on_the_dispatch_path(raw, mode):
    drv, hass = _power_stack(raw)
    await drv.apply_mode(mode, drv.spec_for(mode))
    assert not [t for t in _trace(hass) if t.endswith(POWER_SWITCH)]


@pytest.mark.asyncio
async def test_wake_delegates_and_reports_an_unknown_state_as_false():
    drv, hass = _power_stack("unavailable")
    assert await drv.wake() is False
    assert _trace(hass) == []
    drv, hass = await _stack_after_own_standby()
    assert await drv.wake() is True
    assert _trace(hass) == [f"turn_on:{POWER_SWITCH}"]


@pytest.mark.asyncio
async def test_a_dispatch_mode_does_not_power_on_an_inverter_somebody_else_powered_off():
    drv, hass = _power_stack("222")
    await drv.apply_mode(StorageMode.GridCharge, drv.spec_for(StorageMode.GridCharge))
    assert f"turn_on:{POWER_SWITCH}" not in _trace(hass)


def test_a_powered_down_inverter_is_standby_even_if_a_stale_dispatch_readback_says_running():
    drv, hass = _power_stack("222", active="1")
    hass._states[_ROLES["dispatch_control_mode"]] = _InvState("3")
    hass._states[_ROLES["dispatch_power_target"]] = _InvState("5000")
    assert drv.decode_observed() is StorageMode.StandBy
    assert drv.observe(NOW).mode is StorageMode.StandBy


def test_the_dispatch_surface_carries_the_power_row():
    drv, _ = _power_stack("190")
    for mode, desired in (
        (StorageMode.StandBy, 222), (StorageMode.SelfUse, 190),
        (StorageMode.Discharge, 190), (StorageMode.GridCharge, 190),
    ):
        rows = {r.name: r for r in drv.control_surface(mode)}
        assert rows["power_state"].desired == desired, mode
        assert rows["power_state"].observed == 190, mode


def test_the_dispatch_surface_has_no_power_row_when_the_role_is_unmapped():
    drv, _, _ = _driver()
    for mode in (StorageMode.StandBy, StorageMode.Discharge, None):
        assert "power_state" not in {r.name for r in drv.control_surface(mode)}
