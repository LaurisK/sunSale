"""Number entities for sunSale schedule-policy tuning knobs.

Each entity is a thin proxy over a single ``float`` field of the coordinator's
``ScheduleKnobs``. The coordinator clamps the value into the bounds
declared in ``contract.const`` before packing it into ``SchedulePolicy``
each cycle, so an out-of-range write here never reaches the DP unclamped.

State is persisted via ``RestoreEntity`` so users do not need to re-tune
their setpoints after a HA restart.
"""
from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .contract.const import (
    BUY_ORDER_HOURS_MAX,
    BUY_ORDER_HOURS_MIN,
    BUY_ORDER_KWH_MAX,
    BUY_ORDER_KWH_MIN,
    CONF_LOAD_RESERVE_DAYS_RESET_PENDING,
    DOMAIN,
    SCHEDULE_LOAD_RESERVE_DAYS_MAX,
    SCHEDULE_LOAD_RESERVE_DAYS_MIN,
    SCHEDULE_MAX_DISCHARGE_TO_GRID_KW_MAX,
    SCHEDULE_MAX_DISCHARGE_TO_GRID_KW_MIN,
    SCHEDULE_MODE_CHANGE_PENALTY_MAX,
    SCHEDULE_MODE_CHANGE_PENALTY_MIN,
    SCHEDULE_OVERFILL_BOOST_PCT_MAX,
    SCHEDULE_OVERFILL_BOOST_PCT_MIN,
    SCHEDULE_PRECHARGE_DAYS_MAX,
    SCHEDULE_PRECHARGE_DAYS_MIN,
    SCHEDULE_PRECHARGE_HAIRCUT_PCT_MAX,
    SCHEDULE_PRECHARGE_HAIRCUT_PCT_MIN,
    SCHEDULE_PRECHARGE_TARGET_SOC_PCT_MAX,
    SCHEDULE_PRECHARGE_TARGET_SOC_PCT_MIN,
    SCHEDULE_PROFITABILITY_TILT_ALPHA_MAX,
    SCHEDULE_PROFITABILITY_TILT_ALPHA_MIN,
    SCHEDULE_TERMINAL_VALUE_DISCOUNT_MAX,
    SCHEDULE_TERMINAL_VALUE_DISCOUNT_MIN,
)
from .currency import per_kwh_unit, resolve_currency
from .orchestration.coordinator import SunSaleCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Register sunSale schedule-policy Number entities.

    Args:
        hass: Home Assistant instance.
        entry: Config entry being set up.
        async_add_entities: Callback to register entities with HA.
    """
    coordinator: SunSaleCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([
        ModeChangePenaltyNumber(coordinator, entry),
        ProfitabilityTiltAlphaNumber(coordinator, entry),
        TerminalValueDiscountNumber(coordinator, entry),
        MaxDischargeToGridKwNumber(coordinator, entry),
        LoadReserveDaysNumber(coordinator, entry),
        BuyOrderEnergyNumber(coordinator, entry),
        BuyOrderHoursNumber(coordinator, entry),
        OverfillBoostNumber(coordinator, entry),
        PrechargeDaysNumber(coordinator, entry),
        PrechargeTargetSocNumber(coordinator, entry),
        PrechargeHaircutNumber(coordinator, entry),
    ])


class _SunSalePolicyNumber(CoordinatorEntity, RestoreEntity, NumberEntity):
    """Common scaffolding for a Number entity mirroring a float coordinator attr.

    Subclasses set ``_attr_name``, ``_attr_icon``, ``_unique_suffix``
    (entity unique_id suffix), ``_knob`` (float field on the coordinator's
    ``ScheduleKnobs``) and ``_attr_native_min_value`` / ``_attr_native_max_value``
    / ``_attr_native_step``. First install keeps the knob's own default.
    """

    _attr_mode = NumberMode.BOX
    _attr_entity_category = None    # surface as a primary control, not diagnostic.
    _unique_suffix: str = ""
    _knob: str = ""

    def __init__(self, coordinator: SunSaleCoordinator, entry: ConfigEntry) -> None:
        """Pin the unique_id to the config entry and stash the entry for device_info.

        Args:
            coordinator: sunSale data coordinator.
            entry: Config entry this entity belongs to.
        """
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_{self._unique_suffix}"
        self._entry = entry
        if getattr(self, "_attr_native_unit_of_measurement", None) == "EUR/kWh":
            self._attr_native_unit_of_measurement = per_kwh_unit(resolve_currency(entry))

    async def async_added_to_hass(self) -> None:
        """Restore the persisted setpoint; otherwise keep the knob's default.

        ``unknown`` / ``unavailable`` restore states do not encode a setpoint,
        so we leave the knob's default in place rather than
        overwriting it with NaN.
        """
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is None or last.state in (STATE_UNKNOWN, STATE_UNAVAILABLE, None):
            return
        try:
            value = float(last.state)
        except (TypeError, ValueError):
            return
        setattr(self.coordinator.knobs, self._knob, value)

    @property
    def device_info(self) -> dict:
        """Group all sunSale entities under the same device row."""
        return {
            "identifiers": {(DOMAIN, self._entry.entry_id)},
            "name": "sunSale",
            "manufacturer": "sunSale",
        }

    @property
    def native_value(self) -> float:
        """Return the current value of the backing coordinator attribute."""
        return float(getattr(self.coordinator.knobs, self._knob))

    async def async_set_native_value(self, value: float) -> None:
        """Persist the new value and push state to HA.

        Args:
            value: The new setpoint requested by the user.
        """
        setattr(self.coordinator.knobs, self._knob, float(value))
        self.async_write_ha_state()


class ModeChangePenaltyNumber(_SunSalePolicyNumber):
    """EUR/kWh penalty deducted whenever the planner changes mode between slots."""

    _attr_name = "sunSale Mode-Change Penalty"
    _attr_icon = "mdi:swap-horizontal"
    _attr_native_unit_of_measurement = "EUR/kWh"
    _attr_native_min_value = SCHEDULE_MODE_CHANGE_PENALTY_MIN
    _attr_native_max_value = SCHEDULE_MODE_CHANGE_PENALTY_MAX
    _attr_native_step = 0.001
    _unique_suffix = "mode_change_penalty"
    _knob = "mode_change_penalty_eur_per_kwh"


class ProfitabilityTiltAlphaNumber(_SunSalePolicyNumber):
    """Strength of the profitability-score bias on end-of-horizon SoC value."""

    _attr_name = "sunSale Profitability Tilt α"
    _attr_icon = "mdi:tune-vertical"
    _attr_native_min_value = SCHEDULE_PROFITABILITY_TILT_ALPHA_MIN
    _attr_native_max_value = SCHEDULE_PROFITABILITY_TILT_ALPHA_MAX
    _attr_native_step = 0.05
    _unique_suffix = "profitability_tilt_alpha"
    _knob = "profitability_tilt_alpha"


class TerminalValueDiscountNumber(_SunSalePolicyNumber):
    """Multiplier applied to the in-horizon median sell when valuing end-SoC."""

    _attr_name = "sunSale Terminal-Value Discount"
    _attr_icon = "mdi:percent-outline"
    _attr_native_min_value = SCHEDULE_TERMINAL_VALUE_DISCOUNT_MIN
    _attr_native_max_value = SCHEDULE_TERMINAL_VALUE_DISCOUNT_MAX
    _attr_native_step = 0.05
    _unique_suffix = "terminal_value_discount"
    _knob = "terminal_value_discount"


class LoadReserveDaysNumber(_SunSalePolicyNumber):
    """Days after the plan's end whose uncovered house load the load reserve holds; 0 = no reserve."""

    _attr_name = "sunSale Load Reserve Days"
    _attr_icon = "mdi:calendar-range"
    _attr_native_unit_of_measurement = "d"
    _attr_native_min_value = SCHEDULE_LOAD_RESERVE_DAYS_MIN
    _attr_native_max_value = SCHEDULE_LOAD_RESERVE_DAYS_MAX
    _attr_native_step = 1
    _unique_suffix = "load_reserve_days"
    _knob = "load_reserve_days"

    async def async_added_to_hass(self) -> None:
        """Restore the saved days, then apply the one-time upgrade reset to 0.

        The config-entry migration to minor version 3 leaves a marker in the
        options when the retired Load Reserve switch was off (or had no saved
        state); while it is there the restored days are overridden with 0 and the
        marker is removed, so a later setup keeps whatever the user chose.
        """
        await super().async_added_to_hass()
        if CONF_LOAD_RESERVE_DAYS_RESET_PENDING in self._entry.options:
            self.coordinator.knobs.load_reserve_days = 0
            self.async_write_ha_state()
            self.hass.config_entries.async_update_entry(
                self._entry,
                options={
                    k: v for k, v in self._entry.options.items()
                    if k != CONF_LOAD_RESERVE_DAYS_RESET_PENDING
                },
            )


