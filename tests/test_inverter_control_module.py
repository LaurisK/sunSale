"""Tests for the InverterControlModule (observer / dispatcher behind one entry point)."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.sun_sale.contract.models import (
    UNKNOWN_LIMIT,
    InverterModeChange,
    InverterModeHistory,
    InverterModeReading,
    Schedule,
    ScheduleSlot,
    StorageMode,
)
from custom_components.sun_sale.outbound.inverter import RC_ADJUSTMENT_AC_PORT_VALUE
from custom_components.sun_sale.outbound.inverter_control_module import (
    _DRIFT_RECONCILE_CYCLES,
    _VERIFY_WINDOW_S,
    InverterControlModule,
)
from custom_components.sun_sale.outbound.solis_driver import SolisDriver
from tests.conftest import default_battery_config


def _driver_for(inverter) -> SolisDriver:
    """Wrap a (mock) inverter in a real SolisDriver, as the coordinator does."""
    return SolisDriver(inverter, default_battery_config(), 10_000, 10_000)


NOW = datetime(2026, 5, 30, 12, 0, tzinfo=UTC)


def _mock_inverter() -> MagicMock:
    inv = MagicMock()
    inv.apply_mode = AsyncMock()
    # Default every readback to None so the register-status comparison treats
    # ancillary registers as "unavailable" (no match) rather than choking on a
    # bare MagicMock. Tests that need a match wire concrete values via
    # ``_wire_inverter_to_spec``.
    inv.get_storage_control_word = MagicMock(return_value=None)
    inv.get_charge_current_a = MagicMock(return_value=None)
    inv.get_discharge_current_a = MagicMock(return_value=None)
    inv.get_backflow_power_w = MagicMock(return_value=None)
    inv.get_rc_setpoint_w = MagicMock(return_value=None)
    inv.get_rc_adjustment_value = MagicMock(return_value=None)
    inv.refresh_rc = AsyncMock()
    # No power-off control by default; tests of StandBy's power-off wire it.
    inv.has_power_control = MagicMock(return_value=False)
    inv.get_power_state = MagicMock(return_value=None)
    inv.restore_power = AsyncMock(return_value=True)
    # No advertised bounds by default, so ``effective_spec`` leaves the composed
    # spec untouched. A bare MagicMock here would coerce every reduced target to
    # a stray int and silently rewrite the spec under the tests.
    inv.limit_for = MagicMock(return_value=UNKNOWN_LIMIT)
    return inv


def _wire_inverter_to_spec(
    inv: MagicMock, mod: InverterControlModule, mode: StorageMode
) -> None:
    """Make every inverter readback return the spec values for ``mode``.

    After this, the module's all-register verify sees a full match for
    ``mode`` — the standard "inverter accepted the command" fixture.
    """
    spec = mod._driver.spec_for(mode)
    inv.get_storage_control_word = MagicMock(return_value=spec.reg_43110_value)
    inv.get_charge_current_a = MagicMock(return_value=spec.charge_a)
    inv.get_discharge_current_a = MagicMock(return_value=spec.discharge_a)
    inv.get_backflow_power_w = MagicMock(return_value=spec.export_limit_w)
    inv.get_rc_setpoint_w = MagicMock(return_value=spec.rc_setpoint_w)
    inv.get_rc_adjustment_value = MagicMock(
        return_value=RC_ADJUSTMENT_AC_PORT_VALUE if spec.rc_setpoint_w != 0 else 0,
    )


def _module(inverter=None) -> InverterControlModule:
    return InverterControlModule(
        driver=_driver_for(inverter or _mock_inverter()),
        local_tz=UTC,
    )


def _reading(mode: StorageMode, reg: int | None = None, ts: datetime = NOW) -> InverterModeReading:
    return InverterModeReading(
        timestamp=ts,
        raw_state=reg if reg is not None else 1,
        mode=mode,
        charge_a=0.0,
        discharge_a=0.0,
        rc_setpoint_w=0,
    )


def _schedule_with(mode: StorageMode, now: datetime = NOW) -> Schedule:
    slot = ScheduleSlot(
        start=now - timedelta(minutes=10),
        end=now + timedelta(minutes=50),
        mode=mode,
        power_kw=2.0,
        expected_soc_after=0.5,
        expected_profit_eur=0.1,
        reason="test",
    )
    return Schedule(slots=[slot], total_expected_profit_eur=0.1,
                    degradation_cost_per_kwh=0.02, computed_at=now)


# ---------------------------------------------------------------------------
# Observer-only path (automation OFF)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_observer_only_does_not_call_apply_mode():
    inv = _mock_inverter()
    mod = _module(inv)
    result = await mod.tick(
        now=NOW,
        schedule=_schedule_with(StorageMode.GridCharge),
        reading=_reading(StorageMode.StandBy, reg=1),
        history=InverterModeHistory(samples=()),
        automation_enabled=False,
    )
    inv.apply_mode.assert_not_awaited()
    # Observation recorded even though we never dispatched.
    assert len(result.samples) == 1
    assert result.samples[0].mode == StorageMode.StandBy


@pytest.mark.asyncio
async def test_first_observation_appends_to_history():
    mod = _module()
    history = InverterModeHistory(samples=())
    result = await mod.tick(
        now=NOW, schedule=None,
        reading=_reading(StorageMode.SelfUse, reg=1),
        history=history, automation_enabled=False,
    )
    assert len(result.samples) == 1
    assert result.samples[0].mode == StorageMode.SelfUse
    assert result.samples[0].timestamp == NOW


@pytest.mark.asyncio
async def test_unchanged_mode_does_not_grow_history():
    existing = InverterModeChange(
        timestamp=NOW - timedelta(hours=2),
        mode=StorageMode.StandBy,
        raw_state=1,
    )
    mod = _module()
    result = await mod.tick(
        now=NOW, schedule=None,
        reading=_reading(StorageMode.StandBy, reg=1),
        history=InverterModeHistory(samples=(existing,)),
        automation_enabled=False,
    )
    assert result.samples == (existing,)


@pytest.mark.asyncio
async def test_mode_change_appends_new_entry():
    existing = InverterModeChange(
        timestamp=NOW - timedelta(hours=2),
        mode=StorageMode.StandBy,
        raw_state=1,
    )
    mod = _module()
    result = await mod.tick(
        now=NOW, schedule=None,
        reading=_reading(StorageMode.GridCharge, reg=33),
        history=InverterModeHistory(samples=(existing,)),
        automation_enabled=False,
    )
    assert len(result.samples) == 2
    assert result.samples[-1].mode == StorageMode.GridCharge
    assert result.samples[-1].raw_state == 33


@pytest.mark.asyncio
async def test_skip_append_when_register_readback_unavailable():
    # ``reading.raw_state is None`` is the driver-side "unavailable"
    # signal — we must not pollute history with phantom UNKNOWN entries.
    mod = _module()
    reading = InverterModeReading(
        timestamp=NOW, raw_state=None, mode=StorageMode.UNKNOWN,
        charge_a=None, discharge_a=None, rc_setpoint_w=None,
    )
    result = await mod.tick(
        now=NOW, schedule=None, reading=reading,
        history=InverterModeHistory(samples=()), automation_enabled=False,
    )
    assert result.samples == ()


@pytest.mark.asyncio
async def test_old_samples_pruned_at_yesterday_midnight():
    # Yesterday-local-midnight cutoff in UTC tz = NOW.date() - 1 day at 00:00.
    very_old = InverterModeChange(
        timestamp=NOW - timedelta(days=5),
        mode=StorageMode.StandBy, raw_state=1,
    )
    recent = InverterModeChange(
        timestamp=NOW - timedelta(hours=3),
        mode=StorageMode.GridCharge, raw_state=33,
    )
    mod = _module()
    result = await mod.tick(
        now=NOW, schedule=None,
        reading=_reading(StorageMode.GridCharge, reg=33),
        history=InverterModeHistory(samples=(very_old, recent)),
        automation_enabled=False,
    )
    assert very_old not in result.samples
    assert recent in result.samples


# ---------------------------------------------------------------------------
# Active dispatch path (automation ON)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dispatch_calls_apply_mode_with_current_slot_target():
    inv = _mock_inverter()
    mod = _module(inv)
    schedule = _schedule_with(StorageMode.GridCharge)
    await mod.tick(
        now=NOW, schedule=schedule,
        reading=_reading(StorageMode.StandBy, reg=1),
        history=InverterModeHistory(samples=()),
        automation_enabled=True,
    )
    inv.apply_mode.assert_awaited_once()
    target_mode = inv.apply_mode.await_args.args[0]
    assert target_mode == StorageMode.GridCharge


@pytest.mark.asyncio
async def test_dispatch_skipped_when_no_schedule():
    inv = _mock_inverter()
    mod = _module(inv)
    await mod.tick(
        now=NOW, schedule=None,
        reading=_reading(StorageMode.StandBy, reg=1),
        history=InverterModeHistory(samples=()),
        automation_enabled=True,
    )
    inv.apply_mode.assert_not_awaited()


@pytest.mark.asyncio
async def test_dispatch_skipped_when_no_slot_covers_now():
    inv = _mock_inverter()
    mod = _module(inv)
    # Build a schedule whose only slot is in the past.
    past_slot = ScheduleSlot(
        start=NOW - timedelta(hours=5), end=NOW - timedelta(hours=4),
        mode=StorageMode.GridCharge, power_kw=2.0,
        expected_soc_after=0.5, expected_profit_eur=0.1, reason="x",
    )
    schedule = Schedule(slots=[past_slot], total_expected_profit_eur=0.0,
                        degradation_cost_per_kwh=0.0, computed_at=NOW)
    await mod.tick(
        now=NOW, schedule=schedule,
        reading=_reading(StorageMode.StandBy, reg=1),
        history=InverterModeHistory(samples=()),
        automation_enabled=True,
    )
    inv.apply_mode.assert_not_awaited()


@pytest.mark.asyncio
async def test_current_target_returns_slot_mode():
    mod = _module()
    schedule = _schedule_with(StorageMode.SelfUse)
    assert mod.current_target(NOW, schedule) == StorageMode.SelfUse


@pytest.mark.asyncio
async def test_current_target_returns_none_when_no_schedule():
    assert _module().current_target(NOW, None) is None


# ---------------------------------------------------------------------------
# Manual StorageMode override
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_override_dispatches_overridden_mode_not_slot_mode():
    inv = _mock_inverter()
    mod = _module(inv)
    schedule = _schedule_with(StorageMode.SelfUse)
    await mod.tick(
        now=NOW, schedule=schedule,
        reading=_reading(StorageMode.SelfUse, reg=1),
        history=InverterModeHistory(samples=()),
        automation_enabled=True,
        mode_override=StorageMode.Discharge,
    )
    inv.apply_mode.assert_awaited_once()
    assert inv.apply_mode.await_args.args[0] == StorageMode.Discharge


@pytest.mark.asyncio
async def test_override_dispatches_when_no_schedule_slot_covers_now():
    inv = _mock_inverter()
    mod = _module(inv)
    await mod.tick(
        now=NOW, schedule=None,
        reading=_reading(StorageMode.StandBy, reg=1),
        history=InverterModeHistory(samples=()),
        automation_enabled=True,
        mode_override=StorageMode.GridCharge,
    )
    inv.apply_mode.assert_awaited_once()
    assert inv.apply_mode.await_args.args[0] == StorageMode.GridCharge


@pytest.mark.asyncio
async def test_override_dispatched_even_when_automation_off():
    """Operator override bypasses the automation_enabled gate (Phase 1)."""
    inv = _mock_inverter()
    mod = _module(inv)
    await mod.tick(
        now=NOW, schedule=_schedule_with(StorageMode.SelfUse),
        reading=_reading(StorageMode.SelfUse, reg=1),
        history=InverterModeHistory(samples=()),
        automation_enabled=False,
        mode_override=StorageMode.Discharge,
    )
    inv.apply_mode.assert_awaited_once()
    assert inv.apply_mode.await_args.args[0] == StorageMode.Discharge


@pytest.mark.asyncio
async def test_no_dispatch_when_automation_off_and_no_override():
    """With automation off and no override, the module stays observer-only."""
    inv = _mock_inverter()
    mod = _module(inv)
    await mod.tick(
        now=NOW, schedule=_schedule_with(StorageMode.SelfUse),
        reading=_reading(StorageMode.SelfUse, reg=1),
        history=InverterModeHistory(samples=()),
        automation_enabled=False,
        mode_override=None,
    )
    inv.apply_mode.assert_not_awaited()
    assert mod.last_dispatch_outcome == "automation_disabled"


@pytest.mark.asyncio
async def test_automation_disabled_surfaces_would_have_been_target():
    """A gated-off dispatch still reports the slot's mode as the target.

    Matches the ``last_dispatch_target`` contract — "set even when the dispatch
    was blocked" — so the panel can show "would have dispatched X".
    """
    inv = _mock_inverter()
    mod = _module(inv)
    await mod.tick(
        now=NOW, schedule=_schedule_with(StorageMode.GridCharge),
        reading=_reading(StorageMode.SelfUse, reg=1),
        history=InverterModeHistory(samples=()),
        automation_enabled=False,
        mode_override=None,
    )
    assert mod.last_dispatch_outcome == "automation_disabled"
    assert mod.last_dispatch_target == StorageMode.GridCharge


@pytest.mark.asyncio
async def test_automation_disabled_target_none_without_slot():
    """No covering schedule slot → no would-have-been target to surface."""
    inv = _mock_inverter()
    mod = _module(inv)
    await mod.tick(
        now=NOW, schedule=None,
        reading=_reading(StorageMode.SelfUse, reg=1),
        history=InverterModeHistory(samples=()),
        automation_enabled=False,
        mode_override=None,
    )
    assert mod.last_dispatch_outcome == "automation_disabled"
    assert mod.last_dispatch_target is None


@pytest.mark.asyncio
async def test_current_target_returns_override_when_set():
    mod = _module()
    schedule = _schedule_with(StorageMode.SelfUse)
    assert mod.current_target(
        NOW, schedule, mode_override=StorageMode.FeedIn,
    ) == StorageMode.FeedIn


@pytest.mark.asyncio
async def test_current_target_override_wins_even_without_schedule():
    mod = _module()
    assert mod.current_target(
        NOW, None, mode_override=StorageMode.Discharge,
    ) == StorageMode.Discharge


# ---------------------------------------------------------------------------
# Direct dispatch entry point (panel button — no full coordinator refresh)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dispatch_override_force_writes_the_override():
    """dispatch_override pushes the override straight to the inverter."""
    inv = _mock_inverter()
    mod = _module(inv)
    await mod.dispatch_override(
        now=NOW, schedule=None,
        mode_override=StorageMode.Discharge,
        automation_enabled=False,
    )
    inv.apply_mode.assert_awaited_once()
    assert inv.apply_mode.await_args.args[0] == StorageMode.Discharge
    # Force-write bypasses the solis_modbus readback cache, same as a tick.
    assert inv.apply_mode.await_args.kwargs.get("force") is True
    assert mod.last_dispatch_outcome == "ok"
    assert mod.last_commanded_mode == StorageMode.Discharge


@pytest.mark.asyncio
async def test_dispatch_override_release_falls_back_to_schedule_slot():
    """Releasing to sunsale (None) dispatches the current slot's mode at once."""
    inv = _mock_inverter()
    mod = _module(inv)
    await mod.dispatch_override(
        now=NOW, schedule=_schedule_with(StorageMode.GridCharge),
        mode_override=None,
        automation_enabled=True,
    )
    inv.apply_mode.assert_awaited_once()
    assert inv.apply_mode.await_args.args[0] == StorageMode.GridCharge


