"""Calculation stage: the per-slot expected solar energy over the plannable price slots.

Pure Python — no Home Assistant imports.
"""
from __future__ import annotations

from datetime import datetime

from ..contract.models import (
    CalculationResult,
    GenerationSeries,
    PriceSeries,
    SlotDecision,
)


def calculate(
    prices: PriceSeries,
    generation: GenerationSeries,
    now: datetime,
) -> CalculationResult:
    """Attribute the expected solar energy to each plannable price slot.

    Slots carrying neither a market price nor a forecast fill get no
    ``SlotDecision`` at all. That is the single choke point keeping fabricated
    prices out of dispatch: ``schedule.optimize_schedule`` only considers price
    slots that appear in this result, so a bare placeholder can never be
    optimised over.

    A *forecast-filled* slot (``priced=False, forecast=True``) does get one. It
    carries the engine's predicted price rather than a fabricated zero, and a
    plan is a proposal the next cycle revises, not a booking — so planning past
    the auction edge on an estimate is better than planning on nothing, which
    is what left the inverter with an empty schedule through the 2026-09-23
    feed outage. Everything that books a fact still reads ``priced_slots``;
    see :class:`PriceSlot`.

    Args:
        prices: Full PriceSeries covering the scheduling horizon.
        generation: Expected solar generation aligned to the price grid.
        now: Cycle timestamp.

    Returns:
        CalculationResult with one SlotDecision per plannable price slot.
    """
    slots = tuple(
        SlotDecision(
            start=price_slot.start,
            end=price_slot.end,
            expected_solar_kwh=generation.energy_between(price_slot.start, price_slot.end),
        )
        for price_slot in prices.plannable_slots
    )
    return CalculationResult(slots=slots, computed_at=now)
