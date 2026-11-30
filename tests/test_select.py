"""Tests for select.py — manual StorageMode override entity."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.sun_sale.contract.models import StorageMode
from custom_components.sun_sale.orchestration.cycle_steps import ScheduleKnobs
from custom_components.sun_sale.select import (
    _OVERRIDE_OPTIONS,
    MODE_OVERRIDE_SUNSALE,
    ModeOverrideSelect,
)


def _make_select(
    mode_override: StorageMode | None = None, use_standby: bool = True,
) -> tuple[ModeOverrideSelect, MagicMock]:
    """Build a ModeOverrideSelect wired to a MagicMock coordinator."""
    coord = MagicMock()
    coord.knobs = ScheduleKnobs(use_standby=use_standby)
    coord.use_standby_restored = True
    coord.mode_override = mode_override
    coord.dispatch_mode_override = AsyncMock()
    entry = MagicMock()
    entry.entry_id = "test_entry"
    return ModeOverrideSelect(coord, entry), coord


def test_options_include_sunsale_sentinel_and_all_dispatchable_modes():
    assert MODE_OVERRIDE_SUNSALE in _OVERRIDE_OPTIONS
    for mode in (
        StorageMode.SelfUse,
        StorageMode.NoExport,
        StorageMode.StandBy,
        StorageMode.GridCharge,
        StorageMode.Discharge,
        StorageMode.FeedIn,
    ):
        assert mode.value in _OVERRIDE_OPTIONS
    # UNKNOWN, TRACK are not exposed as overrides.
    assert StorageMode.UNKNOWN.value not in _OVERRIDE_OPTIONS
    assert StorageMode.TRACK.value not in _OVERRIDE_OPTIONS
    assert _OVERRIDE_OPTIONS.count(MODE_OVERRIDE_SUNSALE) == 1


def test_current_option_returns_sunsale_when_no_override():
    sel, _ = _make_select(mode_override=None)
    assert sel.current_option == MODE_OVERRIDE_SUNSALE


def test_current_option_returns_mode_value_when_override_set():
    sel, _ = _make_select(mode_override=StorageMode.Discharge)
    assert sel.current_option == "discharge"


async def test_select_option_clears_override_when_sunsale():
    sel, coord = _make_select(mode_override=StorageMode.Discharge)
    await sel.async_select_option(MODE_OVERRIDE_SUNSALE)
    assert coord.mode_override is None
    coord.dispatch_mode_override.assert_awaited_once()


@pytest.mark.parametrize(
    "option,expected",
    [
        ("self_use", StorageMode.SelfUse),
        ("discharge", StorageMode.Discharge),
        ("grid_charge", StorageMode.GridCharge),
        ("stand_by", StorageMode.StandBy),
        ("feed_in", StorageMode.FeedIn),
    ],
)
async def test_select_option_sets_override_to_chosen_mode(option, expected):
    sel, coord = _make_select(mode_override=None)
    await sel.async_select_option(option)
    assert coord.mode_override == expected
    coord.dispatch_mode_override.assert_awaited_once()


async def test_select_option_ignores_unknown_label():
    sel, coord = _make_select(mode_override=StorageMode.SelfUse)
    await sel.async_select_option("bogus")
    assert coord.mode_override == StorageMode.SelfUse
    coord.dispatch_mode_override.assert_not_awaited()


def test_unique_id_uses_entry_id():
    sel, _ = _make_select()
    assert sel._attr_unique_id == "test_entry_mode_override"


def test_device_info_contains_domain_identifier():
    sel, _ = _make_select()
    info = sel.device_info
    assert any("sun_sale" in str(ident) for ident in info["identifiers"])


async def test_restore_state_applies_persisted_override(monkeypatch):
    sel, coord = _make_select(mode_override=None)

    async def _fake_last_state():
        return SimpleNamespace(state="discharge")

    monkeypatch.setattr(sel, "async_get_last_state", _fake_last_state)
    await sel.async_added_to_hass()

    assert coord.mode_override == StorageMode.Discharge


async def test_restore_state_clears_override_when_sunsale(monkeypatch):
    sel, coord = _make_select(mode_override=StorageMode.Discharge)

    async def _fake_last_state():
        return SimpleNamespace(state=MODE_OVERRIDE_SUNSALE)

    monkeypatch.setattr(sel, "async_get_last_state", _fake_last_state)
    await sel.async_added_to_hass()

    assert coord.mode_override is None


async def test_restore_state_unknown_leaves_coordinator_default(monkeypatch):
    sel, coord = _make_select(mode_override=None)

    async def _fake_last_state():
        return SimpleNamespace(state="unknown")

    monkeypatch.setattr(sel, "async_get_last_state", _fake_last_state)
    await sel.async_added_to_hass()

    assert coord.mode_override is None


# --- The manual stand_by exists only while Use Standby is on ------------------ #


def test_the_offered_options_leave_out_stand_by_while_use_standby_is_off():
    sel_off, _ = _make_select(use_standby=False)
    sel_on, _ = _make_select(use_standby=True)

    assert "stand_by" not in sel_off.options
    assert "stand_by" in sel_on.options
    assert set(sel_off.options) | {"stand_by"} == set(sel_on.options)


async def test_stand_by_cannot_be_selected_while_use_standby_is_off():
    sel, coord = _make_select(mode_override=None, use_standby=False)

    await sel.async_select_option("stand_by")

    assert coord.mode_override is None
    coord.dispatch_mode_override.assert_not_awaited()


async def test_a_restored_stand_by_with_use_standby_off_comes_back_as_sunsale(monkeypatch):
    sel, coord = _make_select(mode_override=None, use_standby=False)

    async def _fake_last_state():
        return SimpleNamespace(state="stand_by")

    monkeypatch.setattr(sel, "async_get_last_state", _fake_last_state)
    await sel.async_added_to_hass()

    assert coord.mode_override is None


async def test_a_restored_stand_by_with_use_standby_on_is_kept(monkeypatch):
    sel, coord = _make_select(mode_override=None, use_standby=True)

    async def _fake_last_state():
        return SimpleNamespace(state="stand_by")

    monkeypatch.setattr(sel, "async_get_last_state", _fake_last_state)
    await sel.async_added_to_hass()

    assert coord.mode_override == StorageMode.StandBy


# --- The stand_by restore does not depend on the platform setup order -------- #


def _restored(monkeypatch, entity, state: str) -> None:
    async def _fake_last_state():
        return SimpleNamespace(state=state)

    monkeypatch.setattr(entity, "async_get_last_state", _fake_last_state)


def _real_coordinator_with_entities(monkeypatch, *, switch_saved: str, select_saved: str, marker=False):
    from custom_components.sun_sale.contract.const import CONF_USE_STANDBY_RESET_PENDING
    from custom_components.sun_sale.switch import UseStandbySwitch
    from tests.test_coordinator import _make_coordinator

    coord, _ = _make_coordinator()
    coord.async_update_listeners = MagicMock()
    entry = MagicMock()
    entry.entry_id = "test_entry"
    entry.options = {CONF_USE_STANDBY_RESET_PENDING: True} if marker else {}
    switch = UseStandbySwitch(coord, entry)
    switch.hass = MagicMock()
    switch.async_write_ha_state = MagicMock()
    select = ModeOverrideSelect(coord, entry)
    _restored(monkeypatch, switch, switch_saved)
    _restored(monkeypatch, select, select_saved)
    return coord, switch, select


@pytest.mark.parametrize("select_first", [True, False])
async def test_a_stand_by_override_survives_a_restart_with_use_standby_on_in_either_order(
    monkeypatch, select_first,
):
    coord, switch, select = _real_coordinator_with_entities(
        monkeypatch, switch_saved="on", select_saved="stand_by",
    )

    for entity in ((select, switch) if select_first else (switch, select)):
        await entity.async_added_to_hass()

    assert coord.knobs.use_standby is True
    assert coord.mode_override == StorageMode.StandBy


@pytest.mark.parametrize("select_first", [True, False])
async def test_a_stand_by_override_is_released_on_a_restart_with_use_standby_off_in_either_order(
    monkeypatch, select_first,
):
    coord, switch, select = _real_coordinator_with_entities(
        monkeypatch, switch_saved="off", select_saved="stand_by",
    )

    for entity in ((select, switch) if select_first else (switch, select)):
        await entity.async_added_to_hass()

    assert coord.knobs.use_standby is False
    assert coord.mode_override is None


@pytest.mark.parametrize("select_first", [True, False])
async def test_the_upgrade_reset_releases_a_saved_stand_by_override_in_either_order(
    monkeypatch, select_first,
):
    coord, switch, select = _real_coordinator_with_entities(
        monkeypatch, switch_saved="on", select_saved="stand_by", marker=True,
    )

    for entity in ((select, switch) if select_first else (switch, select)):
        await entity.async_added_to_hass()

    assert coord.knobs.use_standby is False
    assert coord.mode_override is None