@pytest.mark.asyncio
async def test_dispatch_override_observer_only_when_off_and_released():
    """No override + automation off → observer-only, no write."""
    inv = _mock_inverter()
    mod = _module(inv)
    await mod.dispatch_override(
        now=NOW, schedule=_schedule_with(StorageMode.SelfUse),
        mode_override=None,
        automation_enabled=False,
    )
    inv.apply_mode.assert_not_awaited()
    assert mod.last_dispatch_outcome == "automation_disabled"


@pytest.mark.asyncio
async def test_dispatch_override_does_not_touch_automation_tracking():
    """An override press is not an automation toggle — reassert stays disarmed."""
    inv = _mock_inverter()
    mod = _module(inv)
    await mod.dispatch_override(
        now=NOW, schedule=None,
        mode_override=StorageMode.FeedIn,
        automation_enabled=True,
    )
    # tick's False→True re-assert bookkeeping is untouched by a direct dispatch.
    assert mod._reassert_next is False
    assert mod._last_automation_enabled is None


@pytest.mark.asyncio
async def test_dispatch_override_records_automation_flag_for_diagnostics():
    """The direct path still reports the live automation flag as a diagnostic.

    ``dispatch_override`` skips the tick-transition bookkeeping
    (``_last_automation_enabled`` stays ``None``), but the
    ``automation_enabled_at_last_dispatch`` diagnostic must reflect the flag
    passed to this very dispatch — not a stale value from a previous tick.
    """
    inv = _mock_inverter()
    mod = _module(inv)
    await mod.dispatch_override(
        now=NOW, schedule=None,
        mode_override=StorageMode.FeedIn,
        automation_enabled=True,
    )
    assert mod.automation_enabled_at_last_dispatch is True
    # The tick-transition field is deliberately left untouched.
    assert mod._last_automation_enabled is None


# ---------------------------------------------------------------------------
# Phase 2: commanded-mode tracking + verify loop
# ---------------------------------------------------------------------------


