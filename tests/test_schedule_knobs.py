"""The coordinator owns one knobs object; entities write it by field name.

A misspelt field name used to create a fresh coordinator attribute that nothing
read, silently disabling the knob. These tests tie every entity to a real field
and pin that the defaults come from one place.
"""
from __future__ import annotations

import dataclasses
import inspect
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.sun_sale import number as number_module
from custom_components.sun_sale import switch as switch_module
from custom_components.sun_sale.contract.const import (
    DEFAULT_SCHEDULE_MAX_DISCHARGE_TO_GRID_KW,
    DEFAULT_SCHEDULE_OVERFILL_BOOST_PCT,
    SCHEDULE_MAX_DISCHARGE_TO_GRID_KW_MAX,
)
from custom_components.sun_sale.contract.models import SchedulePolicy
from custom_components.sun_sale.orchestration.coordinator import SunSaleCoordinator
from custom_components.sun_sale.orchestration.cycle_steps import ScheduleKnobs, SchedulePolicyStep

_KNOB_FIELDS = {f.name for f in dataclasses.fields(ScheduleKnobs)}
_NOW = datetime(2026, 7, 10, 9, 0)


def _classes(module, base):
    return [
        cls for _, cls in inspect.getmembers(module, inspect.isclass)
        if issubclass(cls, base) and cls is not base
    ]


_KNOB_SWITCHES = [
    cls for cls in _classes(switch_module, switch_module._SunSaleSwitchBase)
    if cls is not switch_module.AutomationSwitch
]
_KNOB_NUMBERS = _classes(number_module, number_module._SunSalePolicyNumber)


def _entry() -> MagicMock:
    entry = MagicMock()
    entry.entry_id = "e1"
    entry.data = {}
    entry.options = {}
    return entry


def _coordinator() -> MagicMock:
    coordinator = MagicMock()
    coordinator.knobs = ScheduleKnobs()
    return coordinator


def test_the_entity_lists_are_not_empty():
    """The discovery above finds the entities (a zero here would void the tests below)."""
    assert len(_KNOB_SWITCHES) == 8
    assert len(_KNOB_NUMBERS) == 9


@pytest.mark.parametrize("cls", _KNOB_SWITCHES, ids=lambda c: c.__name__)
def test_every_knob_switch_names_a_real_knob(cls):
    assert cls._flag in _KNOB_FIELDS


@pytest.mark.parametrize("cls", _KNOB_NUMBERS, ids=lambda c: c.__name__)
def test_every_knob_number_names_a_real_knob(cls):
    assert cls._knob in _KNOB_FIELDS


def test_the_max_discharge_number_writes_a_real_knob():
    coordinator = _coordinator()
    entity = number_module.MaxDischargeToGridKwNumber(coordinator, _entry())

    assert "max_discharge_to_grid_kw" in _KNOB_FIELDS
    assert entity.native_value == DEFAULT_SCHEDULE_MAX_DISCHARGE_TO_GRID_KW


def test_automation_stays_on_the_coordinator_not_the_knobs():
    """Automation is the master switch, not a schedule knob."""
    assert switch_module.AutomationSwitch._flag not in _KNOB_FIELDS


def test_a_misspelt_knob_name_raises_instead_of_being_ignored():
    knobs = ScheduleKnobs()

    with pytest.raises(AttributeError):
        knobs.precharge_enabld = True  # type: ignore[attr-defined]


@pytest.mark.parametrize("cls", _KNOB_SWITCHES, ids=lambda c: c.__name__)
async def test_a_restored_switch_state_lands_on_the_knob(cls, monkeypatch):
    coordinator = _coordinator()
    entity = cls(coordinator, _entry())
    default = getattr(coordinator.knobs, cls._flag)

    async def last_state():
        return SimpleNamespace(state="off" if default else "on")

    monkeypatch.setattr(entity, "async_get_last_state", last_state)
    await entity.async_added_to_hass()

    assert getattr(coordinator.knobs, cls._flag) is (not default)


@pytest.mark.parametrize("cls", _KNOB_NUMBERS, ids=lambda c: c.__name__)
async def test_a_restored_number_state_lands_on_the_knob(cls, monkeypatch):
    coordinator = _coordinator()
    entity = cls(coordinator, _entry())

    async def last_state():
        return SimpleNamespace(state="2")

    monkeypatch.setattr(entity, "async_get_last_state", last_state)
    await entity.async_added_to_hass()

    assert getattr(coordinator.knobs, cls._knob) == 2.0


async def test_a_restored_max_discharge_state_at_the_maximum_means_unlimited(monkeypatch):
    coordinator = _coordinator()
    entity = number_module.MaxDischargeToGridKwNumber(coordinator, _entry())

    async def last_state():
        return SimpleNamespace(state=str(SCHEDULE_MAX_DISCHARGE_TO_GRID_KW_MAX))

    monkeypatch.setattr(entity, "async_get_last_state", last_state)
    await entity.async_added_to_hass()

    assert coordinator.knobs.max_discharge_to_grid_kw is None


def test_default_knobs_produce_the_default_policy():
    """One set of defaults: the knobs, clamped into a policy, equal a bare SchedulePolicy."""
    primary: dict = {}
    SchedulePolicyStep(lambda: ScheduleKnobs()).seed(primary, _NOW)

    expected = replace(
        SchedulePolicy(), max_discharge_to_grid_kw=DEFAULT_SCHEDULE_MAX_DISCHARGE_TO_GRID_KW,
    )
    assert primary[SchedulePolicy] == expected


def test_the_overfill_default_is_stated_once():
    assert ScheduleKnobs().overfill_boost_pct == DEFAULT_SCHEDULE_OVERFILL_BOOST_PCT
    assert SchedulePolicy().overfill_boost == DEFAULT_SCHEDULE_OVERFILL_BOOST_PCT / 100.0


def test_the_coordinator_owns_one_knobs_object_and_hands_out_copies():
    coordinator = SunSaleCoordinator(MagicMock(), _entry())

    snapshot = coordinator.read_schedule_knobs()
    coordinator.knobs.use_standby = not coordinator.knobs.use_standby

    assert isinstance(coordinator.knobs, ScheduleKnobs)
    assert snapshot is not coordinator.knobs
    assert snapshot.use_standby != coordinator.knobs.use_standby