class BuyOrderEnergyNumber(CoordinatorEntity, NumberEntity):
    """The buy order: energy still to buy (kWh); setting it places an order, 0 cancels.

    Not a knob: it reads the order the coordinator owns and restores nothing. The
    order is a persisted record, and the number counts down as the battery really
    charges from the grid.
    """

    _attr_name = "sunSale Buy Order Energy"
    _attr_icon = "mdi:cart-arrow-down"
    _attr_native_unit_of_measurement = "kWh"
    _attr_native_min_value = BUY_ORDER_KWH_MIN
    _attr_native_max_value = BUY_ORDER_KWH_MAX
    _attr_native_step = 0.5
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator: SunSaleCoordinator, entry: ConfigEntry) -> None:
        """Pin entity to config entry.

        Args:
            coordinator: sunSale data coordinator.
            entry: Config entry this entity belongs to.
        """
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_buy_order_kwh"
        self._entry = entry

    @property
    def device_info(self) -> dict:
        """Group under the sunSale device row."""
        return {
            "identifiers": {(DOMAIN, self._entry.entry_id)},
            "name": "sunSale",
            "manufacturer": "sunSale",
        }

    @property
    def native_value(self) -> float:
        """Return the kWh of the order still to buy (0 with no order)."""
        order = self.coordinator.buy_order
        return float(order.remaining_kwh) if order is not None else 0.0

    async def async_set_native_value(self, value: float) -> None:
        """Place an order of ``value`` kWh due in the order's hours (0 cancels).

        Args:
            value: kWh to buy, requested by the user.
        """
        await self.coordinator.place_buy_order(float(value))
        self.async_write_ha_state()