def _module_with_hass(inverter=None) -> InverterControlModule:
    """Build a module with a non-None hass so the verify scheduler runs."""
    return InverterControlModule(
        driver=_driver_for(inverter or _mock_inverter()),
        local_tz=UTC,
        hass=MagicMock(),
    )


class _ScheduledCallback:
    """Captures the most recent ``async_call_later`` invocation.

    Replaces the real helper for tests so we can verify (a) the verify-tick
    is scheduled with the right delay and (b) the captured async callback
    runs the correct read-back logic when manually fired.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[int, object]] = []
        self.cancels: int = 0

    def __call__(self, _hass, delay, callback):
        self.calls.append((delay, callback))

        def _cancel() -> None:
            self.cancels += 1

        return _cancel

    @property
    def last_callback(self):
        return self.calls[-1][1] if self.calls else None


@pytest.fixture
def call_later(monkeypatch):
    """Patch ``async_call_later`` in the control module for verify-loop tests."""
    sched = _ScheduledCallback()
    monkeypatch.setattr(
        "custom_components.sun_sale.outbound.inverter_control_module."
        "async_call_later",
        sched,
    )
    return sched


@pytest.mark.asyncio
async def test_commanded_change_force_writes_and_schedules_verify(call_later):
    inv = _mock_inverter()
    inv.get_storage_control_word = MagicMock(return_value=None)
    mod = _module_with_hass(inv)
    await mod.tick(
        now=NOW, schedule=_schedule_with(StorageMode.Discharge),
        reading=_reading(StorageMode.SelfUse, reg=1),
        history=InverterModeHistory(samples=()),
        automation_enabled=True,
    )
    inv.apply_mode.assert_awaited_once()
    assert inv.apply_mode.await_args.kwargs.get("force") is True
    assert mod.last_commanded_mode == StorageMode.Discharge
    assert mod.last_commanded_at == NOW
    assert mod.verify_state == "pending"
    assert len(call_later.calls) == 1
    assert call_later.calls[0][0] == 2  # _VERIFY_INITIAL_DELAY_S


@pytest.mark.asyncio
async def test_shutdown_cancels_pending_verify_and_drops_callback(call_later):
    """Shutdown must cancel the scheduled verify so no callback fires post-unload."""
    inv = _mock_inverter()
    on_change = MagicMock()
    mod = InverterControlModule(
        driver=_driver_for(inv),
        local_tz=UTC,
        hass=MagicMock(),
        on_state_change=on_change,
    )
    # Command a change so a verify-tick is scheduled (i.e. _verify_cancel set).
    await mod.tick(
        now=NOW, schedule=_schedule_with(StorageMode.Discharge),
        reading=_reading(StorageMode.SelfUse, reg=1),
        history=InverterModeHistory(samples=()),
        automation_enabled=True,
    )
    assert len(call_later.calls) == 1
    assert call_later.cancels == 0

    mod.shutdown()

    assert call_later.cancels == 1  # pending verify cancelled
    assert mod._verify_cancel is None
    assert mod._on_state_change is None  # no push into a torn-down coordinator
    # Idempotent — a second shutdown is a no-op, not a crash.
    mod.shutdown()
    assert call_later.cancels == 1


@pytest.mark.asyncio
async def test_unchanged_command_holds_without_rewriting(call_later):
    """Holding the same target re-asserts nothing — the mode is set once."""
    inv = _mock_inverter()
    mod = _module_with_hass(inv)
    # First tick commands Discharge — force-write, one verify scheduled.
    await mod.tick(
        now=NOW, schedule=_schedule_with(StorageMode.Discharge),
        reading=_reading(StorageMode.SelfUse, reg=1),
        history=InverterModeHistory(samples=()),
        automation_enabled=True,
    )
    assert inv.apply_mode.await_count == 1
    assert len(call_later.calls) == 1
    # Second tick same target — no write, no new verify, "holding" outcome.
    later = NOW + timedelta(minutes=5)
    await mod.tick(
        now=later, schedule=_schedule_with(StorageMode.Discharge, now=later),
        reading=_reading(StorageMode.Discharge, reg=2, ts=later),
        history=InverterModeHistory(samples=()),
        automation_enabled=True,
    )
    assert inv.apply_mode.await_count == 1  # no re-write
    assert mod.last_dispatch_outcome == "holding"
    assert len(call_later.calls) == 1  # no new schedule


@pytest.mark.asyncio
async def test_verify_tick_marks_state_ok_when_observed_matches(call_later):
    inv = _mock_inverter()
    mod = _module_with_hass(inv)
    spec_reg_for_discharge = mod._driver.spec_for(StorageMode.Discharge).reg_43110_value
    # Every register reads back its commanded value → full match.
    _wire_inverter_to_spec(inv, mod, StorageMode.Discharge)
    await mod.tick(
        now=NOW, schedule=_schedule_with(StorageMode.Discharge),
        reading=_reading(StorageMode.SelfUse, reg=1),
        history=InverterModeHistory(samples=()),
        automation_enabled=True,
    )
    # First poll fires at +2 s — observed already matches commanded, so we
    # land on "ok" without burning the rest of the window.
    await call_later.last_callback(NOW + timedelta(seconds=2))
    assert mod.verify_state == "ok"
    assert mod.last_verify_observed_reg == spec_reg_for_discharge
    assert mod.last_verify_at == NOW + timedelta(seconds=2)
    assert all(r["match"] for r in mod.register_status)


@pytest.mark.asyncio
async def test_verify_keeps_polling_within_window_on_mismatch(call_later):
    """Mismatch within the 30 s window must reschedule, not retry."""
    inv = _mock_inverter()
    inv.get_storage_control_word = MagicMock(return_value=0xDEAD)  # wrong reg
    mod = _module_with_hass(inv)
    await mod.tick(
        now=NOW, schedule=_schedule_with(StorageMode.Discharge),
        reading=_reading(StorageMode.SelfUse, reg=1),
        history=InverterModeHistory(samples=()),
        automation_enabled=True,
    )
    initial_write_count = inv.apply_mode.await_count
    # Fire several polls within the 30 s window — each should schedule the
    # next at +5 s without re-issuing the write.
    for elapsed in (2, 7, 12, 17, 22, 27):
        cb = call_later.last_callback
        await cb(NOW + timedelta(seconds=elapsed))
        assert mod.verify_state == "pending"
    assert inv.apply_mode.await_count == initial_write_count  # no retry yet
    # Each poll past the first scheduled a follow-up at the 5 s cadence.
    assert all(c[0] == 5 for c in call_later.calls[1:])


@pytest.mark.asyncio
async def test_verify_mismatch_retries_then_marks_mismatch(call_later):
    inv = _mock_inverter()
    inv.get_storage_control_word = MagicMock(return_value=0xDEAD)  # wrong reg
    mod = _module_with_hass(inv)
    await mod.tick(
        now=NOW, schedule=_schedule_with(StorageMode.Discharge),
        reading=_reading(StorageMode.SelfUse, reg=1),
        history=InverterModeHistory(samples=()),
        automation_enabled=True,
    )
    initial_write_count = inv.apply_mode.await_count
    # First window — fire a poll past the 30 s mark. This triggers the
    # single force-write retry and resets the window.
    await call_later.last_callback(NOW + timedelta(seconds=31))
    assert mod.verify_state == "pending"  # mid-retry, still polling
    assert inv.apply_mode.await_count == initial_write_count + 1
    assert inv.apply_mode.await_args.kwargs.get("force") is True
    # Retry window — fire a poll past the 30 s retry mark.
    await call_later.last_callback(NOW + timedelta(seconds=31 + 31))
    assert mod.verify_state == "mismatch"
    # No further retries.
    assert inv.apply_mode.await_count == initial_write_count + 1


@pytest.mark.asyncio
async def test_force_verify_now_noop_before_any_command(call_later):
    inv = _mock_inverter()
    inv.get_storage_control_word = MagicMock(return_value=None)
    mod = _module_with_hass(inv)
    await mod.force_verify_now()
    # No commanded mode → no read, no apply_mode call.
    inv.get_storage_control_word.assert_not_called()
    inv.apply_mode.assert_not_awaited()
    assert mod.verify_state is None


@pytest.mark.asyncio
async def test_force_verify_now_runs_verify_immediately(call_later):
    inv = _mock_inverter()
    mod = _module_with_hass(inv)
    _wire_inverter_to_spec(inv, mod, StorageMode.Discharge)
    # Establish a commanded mode first.
    await mod.tick(
        now=NOW, schedule=_schedule_with(StorageMode.Discharge),
        reading=_reading(StorageMode.SelfUse, reg=1),
        history=InverterModeHistory(samples=()),
        automation_enabled=True,
    )
    pending_before = call_later.cancels
    # Force-verify — should cancel pending scheduled verify and re-run now.
    await mod.force_verify_now()
    assert call_later.cancels == pending_before + 1
    assert mod.verify_state == "ok"


@pytest.mark.asyncio
async def test_new_command_cancels_pending_verify(call_later):
    inv = _mock_inverter()
    inv.get_storage_control_word = MagicMock(return_value=None)
    mod = _module_with_hass(inv)
    # First command — schedules verify@30s.
    await mod.tick(
        now=NOW, schedule=_schedule_with(StorageMode.Discharge),
        reading=_reading(StorageMode.SelfUse, reg=1),
        history=InverterModeHistory(samples=()),
        automation_enabled=True,
    )
    assert call_later.cancels == 0
    # Second command (different mode) — should cancel pending verify and
    # schedule a fresh one.
    later = NOW + timedelta(seconds=5)
    await mod.tick(
        now=later, schedule=_schedule_with(StorageMode.GridCharge, now=later),
        reading=_reading(StorageMode.SelfUse, reg=1, ts=later),
        history=InverterModeHistory(samples=()),
        automation_enabled=True,
    )
    assert call_later.cancels == 1
    assert len(call_later.calls) == 2
    assert mod.last_commanded_mode == StorageMode.GridCharge


# ---------------------------------------------------------------------------
# Phase 2.5: slow drift reconciliation + automation re-enable re-assert
# ---------------------------------------------------------------------------


async def _engage_ok(mod, inv, call_later, mode=StorageMode.Discharge, now=NOW):
    """Command ``mode`` and drive the verify loop to ``ok``.

    Leaves the inverter wired so every register reads back its commanded
    value — the steady "engaged" state drift reconciliation watches.
    """
    _wire_inverter_to_spec(inv, mod, mode)
    await mod.tick(
        now=now, schedule=_schedule_with(mode, now=now),
        reading=_reading(StorageMode.SelfUse, reg=1, ts=now),
        history=InverterModeHistory(samples=()), automation_enabled=True,
    )
    await call_later.last_callback(now + timedelta(seconds=2))
    assert mod.verify_state == "ok"


async def _hold_tick(mod, mode, minutes, automation_enabled=True):
    """Run one same-target holding tick ``minutes`` after NOW."""
    t = NOW + timedelta(minutes=minutes)
    await mod.tick(
        now=t, schedule=_schedule_with(mode, now=t),
        reading=_reading(mode, reg=2, ts=t),
        history=InverterModeHistory(samples=()),
        automation_enabled=automation_enabled,
    )


@pytest.mark.asyncio
async def test_drift_after_ok_reconciles_after_threshold_cycles(call_later):
    """An engaged mode that drifts is re-commanded once the debounce trips."""
    inv = _mock_inverter()
    mod = _module_with_hass(inv)
    await _engage_ok(mod, inv, call_later)
    assert inv.apply_mode.await_count == 1
    # Drift: the storage control word slips away from the commanded spec.
    inv.get_storage_control_word = MagicMock(return_value=0xDEAD)
    # First _DRIFT_RECONCILE_CYCLES-1 drifted ticks are debounced → holding.
    for i in range(1, _DRIFT_RECONCILE_CYCLES):
        await _hold_tick(mod, StorageMode.Discharge, minutes=5 * i)
        assert mod.last_dispatch_outcome == "holding"
        assert inv.apply_mode.await_count == 1
    # The threshold-th consecutive drifted tick re-commands.
    await _hold_tick(mod, StorageMode.Discharge, minutes=5 * _DRIFT_RECONCILE_CYCLES)
    assert mod.last_dispatch_outcome == "reconcile"
    assert inv.apply_mode.await_count == 2
    assert inv.apply_mode.await_args.kwargs.get("force") is True
    assert mod.verify_state == "pending"  # reconcile restarts the verify loop


@pytest.mark.asyncio
async def test_single_drift_cycle_resets_counter_on_recovery(call_later):
    """A drift that clears before the threshold must not carry over."""
    inv = _mock_inverter()
    mod = _module_with_hass(inv)
    await _engage_ok(mod, inv, call_later)
    spec_reg = mod._driver.spec_for(StorageMode.Discharge).reg_43110_value
    # One drifted tick (counter → 1, below threshold of 2).
    inv.get_storage_control_word = MagicMock(return_value=0xDEAD)
    await _hold_tick(mod, StorageMode.Discharge, minutes=5)
    assert mod.last_dispatch_outcome == "holding"
    # Recover: register matches again → counter resets.
    inv.get_storage_control_word = MagicMock(return_value=spec_reg)
    await _hold_tick(mod, StorageMode.Discharge, minutes=10)
    assert mod.last_dispatch_outcome == "holding"
    # Drift once more — because the counter reset, a single cycle is again
    # below threshold and must not reconcile.
    inv.get_storage_control_word = MagicMock(return_value=0xDEAD)
    await _hold_tick(mod, StorageMode.Discharge, minutes=15)
    assert mod.last_dispatch_outcome == "holding"
    assert inv.apply_mode.await_count == 1  # never re-commanded


@pytest.mark.asyncio
async def test_total_readback_blackout_retries_the_write(call_later):
    """A command issued into an integration restart is re-written once.

    Every row unreadable means the write itself probably never landed —
    ``EntityActuator`` logs and swallows a service call against an unavailable
    entity — so one re-write is the only way to find out. Seen live: a mode
    commanded 10 s after an HA restart vanished silently and was never retried.
    """
    inv = _mock_inverter()  # every readback None → total blackout
    mod = _module_with_hass(inv)
    await mod.tick(
        now=NOW, schedule=_schedule_with(StorageMode.Discharge),
        reading=_reading(StorageMode.SelfUse, reg=1),
        history=InverterModeHistory(samples=()), automation_enabled=True,
    )
    assert inv.apply_mode.await_count == 1
    await call_later.last_callback(NOW + timedelta(seconds=31))
    assert inv.apply_mode.await_count == 2  # blackout → one retry
    assert mod.verify_state == "pending"
    # Entities come back, matching the command → the retry confirms.
    _wire_inverter_to_spec(inv, mod, StorageMode.Discharge)
    await call_later.last_callback(NOW + timedelta(seconds=33))
    assert mod.verify_state == "ok"


@pytest.mark.asyncio
async def test_partial_outage_does_not_retry(call_later):
    """Some rows matching proves the write landed — no retry, verdict ``unknown``."""
    inv = _mock_inverter()
    mod = _module_with_hass(inv)
    _wire_inverter_to_spec(inv, mod, StorageMode.Discharge)
    inv.get_charge_current_a = MagicMock(return_value=None)
    inv.get_discharge_current_a = MagicMock(return_value=None)
    await mod.tick(
        now=NOW, schedule=_schedule_with(StorageMode.Discharge),
        reading=_reading(StorageMode.SelfUse, reg=1),
        history=InverterModeHistory(samples=()), automation_enabled=True,
    )
    await call_later.last_callback(NOW + timedelta(seconds=31))
    assert mod.verify_state == "unknown"
    assert inv.apply_mode.await_count == 1


@pytest.mark.asyncio
async def test_drift_reconciles_from_unknown_verify_state(call_later):
    """One unreadable row must not disable drift recovery for the readable ones.

    With the battery-current entities unavailable, ``verify_state`` sticks at
    ``unknown`` forever. A control point that *is* readable and disagrees is
    still real drift — conditioning reconciliation on ``ok`` alone left it
    unrecoverable until the next slot boundary.
    """
    inv = _mock_inverter()
    mod = _module_with_hass(inv)
    _wire_inverter_to_spec(inv, mod, StorageMode.Discharge)
    inv.get_charge_current_a = MagicMock(return_value=None)
    inv.get_discharge_current_a = MagicMock(return_value=None)
    await mod.tick(
        now=NOW, schedule=_schedule_with(StorageMode.Discharge),
        reading=_reading(StorageMode.SelfUse, reg=1),
        history=InverterModeHistory(samples=()), automation_enabled=True,
    )
    await call_later.last_callback(NOW + timedelta(seconds=31))
    assert mod.verify_state == "unknown"
    assert inv.apply_mode.await_count == 1
    # Now the RC selector reverts inverter-side — readable, and wrong.
    inv.get_rc_adjustment_value = MagicMock(return_value=0)
    for i in range(1, _DRIFT_RECONCILE_CYCLES):
        await _hold_tick(mod, StorageMode.Discharge, minutes=5 * i)
        assert mod.last_dispatch_outcome == "holding"
    await _hold_tick(mod, StorageMode.Discharge, minutes=5 * _DRIFT_RECONCILE_CYCLES)
    assert mod.last_dispatch_outcome == "reconcile"
    assert inv.apply_mode.await_count == 2


@pytest.mark.asyncio
async def test_reconcile_skipped_while_verify_pending(call_later):
    """Drift reconciliation defers to the verify loop while it owns the window."""
    inv = _mock_inverter()
    inv.get_storage_control_word = MagicMock(return_value=0xDEAD)  # never matches
    mod = _module_with_hass(inv)
    await mod.tick(
        now=NOW, schedule=_schedule_with(StorageMode.Discharge),
        reading=_reading(StorageMode.SelfUse, reg=1),
        history=InverterModeHistory(samples=()), automation_enabled=True,
    )
    assert mod.verify_state == "pending"
    # Several drifted holding ticks while verify is still pending → no rewrite.
    for i in range(1, _DRIFT_RECONCILE_CYCLES + 3):
        await _hold_tick(mod, StorageMode.Discharge, minutes=5 * i)
        assert mod.last_dispatch_outcome == "holding"
    assert inv.apply_mode.await_count == 1


@pytest.mark.asyncio
async def test_reconcile_skipped_while_verify_mismatch(call_later):
    """A terminal mismatch is not re-spammed by the drift path."""
    inv = _mock_inverter()
    inv.get_storage_control_word = MagicMock(return_value=0xDEAD)
    mod = _module_with_hass(inv)
    await mod.tick(
        now=NOW, schedule=_schedule_with(StorageMode.Discharge),
        reading=_reading(StorageMode.SelfUse, reg=1),
        history=InverterModeHistory(samples=()), automation_enabled=True,
    )
    # Drive the verify loop to its terminal mismatch (retry, then give up).
    await call_later.last_callback(NOW + timedelta(seconds=31))
    await call_later.last_callback(NOW + timedelta(seconds=62))
    assert mod.verify_state == "mismatch"
    writes = inv.apply_mode.await_count  # initial + one retry
    # Continued drift across many holding ticks must not re-command.
    for i in range(1, _DRIFT_RECONCILE_CYCLES + 3):
        await _hold_tick(mod, StorageMode.Discharge, minutes=5 * i)
        assert mod.last_dispatch_outcome == "holding"
        assert mod.verify_state == "mismatch"
    assert inv.apply_mode.await_count == writes


@pytest.mark.asyncio
async def test_mismatch_self_heals_when_registers_reconverge(call_later):
    """A stale mismatch flips back to ok once the inverter matches again."""
    inv = _mock_inverter()
    inv.get_storage_control_word = MagicMock(return_value=0xDEAD)
    mod = _module_with_hass(inv)
    await mod.tick(
        now=NOW, schedule=_schedule_with(StorageMode.Discharge),
        reading=_reading(StorageMode.SelfUse, reg=1),
        history=InverterModeHistory(samples=()), automation_enabled=True,
    )
    await call_later.last_callback(NOW + timedelta(seconds=31))
    await call_later.last_callback(NOW + timedelta(seconds=62))
    assert mod.verify_state == "mismatch"
    writes = inv.apply_mode.await_count
    # Inverter returns to the commanded spec (operator fixed it / comms back).
    _wire_inverter_to_spec(inv, mod, StorageMode.Discharge)
    await _hold_tick(mod, StorageMode.Discharge, minutes=5)
    assert mod.verify_state == "ok"
    assert mod.last_dispatch_outcome == "holding"
    assert inv.apply_mode.await_count == writes  # self-heal issues no write


@pytest.mark.asyncio
async def test_automation_reenable_reasserts_held_mode(call_later):
    """Toggling automation off→on re-commands the held mode (no drift needed)."""
    inv = _mock_inverter()
    mod = _module_with_hass(inv)
    await _engage_ok(mod, inv, call_later)
    assert inv.apply_mode.await_count == 1
    # Automation OFF — observer-only, no rewrite, commanded truth preserved.
    await _hold_tick(mod, StorageMode.Discharge, minutes=5, automation_enabled=False)
    assert mod.last_dispatch_outcome == "automation_disabled"
    assert inv.apply_mode.await_count == 1
    # Automation back ON — re-assert even though the target is unchanged and
    # the registers never drifted.
    await _hold_tick(mod, StorageMode.Discharge, minutes=10, automation_enabled=True)
    assert mod.last_dispatch_outcome == "reconcile"
    assert inv.apply_mode.await_count == 2
    assert mod.verify_state == "pending"


@pytest.mark.asyncio
async def test_first_tick_does_not_spuriously_reassert(call_later):
    """The None→True automation start must not be read as a re-enable."""
    inv = _mock_inverter()
    mod = _module_with_hass(inv)
    # First-ever tick with automation already on commands once (a genuine
    # commanded change), not a reconcile.
    await mod.tick(
        now=NOW, schedule=_schedule_with(StorageMode.Discharge),
        reading=_reading(StorageMode.SelfUse, reg=1),
        history=InverterModeHistory(samples=()), automation_enabled=True,
    )
    assert mod.last_dispatch_outcome == "ok"
    assert inv.apply_mode.await_count == 1


# ---------------------------------------------------------------------------
# RC deadman keep-alive (registers 43132 / 43282 / 43128)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_holding_engaged_rc_mode_refreshes_deadman(call_later):
    """Every ok-holding tick re-asserts the RC registers of the held mode."""
    inv = _mock_inverter()
    mod = _module_with_hass(inv)
    await _engage_ok(mod, inv, call_later)  # Discharge — RC-backed
    assert inv.refresh_rc.await_count == 0  # the initial apply wrote a full window
    await _hold_tick(mod, StorageMode.Discharge, minutes=5)
    assert mod.last_dispatch_outcome == "holding"
    assert inv.refresh_rc.await_count == 1
    assert inv.refresh_rc.await_args.args[0] == mod._driver.spec_for(StorageMode.Discharge)
    await _hold_tick(mod, StorageMode.Discharge, minutes=10)
    assert inv.refresh_rc.await_count == 2


@pytest.mark.asyncio
async def test_rc_refresh_runs_regardless_of_verify_state(call_later):
    """The deadman keeps running through pending and a terminal mismatch.

    ``verify_state`` says nothing about whether the volatile RC function is
    about to expire, and a mismatch is often the RC selector itself having
    reverted — the very drop this re-arm repairs. Gating the keep-alive on
    ``ok`` let a commanded Discharge expire minutes in while every register
    still read "engaged".
    """
    inv = _mock_inverter()
    inv.get_storage_control_word = MagicMock(return_value=0xDEAD)  # never matches
    mod = _module_with_hass(inv)
    await mod.tick(
        now=NOW, schedule=_schedule_with(StorageMode.Discharge),
        reading=_reading(StorageMode.SelfUse, reg=1),
        history=InverterModeHistory(samples=()), automation_enabled=True,
    )
    assert mod.verify_state == "pending"
    await _hold_tick(mod, StorageMode.Discharge, minutes=5)
    assert inv.refresh_rc.await_count == 1
    # Drive to terminal mismatch — the keep-alive still re-arms.
    await call_later.last_callback(NOW + timedelta(seconds=31))
    await call_later.last_callback(NOW + timedelta(seconds=62))
    assert mod.verify_state == "mismatch"
    await _hold_tick(mod, StorageMode.Discharge, minutes=10)
    assert inv.refresh_rc.await_count == 2


@pytest.mark.asyncio
async def test_register_status_rc_enable_row_only_for_rc_modes(call_later):
    """RC-backed modes expose the 43132 selector row; passive modes don't."""
    inv = _mock_inverter()
    mod = _module_with_hass(inv)
    await _engage_ok(mod, inv, call_later, mode=StorageMode.Discharge)
    rows = {r["name"]: r for r in mod.register_status}
    assert "rc_enable" in rows
    assert rows["rc_enable"]["match"] is True
    await _engage_ok(mod, inv, call_later, mode=StorageMode.SelfUse, now=NOW + timedelta(minutes=15))
    assert "rc_enable" not in {r["name"] for r in mod.register_status}


