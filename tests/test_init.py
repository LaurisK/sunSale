"""Tests for __init__.py — async_setup_entry and async_unload_entry."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.sun_sale import _PANEL_URLS_KEY, async_setup_entry, async_unload_entry
from custom_components.sun_sale.contract.const import (
    CONF_LOAD_RESERVE_DAYS_RESET_PENDING,
    CONF_USE_STANDBY_RESET_PENDING,
    DOMAIN,
)
from tests import ha_surface


def make_hass(domain_data: dict | None = None) -> MagicMock:
    hass = ha_surface.make_hass()
    hass.data = {DOMAIN: domain_data} if domain_data is not None else {}
    hass.http.async_register_static_paths = AsyncMock()
    hass.services.has_service.return_value = False
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    return hass


def make_entry(entry_id: str = "test_entry") -> MagicMock:
    entry = ha_surface.make_config_entry()
    entry.entry_id = entry_id
    entry.add_update_listener.return_value = MagicMock()
    return entry


async def test_async_setup_entry_registers_coordinator():
    hass = make_hass()
    entry = make_entry()

    with patch("custom_components.sun_sale.SunSaleCoordinator") as MockCoord:
        mock_coord = MagicMock()
        mock_coord.async_setup = AsyncMock()
        mock_coord.async_config_entry_first_refresh = AsyncMock()
        MockCoord.return_value = mock_coord

        result = await async_setup_entry(hass, entry)

    assert result is True
    assert DOMAIN in hass.data
    assert hass.data[DOMAIN]["test_entry"] is mock_coord


async def test_async_setup_entry_registers_debug_view_once():
    hass = make_hass()
    entry = make_entry()

    with patch("custom_components.sun_sale.SunSaleCoordinator") as MockCoord:
        mock_coord = MagicMock()
        mock_coord.async_setup = AsyncMock()
        mock_coord.async_config_entry_first_refresh = AsyncMock()
        MockCoord.return_value = mock_coord

        await async_setup_entry(hass, entry)

    hass.http.register_view.assert_called_once()


async def test_async_setup_entry_registers_service():
    hass = make_hass()
    entry = make_entry()

    with patch("custom_components.sun_sale.SunSaleCoordinator") as MockCoord:
        mock_coord = MagicMock()
        mock_coord.async_setup = AsyncMock()
        mock_coord.async_config_entry_first_refresh = AsyncMock()
        MockCoord.return_value = mock_coord

        await async_setup_entry(hass, entry)

    # Both force_recalculate and force_verify_inverter_mode should register.
    service_names = {
        c.args[1] for c in hass.services.async_register.call_args_list
    }
    assert "force_recalculate" in service_names
    assert "force_verify_inverter_mode" in service_names


async def test_async_setup_entry_skips_duplicate_debug_view():
    hass = make_hass()
    hass.data["sun_sale_debug_view_registered"] = True
    entry = make_entry()

    with patch("custom_components.sun_sale.SunSaleCoordinator") as MockCoord:
        mock_coord = MagicMock()
        mock_coord.async_setup = AsyncMock()
        mock_coord.async_config_entry_first_refresh = AsyncMock()
        MockCoord.return_value = mock_coord

        await async_setup_entry(hass, entry)

    hass.http.register_view.assert_not_called()


# ---------------------------------------------------------------------------
# Per-entry sidebar panel registration + naming
# ---------------------------------------------------------------------------

async def test_single_entry_panel_default_name_and_clean_url():
    from custom_components.sun_sale import _PANELS_KEY, _async_sync_panels
    hass = make_hass()
    hass.data[_PANELS_KEY] = {"e1": {"title_override": ""}}
    with patch("custom_components.sun_sale.async_register_panel", new=AsyncMock()) as reg, \
            patch("custom_components.sun_sale.async_remove_panel"):
        await _async_sync_panels(hass)
    reg.assert_called_once()
    kw = reg.call_args.kwargs
    assert kw["frontend_url_path"] == "sun-sale"
    assert kw["sidebar_title"] == "sunSale"
    assert kw["config"] == {"entry_id": "e1"}


async def test_multiple_entries_share_default_name_with_unique_urls():
    from custom_components.sun_sale import _PANELS_KEY, _async_sync_panels
    hass = make_hass()
    hass.data[_PANELS_KEY] = {
        "e1": {"title_override": ""},
        "e2": {"title_override": "Barn"},   # user-customised the second
    }
    with patch("custom_components.sun_sale.async_register_panel", new=AsyncMock()) as reg, \
            patch("custom_components.sun_sale.async_remove_panel"):
        await _async_sync_panels(hass)
    by_entry = {c.kwargs["config"]["entry_id"]: c.kwargs for c in reg.call_args_list}
    # Default title for both unless overridden; URLs are per-entry (unique).
    assert by_entry["e1"]["frontend_url_path"] == "sun-sale-e1"
    assert by_entry["e1"]["sidebar_title"] == "sunSale"
    assert by_entry["e2"]["frontend_url_path"] == "sun-sale-e2"
    assert by_entry["e2"]["sidebar_title"] == "Barn"


async def test_user_title_override_wins():
    from custom_components.sun_sale import _PANELS_KEY, _async_sync_panels
    hass = make_hass()
    hass.data[_PANELS_KEY] = {"e1": {"title_override": "My Solar"}}
    with patch("custom_components.sun_sale.async_register_panel", new=AsyncMock()) as reg, \
            patch("custom_components.sun_sale.async_remove_panel"):
        await _async_sync_panels(hass)
    assert reg.call_args.kwargs["sidebar_title"] == "My Solar"


async def test_sync_removes_previously_registered_panels():
    from custom_components.sun_sale import _PANEL_URLS_KEY, _PANELS_KEY, _async_sync_panels
    hass = make_hass()
    hass.data[_PANEL_URLS_KEY] = {"sun-sale-stale"}
    hass.data[_PANELS_KEY] = {}        # no entries left
    with patch("custom_components.sun_sale.async_register_panel", new=AsyncMock()) as reg, \
            patch("custom_components.sun_sale.async_remove_panel") as rm:
        await _async_sync_panels(hass)
    rm.assert_called_once_with(hass, "sun-sale-stale")
    reg.assert_not_called()
    assert hass.data[_PANEL_URLS_KEY] == set()


def test_resolve_panel_title_override_reads_options_then_data():
    from custom_components.sun_sale import _resolve_panel_title_override
    e = MagicMock()
    e.options = {"panel_title": "  Custom  "}
    e.data = {}
    assert _resolve_panel_title_override(e) == "Custom"
    # Non-string (e.g. absent) → empty so the automatic default applies.
    e2 = MagicMock()
    e2.options = {}
    e2.data = {}
    assert _resolve_panel_title_override(e2) == ""


async def test_async_unload_entry_removes_coordinator_on_success():
    coord = MagicMock()
    coord.async_shutdown = AsyncMock()
    hass = make_hass(domain_data={"test_entry": coord})
    entry = make_entry()

    result = await async_unload_entry(hass, entry)

    assert result is True
    assert "test_entry" not in hass.data[DOMAIN]
    # Verify timer + scheduled refresh must be cancelled so no callback
    # fires against torn-down state after unload.
    coord.async_shutdown.assert_awaited_once()


async def test_async_unload_entry_keeps_coordinator_on_failure():
    coord = MagicMock()
    coord.async_shutdown = AsyncMock()
    hass = make_hass(domain_data={"test_entry": coord})
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=False)
    entry = make_entry()

    result = await async_unload_entry(hass, entry)

    assert result is False
    assert "test_entry" in hass.data[DOMAIN]
    # A failed platform unload leaves the coordinator live; it must not be
    # shut down.
    coord.async_shutdown.assert_not_awaited()


# ---------------------------------------------------------------------------
# A failed setup must not leave a live coordinator behind
# ---------------------------------------------------------------------------

def _failing_coordinator(*, setup_error=None, refresh_error=None) -> MagicMock:
    coord = MagicMock()
    coord.async_setup = AsyncMock(side_effect=setup_error)
    coord.async_config_entry_first_refresh = AsyncMock(side_effect=refresh_error)
    coord.async_shutdown = AsyncMock()
    return coord


async def test_first_refresh_failure_shuts_the_coordinator_down():
    """A ConfigEntryNotReady retry must not leave the first coordinator ticking."""
    import pytest

    hass = make_hass()
    hass.is_running = True
    entry = make_entry()
    coord = _failing_coordinator(refresh_error=RuntimeError("inverter offline"))

    with patch("custom_components.sun_sale.SunSaleCoordinator", return_value=coord):
        with pytest.raises(Exception):  # ConfigEntryNotReady is a stub class here
            await async_setup_entry(hass, entry)

    coord.async_shutdown.assert_awaited_once()
    assert "test_entry" not in hass.data.get(DOMAIN, {})


async def test_setup_failure_shuts_the_coordinator_down():
    """A store or config error inside async_setup releases what it had started."""
    import pytest

    hass = make_hass()
    entry = make_entry()
    coord = _failing_coordinator(setup_error=KeyError("battery_nominal_capacity"))

    with patch("custom_components.sun_sale.SunSaleCoordinator", return_value=coord):
        with pytest.raises(KeyError):
            await async_setup_entry(hass, entry)

    coord.async_shutdown.assert_awaited_once()


async def test_platform_forward_failure_shuts_the_coordinator_down():
    """A failing platform setup leaves no coordinator running behind the entry."""
    import pytest

    hass = make_hass()
    hass.config_entries.async_forward_entry_setups = AsyncMock(side_effect=RuntimeError("platform"))
    entry = make_entry()
    coord = _failing_coordinator()

    with patch("custom_components.sun_sale.SunSaleCoordinator", return_value=coord):
        with pytest.raises(RuntimeError):
            await async_setup_entry(hass, entry)

    coord.async_shutdown.assert_awaited_once()
    assert "test_entry" not in hass.data.get(DOMAIN, {})


async def test_a_failure_after_the_last_registration_step_leaves_no_platforms_forwarded():
    """The platforms are forwarded last: a panel failure must not leave them set up.

    HA does not unload the platforms of an entry whose setup failed, so a retry
    would be refused by the entity component.
    """
    import pytest

    hass = make_hass()
    entry = make_entry()
    coord = _failing_coordinator()

    with patch("custom_components.sun_sale.SunSaleCoordinator", return_value=coord), \
            patch(
                "custom_components.sun_sale.async_register_panel",
                new=AsyncMock(side_effect=RuntimeError("panel")),
            ):
        with pytest.raises(RuntimeError):
            await async_setup_entry(hass, entry)

    hass.config_entries.async_forward_entry_setups.assert_not_awaited()
    coord.async_shutdown.assert_awaited_once()


@pytest.mark.parametrize("failing_step", ["service registration", "platform forward"])
async def test_a_failure_after_the_panel_registration_leaves_no_panel_and_no_listener(failing_step):
    """A failed setup that HA does not unload must not leave a tab or listeners behind."""
    hass = make_hass()
    hass.is_running = False
    if failing_step == "service registration":
        hass.services.async_register = MagicMock(side_effect=RuntimeError(failing_step))
    else:
        hass.config_entries.async_forward_entry_setups = AsyncMock(
            side_effect=RuntimeError(failing_step),
        )
    entry = make_entry()
    coord = _failing_coordinator()

    with patch("custom_components.sun_sale.SunSaleCoordinator", return_value=coord), \
            patch("custom_components.sun_sale.async_register_panel", new=AsyncMock()), \
            patch("custom_components.sun_sale.async_remove_panel") as remove_panel:
        with pytest.raises(RuntimeError):
            await async_setup_entry(hass, entry)

    remove_panel.assert_called_once_with(hass, "sun-sale")
    assert hass.data[_PANEL_URLS_KEY] == set()
    entry.add_update_listener.assert_not_called()
    hass.bus.async_listen_once.assert_not_called()
    entry.async_on_unload.assert_not_called()


async def test_a_successful_setup_registers_the_update_and_started_listeners():
    """The listeners move behind the platform forward; a good setup still has both."""
    hass = make_hass()
    hass.is_running = False
    entry = make_entry()
    coord = _failing_coordinator()

    with patch("custom_components.sun_sale.SunSaleCoordinator", return_value=coord), \
            patch("custom_components.sun_sale.async_register_panel", new=AsyncMock()):
        await async_setup_entry(hass, entry)

    entry.add_update_listener.assert_called_once()
    hass.bus.async_listen_once.assert_called_once()
    assert entry.async_on_unload.call_count == 2


async def test_setup_removes_the_registry_entries_of_the_retired_sensors():
    """The forecast and calculation sensors no longer exist; their entries must not linger."""
    registry = ha_surface.fake("EntityRegistry")
    registered = {
        "test_entry_forecast_pipeline": "sensor.sunsale_forecast",
        "test_entry_calculation_pipeline": "sensor.sunsale_calculation",
        "test_entry_dashboard": "sensor.sunsale_dashboard",
        "other_entry_forecast_pipeline": "sensor.other_forecast",
    }
    registry.async_get_entity_id.side_effect = (
        lambda domain, platform, unique_id: (
            registered.get(unique_id) if (domain, platform) == ("sensor", DOMAIN) else None
        )
    )
    hass = make_hass()
    entry = make_entry()
    coord = _failing_coordinator()

    with patch("custom_components.sun_sale.SunSaleCoordinator", return_value=coord), \
            patch("custom_components.sun_sale.er") as er_module:
        er_module.async_get.return_value = registry
        await async_setup_entry(hass, entry)

    removed = {c.args[0] for c in registry.async_remove.call_args_list}
    assert removed == {"sensor.sunsale_forecast", "sensor.sunsale_calculation"}


async def test_setup_removes_the_registry_entry_of_the_retired_load_reserve_extra_number():
    """The buy order replaced the Load Reserve Extra number; its entry must not linger as unavailable."""
    registry = ha_surface.fake("EntityRegistry")
    registered = {
        "test_entry_load_reserve_extra_kwh": "number.sunsale_load_reserve_extra",
        "test_entry_load_reserve_days": "number.sunsale_load_reserve_days",
        "other_entry_load_reserve_extra_kwh": "number.other_load_reserve_extra",
    }
    registry.async_get_entity_id.side_effect = (
        lambda domain, platform, unique_id: (
            registered.get(unique_id) if (domain, platform) == ("number", DOMAIN) else None
        )
    )
    hass = make_hass()
    entry = make_entry()

    with patch("custom_components.sun_sale.SunSaleCoordinator", return_value=_failing_coordinator()), \
            patch("custom_components.sun_sale.er") as er_module:
        er_module.async_get.return_value = registry
        await async_setup_entry(hass, entry)

    removed = {c.args[0] for c in registry.async_remove.call_args_list}
    assert removed == {"number.sunsale_load_reserve_extra"}


async def test_setup_with_no_retired_sensor_entries_removes_nothing():
    """A fresh install has nothing to clean up."""
    registry = ha_surface.fake("EntityRegistry")
    registry.async_get_entity_id.return_value = None
    hass = make_hass()
    entry = make_entry()

    with patch("custom_components.sun_sale.SunSaleCoordinator", return_value=_failing_coordinator()), \
            patch("custom_components.sun_sale.er") as er_module:
        er_module.async_get.return_value = registry
        await async_setup_entry(hass, entry)

    registry.async_remove.assert_not_called()


# --- Use Standby is switched off once on upgrade (config entry minor version 2) --- #


def _stored_state(entity_id: str, state: str) -> MagicMock:
    """Return a saved state of ``entity_id`` as HA's restore data holds it."""
    stored = ha_surface.fake("StoredState")
    stored.state = ha_surface.fake("State")
    stored.state.entity_id = entity_id
    stored.state.state = state
    return stored


