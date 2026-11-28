"""The DP's per-cell outcome table must not change any plan.

Oracle: the same ``optimize_schedule`` call with the table disabled (every cell
simulated afresh, the behaviour before the table existed) must return a Schedule
equal to the one the table-sharing stages produce. Geometry: the two-day hourly
horizon of the gate and floor tests (UTC, 10 kWh / 5 kW battery, 10-95 % SoC).
"""
from __future__ import annotations

from datetime import UTC, date, timedelta

import pytest

from custom_components.sun_sale.contract.models import (
    GenerationSeries,
    GenerationSlot,
    Precharge,
    RunningBuyAverage,
    RunningSellAverage,
)
from custom_components.sun_sale.inbound.pricing import build_price_series
from custom_components.sun_sale.pipeline import schedule as schedule_module
from custom_components.sun_sale.pipeline.battery import degradation_cost_per_kwh
from custom_components.sun_sale.pipeline.calculation import calculate
from custom_components.sun_sale.pipeline.schedule import LoadReserve, optimize_schedule
from tests.conftest import (
    BASE_DT,
    default_battery_config,
    default_battery_state,
    default_tariff_config,
    make_price,
)

NOW = BASE_DT
TODAY = date(2024, 1, 15)
DAY2 = BASE_DT + timedelta(days=1)
SELL_AVERAGE = RunningSellAverage(0.30, TODAY)
BUY_AVERAGE = RunningBuyAverage(0.20, TODAY)


class _NeverKnown(bytearray):
    """A ``known`` flag array that forgets every write, so no cell is ever reused."""

    def __getitem__(self, index):
        return 0

    def __setitem__(self, index, value):
        return None


class _ForgetfulTable(schedule_module._OutcomeTable):
    """An outcome table that never reports a cell as already simulated."""

    def __init__(self, n_cells: int) -> None:
        super().__init__(n_cells)
        self.known = _NeverKnown(n_cells)


def _plan(soc: float, sun_kwh: float, **kwargs):
    """Run ``optimize_schedule`` over two days with a morning/evening price shape."""
    spots = {h: 0.05 for h in range(2, 5)} | {h: 0.45 for h in range(18, 21)}
    prices = [make_price(h, spots.get(h, 0.12), BASE_DT) for h in range(24)]
    prices += [make_price(h, spots.get(h, 0.12) + 0.03, DAY2) for h in range(24)]
    gen = GenerationSeries(slots=tuple(
        GenerationSlot(
            start=DAY2.replace(hour=h), end=DAY2.replace(hour=h) + timedelta(hours=1),
            expected_kwh=sun_kwh,
        )
        for h in range(9, 16)
    ))
    bc = default_battery_config()
    state = default_battery_state(soc)
    deg = degradation_cost_per_kwh(bc, state)
    series = build_price_series(prices, default_tariff_config(), now=NOW)
    calc = calculate(series, gen, NOW)
    return optimize_schedule(series, calc, bc, state, deg, NOW, local_tz=UTC, **kwargs)


_PRECHARGE = Precharge(
    average=BUY_AVERAGE, active=True, target_soc=0.9, peak_soc=0.3,
    shortfall_kwh=6.0, haircut=0.25,
)

_POLICIES = {
    "plain": {},
    "gate": {"running_average": SELL_AVERAGE, "discharge_gate_enabled": True},
    "gate_overfill_boost": {
        "running_average": SELL_AVERAGE, "discharge_gate_enabled": True, "overfill_boost": 0.5,
    },
    "gate_precharge_haircut": {
        "running_average": SELL_AVERAGE, "discharge_gate_enabled": True,
        "precharge": _PRECHARGE,
    },
    "floor_guard_reruns_stages": {
        "running_average": SELL_AVERAGE, "feed_in_floor_enabled": True,
        "discharge_gate_enabled": True, "precharge": _PRECHARGE,
        "load_reserve": LoadReserve(storage_kwh=2.0, house_kwh=1.8),
    },
}


@pytest.mark.parametrize("policy", sorted(_POLICIES))
@pytest.mark.parametrize(("soc", "sun_kwh"), [(0.3, 1.0), (0.7, 3.0)])
def test_shared_outcome_table_gives_the_plan_a_fresh_simulation_gives(
    monkeypatch, policy, soc, sun_kwh,
):
    shared = _plan(soc, sun_kwh, **_POLICIES[policy])
    monkeypatch.setattr(schedule_module, "_OutcomeTable", _ForgetfulTable)
    fresh = _plan(soc, sun_kwh, **_POLICIES[policy])
    assert shared == fresh