@pytest.mark.asyncio
async def test_register_status_rc_enable_flags_dropped_selector(call_later):
    """A selector that reads OFF shows as a mismatching row."""
    inv = _mock_inverter()
    mod = _module_with_hass(inv)
    await _engage_ok(mod, inv, call_later, mode=StorageMode.Discharge)
    inv.get_rc_adjustment_value = MagicMock(return_value=0)  # dropped to OFF
    await _hold_tick(mod, StorageMode.Discharge, minutes=5)
    rows = {r["name"]: r for r in mod.register_status}
    assert rows["rc_enable"]["match"] is False


# ---------------------------------------------------------------------------
# register_panel: always-populated canonical comparison + observed_mode
# ---------------------------------------------------------------------------


def test_register_panel_populated_before_any_command():
    """register_panel surfaces live observed values even with no commanded mode.

    The whole point of the panel view: register values must be visible (with
    no target to compare against) before any dispatch and when the observed
    bitmask maps to no named mode.
    """
    inv = _mock_inverter()
    inv.get_storage_control_word = MagicMock(return_value=99)  # maps to no mode
    inv.get_charge_current_a = MagicMock(return_value=12.5)
    mod = _module(inv)
    assert mod.last_commanded_mode is None
    rows = {r["name"]: r for r in mod.register_panel}
    # The full canonical set is present, observed-only (no target).
    assert {"reg_43110", "charge_a", "discharge_a", "export_limit_w",
            "rc_setpoint_w"} <= set(rows)
    assert rows["reg_43110"]["observed"] == 99
    assert rows["reg_43110"]["desired"] is None
    assert rows["reg_43110"]["match"] is None          # no target → neutral
    assert rows["charge_a"]["observed"] == 12.5
    # No RC-backed command → no selector row in the always-on set.
    assert "rc_enable" not in rows