async def _migrate_with_load_reserve_switch(saved_state: str | None, *, switch_registered: bool = True,
                                      minor_version: int = 2):
    """Run async_migrate_entry for an entry whose retired Load Reserve switch last held ``saved_state``.

    ``saved_state`` ``None`` = the restore data has no record of the switch.
    Returns the hass whose ``async_update_entry`` call is to be inspected.
    """
    from custom_components.sun_sale import async_migrate_entry

    switch_id = "switch.sunsale_load_reserve"
    registry = ha_surface.fake("EntityRegistry")
    registry.async_get_entity_id.side_effect = (
        lambda domain, platform, unique_id: (
            switch_id if switch_registered and (domain, platform, unique_id)
            == ("switch", DOMAIN, "test_entry_load_reserve") else None
        )
    )
    restore_data = ha_surface.fake("RestoreStateData")
    restore_data.async_get_stored_states.return_value = [] if saved_state is None else [
        _stored_state("switch.some_other_entity", "on"),
        _stored_state(switch_id, saved_state),
    ]
    hass = make_hass()
    entry = make_entry()
    entry.minor_version = minor_version
    entry.options = {"some_option": 5}
    with patch("custom_components.sun_sale.er") as er_module, \
            patch("custom_components.sun_sale.async_get_restore_state", return_value=restore_data):
        er_module.async_get.return_value = registry
        assert await async_migrate_entry(hass, entry) is True
    return hass, entry


