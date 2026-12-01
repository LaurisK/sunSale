"""Tests for number.py — schedule-policy tuning knob entities."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.sun_sale.contract.const import CONF_LOAD_RESERVE_DAYS_RESET_PENDING
from custom_components.sun_sale.contract.models import BuyOrder
from custom_components.sun_sale.number import (
    BuyOrderEnergyNumber,
    BuyOrderHoursNumber,
    LoadReserveDaysNumber,
    ModeChangePenaltyNumber,
    OverfillBoostNumber,
    PrechargeDaysNumber,
    PrechargeHaircutNumber,
    PrechargeTargetSocNumber,
    ProfitabilityTiltAlphaNumber,
    TerminalValueDiscountNumber,
)
from custom_components.sun_sale.orchestration.coordinator import SunSaleCoordinator
from custom_components.sun_sale.orchestration.cycle_steps import ScheduleKnobs


def _make_number(cls, attr: str, initial: float):
    """Construct a Number entity bound to a coordinator holding real ScheduleKnobs."""
    coord = MagicMock()
    coord.knobs = ScheduleKnobs(**{attr: initial})
    entry = MagicMock()
    entry.entry_id = "test_entry"
    return cls(coord, entry), coord


@pytest.mark.parametrize(
    ("cls", "attr", "suffix", "initial"),
    [
        (ModeChangePenaltyNumber, "mode_change_penalty_eur_per_kwh", "mode_change_penalty", 0.005),
        (ProfitabilityTiltAlphaNumber, "profitability_tilt_alpha", "profitability_tilt_alpha", 0.5),
        (TerminalValueDiscountNumber, "terminal_value_discount", "terminal_value_discount", 0.5),
        (LoadReserveDaysNumber, "load_reserve_days", "load_reserve_days", 3),
        (BuyOrderHoursNumber, "buy_order_hours", "buy_order_hours", 6.0),
        (OverfillBoostNumber, "overfill_boost_pct", "overfill_boost_pct", 20.0),
        (PrechargeDaysNumber, "precharge_days", "precharge_days", 3),
        (PrechargeTargetSocNumber, "precharge_target_soc_pct", "precharge_target_soc_pct", 80.0),
        (PrechargeHaircutNumber, "precharge_haircut_pct", "precharge_haircut_pct", 10.0),
    ],
)
def test_native_value_mirrors_coordinator(cls, attr, suffix, initial):
    n, _ = _make_number(cls, attr, initial)
    assert n.native_value == pytest.approx(initial)
    assert n._attr_unique_id == f"test_entry_{suffix}"


@pytest.mark.parametrize(
    ("cls", "attr"),
    [
        (ModeChangePenaltyNumber, "mode_change_penalty_eur_per_kwh"),
        (ProfitabilityTiltAlphaNumber, "profitability_tilt_alpha"),
        (TerminalValueDiscountNumber, "terminal_value_discount"),
        (LoadReserveDaysNumber, "load_reserve_days"),
        (OverfillBoostNumber, "overfill_boost_pct"),
        (PrechargeDaysNumber, "precharge_days"),
        (PrechargeTargetSocNumber, "precharge_target_soc_pct"),
        (PrechargeHaircutNumber, "precharge_haircut_pct"),
    ],
)
async def test_set_native_value_writes_to_coordinator(cls, attr):
    n, coord = _make_number(cls, attr, 0.0)
    await n.async_set_native_value(0.25)
    assert getattr(coord.knobs, attr) == pytest.approx(0.25)


@pytest.mark.parametrize(
    "cls",
    [ModeChangePenaltyNumber, ProfitabilityTiltAlphaNumber, TerminalValueDiscountNumber],
)
def test_device_info_groups_under_sunsale(cls):
    n, _ = _make_number(cls, cls._knob, 0.0)
    info = n.device_info
    assert any("sun_sale" in str(ident) for ident in info["identifiers"])


# ---------------------------------------------------------------------------
# Restore logic — only numeric strings should overwrite the init default.
# ---------------------------------------------------------------------------


async def test_restore_unknown_state_preserves_default(monkeypatch):
    n, coord = _make_number(
        ModeChangePenaltyNumber, "mode_change_penalty_eur_per_kwh", 0.005,
    )

    async def _fake_last_state():
        return SimpleNamespace(state="unknown")

    monkeypatch.setattr(n, "async_get_last_state", _fake_last_state)
    await n.async_added_to_hass()

    assert coord.knobs.mode_change_penalty_eur_per_kwh == pytest.approx(0.005)


async def test_restore_non_numeric_state_preserves_default(monkeypatch):
    n, coord = _make_number(
        ProfitabilityTiltAlphaNumber, "profitability_tilt_alpha", 0.5,
    )

    async def _fake_last_state():
        return SimpleNamespace(state="not-a-number")

    monkeypatch.setattr(n, "async_get_last_state", _fake_last_state)
    await n.async_added_to_hass()

    assert coord.knobs.profitability_tilt_alpha == pytest.approx(0.5)


async def test_restore_numeric_state_overrides_default(monkeypatch):
    n, coord = _make_number(
        TerminalValueDiscountNumber, "terminal_value_discount", 0.5,
    )

    async def _fake_last_state():
        return SimpleNamespace(state="0.25")

    monkeypatch.setattr(n, "async_get_last_state", _fake_last_state)
    await n.async_added_to_hass()

    assert coord.knobs.terminal_value_discount == pytest.approx(0.25)


def test_load_reserve_days_span_0_to_6_in_whole_days():
    days, _ = _make_number(LoadReserveDaysNumber, "load_reserve_days", 3)
    assert (
        days._attr_native_min_value, days._attr_native_max_value, days._attr_native_step,
    ) == (0, 6, 1)


def test_a_new_install_has_load_reserve_days_at_zero():
    assert ScheduleKnobs().load_reserve_days == 0


@pytest.mark.parametrize("days", [0, 1, 6])
async def test_load_reserve_days_accept_0_1_and_6(days):
    n, coord = _make_number(LoadReserveDaysNumber, "load_reserve_days", 3)
    await n.async_set_native_value(days)
    assert coord.knobs.load_reserve_days == days


# --- Load Reserve Days is reset to 0 once on upgrade (one-shot marker in the options) --- #


def _days_number_with_options(options: dict, saved: str, monkeypatch):
    n, coord = _make_number(LoadReserveDaysNumber, "load_reserve_days", 0)
    n._entry.options = options
    n.hass = MagicMock()
    n.async_write_ha_state = MagicMock()

    async def _fake_last_state():
        return SimpleNamespace(state=saved)

    monkeypatch.setattr(n, "async_get_last_state", _fake_last_state)
    return n, coord


async def test_restored_days_with_the_upgrade_marker_become_zero_and_the_marker_is_removed(monkeypatch):
    n, coord = _days_number_with_options(
        {CONF_LOAD_RESERVE_DAYS_RESET_PENDING: True, "keep": 1}, "3", monkeypatch,
    )

    await n.async_added_to_hass()

    assert coord.knobs.load_reserve_days == 0
    assert n.native_value == 0
    n.hass.config_entries.async_update_entry.assert_called_once_with(n._entry, options={"keep": 1})


async def test_restored_days_without_the_marker_are_kept_on_a_later_setup(monkeypatch):
    n, coord = _days_number_with_options({"keep": 1}, "3", monkeypatch)

    await n.async_added_to_hass()

    assert coord.knobs.load_reserve_days == 3
    n.hass.config_entries.async_update_entry.assert_not_called()


async def test_the_upgrade_marker_resets_days_even_with_no_saved_state(monkeypatch):
    n, coord = _days_number_with_options({CONF_LOAD_RESERVE_DAYS_RESET_PENDING: True}, "unknown", monkeypatch)
    coord.knobs.load_reserve_days = 3

    await n.async_added_to_hass()

    assert coord.knobs.load_reserve_days == 0


def test_overfill_boost_knob_is_a_percentage_defaulting_to_twenty():
    """The boost is a whole-percent knob from 0 to 100."""
    boost, _ = _make_number(OverfillBoostNumber, "overfill_boost_pct", 20.0)
    assert (
        boost._attr_native_min_value, boost._attr_native_max_value, boost._attr_native_step,
    ) == (0.0, 100.0, 5)
    assert boost._attr_native_unit_of_measurement == "%"
    assert ScheduleKnobs().overfill_boost_pct == 20.0


def test_precharge_knobs_span_a_week_and_a_percent_scale():
    """Days run 1–7 in whole days, defaulting to 3; the target is a percent defaulting to 80."""
    days, _ = _make_number(PrechargeDaysNumber, "precharge_days", 3)
    target, _ = _make_number(PrechargeTargetSocNumber, "precharge_target_soc_pct", 80.0)
    assert (
        days._attr_native_min_value, days._attr_native_max_value, days._attr_native_step,
    ) == (1, 7, 1)
    assert ScheduleKnobs().precharge_days == 3
    assert (
        target._attr_native_min_value, target._attr_native_max_value, target._attr_native_step,
    ) == (10.0, 100.0, 5)
    assert target._attr_native_unit_of_measurement == "%"
    assert ScheduleKnobs().precharge_target_soc_pct == 80.0


def test_precharge_haircut_is_a_percent_that_defaults_to_trusting_the_forecast():
    """0–50 % in steps of 5, defaulting to 0 so the precharge plans on the forecast as given."""
    haircut, _ = _make_number(PrechargeHaircutNumber, "precharge_haircut_pct", 0.0)
    assert (
        haircut._attr_native_min_value, haircut._attr_native_max_value, haircut._attr_native_step,
    ) == (0.0, 50.0, 5)
    assert haircut._attr_native_unit_of_measurement == "%"
    assert ScheduleKnobs().precharge_haircut_pct == 0.0


# ---------------------------------------------------------------------------
# Buy order numbers: views of the order the coordinator owns
# ---------------------------------------------------------------------------


class _MemoryStore:
    """A fake of ``PersistentStore``: the cached value and an awaitable save."""

    def __init__(self, value=None) -> None:
        self.value = value

    async def save(self, value) -> None:
        self.value = value


def _buy_order_numbers(order=None):
    """Both buy-order numbers on a real coordinator whose order store is in memory."""
    entry = MagicMock()
    entry.entry_id = "test_entry"
    entry.data = {}
    coord = SunSaleCoordinator(MagicMock(), entry)
    coord._buy_order_store = _MemoryStore(order)  # noqa: SLF001
    return BuyOrderEnergyNumber(coord, entry), BuyOrderHoursNumber(coord, entry), coord


async def test_setting_the_energy_places_an_order_due_the_hours_number_after_now():
    energy, hours, coord = _buy_order_numbers()
    await hours.async_set_native_value(6.0)
    before = datetime.now(UTC)
    await energy.async_set_native_value(5.0)
    after = datetime.now(UTC)
    order = coord.buy_order
    assert order is not None
    assert (order.placed_kwh, order.remaining_kwh) == (5.0, 5.0)
    assert before <= order.placed_at <= after
    assert order.deadline - order.placed_at == timedelta(hours=6)


async def test_setting_the_energy_to_zero_cancels_the_order():
    energy, _, coord = _buy_order_numbers()
    await energy.async_set_native_value(5.0)
    await energy.async_set_native_value(0.0)
    assert energy.native_value == 0.0
    assert coord.buy_order is not None
    assert coord.buy_order.remaining_kwh == 0.0


async def test_changing_the_hours_moves_the_open_orders_deadline_to_now_plus_the_hours():
    energy, hours, coord = _buy_order_numbers()
    await energy.async_set_native_value(5.0)
    before = datetime.now(UTC)
    await hours.async_set_native_value(30.0)
    after = datetime.now(UTC)
    assert coord.buy_order is not None
    assert before + timedelta(hours=30) <= coord.buy_order.deadline <= after + timedelta(hours=30)
    assert coord.buy_order.remaining_kwh == 5.0


def test_the_energy_number_reads_the_remaining_kwh_from_the_coordinator():
    now = datetime(2024, 1, 15, tzinfo=UTC)
    energy, _, coord = _buy_order_numbers()
    assert energy.native_value == 0.0
    coord._buy_order_store.value = BuyOrder(5.0, now, now + timedelta(hours=12), 3.25, now)  # noqa: SLF001
    assert energy.native_value == pytest.approx(3.25)


def test_the_buy_order_numbers_are_one_to_forty_eight_hours_and_a_kwh_amount():
    energy, hours, _ = _buy_order_numbers()
    assert (hours._attr_native_min_value, hours._attr_native_max_value) == (1, 48)
    assert hours._attr_native_unit_of_measurement == "h"
    assert energy._attr_native_min_value == 0.0
    assert energy._attr_native_unit_of_measurement == "kWh"
    assert energy._attr_unique_id != hours._attr_unique_id
