"""Tests for switch.py — automation master and schedule-policy toggles."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.sun_sale.orchestration.cycle_steps import ScheduleKnobs
from custom_components.sun_sale.switch import (
    AllowDischargeToGridSwitch,
    AllowFeedInSwitch,
    AllowGridChargingSwitch,
    AutomationSwitch,
    DischargeGateSwitch,
    FeedInFloorSwitch,
    LoadReserveSwitch,
    PrechargeSwitch,
    UseStandbySwitch,
)


def make_switch(automation_enabled: bool = True):
    coord = MagicMock()
    coord.automation_enabled = automation_enabled
    entry = MagicMock()
    entry.entry_id = "test_entry"
    sw = AutomationSwitch(coord, entry)
    return sw, coord


def test_is_on_when_enabled():
    sw, _ = make_switch(automation_enabled=True)
    assert sw.is_on is True


def test_is_off_when_disabled():
    sw, _ = make_switch(automation_enabled=False)
    assert sw.is_on is False


async def test_turn_on_enables_automation():
    sw, coord = make_switch(automation_enabled=False)
    await sw.async_turn_on()
    assert coord.automation_enabled is True


async def test_turn_off_disables_automation():
    sw, coord = make_switch(automation_enabled=True)
    await sw.async_turn_off()
    assert coord.automation_enabled is False


def test_unique_id_uses_entry_id():
    sw, _ = make_switch()
    assert sw._attr_unique_id == "test_entry_enabled"


def test_device_info_contains_domain_identifier():
    sw, _ = make_switch()
    info = sw.device_info
    assert any("sun_sale" in str(ident) for ident in info["identifiers"])


# ---------------------------------------------------------------------------
# Policy switches (use_standby / allow_grid_charging / allow_feed_in /
# allow_discharge_to_grid)
# ---------------------------------------------------------------------------


def _make_policy_switch(cls, **knob_values):
    """Build a policy switch wired to a coordinator holding real ScheduleKnobs."""
    coord = MagicMock()
    coord.knobs = ScheduleKnobs(**knob_values)
    coord.reset_standby_override = AsyncMock()
    entry = MagicMock()
    entry.entry_id = "test_entry"
    return cls(coord, entry), coord


@pytest.mark.parametrize(
    ("cls", "attr", "suffix"),
    [
        (UseStandbySwitch, "use_standby", "use_standby"),
        (AllowGridChargingSwitch, "allow_grid_charging", "allow_grid_charging"),
        (AllowFeedInSwitch, "allow_feed_in", "allow_feed_in"),
        (AllowDischargeToGridSwitch, "allow_discharge_to_grid", "allow_discharge_to_grid"),
        (LoadReserveSwitch, "load_reserve_enabled", "load_reserve"),
        (DischargeGateSwitch, "discharge_gate_enabled", "discharge_gate"),
        (FeedInFloorSwitch, "feed_in_floor_enabled", "feed_in_floor"),
        (PrechargeSwitch, "precharge_enabled", "precharge"),
    ],
)
def test_policy_switch_mirrors_coordinator(cls, attr, suffix):
    sw, coord = _make_policy_switch(cls, **{attr: True})
    assert sw.is_on is True
    assert sw._attr_unique_id == f"test_entry_{suffix}"
    setattr(coord.knobs, attr, False)
    assert sw.is_on is False


@pytest.mark.parametrize(
    ("cls", "attr"),
    [
        (UseStandbySwitch, "use_standby"),
        (AllowGridChargingSwitch, "allow_grid_charging"),
        (AllowFeedInSwitch, "allow_feed_in"),
        (AllowDischargeToGridSwitch, "allow_discharge_to_grid"),
        (LoadReserveSwitch, "load_reserve_enabled"),
        (DischargeGateSwitch, "discharge_gate_enabled"),
        (FeedInFloorSwitch, "feed_in_floor_enabled"),
        (PrechargeSwitch, "precharge_enabled"),
    ],
)
async def test_policy_switch_turn_on_off(cls, attr):
    sw, coord = _make_policy_switch(cls, **{attr: False})
    await sw.async_turn_on()
    assert getattr(coord.knobs, attr) is True
    await sw.async_turn_off()
    assert getattr(coord.knobs, attr) is False


# ---------------------------------------------------------------------------
# Restore-state fix — unknown/unavailable must not flip a default-True flag
# ---------------------------------------------------------------------------


async def test_restore_unknown_state_preserves_default(monkeypatch):
    """`unknown` carries no policy decision; coordinator default must survive."""
    sw, coord = _make_policy_switch(UseStandbySwitch, use_standby=True)

    async def _fake_last_state():
        return SimpleNamespace(state="unknown")

    monkeypatch.setattr(sw, "async_get_last_state", _fake_last_state)
    await sw.async_added_to_hass()

    assert coord.knobs.use_standby is True


async def test_restore_unavailable_state_preserves_default(monkeypatch):
    sw, coord = _make_policy_switch(AllowGridChargingSwitch, allow_grid_charging=True)

    async def _fake_last_state():
        return SimpleNamespace(state="unavailable")

    monkeypatch.setattr(sw, "async_get_last_state", _fake_last_state)
    await sw.async_added_to_hass()

    assert coord.knobs.allow_grid_charging is True


async def test_restore_explicit_off_state_persists(monkeypatch):
    """An explicit 'off' restore must flip the knob, no matter the default."""
    sw, coord = _make_policy_switch(AllowFeedInSwitch, allow_feed_in=True)

    async def _fake_last_state():
        return SimpleNamespace(state="off")

    monkeypatch.setattr(sw, "async_get_last_state", _fake_last_state)
    await sw.async_added_to_hass()

    assert coord.knobs.allow_feed_in is False


async def test_restore_explicit_on_state_persists(monkeypatch):
    sw, coord = _make_policy_switch(AllowDischargeToGridSwitch, allow_discharge_to_grid=False)

    async def _fake_last_state():
        return SimpleNamespace(state="on")

    monkeypatch.setattr(sw, "async_get_last_state", _fake_last_state)
    await sw.async_added_to_hass()

    assert coord.knobs.allow_discharge_to_grid is True


def test_discharge_gate_switch_is_off_by_default():
    """Dispatch-affecting, so it stays off until the user turns it on."""
    assert ScheduleKnobs().discharge_gate_enabled is False


def test_feed_in_floor_switch_is_off_by_default():
    """Dispatch-affecting, so it stays off until the user turns it on."""
    assert ScheduleKnobs().feed_in_floor_enabled is False


def test_precharge_switch_is_off_by_default():
    """Dispatch-affecting, so it stays off until the user turns it on."""
    assert ScheduleKnobs().precharge_enabled is False


# ---------------------------------------------------------------------------
# Use Standby defaults to off for a new entry; a saved state is kept
# ---------------------------------------------------------------------------


def test_use_standby_is_off_for_a_new_entry():
    sw, coord = _make_policy_switch(UseStandbySwitch)
    assert ScheduleKnobs().use_standby is False
    assert sw.is_on is False


@pytest.mark.parametrize("saved", ["on", "off"])
async def test_use_standby_keeps_the_state_saved_before_the_default_changed(saved, monkeypatch):
    sw, coord = _make_policy_switch(UseStandbySwitch)

    async def _fake_last_state():
        return SimpleNamespace(state=saved)

    monkeypatch.setattr(sw, "async_get_last_state", _fake_last_state)
    await sw.async_added_to_hass()

    assert coord.knobs.use_standby is (saved == "on")
    assert sw.is_on is (saved == "on")


async def test_use_standby_stays_off_when_the_saved_state_is_unknown(monkeypatch):
    sw, coord = _make_policy_switch(UseStandbySwitch)

    async def _fake_last_state():
        return SimpleNamespace(state="unknown")

    monkeypatch.setattr(sw, "async_get_last_state", _fake_last_state)
    await sw.async_added_to_hass()

    assert coord.knobs.use_standby is False


# ---------------------------------------------------------------------------
# Use Standby is switched off once on upgrade (one-shot marker in the options)
# ---------------------------------------------------------------------------


def _use_standby_switch_with_options(options: dict, saved: str, monkeypatch):
    sw, coord = _make_policy_switch(UseStandbySwitch)
    sw._entry.options = options
    sw.hass = MagicMock()
    sw.async_write_ha_state = MagicMock()

    async def _fake_last_state():
        return SimpleNamespace(state=saved)

    monkeypatch.setattr(sw, "async_get_last_state", _fake_last_state)
    return sw, coord


async def test_a_restored_on_with_the_upgrade_marker_is_switched_off_and_the_marker_removed(monkeypatch):
    from custom_components.sun_sale.contract.const import CONF_USE_STANDBY_RESET_PENDING

    sw, coord = _use_standby_switch_with_options(
        {CONF_USE_STANDBY_RESET_PENDING: True, "keep": 1}, "on", monkeypatch,
    )

    await sw.async_added_to_hass()

    assert coord.knobs.use_standby is False
    assert sw.is_on is False
    coord.reset_standby_override.assert_awaited_once()
    sw.hass.config_entries.async_update_entry.assert_called_once_with(
        sw._entry, options={"keep": 1},
    )


async def test_a_restored_on_without_the_marker_is_kept_on_a_later_setup(monkeypatch):
    sw, coord = _use_standby_switch_with_options({"keep": 1}, "on", monkeypatch)

    await sw.async_added_to_hass()

    assert coord.knobs.use_standby is True
    sw.hass.config_entries.async_update_entry.assert_not_called()


# ---------------------------------------------------------------------------
# Turning Use Standby off releases a manual stand_by override
# ---------------------------------------------------------------------------


async def test_turning_use_standby_off_resets_a_stand_by_override_through_the_coordinator():
    sw, coord = _make_policy_switch(UseStandbySwitch, use_standby=True)
    sw.async_write_ha_state = MagicMock()

    await sw.async_turn_off()

    assert coord.knobs.use_standby is False
    coord.reset_standby_override.assert_awaited_once()


async def test_turning_use_standby_on_does_not_touch_the_override():
    sw, coord = _make_policy_switch(UseStandbySwitch, use_standby=False)
    sw.async_write_ha_state = MagicMock()

    await sw.async_turn_on()

    coord.reset_standby_override.assert_not_awaited()