class BuyOrderHoursNumber(_SunSalePolicyNumber):
    """Hours until the buy order's deadline; changing it re-anchors an open order to now."""

    _attr_name = "sunSale Buy Order Hours"
    _attr_icon = "mdi:timer-outline"
    _attr_native_unit_of_measurement = "h"
    _attr_native_min_value = BUY_ORDER_HOURS_MIN
    _attr_native_max_value = BUY_ORDER_HOURS_MAX
    _attr_native_step = 1
    _unique_suffix = "buy_order_hours"
    _knob = "buy_order_hours"

    async def async_set_native_value(self, value: float) -> None:
        """Set the hours and move an open order's deadline to now + ``value`` hours.

        Args:
            value: Hours requested by the user.
        """
        await self.coordinator.set_buy_order_hours(float(value))
        self.async_write_ha_state()


class OverfillBoostNumber(_SunSalePolicyNumber):
    """Percent added to the generation forecast when the discharge gate plans."""

    _attr_name = "sunSale Overfill Generation Boost"
    _attr_icon = "mdi:solar-power-variant"
    _attr_native_unit_of_measurement = "%"
    _attr_native_min_value = SCHEDULE_OVERFILL_BOOST_PCT_MIN
    _attr_native_max_value = SCHEDULE_OVERFILL_BOOST_PCT_MAX
    _attr_native_step = 5
    _unique_suffix = "overfill_boost_pct"
    _knob = "overfill_boost_pct"


class PrechargeDaysNumber(_SunSalePolicyNumber):
    """Days of forecast solar the precharge checks before deciding to buy."""

    _attr_name = "sunSale Precharge Days"
    _attr_icon = "mdi:calendar-week"
    _attr_native_unit_of_measurement = "d"
    _attr_native_min_value = SCHEDULE_PRECHARGE_DAYS_MIN
    _attr_native_max_value = SCHEDULE_PRECHARGE_DAYS_MAX
    _attr_native_step = 1
    _unique_suffix = "precharge_days"
    _knob = "precharge_days"


