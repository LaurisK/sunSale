"""A store whose content did not change is not written again.

The yesterday buckets, the monthly bill and the price history are recomputed
every cycle but change a few times a day. HA's Store does not compare data, so
each redundant save rewrites the whole file.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

from custom_components.sun_sale.contract.const import CONF_NORDPOOL_ENTITY
from custom_components.sun_sale.contract.models import (
    MonthlyBillResult,
    MonthlyBillState,
    NordpoolData,
    PriceEntry,
    PriceSeries,
    PriceSlot,
    SolarData,
    SolarEntry,
    SunSaleConfig,
)
from custom_components.sun_sale.orchestration.coordinator import SunSaleCoordinator
from custom_components.sun_sale.orchestration.cycle_steps import YesterdayRotationStep
from tests.conftest import default_battery_config, default_tariff_config

_TZ = ZoneInfo("Europe/Vilnius")
_NOW = datetime(2026, 7, 10, 9, 0, tzinfo=UTC)


class _CountingStore:
    """Stand-in for PersistentStore that counts how often save is called."""

    def __init__(self, value=None):
        """Seed the cached value."""
        self.value = value
        self.saves = 0

    async def save(self, value):
        """Cache and count the save."""
        self.value = value
        self.saves += 1


def _coordinator() -> SunSaleCoordinator:
    entry = MagicMock()
    entry.data = {CONF_NORDPOOL_ENTITY: "sensor.nordpool"}
    coordinator = SunSaleCoordinator(MagicMock(), entry)
    coordinator._sun_sale_config = SunSaleConfig(
        tariff=default_tariff_config(), battery=default_battery_config(), local_tz=_TZ,
    )
    return coordinator


async def test_yesterday_buckets_identical_cycle_is_not_saved_again():
    """The second cycle with the same today slice leaves the store untouched."""
    config = _coordinator()._sun_sale_config
    pe = PriceEntry(start=_NOW, end=_NOW + timedelta(hours=1), price_eur_kwh=0.3)
    se = SolarEntry(start=_NOW, end=_NOW + timedelta(hours=1), expected_kwh=0.7, source="t")
    store = _CountingStore()
    step = YesterdayRotationStep(store, config)

    for _ in range(2):
        primary = {
            NordpoolData: NordpoolData(entries=[pe], resolution=timedelta(hours=1)),
            SolarData: SolarData(entries=[se]),
        }
        await step.persist(primary, _NOW)

    assert store.saves == 1


async def test_yesterday_buckets_changed_slice_is_saved():
    """A changed forecast slice is persisted."""
    config = _coordinator()._sun_sale_config
    pe = PriceEntry(start=_NOW, end=_NOW + timedelta(hours=1), price_eur_kwh=0.3)
    store = _CountingStore()
    step = YesterdayRotationStep(store, config)

    for expected in (0.7, 0.8):
        se = SolarEntry(start=_NOW, end=_NOW + timedelta(hours=1), expected_kwh=expected, source="t")
        primary = {
            NordpoolData: NordpoolData(entries=[pe], resolution=timedelta(hours=1)),
            SolarData: SolarData(entries=[se]),
        }
        await step.persist(primary, _NOW)

    assert store.saves == 2


async def test_monthly_bill_unchanged_state_is_not_saved_again():
    """The bill ledger is written when a day's cost changes, not every cycle."""
    coordinator = _coordinator()
    store = _CountingStore()
    coordinator._monthly_bill_store = store

    for cost in (1.5, 1.5, 1.6):
        result = MagicMock(spec=MonthlyBillResult)
        result.updated_state = MonthlyBillState(finalized_days=(("2026-07-09", cost),))
        await coordinator._persist_secondary_outputs({}, {MonthlyBillResult: result}, _NOW)

    assert store.saves == 2


async def test_price_history_unchanged_peak_is_not_saved_again():
    """The daily-peak list is written when today's peak moves, not every cycle."""
    coordinator = _coordinator()
    store = _CountingStore([])
    coordinator._price_history_store = store

    def series(spot: float) -> PriceSeries:
        slot = PriceSlot(
            start=_NOW, end=_NOW + timedelta(hours=1), buy_eur_kwh=spot, sell_eur_kwh=spot,
            spot_eur_kwh=spot, sources=("nordpool", "tariff"),
        )
        return PriceSeries(slots=(slot,), resolution=timedelta(hours=1), computed_at=_NOW)

    for spot in (0.2, 0.2, 0.25):
        await coordinator._persist_secondary_outputs({}, {PriceSeries: series(spot)}, _NOW)

    assert store.saves == 2
