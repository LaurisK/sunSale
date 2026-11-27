"""Tests for pipeline/clear_sky.py — pure Python, no HA required.

The clear-sky model is a *relative* one: what has to be right is its **shape**
against solar elevation.
"""
from __future__ import annotations

import math

import pytest

from custom_components.sun_sale.pipeline.clear_sky import (
    MIN_MODELLED_ELEVATION_DEG,
    air_mass,
    clear_sky_dni_wm2,
)

# ---------------------------------------------------------------------------
# Air mass
# ---------------------------------------------------------------------------


def test_air_mass_is_unity_at_the_zenith():
    """Straight overhead, the beam crosses exactly one atmosphere."""
    assert air_mass(90.0) == pytest.approx(1.0, abs=0.01)


def test_air_mass_grows_toward_the_horizon_and_stays_finite():
    """Kasten–Young must not diverge at the horizon the way 1/sin(h) does."""
    assert air_mass(30.0) == pytest.approx(2.0, abs=0.05)
    horizon = air_mass(0.001)
    assert 30.0 < horizon < 45.0, f"horizon air mass {horizon} is not physical"


def test_air_mass_is_infinite_below_the_horizon():
    """Below the horizon there is no beam path to speak of."""
    assert air_mass(-1.0) == math.inf


def test_air_mass_is_monotonic_in_elevation():
    """Lower sun always means a longer atmospheric path."""
    values = [air_mass(e) for e in range(1, 90)]
    assert all(a > b for a, b in zip(values, values[1:], strict=False))


# ---------------------------------------------------------------------------
# Direct normal irradiance
# ---------------------------------------------------------------------------


def test_dni_at_zenith_is_physically_plausible():
    """Clear-sky DNI overhead sits near ~950 W/m², well under the 1367 constant."""
    assert 850.0 < clear_sky_dni_wm2(90.0) < 1050.0


def test_dni_is_zero_below_the_modelling_floor():
    """Near the horizon the model is abandoned rather than extrapolated."""
    assert clear_sky_dni_wm2(MIN_MODELLED_ELEVATION_DEG - 0.01) == 0.0
    assert clear_sky_dni_wm2(-5.0) == 0.0


def test_dni_falls_off_toward_the_horizon():
    """More atmosphere means less beam reaching the array."""
    assert clear_sky_dni_wm2(60.0) > clear_sky_dni_wm2(30.0) > clear_sky_dni_wm2(10.0)