class PrechargeTargetSocNumber(_SunSalePolicyNumber):
    """SoC the precharge holds at the end of the plan when the sun will not reach it."""

    _attr_name = "sunSale Precharge Target SoC"
    _attr_icon = "mdi:battery-charging-high"
    _attr_native_unit_of_measurement = "%"
    _attr_native_min_value = SCHEDULE_PRECHARGE_TARGET_SOC_PCT_MIN
    _attr_native_max_value = SCHEDULE_PRECHARGE_TARGET_SOC_PCT_MAX
    _attr_native_step = 5
    _unique_suffix = "precharge_target_soc_pct"
    _knob = "precharge_target_soc_pct"


class PrechargeHaircutNumber(_SunSalePolicyNumber):
    """Percent the forecast sun is assumed to run high by when the precharge buys."""

    _attr_name = "sunSale Precharge Forecast Haircut"
    _attr_icon = "mdi:weather-partly-cloudy"
    _attr_native_unit_of_measurement = "%"
    _attr_native_min_value = SCHEDULE_PRECHARGE_HAIRCUT_PCT_MIN
    _attr_native_max_value = SCHEDULE_PRECHARGE_HAIRCUT_PCT_MAX
    _attr_native_step = 5
    _unique_suffix = "precharge_haircut_pct"
    _knob = "precharge_haircut_pct"


class MaxDischargeToGridKwNumber(CoordinatorEntity, RestoreEntity, NumberEntity):
    """AC power cap (kW) for Discharge-to-grid mode.

    Setting this below the hardware max limits how aggressively the DP
    schedules grid export. ``max_discharge_to_grid_kw`` on the coordinator
    stores ``None`` for "use hardware max", represented in the UI as the
    entity's maximum value (``SCHEDULE_MAX_DISCHARGE_TO_GRID_KW_MAX``).

    This knob can only ever *reduce* the planned export rate. The coordinator
    additionally reduces it by the driver's live ``capability()`` before the DP
    sees it (``read_schedule_knobs``), so a value above what the inverter's
    control registers will accept has no effect — the binding cap wins. Raising
    this to its maximum therefore means "no planner-side cap beyond the
    hardware's own", not "export faster than the hardware allows".
    """

    _attr_name = "sunSale Max Discharge to Grid"
    _attr_icon = "mdi:transmission-tower-export"
    _attr_native_unit_of_measurement = "kW"
    _attr_native_min_value = SCHEDULE_MAX_DISCHARGE_TO_GRID_KW_MIN
    _attr_native_max_value = SCHEDULE_MAX_DISCHARGE_TO_GRID_KW_MAX
    _attr_native_step = 0.5
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator: SunSaleCoordinator, entry: ConfigEntry) -> None:
        """Pin entity to config entry.

        Args:
            coordinator: sunSale data coordinator.
            entry: Config entry this entity belongs to.
        """
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_max_discharge_to_grid_kw"
        self._entry = entry

    async def async_added_to_hass(self) -> None:
        """Restore persisted setpoint on startup.

        Args: none (inherited HA lifecycle hook).
        """
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is None or last.state in (STATE_UNKNOWN, STATE_UNAVAILABLE, None):
            return
        try:
            value = float(last.state)
        except (TypeError, ValueError):
            return
        # Treat max value as "unlimited" sentinel → None
        if value >= SCHEDULE_MAX_DISCHARGE_TO_GRID_KW_MAX:
            self.coordinator.knobs.max_discharge_to_grid_kw = None
        else:
            self.coordinator.knobs.max_discharge_to_grid_kw = value

    @property
    def device_info(self) -> dict:
        """Group under the sunSale device row."""
        return {
            "identifiers": {(DOMAIN, self._entry.entry_id)},
            "name": "sunSale",
            "manufacturer": "sunSale",
        }

    @property
    def native_value(self) -> float:
        """Return kW cap; maps None (unlimited) to the entity maximum."""
        v = self.coordinator.knobs.max_discharge_to_grid_kw
        return v if v is not None else SCHEDULE_MAX_DISCHARGE_TO_GRID_KW_MAX

    async def async_set_native_value(self, value: float) -> None:
        """Update the discharge cap; treat max value as unlimited.

        Args:
            value: New kW setpoint from HA UI.
        """
        if value >= SCHEDULE_MAX_DISCHARGE_TO_GRID_KW_MAX:
            self.coordinator.knobs.max_discharge_to_grid_kw = None
        else:
            self.coordinator.knobs.max_discharge_to_grid_kw = value
        self.async_write_ha_state()