@pytest.mark.parametrize("saved_state", ["off", "unknown", "unavailable", None])
async def test_migration_to_3_marks_an_entry_whose_load_reserve_switch_was_off_or_never_set(saved_state):
    hass, entry = await _migrate_with_load_reserve_switch(saved_state)

    hass.config_entries.async_update_entry.assert_called_once_with(
        entry,
        options={"some_option": 5, CONF_LOAD_RESERVE_DAYS_RESET_PENDING: True},
        minor_version=3,
    )


async def test_migration_to_3_leaves_an_entry_whose_load_reserve_switch_was_on_with_its_days():
    hass, entry = await _migrate_with_load_reserve_switch("on")

    hass.config_entries.async_update_entry.assert_called_once_with(
        entry, options={"some_option": 5}, minor_version=3,
    )


async def test_migration_to_3_leaves_an_entry_with_no_load_reserve_switch_with_its_own_days():
    hass, entry = await _migrate_with_load_reserve_switch("off", switch_registered=False)

    hass.config_entries.async_update_entry.assert_called_once_with(
        entry, options={"some_option": 5}, minor_version=3,
    )


async def test_a_minor_version_1_entry_gets_both_markers():
    hass, entry = await _migrate_with_load_reserve_switch("off", minor_version=1)

    hass.config_entries.async_update_entry.assert_called_once_with(
        entry,
        options={
            "some_option": 5,
            CONF_USE_STANDBY_RESET_PENDING: True,
            CONF_LOAD_RESERVE_DAYS_RESET_PENDING: True,
        },
        minor_version=3,
    )