@pytest.mark.asyncio
async def test_register_panel_pairs_target_with_observed_when_commanded(call_later):
    """Once a mode is commanded, register_panel pairs spec target vs observed."""
    inv = _mock_inverter()
    mod = _module_with_hass(inv)
    _wire_inverter_to_spec(inv, mod, StorageMode.GridCharge)
    spec = mod._driver.spec_for(StorageMode.GridCharge)
    await mod.tick(
        now=NOW, schedule=_schedule_with(StorageMode.GridCharge),
        reading=_reading(StorageMode.SelfUse, reg=1),
        history=InverterModeHistory(samples=()), automation_enabled=True,
    )
    rows = {r["name"]: r for r in mod.register_panel}
    assert rows["reg_43110"]["desired"] == spec.reg_43110_value
    assert rows["reg_43110"]["observed"] == spec.reg_43110_value
    assert rows["reg_43110"]["match"] is True
    # GridCharge is RC-backed → the 43132 selector row participates.
    assert "rc_enable" in rows
    assert rows["rc_enable"]["match"] is True


@pytest.mark.asyncio
async def test_register_status_is_constrained_subset_of_panel(call_later):
    """register_status == the panel rows that carry a target (desired not None)."""
    inv = _mock_inverter()
    mod = _module_with_hass(inv)
    _wire_inverter_to_spec(inv, mod, StorageMode.SelfUse)
    await mod.tick(
        now=NOW, schedule=_schedule_with(StorageMode.SelfUse),
        reading=_reading(StorageMode.SelfUse, reg=1),
        history=InverterModeHistory(samples=()), automation_enabled=True,
    )
    status_names = [r["name"] for r in mod.register_status]
    constrained = [r["name"] for r in mod.register_panel if r["desired"] is not None]
    assert status_names == constrained
    # Every status row has a concrete (non-None) match — never the neutral state.
    assert all(r["match"] is not None for r in mod.register_status)


