"""The observed-series deep checks accept what the observed-series engine builds.

The engine averages each slot over time (a sample holds until the next one), so a
check that averages the samples by count flags every slot of an irregular stream.
The payloads below are serialised the way ``debug_view`` publishes them.
"""
from __future__ import annotations

import random
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from custom_components.sun_sale.contract.models import (  # noqa: E402
    GridExportPowerHistory,
    GridExportPowerReading,
    GridImportPowerHistory,
    GridImportPowerReading,
    PriceEntry,
    PvPowerHistory,
    PvPowerReading,
)
from custom_components.sun_sale.inbound.observer.generation import (  # noqa: E402
    build_observed_generation_series,
)
from custom_components.sun_sale.inbound.observer.grid import (  # noqa: E402
    build_observed_grid_series,
)
from custom_components.sun_sale.inbound.pricing import build_price_series  # noqa: E402
from tests.conftest import BASE_DT, default_tariff_config  # noqa: E402
from tools.integration_check import (  # noqa: E402
    Snapshot,
    check_observed_generation,
    check_observed_grid,
)

NOW = BASE_DT + timedelta(hours=14, minutes=37, seconds=12)


def _hourly_slots() -> tuple:
    """Three days of hourly price slots, from the day before yesterday 00:00 UTC."""
    first = BASE_DT - timedelta(days=2)
    entries = [
        PriceEntry(start=first + timedelta(hours=h), end=first + timedelta(hours=h + 1), price_eur_kwh=0.1)
        for h in range(24 * 4)
    ]
    return build_price_series(entries, default_tariff_config(), now=NOW).slots


def _irregular_times(first: datetime, last: datetime, seed: int) -> list[datetime]:
    """Sample times 20-400 s apart, with one 3 h hole yesterday (an outage)."""
    rng = random.Random(seed)
    times: list[datetime] = []
    t = first
    hole_start = BASE_DT - timedelta(hours=14)
    hole_end = hole_start + timedelta(hours=3)
    while t < last:
        if not hole_start <= t < hole_end:
            times.append(t)
        t += timedelta(seconds=rng.randint(20, 400))
    return times


def _values(count: int, seed: int) -> list[float]:
    """Step-wise power values, 0-5 (kW or kW-scaled W), like a register that changes on update."""
    rng = random.Random(seed)
    return [round(rng.uniform(0.0, 5.0), 3) for _ in range(count)]


def _grid_snapshot() -> Snapshot:
    first = BASE_DT - timedelta(days=2)
    imp_times = _irregular_times(first, NOW, seed=1)
    exp_times = _irregular_times(first, NOW, seed=2)
    imports = GridImportPowerHistory(samples=tuple(
        GridImportPowerReading(power_kw=kw, timestamp=t)
        for t, kw in zip(imp_times, _values(len(imp_times), 3), strict=True)
    ))
    exports = GridExportPowerHistory(samples=tuple(
        GridExportPowerReading(power_kw=kw, timestamp=t)
        for t, kw in zip(exp_times, _values(len(exp_times), 4), strict=True)
    ))
    series = build_observed_grid_series(imports, exports, _hourly_slots(), now=NOW)
    return Snapshot(entry_id="t", debug={
        "inputs": {
            "grid_import_power_history": {"samples": [
                {"timestamp": s.timestamp.isoformat(), "power_kw": s.power_kw} for s in imports.samples
            ]},
            "grid_export_power_history": {"samples": [
                {"timestamp": s.timestamp.isoformat(), "power_kw": s.power_kw} for s in exports.samples
            ]},
        },
        "pipeline": {"observed_grid": {
            "slot_count": len(series.slots),
            "total_yesterday_imported_kwh": round(series.total_yesterday_imported_kwh, 4),
            "total_yesterday_exported_kwh": round(series.total_yesterday_exported_kwh, 4),
            "total_today_imported_kwh": round(series.total_today_imported_kwh, 4),
            "total_today_exported_kwh": round(series.total_today_exported_kwh, 4),
            "computed_at": series.computed_at.isoformat(),
            "slots": [
                {
                    "start": s.start.isoformat(), "end": s.end.isoformat(),
                    "imported_kwh": round(s.imported_kwh, 4), "exported_kwh": round(s.exported_kwh, 4),
                }
                for s in series.slots
            ],
        }},
    })


def _generation_snapshot() -> Snapshot:
    times = _irregular_times(BASE_DT - timedelta(days=2), NOW, seed=5)
    pv = PvPowerHistory(samples=tuple(
        PvPowerReading(power_w=kw * 1000.0, timestamp=t)
        for t, kw in zip(times, _values(len(times), 6), strict=True)
    ))
    series = build_observed_generation_series(pv, _hourly_slots(), now=NOW)
    return Snapshot(entry_id="t", debug={
        "inputs": {"pv_power_history": {"samples": [
            {"timestamp": s.timestamp.isoformat(), "power_w": s.power_w} for s in pv.samples
        ]}},
        "pipeline": {"observed_generation": {
            "slot_count": len(series.slots),
            "total_yesterday_kwh": round(series.total_yesterday_kwh, 4),
            "total_today_so_far_kwh": round(series.total_today_so_far_kwh, 4),
            "computed_at": series.computed_at.isoformat(),
            "slots": [
                {
                    "start": s.start.isoformat(), "end": s.end.isoformat(),
                    "generated_kwh": round(s.generated_kwh, 4),
                }
                for s in series.slots
            ],
        }},
    })


def test_a_grid_series_built_by_the_engine_passes_its_own_check():
    result = check_observed_grid(_grid_snapshot())

    assert (result.overall_ok, result.mismatches) == (True, [])


def test_the_grid_check_compares_every_past_slot_that_has_samples():
    """The pass above is not vacuous: past slots were rebuilt from samples and compared."""
    result = check_observed_grid(_grid_snapshot())

    compared = [r for r in result.slot_rows if r["sample_count"] > 0 and r["imported_kwh"] > 0]
    assert len(compared) > 24


def test_the_grid_check_flags_a_slot_whose_published_energy_is_wrong():
    snap = _grid_snapshot()
    snap.debug["pipeline"]["observed_grid"]["slots"][30]["imported_kwh"] += 0.5

    result = check_observed_grid(snap)

    assert "1_energy_mismatch" in result.mismatches[0]


def test_a_generation_series_built_by_the_engine_passes_its_own_check():
    result = check_observed_generation(_generation_snapshot())

    assert (result.overall_ok, result.mismatches) == (True, [])


def test_the_generation_check_compares_energy_in_todays_slots():
    """Generation slots carry an end, so today's energy is rebuilt and compared."""
    result = check_observed_generation(_generation_snapshot())

    compared = [r for r in result.slot_rows if r["sample_count"] > 0 and r["generated_kwh"] > 0]
    assert len(compared) >= 14


def test_the_generation_check_flags_a_slot_whose_published_energy_is_wrong():
    snap = _generation_snapshot()
    today_slot = next(
        s for s in snap.debug["pipeline"]["observed_generation"]["slots"]
        if s["start"].startswith("2024-01-15T05")
    )
    today_slot["generated_kwh"] += 0.5

    result = check_observed_generation(snap)

    assert any("energy_mismatch" in m for m in result.mismatches)
