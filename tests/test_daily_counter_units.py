"""Daily energy counters and yesterday totals are read in kWh whatever unit the sensor publishes."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime

import pytest

from custom_components.sun_sale.contract.models import CounterSnapshotHistory
from custom_components.sun_sale.inbound.observer.generation import GenerationTranslator
from custom_components.sun_sale.inbound.observer.grid import (
    GridExportTotalTranslator,
    GridImportTotalTranslator,
)
from custom_components.sun_sale.inbound.yesterday_total_resolver import (
    DEDICATED_ENTITY_CONFIG_KEY,
    resolve_yesterday_total,
)

NOW = datetime(2024, 1, 15, 12, 0, tzinfo=UTC)


@dataclass(frozen=True)
class _State:
    state: str
    attributes: dict = field(default_factory=dict)


class _Hass:
    """Minimal hass stub exposing ``states.get``."""

    def __init__(self, states: dict[str, _State]) -> None:
        self.states = self  # type: ignore[assignment]
        self._states = states

    def get(self, entity_id: str) -> _State | None:
        """Return the stubbed state or None."""
        return self._states.get(entity_id)


def _counter(value: str, unit: str | None) -> _Hass:
    """Return a hass holding one counter sensor ``sensor.c`` in ``unit``."""
    attributes = {} if unit is None else {"unit_of_measurement": unit}
    return _Hass({"sensor.c": _State(value, attributes)})


_COUNTER_READERS = [
    pytest.param(lambda hass: GenerationTranslator("sensor.c").parse(hass, NOW), id="generation"),
    pytest.param(lambda hass: GridImportTotalTranslator("sensor.c")._parse(hass, NOW), id="grid_import"),
    pytest.param(lambda hass: GridExportTotalTranslator("sensor.c")._parse(hass, NOW), id="grid_export"),
]


@pytest.mark.parametrize("read", _COUNTER_READERS)
@pytest.mark.parametrize(
    ("raw", "unit", "expected_kwh"),
    [
        ("12345", "Wh", 12.345),
        ("0.012345", "MWh", 12.345),
        ("12.345", "kWh", 12.345),
        ("12.345", None, 12.345),
    ],
)
def test_daily_counter_reading_is_in_kwh(read, raw, unit, expected_kwh):
    """A today-total counter published in Wh / MWh / kWh / no unit reads as kWh."""
    reading = read(_counter(raw, unit))
    assert reading.today_total_kwh == pytest.approx(expected_kwh)


@pytest.mark.parametrize("read", _COUNTER_READERS)
def test_daily_counter_unavailable_reads_nothing(read):
    """An unavailable counter yields no reading."""
    assert read(_counter("unavailable", "Wh")) is None


@pytest.mark.parametrize(
    ("raw", "unit", "expected_kwh"),
    [("13500", "Wh", 13.5), ("13.5", "kWh", 13.5), ("13.5", None, 13.5)],
)
def test_dedicated_yesterday_total_is_in_kwh(raw, unit, expected_kwh):
    """A dedicated yesterday-total sensor in Wh is converted before it scales the slots."""
    result = resolve_yesterday_total(
        side_id="generation",
        target_date_local=date(2024, 1, 14),
        hass=_counter(raw, unit),
        raw_config={DEDICATED_ENTITY_CONFIG_KEY["generation"]: "sensor.c"},
        snapshot_history=CounterSnapshotHistory(records=()),
        local_tz=UTC,
    )
    assert result is not None
    assert result[0] == pytest.approx(expected_kwh)