def test_observed_mode_decodes_from_live_readbacks():
    """observed_mode decodes the live register cache independent of any command."""
    inv = _mock_inverter()
    mod = _module(inv)
    # Bitmask 33 → GridCharge regardless of currents.
    inv.get_storage_control_word = MagicMock(return_value=33)
    assert mod.observed_mode is StorageMode.GridCharge
    # Unreadable register → UNKNOWN.
    inv.get_storage_control_word = MagicMock(return_value=None)
    assert mod.observed_mode is StorageMode.UNKNOWN


# ---------------------------------------------------------------------------
# Unreadable ≠ drifted (capability seam, phase 2)
#
# An entity that stops publishing must not read as register drift. The live
# 2026-08-03 failure: solis_modbus stopped publishing 43117/43118, every
# targeted current row went observed=None, and because ``match=False`` covered
# both "wrong" and "unreadable" the module treated a comms gap as a control
# fault — pinning ``_registers_drifted()`` True, starving the stale-verdict
# self-heal, and burning two force-writes plus an ERROR per slot boundary.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unreadable_registers_do_not_count_as_drift(call_later):
    """Currents going unavailable must not trigger reconcile re-writes."""
    inv = _mock_inverter()
    mod = _module_with_hass(inv)
    await _engage_ok(mod, inv, call_later)
    assert inv.apply_mode.await_count == 1

    # The two current registers stop being published; everything else still reads.
    inv.get_charge_current_a = MagicMock(return_value=None)
    inv.get_discharge_current_a = MagicMock(return_value=None)

    # Well past the drift debounce: still holding, never re-commanded.
    for i in range(1, _DRIFT_RECONCILE_CYCLES + 3):
        await _hold_tick(mod, StorageMode.Discharge, minutes=5 * i)
        assert mod.last_dispatch_outcome == "holding"
    assert inv.apply_mode.await_count == 1
    assert mod.verify_state == "ok"


@pytest.mark.asyncio
async def test_unreadable_rows_report_unknown_status(call_later):
    """The panel payload distinguishes unreadable from wrong."""
    inv = _mock_inverter()
    mod = _module_with_hass(inv)
    await _engage_ok(mod, inv, call_later)
    inv.get_charge_current_a = MagicMock(return_value=None)
    await _hold_tick(mod, StorageMode.Discharge, minutes=5)

    rows = {r["name"]: r for r in mod.register_status}
    assert rows["charge_a"]["status"] == "unknown"
    assert rows["reg_43110"]["status"] == "match"
    # Legacy boolean stays available and falsy for the unreadable row.
    assert rows["charge_a"]["match"] is False


@pytest.mark.asyncio
async def test_verify_reports_unknown_not_mismatch_when_only_unreadable(call_later):
    """A comms gap during verify yields ``unknown`` and issues no retry.

    Re-writing a register we cannot read proves nothing, so the retry is skipped
    entirely — the old code force-wrote twice and then declared ``mismatch``.
    """
    inv = _mock_inverter()
    mod = _module_with_hass(inv)
    # reg_43110 matches; the currents this mode targets are unreadable.
    spec = mod._driver.spec_for(StorageMode.SelfUse)
    inv.get_storage_control_word = MagicMock(return_value=spec.reg_43110_value)
    inv.get_backflow_power_w = MagicMock(return_value=spec.export_limit_w)
    inv.get_rc_setpoint_w = MagicMock(return_value=spec.rc_setpoint_w)
    inv.get_rc_adjustment_value = MagicMock(return_value=0)

    await mod.tick(
        now=NOW, schedule=_schedule_with(StorageMode.SelfUse),
        reading=_reading(StorageMode.SelfUse, reg=1),
        history=InverterModeHistory(samples=()), automation_enabled=True,
    )
    assert inv.apply_mode.await_count == 1
    # Exhaust the verify window.
    await call_later.last_callback(NOW + timedelta(seconds=_VERIFY_WINDOW_S + 5))
    assert mod.verify_state == "unknown"
    assert inv.apply_mode.await_count == 1  # no retry issued


@pytest.mark.asyncio
async def test_unknown_verify_clears_to_ok_only_on_positive_confirmation(call_later):
    """``unknown`` needs every row read back and matching before it clears.

    "Not drifted" is insufficient — an unreadable row is also not drifted, so
    accepting that would flip the badge green with no evidence.
    """
    inv = _mock_inverter()
    mod = _module_with_hass(inv)
    spec = mod._driver.spec_for(StorageMode.SelfUse)
    inv.get_storage_control_word = MagicMock(return_value=spec.reg_43110_value)
    inv.get_backflow_power_w = MagicMock(return_value=spec.export_limit_w)
    inv.get_rc_setpoint_w = MagicMock(return_value=spec.rc_setpoint_w)
    inv.get_rc_adjustment_value = MagicMock(return_value=0)
    await mod.tick(
        now=NOW, schedule=_schedule_with(StorageMode.SelfUse),
        reading=_reading(StorageMode.SelfUse, reg=1),
        history=InverterModeHistory(samples=()), automation_enabled=True,
    )
    await call_later.last_callback(NOW + timedelta(seconds=_VERIFY_WINDOW_S + 5))
    assert mod.verify_state == "unknown"

    # Still unreadable → stays unknown, no false green.
    await _hold_tick(mod, StorageMode.SelfUse, minutes=5)
    assert mod.verify_state == "unknown"

    # Registers come back and agree → now it may clear.
    _wire_inverter_to_spec(inv, mod, StorageMode.SelfUse)
    await _hold_tick(mod, StorageMode.SelfUse, minutes=10)
    assert mod.verify_state == "ok"


@pytest.mark.asyncio
async def test_genuine_drift_still_reconciles_after_seam_change(call_later):
    """Guard: making unreadable benign must not disarm real drift detection."""
    inv = _mock_inverter()
    mod = _module_with_hass(inv)
    await _engage_ok(mod, inv, call_later)
    # A readable-but-wrong current is drift, and must still be re-commanded.
    inv.get_charge_current_a = MagicMock(return_value=1.0)
    for i in range(1, _DRIFT_RECONCILE_CYCLES):
        await _hold_tick(mod, StorageMode.Discharge, minutes=5 * i)
        assert mod.last_dispatch_outcome == "holding"
    await _hold_tick(mod, StorageMode.Discharge, minutes=5 * _DRIFT_RECONCILE_CYCLES)
    assert mod.last_dispatch_outcome == "reconcile"
    assert inv.apply_mode.await_count == 2


