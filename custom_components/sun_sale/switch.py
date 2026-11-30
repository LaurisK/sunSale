"""Switch entities for sunSale: master automation + schedule policy toggles."""
from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .contract.const import CONF_USE_STANDBY_RESET_PENDING, DOMAIN
from .orchestration.coordinator import SunSaleCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up sunSale switches (automation master + schedule policy toggles).

    Args:
        hass: Home Assistant instance.
        entry: Config entry being set up.
        async_add_entities: Callback to register entities with HA.
    """
    coordinator: SunSaleCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([
        AutomationSwitch(coordinator, entry),
        UseStandbySwitch(coordinator, entry),
        AllowGridChargingSwitch(coordinator, entry),
        AllowFeedInSwitch(coordinator, entry),
        AllowDischargeToGridSwitch(coordinator, entry),
        LoadReserveSwitch(coordinator, entry),
        DischargeGateSwitch(coordinator, entry),
        FeedInFloorSwitch(coordinator, entry),
        PrechargeSwitch(coordinator, entry),
    ])


class _SunSaleSwitchBase(CoordinatorEntity, RestoreEntity, SwitchEntity):
    """Common scaffolding for sunSale switches that mirror a coordinator flag.

    Subclasses set ``_attr_name``, ``_attr_icon``, ``_unique_suffix`` (used to
    build the entity unique_id) and ``_flag`` (name of the bool field it mirrors
    on :attr:`_owner`). First install keeps the flag's own default.
    """

    _unique_suffix: str = ""
    _flag: str = ""

    @property
    def _owner(self) -> object:
        """Return the object holding the flag: the coordinator's schedule knobs."""
        return self.coordinator.knobs

    def __init__(self, coordinator: SunSaleCoordinator, entry: ConfigEntry) -> None:
        """Initialise the switch and pin its unique_id to the config entry.

        Args:
            coordinator: sunSale data coordinator.
            entry: Config entry this switch belongs to.
        """
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_{self._unique_suffix}"
        self._entry = entry

    async def async_added_to_hass(self) -> None:
        """Restore the persisted on/off state when available.

        HA may restore the entity with ``unknown``/``unavailable`` during boot
        — those states carry no policy decision, so we keep the flag's default
        instead of forcing it to False.
        """
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None and last.state in (STATE_ON, STATE_OFF):
            setattr(self._owner, self._flag, last.state == STATE_ON)

    @property
    def device_info(self) -> dict:
        """Return device registry info so all switches group under the sunSale device."""
        return {
            "identifiers": {(DOMAIN, self._entry.entry_id)},
            "name": "sunSale",
            "manufacturer": "sunSale",
        }

    @property
    def is_on(self) -> bool:
        """Return the current value of the backing coordinator flag."""
        return bool(getattr(self._owner, self._flag))

    async def async_turn_on(self, **kwargs) -> None:
        """Flip the backing flag on and push the new state to HA."""
        setattr(self._owner, self._flag, True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs) -> None:
        """Flip the backing flag off and push the new state to HA."""
        setattr(self._owner, self._flag, False)
        self.async_write_ha_state()


class AutomationSwitch(_SunSaleSwitchBase):
    """When off the coordinator still computes schedules but sends no commands.

    The one exception: it powers the inverter back on if sunSale powered it off.

    State is persisted via RestoreEntity so it survives HA restarts.
    Defaults to OFF on first install.
    """

    _attr_name = "sunSale Automation"
    _attr_icon = "mdi:auto-fix"
    _unique_suffix = "enabled"
    _flag = "automation_enabled"

    @property
    def _owner(self) -> object:
        """Return the coordinator itself: automation is not a schedule knob."""
        return self.coordinator


class UseStandbySwitch(_SunSaleSwitchBase):
    """When on the scheduler may plan StandBy, the inverter's power-off, at night.

    StandBy is planned only in slots with the sun below the horizon (at the home
    location), at any battery charge, and only where it beats keeping the inverter
    on. When off StandBy is removed from the DP action set, so the planner falls
    back to SelfUse. Defaults to OFF for a new entry; the upgrade to config entry
    minor version 2 switches it off once for an existing one.
    """

    _attr_name = "sunSale Use Standby"
    _attr_icon = "mdi:battery-clock"
    _unique_suffix = "use_standby"
    _flag = "use_standby"

    async def async_turn_off(self, **kwargs) -> None:
        """Switch off and release a manual ``stand_by`` override, which needs this on."""
        await super().async_turn_off(**kwargs)
        await self.coordinator.reset_standby_override()

    async def async_added_to_hass(self) -> None:
        """Restore the saved state, apply the one-time upgrade reset, release a stand_by override.

        The config-entry migration to minor version 2 leaves a marker in the
        options; while it is there the restored state is overridden with off and
        the marker is removed, so a later setup keeps whatever the user chose.
        Once the state is settled, a manual ``stand_by`` override restored by the
        select (whichever platform was set up first) is released if Use Standby
        is off.
        """
        await super().async_added_to_hass()
        if CONF_USE_STANDBY_RESET_PENDING in self._entry.options:
            self.coordinator.knobs.use_standby = False
            self.async_write_ha_state()
            self.hass.config_entries.async_update_entry(
                self._entry,
                options={
                    k: v for k, v in self._entry.options.items()
                    if k != CONF_USE_STANDBY_RESET_PENDING
                },
            )
        self.coordinator.use_standby_restored = True
        if not self.coordinator.knobs.use_standby:
            await self.coordinator.reset_standby_override()


