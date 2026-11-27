"""Clear-sky beam irradiance — pure, no HA.

Used by ``online_shape`` to draw the relative shape of a day's solar
irradiance when no weather integration publishes one.

Model
-----
Beam irradiance follows the Meinel air-mass attenuation
``DNI = 1367 · 0.7^(AM^0.678)`` with Kasten–Young air mass. This is a
*relative* model: only its shape against solar elevation matters to its
consumer, not its absolute calibration.
"""
from __future__ import annotations

import math

# Solar constant (W/m²) at the top of the atmosphere.
_SOLAR_CONSTANT_WM2 = 1367.0
# Broadband clear-sky atmospheric transmittance at air mass 1.
_TRANSMITTANCE = 0.7
# Meinel exponent for the air-mass dependence of beam attenuation.
_AIR_MASS_EXPONENT = 0.678

# Below this elevation the air-mass model degrades badly and output is a
# rounding error anyway — the reference is reported as zero.
MIN_MODELLED_ELEVATION_DEG = 1.0


def air_mass(elevation_deg: float) -> float:
    """Return relative optical air mass at a solar elevation (Kasten–Young).

    The plain ``1/sin(h)`` form diverges at the horizon; Kasten–Young stays
    finite and is accurate to below 1 % down to the horizon.

    Args:
        elevation_deg: Apparent solar elevation in degrees.

    Returns:
        Relative air mass (1.0 at the zenith), or ``math.inf`` below the horizon.
    """
    if elevation_deg <= 0.0:
        return math.inf
    h = elevation_deg
    return float(1.0 / (math.sin(math.radians(h)) + 0.50572 * (h + 6.07995) ** -1.6364))


def clear_sky_dni_wm2(elevation_deg: float) -> float:
    """Return clear-sky direct normal irradiance at a solar elevation.

    Args:
        elevation_deg: Apparent solar elevation in degrees.

    Returns:
        Beam irradiance on a surface normal to the sun (W/m²); 0 below
        ``MIN_MODELLED_ELEVATION_DEG``.
    """
    if elevation_deg < MIN_MODELLED_ELEVATION_DEG:
        return 0.0
    return float(
        _SOLAR_CONSTANT_WM2 * _TRANSMITTANCE ** (air_mass(elevation_deg) ** _AIR_MASS_EXPONENT)
    )