# ---------------------------------------------------------------------------
# Wake rules: start, no command, unload
# ---------------------------------------------------------------------------


def _recording_inverter(power_on_answers: list) -> tuple[MagicMock, list[str]]:
    """An inverter whose power-on answers come from a script and whose writes are recorded.

    Each ``restore_power`` pops the next answer (``True`` on, ``None`` unknown).
    """
    inv = _mock_inverter()
    writes: list[str] = []

    async def restore_power(adopt: bool = False, fresh: bool = False):
        writes.append("power_on")
        return power_on_answers.pop(0) if power_on_answers else True

    async def apply_mode(mode, _spec, force=False):
        writes.append(f"mode_{mode.value}")

    inv.restore_power = restore_power
    inv.apply_mode = apply_mode
    return inv, writes


async def _tick(
    mod: InverterControlModule, schedule, automation_enabled=True, minutes=0,
    override=None, standby_in_use=False,
):
    await mod.tick(
        now=NOW + timedelta(minutes=minutes), schedule=schedule,
        reading=_reading(StorageMode.StandBy, reg=1),
        history=InverterModeHistory(samples=()),
        automation_enabled=automation_enabled, mode_override=override,
        standby_in_use=standby_in_use,
    )


async def test_first_tick_wakes_the_inverter_and_then_dispatches_standby():
    inv, writes = _recording_inverter([True])
    mod = _module(inv)

    await _tick(mod, _schedule_with(StorageMode.StandBy))

    assert writes == ["power_on", "mode_stand_by"], "start wake must come before the first command"


async def test_start_wake_is_retried_each_tick_while_the_power_state_is_unknown_then_stops():
    inv, writes = _recording_inverter([None, None, True])
    mod = _module(inv)
    schedule = _schedule_with(StorageMode.StandBy)

    await _tick(mod, schedule, minutes=0)
    await _tick(mod, schedule, minutes=5)
    await _tick(mod, schedule, minutes=10)
    wakes_while_unknown_and_first_success = writes.count("power_on")
    await _tick(mod, schedule, minutes=15)
    await _tick(mod, schedule, minutes=20)

    assert wakes_while_unknown_and_first_success == 3
    assert writes.count("power_on") == 3, "a successful start wake must not repeat on later ticks"


async def test_late_start_wake_recommands_a_standby_hold_written_before_it():
    inv, writes = _recording_inverter([None, True])
    mod = _module(inv)
    schedule = _schedule_with(StorageMode.StandBy)

    await _tick(mod, schedule, minutes=0)
    await _tick(mod, schedule, minutes=5)

    assert writes == ["power_on", "mode_stand_by", "power_on", "mode_stand_by"]


async def test_a_failing_start_wake_does_not_stop_the_dispatch():
    inv = _mock_inverter()
    inv.restore_power = AsyncMock(side_effect=RuntimeError("modbus down"))
    mod = _module(inv)
    inv.apply_mode = AsyncMock()

    await _tick(mod, _schedule_with(StorageMode.SelfUse))

    inv.apply_mode.assert_awaited_once()


async def test_automation_off_without_override_wakes_and_writes_nothing_else():
    inv, writes = _recording_inverter([])
    mod = _module(inv)

    await _tick(mod, _schedule_with(StorageMode.StandBy), automation_enabled=False)

    assert writes == ["power_on"]
    assert mod.last_dispatch_outcome == "automation_disabled"


async def test_a_tick_with_no_schedule_slot_wakes_and_writes_nothing_else():
    inv, writes = _recording_inverter([])
    mod = _module(inv)

    await _tick(mod, None)

    assert writes == ["power_on"]
    assert mod.last_dispatch_outcome == "no_target"


async def test_automation_off_wakes_on_every_tick():
    inv, writes = _recording_inverter([])
    mod = _module(inv)
    schedule = _schedule_with(StorageMode.StandBy)

    await _tick(mod, schedule, automation_enabled=False, minutes=0)
    await _tick(mod, schedule, automation_enabled=False, minutes=5)

    assert writes == ["power_on", "power_on"]


async def test_an_override_with_automation_off_dispatches_and_does_not_take_the_idle_wake():
    inv, writes = _recording_inverter([])
    mod = _module(inv)

    await _tick(mod, None, automation_enabled=False, override=StorageMode.StandBy)

    assert writes == ["power_on", "mode_stand_by"]


async def test_release_for_unload_wakes_the_inverter():
    inv, writes = _recording_inverter([])
    mod = _module(inv)

    await mod.release_for_unload()

    assert writes == ["power_on"]


async def test_release_for_unload_swallows_a_failing_wake():
    inv = _mock_inverter()
    inv.restore_power = AsyncMock(side_effect=RuntimeError("modbus down"))
    mod = _module(inv)

    await mod.release_for_unload()


async def test_wake_never_runs_while_a_dispatch_write_is_in_flight():
    """Driver double with no lock of its own, so only the module's lock can serialise."""
    log: list[str] = []
    write_started = asyncio.Event()
    finish_write = asyncio.Event()

    async def apply_mode(mode, _spec, force=False):
        log.append("write_start")
        write_started.set()
        await finish_write.wait()
        log.append("write_end")

    async def wake(fresh: bool = False, adopt: bool = False) -> bool:
        log.append("wake")
        return True

    driver = MagicMock()
    driver.spec_for = MagicMock(return_value=object())
    driver.control_surface = MagicMock(return_value=[])
    driver.apply_mode = apply_mode
    driver.wake = wake
    mod = InverterControlModule(driver=driver, local_tz=UTC)
    # Past the start wake, so the only wake left is the one released for unload.
    await mod._wake_without_command("test setup")
    log.clear()

    dispatching = asyncio.create_task(_tick(mod, _schedule_with(StorageMode.SelfUse)))
    await write_started.wait()
    releasing = asyncio.create_task(mod.release_for_unload())
    for _ in range(5):
        await asyncio.sleep(0)
    finish_write.set()
    await asyncio.gather(dispatching, releasing)

    assert log == ["write_start", "write_end", "wake"]


async def test_start_wake_writes_nothing_on_a_restored_power_state_and_stays_pending():
    from tests.test_inverter_solis import POWER_ENTITY_IDS, POWER_SWITCH, _call_targets, _State
    from tests.test_solis_driver import _stack

    drv, hass = _stack("222")
    power_entity = POWER_ENTITY_IDS["power_state"]
    # 222 restored from before sunSale started, never reported since.
    hass._states[power_entity] = _State("222", last_reported=datetime(2020, 1, 1, tzinfo=UTC))
    mod = InverterControlModule(driver=drv, local_tz=UTC)
    schedule = _schedule_with(StorageMode.StandBy)

    await _tick(mod, schedule, minutes=0, standby_in_use=True)
    await _tick(mod, schedule, minutes=5, standby_in_use=True)
    assert ("turn_on", POWER_SWITCH) not in _call_targets(hass)

    hass._states[power_entity] = _State("222", last_reported=datetime(2099, 1, 1, tzinfo=UTC))
    await _tick(mod, schedule, minutes=10, standby_in_use=True)
    assert ("turn_on", POWER_SWITCH) in _call_targets(hass)


# --- Own power-off versus a power-off from outside --------------------------- #

_FRESH = datetime(2099, 1, 1, tzinfo=UTC)


def _real_stack(power: str, mode_in_registers: StorageMode):
    """Return (module, hass) over a real controller, registers already at ``mode``."""
    from tests.test_inverter_solis import SOLIS_ENTITY_IDS, _State
    from tests.test_solis_driver import _stack

    drv, hass = _stack(power)
    reg = drv.effective_spec(mode_in_registers).reg_43110_value
    hass._states[SOLIS_ENTITY_IDS["storage_control_readback"]] = _State(str(reg))
    return InverterControlModule(driver=drv, local_tz=UTC), hass


def _set_power_readback(hass, raw: str) -> None:
    from tests.test_inverter_solis import POWER_ENTITY_IDS, _State

    hass._states[POWER_ENTITY_IDS["power_state"]] = _State(raw, last_reported=_FRESH)


def _power_writes(hass) -> list[str]:
    from tests.test_inverter_solis import POWER_SWITCH, _call_targets

    return [svc for svc, entity in _call_targets(hass) if entity == POWER_SWITCH]


def _two_slots(first: StorageMode, second: StorageMode) -> Schedule:
    """Slot 1 covers minutes -10..+20 of NOW, slot 2 minutes +20..+50."""
    def slot(start_min: int, end_min: int, mode: StorageMode) -> ScheduleSlot:
        return ScheduleSlot(
            start=NOW + timedelta(minutes=start_min), end=NOW + timedelta(minutes=end_min),
            mode=mode, power_kw=2.0, expected_soc_after=0.5, expected_profit_eur=0.1,
            reason="test",
        )
    return Schedule(
        slots=[slot(-10, 20, first), slot(20, 50, second)],
        total_expected_profit_eur=0.1, degradation_cost_per_kwh=0.02, computed_at=NOW,
    )