class AllowGridChargingSwitch(_SunSaleSwitchBase):
    """When on the scheduler may pick GridCharge (force grid-charge) at low prices.

    When off GridCharge is removed from the DP action set, prohibiting battery
    charging from the grid no matter how cheap import becomes. Defaults to ON
    so existing installs see no change.
    """

    _attr_name = "sunSale Allow Grid Charging"
    _attr_icon = "mdi:transmission-tower-import"
    _unique_suffix = "allow_grid_charging"
    _flag = "allow_grid_charging"


class AllowFeedInSwitch(_SunSaleSwitchBase):
    """When on the scheduler may pick FeedIn-priority during surplus solar slots.

    When off, FeedIn is removed from the action set. Export to the grid can
    still occur via SelfUse when there is over-cap solar, but the explicit
    feed-in-priority mode is suppressed. Defaults to ON.
    """

    _attr_name = "sunSale Allow Feed-In"
    _attr_icon = "mdi:transmission-tower-export"
    _unique_suffix = "allow_feed_in"
    _flag = "allow_feed_in"


class AllowDischargeToGridSwitch(_SunSaleSwitchBase):
    """When on the scheduler may pick the explicit Discharge-to-grid mode at high sell prices.

    When off, Discharge is removed from the action set. The battery may still
    discharge to cover local load via SelfUse/NoExport, but the planner will
    not actively sell stored energy. Defaults to ON.
    """

    _attr_name = "sunSale Allow Discharge to Grid"
    _attr_icon = "mdi:battery-arrow-up"
    _unique_suffix = "allow_discharge_to_grid"
    _flag = "allow_discharge_to_grid"


class LoadReserveSwitch(_SunSaleSwitchBase):
    """When on the scheduler holds charge for the next days' uncovered house load.

    End-of-horizon charge up to the household load that forecast solar will not
    cover over the next three days is valued at what buying that load would
    cost, instead of the flat sell-side terminal value — so the planner stops
    selling at an evening peak what the house then buys back overnight.
    Dispatch-affecting, hence OFF by default.
    """

    _attr_name = "sunSale Load Reserve"
    _attr_icon = "mdi:home-battery"
    _unique_suffix = "load_reserve"
    _flag = "load_reserve_enabled"


class DischargeGateSwitch(_SunSaleSwitchBase):
    """When on the scheduler sells stored energy only above the running sell average.

    Discharge-to-grid is then offered only in slots selling at or above the
    running sell-price average (0.9 × previous + 0.1 × the price yesterday's
    discharges to the grid really sold at, updated daily) — with two additions
    that sell below it only for energy that comes back: stage 1 (overfill) plans
    for a stronger sun than forecast (the overfill boost) and sells stored energy
    in the best-priced slots to make room for the surplus, and stage 6 (profit)
    plans a buy→sell or sell→buy pair inside the known prices that returns what
    it sells. Each stage appends to the plan before it and never takes a slot
    back. Dispatch-affecting, hence OFF by default.
    """

    _attr_name = "sunSale Discharge Above Average"
    _attr_icon = "mdi:battery-arrow-up-outline"
    _unique_suffix = "discharge_gate"
    _flag = "discharge_gate_enabled"


class FeedInFloorSwitch(_SunSaleSwitchBase):
    """When on the scheduler feeds solar in only above what storing it would fetch.

    FeedIn is then offered only in slots selling at or above the running sell
    average × round-trip efficiency − the wear of both legs: a kWh stored now and
    sold at the average comes back as that much. Below it the surplus goes into
    the battery (self-use) and only what does not fit is exported, so cheap
    midday feed-in makes way for the better-priced slots ahead. A plan that would
    fill the battery anyway is left as it is. Dispatch-affecting, hence OFF by
    default.
    """

    _attr_name = "sunSale Feed-in Above Average"
    _attr_icon = "mdi:transmission-tower-export"
    _unique_suffix = "feed_in_floor"
    _flag = "feed_in_floor_enabled"


class PrechargeSwitch(_SunSaleSwitchBase):
    """When on the scheduler fills leftover cheap slots up toward a target SoC.

    If the next Precharge Days of forecast solar would not lift the battery to
    the Precharge Target SoC (counting only 1 − the Precharge Forecast Haircut of
    the forecast), the plan so far stops short of it, and a confirmed price slot
    buys below the running buy-price average (0.9 × previous + 0.1 × the price
    yesterday's grid charging really paid, updated daily), the planner plans
    again with the missing energy worth that average at the end of its horizon —
    so the unused slots under the average fill up. Meant for the dark months, to
    have charge in hand for prices beyond the plan's reach. Dispatch-affecting,
    hence OFF by default.
    """

    _attr_name = "sunSale Precharge Below Average"
    _attr_icon = "mdi:battery-plus-outline"
    _unique_suffix = "precharge"
    _flag = "precharge_enabled"
