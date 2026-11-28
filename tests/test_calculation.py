"""Tests for calculation.py — pure Python, no HA required."""
from datetime import timedelta

from custom_components.sun_sale.contract.models import (
    GenerationSeries,
    GenerationSlot,
    PriceEntry,
)
from custom_components.sun_sale.inbound.pricing import build_price_series
from custom_components.sun_sale.pipeline.calculation import calculate
from tests.conftest import BASE_DT, default_tariff_config, make_price

NOW = BASE_DT


def _gen_series(hour_kwh: dict[int, float]) -> GenerationSeries:
    slots = tuple(
        GenerationSlot(
            start=NOW.replace(hour=h),
            end=NOW.replace(hour=h) + timedelta(hours=1),
            expected_kwh=kwh,
        )
        for h, kwh in sorted(hour_kwh.items())
    )
    return GenerationSeries(slots=slots)


def run(prices, gen=None):
    ps = build_price_series(prices, default_tariff_config(), now=NOW)
    return calculate(ps, gen or GenerationSeries(slots=()), NOW)


# ---------------------------------------------------------------------------
# Solar attribution per price slot
# ---------------------------------------------------------------------------

def test_every_priced_slot_gets_a_decision_with_its_expected_solar():
    gen = _gen_series({10: 3.0, 11: 1.5})
    result = run([make_price(h, 0.10) for h in range(24)], gen=gen)

    kwh_by_hour = {s.start.hour: s.expected_solar_kwh for s in result.slots}
    assert len(result.slots) == 24
    assert kwh_by_hour[10] == 3.0
    assert kwh_by_hour[11] == 1.5
    assert kwh_by_hour[12] == 0.0


def test_solar_is_attributed_whatever_the_sell_price():
    """A non-positive sell price does not change the slot's expected solar."""
    from tests.conftest import flat_tariff
    tariff = flat_tariff(buy_fee=0.0, vat=0.0, markup=0.0, sell_fee=0.20, sell_tax=0.0, sell_markup=0.0)
    ps = build_price_series([make_price(10, 0.05)], tariff, now=NOW)   # sell = 0.05 - 0.20 < 0

    result = calculate(ps, _gen_series({10: 3.0}), NOW)

    assert result.slots[0].expected_solar_kwh == 3.0


def test_slot_bounds_follow_the_price_slot():
    result = run([make_price(10, 0.10)])

    assert result.slots[0].start == NOW.replace(hour=10)
    assert result.slots[0].end == NOW.replace(hour=11)


# ---------------------------------------------------------------------------
# Unpriced slots — the choke point keeping fabricated prices out of dispatch
#
# A slot with no known market price (tomorrow before the day-ahead auction
# publishes, or a feed outage) carries a filler zero. Priced as if real it
# would be optimised over. `calculate` drops it, and `optimize_schedule` only
# considers price slots that reached a SlotDecision.
# ---------------------------------------------------------------------------

def _unpriced(hour: int):
    """Build a placeholder entry for a given hour of BASE_DT."""
    start = NOW.replace(hour=hour, minute=0, second=0, microsecond=0)
    return PriceEntry(
        start=start, end=start + timedelta(hours=1),
        price_eur_kwh=0.0, priced=False,
    )


def test_unpriced_slots_get_no_decision():
    prices = [make_price(h, 0.10) for h in range(12)] + [_unpriced(h) for h in range(12, 24)]
    result = run(prices)
    assert len(result.slots) == 12
    assert {s.start.hour for s in result.slots} == set(range(12))