async def test_an_outside_power_off_is_not_repaired_inside_the_slot():
    mod, hass = _real_stack("222", StorageMode.SelfUse)
    schedule = _two_slots(StorageMode.SelfUse, StorageMode.SelfUse)

    for minutes in (0, 5, 10, 15):
        await _tick(mod, schedule, minutes=minutes)

    assert _power_writes(hass) == []


async def test_an_outside_power_off_is_undone_once_at_the_next_slot_change():
    mod, hass = _real_stack("222", StorageMode.SelfUse)
    schedule = _two_slots(StorageMode.SelfUse, StorageMode.SelfUse)
    for minutes in (0, 5, 10, 15):
        await _tick(mod, schedule, minutes=minutes)

    await _tick(mod, schedule, minutes=25)

    assert _power_writes(hass) == ["turn_on"]


async def test_an_outside_power_off_is_undone_at_a_slot_change_that_changes_the_mode():
    mod, hass = _real_stack("222", StorageMode.SelfUse)
    schedule = _two_slots(StorageMode.SelfUse, StorageMode.GridCharge)
    for minutes in (0, 5, 10, 15):
        await _tick(mod, schedule, minutes=minutes)

    await _tick(mod, schedule, minutes=25)

    assert "turn_on" in _power_writes(hass)


async def test_a_mid_slot_override_press_does_not_power_on_an_outside_power_off():
    mod, hass = _real_stack("222", StorageMode.SelfUse)
    schedule = _two_slots(StorageMode.SelfUse, StorageMode.SelfUse)
    await _tick(mod, schedule, minutes=0)

    await mod.dispatch_override(
        NOW + timedelta(minutes=5), schedule, StorageMode.GridCharge, automation_enabled=True,
    )

    assert _power_writes(hass) == []


async def test_a_slot_change_under_an_override_does_not_power_on():
    mod, hass = _real_stack("222", StorageMode.SelfUse)
    schedule = _two_slots(StorageMode.SelfUse, StorageMode.SelfUse)
    await _tick(mod, schedule, minutes=0, override=StorageMode.SelfUse)

    await _tick(mod, schedule, minutes=25, override=StorageMode.SelfUse)

    assert _power_writes(hass) == []


async def test_a_slot_change_with_automation_off_does_not_power_on_an_outside_power_off():
    mod, hass = _real_stack("222", StorageMode.SelfUse)
    schedule = _two_slots(StorageMode.SelfUse, StorageMode.SelfUse)
    await _tick(mod, schedule, minutes=0, automation_enabled=False)

    await _tick(mod, schedule, minutes=25, automation_enabled=False)

    assert _power_writes(hass) == []


async def test_automation_off_undoes_only_its_own_power_off():
    mod, hass = _real_stack("190", StorageMode.StandBy)
    schedule = _two_slots(StorageMode.StandBy, StorageMode.StandBy)
    await _tick(mod, schedule, minutes=0)  # sunSale's own StandBy: powers off
    assert _power_writes(hass) == ["turn_off"]
    _set_power_readback(hass, "222")

    await _tick(mod, schedule, minutes=5, automation_enabled=False)

    assert _power_writes(hass) == ["turn_off", "turn_on"]


async def test_automation_off_leaves_an_outside_power_off_alone():
    mod, hass = _real_stack("222", StorageMode.SelfUse)
    schedule = _two_slots(StorageMode.SelfUse, StorageMode.SelfUse)

    await _tick(mod, schedule, minutes=0, automation_enabled=False)
    await _tick(mod, schedule, minutes=5, automation_enabled=False)

    assert _power_writes(hass) == []


async def test_unload_leaves_an_outside_power_off_alone():
    mod, hass = _real_stack("222", StorageMode.SelfUse)
    await _tick(mod, _two_slots(StorageMode.SelfUse, StorageMode.SelfUse), minutes=0)

    await mod.release_for_unload()

    assert _power_writes(hass) == []


async def test_unload_undoes_its_own_power_off():
    mod, hass = _real_stack("190", StorageMode.StandBy)
    await _tick(mod, _two_slots(StorageMode.StandBy, StorageMode.StandBy), minutes=0)
    _set_power_readback(hass, "222")

    await mod.release_for_unload()

    assert _power_writes(hass) == ["turn_off", "turn_on"]


async def test_start_with_use_standby_off_leaves_an_off_inverter_alone():
    mod, hass = _real_stack("222", StorageMode.SelfUse)

    await _tick(mod, _two_slots(StorageMode.SelfUse, StorageMode.SelfUse), minutes=0)

    assert _power_writes(hass) == []


async def test_start_with_use_standby_on_powers_an_off_inverter_on():
    mod, hass = _real_stack("222", StorageMode.SelfUse)

    await _tick(
        mod, _two_slots(StorageMode.SelfUse, StorageMode.SelfUse), minutes=0,
        standby_in_use=True,
    )

    assert _power_writes(hass)[:1] == ["turn_on"]
    assert "turn_off" not in _power_writes(hass)


async def test_start_with_a_stand_by_override_powers_an_off_inverter_on_first():
    mod, hass = _real_stack("222", StorageMode.StandBy)

    await _tick(
        mod, _two_slots(StorageMode.SelfUse, StorageMode.SelfUse), minutes=0,
        override=StorageMode.StandBy,
    )

    assert _power_writes(hass)[:1] == ["turn_on"]


async def test_an_outside_power_on_during_standby_is_left_inside_the_slot_and_undone_at_the_change():
    mod, hass = _real_stack("190", StorageMode.StandBy)
    schedule = _two_slots(StorageMode.StandBy, StorageMode.StandBy)
    await _tick(mod, schedule, minutes=0)  # own power-off
    _set_power_readback(hass, "222")
    await mod._on_verify_tick(NOW + timedelta(seconds=40))  # window over: hold engaged
    _set_power_readback(hass, "190")  # somebody powers it on again

    for minutes in (5, 10, 15):
        await _tick(mod, schedule, minutes=minutes)
    assert _power_writes(hass) == ["turn_off"]

    await _tick(mod, schedule, minutes=25)

    assert _power_writes(hass) == ["turn_off", "turn_off"]


async def test_the_start_wake_re_command_is_logged_as_the_start_wake(caplog):
    mod, hass = _real_stack("unavailable", StorageMode.SelfUse)
    schedule = _two_slots(StorageMode.SelfUse, StorageMode.SelfUse)
    await _tick(mod, schedule, minutes=0)  # dispatches; the wake cannot read the power state
    _set_power_readback(hass, "190")

    with caplog.at_level("WARNING"):
        await _tick(mod, schedule, minutes=5)

    reconciling = [r.getMessage() for r in caplog.records if "reconciling" in r.getMessage()]
    assert len(reconciling) == 1
    assert "start wake" in reconciling[0]
    assert "automation re-enabled" not in reconciling[0]


# --- Unload: nothing may power the inverter off again after the wake ---------- #


async def _standby_commanded_then_released(call_later):
    """Own StandBy commanded with its verify pending, the readback not yet matching, then released."""
    mod, hass = _real_stack("190", StorageMode.SelfUse)  # registers still at SelfUse: verify mismatches
    mod = InverterControlModule(driver=mod.driver, local_tz=UTC, hass=MagicMock())
    schedule = _two_slots(StorageMode.StandBy, StorageMode.StandBy)
    await _tick(mod, schedule, minutes=0)
    assert _power_writes(hass) == ["turn_off"]
    _set_power_readback(hass, "222")
    await mod.release_for_unload()
    assert _power_writes(hass) == ["turn_off", "turn_on"]
    _set_power_readback(hass, "190")  # the wake took
    return mod, hass, schedule


async def test_a_verify_retry_after_the_unload_wake_does_not_power_the_inverter_off_again(call_later):
    mod, hass, _ = await _standby_commanded_then_released(call_later)
    verify = call_later.last_callback

    await verify(NOW + timedelta(seconds=40))  # window exhausted: would retry the StandBy write

    assert _power_writes(hass) == ["turn_off", "turn_on"]


async def test_the_unload_wake_cancels_the_pending_verify(call_later):
    await _standby_commanded_then_released(call_later)
    assert call_later.cancels >= 1


async def test_a_tick_or_override_after_the_unload_wake_writes_nothing(call_later):
    mod, hass, schedule = await _standby_commanded_then_released(call_later)
    calls_after_wake = len(hass.services.async_call.call_args_list)

    await _tick(mod, schedule, minutes=25)  # a slot change: would re-command StandBy
    await mod.dispatch_override(
        NOW + timedelta(minutes=26), schedule, StorageMode.GridCharge, automation_enabled=True,
    )

    assert len(hass.services.async_call.call_args_list) == calls_after_wake
