"""Tests for number.py — schedule-policy tuning knob entities."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.sun_sale.number import (
    LoadReserveDaysNumber,
    LoadReserveExtraKwhNumber,
    ModeChangePenaltyNumber,
    OverfillBoostNumber,
    PrechargeDaysNumber,
    PrechargeHaircutNumber,
    PrechargeTargetSocNumber,
    ProfitabilityTiltAlphaNumber,
    TerminalValueDiscountNumber,
)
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
        (LoadReserveExtraKwhNumber, "load_reserve_extra_kwh", "load_reserve_extra_kwh", 12.5),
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
        (LoadReserveExtraKwhNumber, "load_reserve_extra_kwh"),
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


def test_load_reserve_knob_bounds():
    """Days span 3–6 in whole days; extra kWh starts at 0."""
    days, _ = _make_number(LoadReserveDaysNumber, "load_reserve_days", 3)
    extra, _ = _make_number(LoadReserveExtraKwhNumber, "load_reserve_extra_kwh", 0.0)
    assert (
        days._attr_native_min_value, days._attr_native_max_value, days._attr_native_step,
    ) == (3, 6, 1)
    assert extra._attr_native_min_value == 0.0
    assert extra._attr_native_unit_of_measurement == "kWh"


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
