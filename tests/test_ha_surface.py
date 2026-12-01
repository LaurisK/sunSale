"""The HA fakes accept only the names declared in tests/ha_surface.py."""
from __future__ import annotations

import pytest

from tests import ha_surface


def test_a_fake_rejects_reading_a_name_the_real_class_lacks():
    restore_data = ha_surface.fake("RestoreStateData")

    with pytest.raises(AttributeError):
        restore_data.last_states  # noqa: B018 - the attribute read is the test


def test_a_fake_rejects_assigning_a_name_the_real_class_lacks():
    restore_data = ha_surface.fake("RestoreStateData")

    with pytest.raises(AttributeError):
        restore_data.last_states = {}


def test_a_fake_accepts_a_declared_name():
    restore_data = ha_surface.fake("RestoreStateData")
    restore_data.async_get_stored_states.return_value = []

    assert restore_data.async_get_stored_states() == []


def test_the_hass_fake_wires_every_declared_runtime_object_as_a_limited_fake():
    hass = ha_surface.make_hass()

    with pytest.raises(AttributeError):
        hass.states.async_set  # noqa: B018 - sunSale never writes states
    with pytest.raises(AttributeError):
        hass.config_entries.async_setup  # noqa: B018 - not a name sunSale calls


def test_an_undeclared_class_is_refused():
    with pytest.raises(KeyError):
        ha_surface.fake("NoSuchHaClass")
