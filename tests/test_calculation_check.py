"""Tests for the calculation integration check (``tools/checks/calculation.py``).

The payload is the debug view's own serialisation of the stage, so a clean run
proves the check reads the shape the view emits; each test then corrupts one
claim and asserts the check notices.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from custom_components.sun_sale.contract.models import (
    GenerationSeries,
    GenerationSlot,
    PriceEntry,
)
from custom_components.sun_sale.inbound.pricing import build_price_series
from custom_components.sun_sale.pipeline.calculation import calculate
from tests.conftest import BASE_DT, default_tariff_config, make_price
from tools.checks import check_calculation
from tools.checks.snapshot import Snapshot

NOW = BASE_DT


def _unpriced(hour: int) -> PriceEntry:
    start = NOW.replace(hour=hour, minute=0, second=0, microsecond=0)
    return PriceEntry(start=start, end=start + timedelta(hours=1), price_eur_kwh=0.0, priced=False)


def _payload() -> dict:
    """Return a debug payload for 12 priced and 12 unpriced hours with solar at 10-11."""
    entries = [make_price(h, 0.10) for h in range(12)] + [_unpriced(h) for h in range(12, 24)]
    prices = build_price_series(entries, default_tariff_config(), now=NOW)
    generation = GenerationSeries(slots=tuple(
        GenerationSlot(
            start=NOW.replace(hour=h), end=NOW.replace(hour=h) + timedelta(hours=1),
            expected_kwh=2.0 if 10 <= h < 12 else 0.0,
        )
        for h in range(24)
    ))
    result = calculate(prices, generation, NOW)
    return {"pipeline": {
        "pricing": {"slots": [
            {"start": s.start.isoformat(), "priced": s.priced, "forecast": s.forecast}
            for s in prices.slots
        ]},
        "forecast": {"slots": [
            {"start": s.start.isoformat(), "expected_kwh": s.expected_kwh} for s in generation.slots
        ]},
        "calculation": {
            "slot_count": len(result.slots),
            "computed_at": result.computed_at.isoformat(),
            "slots": [
                {"start": s.start.isoformat(), "expected_solar_kwh": round(s.expected_solar_kwh, 4)}
                for s in result.slots
            ],
        },
    }}


def _check(payload: dict):
    return check_calculation(Snapshot(entry_id="e1", debug=payload))


def test_a_consistent_payload_passes():
    result = _check(_payload())
    assert not result.skipped, result.skip_reason
    assert result.overall_ok, result.mismatches
    assert len(result.slot_rows) == 12


def test_a_slot_with_the_wrong_solar_energy_fails():
    payload = _payload()
    payload["pipeline"]["calculation"]["slots"][10]["expected_solar_kwh"] = 5.0

    result = _check(payload)

    assert not result.overall_ok
    assert any("solar mismatch" in m for m in result.mismatches)


def test_a_decision_for_an_unpriced_slot_fails():
    payload = _payload()
    unpriced_start = next(
        s["start"] for s in payload["pipeline"]["pricing"]["slots"] if not s["priced"]
    )
    payload["pipeline"]["calculation"]["slots"].append(
        {"start": unpriced_start, "expected_solar_kwh": 0.0},
    )
    payload["pipeline"]["calculation"]["slot_count"] += 1

    result = _check(payload)

    assert not result.overall_ok
    assert any("no market price" in m for m in result.mismatches)


def test_a_plannable_slot_without_a_decision_fails():
    payload = _payload()
    payload["pipeline"]["calculation"]["slots"].pop()
    payload["pipeline"]["calculation"]["slot_count"] -= 1

    result = _check(payload)

    assert not result.overall_ok
    assert any("no decision" in m for m in result.mismatches)


def test_a_declared_count_that_differs_from_the_list_fails():
    payload = _payload()
    payload["pipeline"]["calculation"]["slot_count"] = 99

    assert not _check(payload).overall_ok


def test_a_missing_calculation_block_is_skipped():
    payload = _payload()
    payload["pipeline"]["calculation"] = None

    result = _check(payload)

    assert result.skipped


@pytest.mark.parametrize("missing", ["pricing"])
def test_missing_pricing_is_skipped(missing):
    payload = _payload()
    payload["pipeline"][missing] = None

    assert _check(payload).skipped