async def test_a_minor_version_1_entry_with_the_switch_on_gets_only_the_use_standby_marker():
    hass, entry = await _migrate_with_load_reserve_switch("on", minor_version=1)

    hass.config_entries.async_update_entry.assert_called_once_with(
        entry,
        options={"some_option": 5, CONF_USE_STANDBY_RESET_PENDING: True},
        minor_version=3,
    )


async def test_a_minor_version_3_entry_is_not_migrated():
    hass, _ = await _migrate_with_load_reserve_switch("off", minor_version=3)

    hass.config_entries.async_update_entry.assert_not_called()


def test_new_config_entries_are_created_at_minor_version_3():
    from custom_components.sun_sale.config_flow import SunSaleConfigFlow

    assert SunSaleConfigFlow.MINOR_VERSION == 3


async def test_setup_removes_the_registry_entry_of_the_retired_load_reserve_switch():
    """The Days number replaced the Load Reserve switch; its entry must not linger as unavailable."""
    registry = ha_surface.fake("EntityRegistry")
    registered = {
        "test_entry_load_reserve": "switch.sunsale_load_reserve",
        "test_entry_precharge": "switch.sunsale_precharge",
        "other_entry_load_reserve": "switch.other_load_reserve",
    }
    registry.async_get_entity_id.side_effect = (
        lambda domain, platform, unique_id: (
            registered.get(unique_id) if (domain, platform) == ("switch", DOMAIN) else None
        )
    )
    hass = make_hass()
    entry = make_entry()

    with patch("custom_components.sun_sale.SunSaleCoordinator", return_value=_failing_coordinator()), \
            patch("custom_components.sun_sale.er") as er_module:
        er_module.async_get.return_value = registry
        await async_setup_entry(hass, entry)

    removed = {c.args[0] for c in registry.async_remove.call_args_list}
    assert removed == {"switch.sunsale_load_reserve"}
