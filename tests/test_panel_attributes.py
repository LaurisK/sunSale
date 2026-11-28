"""The sensors the panel reads publish only the attributes the panel reads.

Each attribute is rewritten into the state machine every cycle and pushed to
every open browser, so one the panel never reads is pure cost. The panel's
source is the reference: a published key (or a key inside a published slot)
that does not appear in it is dead weight.
"""
from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

from custom_components.sun_sale.contract.models import (
    BatteryStatus,
    BillSlot,
    ForecastErrorSeries,
    ForecastErrorSlot,
    GenerationSeries,
    GenerationSlot,
    MonthlyBillResult,
    MonthlyBillState,
    PriceCurvePoint,
    PriceErrorPoint,
    PriceForecast,
    PriceSeries,
    PriceSlot,
)
from custom_components.sun_sale.sensor import (
    DashboardSensor,
    MonthlyBillSensor,
    PricingPipelineSensor,
)
from tests.conftest import default_battery_config

_PANEL_JS = (
    Path(__file__).parent.parent / "custom_components" / "sun_sale" / "www" / "sun-sale-panel.js"
).read_text()

_T0 = datetime(2026, 7, 10, 9, 0, tzinfo=UTC)
_T1 = _T0 + timedelta(minutes=15)


def _read_by_panel(key: str) -> bool:
    return re.search(rf"\b{re.escape(key)}\b", _PANEL_JS) is not None


def _entry() -> MagicMock:
    entry = MagicMock()
    entry.entry_id = "entry1"
    entry.data = {}
    entry.options = {}
    return entry


def _dashboard_attributes() -> dict:
    status = BatteryStatus(
        total_capacity_kwh=10.0, max_charge_power_kw=5.0, max_discharge_power_kw=5.0,
        soc=0.5, remaining_capacity_kwh=5.0,
    )
    coord = MagicMock()
    coord.battery_config = default_battery_config()
    coord.automation_enabled = True
    coord.data = {
        "battery_status": status,
        "battery_power_kw": 1.0,
        "forecast": GenerationSeries(slots=(GenerationSlot(start=_T0, end=_T1, expected_kwh=0.5),)),
        "forecast_error": ForecastErrorSeries(
            slots=(ForecastErrorSlot(
                start=_T0, end=_T1, forecast_kwh=0.5, observed_kwh=0.4, error_kwh=-0.1,
                relative_error=-0.2,
            ),),
            total_forecast_kwh=0.5, total_observed_kwh=0.4, total_error_kwh=-0.1,
            mean_absolute_error_kwh=0.1, bias_kwh=-0.1,
            mean_absolute_percentage_error=0.2, computed_at=_T0,
        ),
        "price_forecast": PriceForecast(
            predicted_slots=(PriceCurvePoint(
                start=_T1, spot_eur_kwh=0.1, buy_eur_kwh=0.2, sell_eur_kwh=0.05,
            ),),
            error_slots=(PriceErrorPoint(
                start=_T0, forecast_eur_kwh=0.1, actual_eur_kwh=0.12, error_eur_kwh=0.02,
            ),),
        ),
    }
    return DashboardSensor(coord, _entry()).extra_state_attributes


def test_dashboard_publishes_no_attribute_the_panel_does_not_read():
    """Every dashboard attribute name appears in the panel's source."""
    attributes = _dashboard_attributes()

    unread = [key for key in attributes if not _read_by_panel(key)]

    assert unread == [], f"dashboard attributes the panel never reads: {unread}"


def test_dashboard_slot_payloads_carry_only_fields_the_panel_reads():
    """The per-slot dicts inside the dashboard attributes carry no unread field."""
    attributes = _dashboard_attributes()

    unread = {
        (list_key, field)
        for list_key in (
            "forecast_slots", "forecast_error_slots", "forecast_price_slots", "price_error_slots",
        )
        for slot in attributes[list_key]
        for field in slot
        if not _read_by_panel(field)
    }

    assert unread == set(), f"slot fields the panel never reads: {sorted(unread)}"
    assert attributes["forecast_slots"], "fixture must exercise the slot payload"
    assert attributes["price_error_slots"], "fixture must exercise the slot payload"


def test_monthly_bill_publishes_only_what_the_panel_reads():
    """The bill's attributes and per-slot fields are all drawn or shown by the panel."""
    slot = BillSlot(
        start=_T0, end=_T1, imported_kwh=1.0, exported_kwh=0.5,
        buy_eur_kwh=0.2, sell_eur_kwh=0.1, net_cost_eur=0.15,
    )
    result = MonthlyBillResult(
        slots=(slot,), carry_eur=1.0, yday_to_now_eur=0.15, total_month_eur=1.15,
        month_str="2026-07", previous_month_str="2026-06", previous_month_eur=3.0,
        updated_state=MonthlyBillState(), computed_at=_T0,
    )
    coord = MagicMock()
    coord.data = {"monthly_bill": result}
    attributes = MonthlyBillSensor(coord, _entry()).extra_state_attributes

    unread_attributes = [key for key in attributes if not _read_by_panel(key)]
    unread_slot_fields = [key for key in attributes["slots"][0] if not _read_by_panel(key)]

    assert unread_attributes == []
    assert unread_slot_fields == []


def _panel_method_source(name: str) -> str:
    """Return the source of one panel method, up to the next section marker."""
    start = _PANEL_JS.index(f"\n    {name}(")
    end = _PANEL_JS.index("\n    // ──", start)
    return _PANEL_JS[start:end]


def test_pricing_sensor_publishes_only_what_the_panel_reads():
    """The pricing sensor's attributes and slot fields are all read by its panel reader.

    The reference is the one panel method that reads this sensor, not the whole
    panel: words such as `end` or `forecast` appear elsewhere in it and would
    pass any unread key.
    """
    reader = _panel_method_source("_readPricingSlots")
    slots = tuple(
        PriceSlot(
            start=_T0 + timedelta(minutes=15 * i), end=_T1 + timedelta(minutes=15 * i),
            buy_eur_kwh=0.3, sell_eur_kwh=0.1, spot_eur_kwh=0.15,
            sources=("test",), priced=i == 0, forecast=i != 0,
        )
        for i in range(2)
    )
    coord = MagicMock()
    coord.data = {"pricing": PriceSeries(
        slots=slots, resolution=timedelta(minutes=15), computed_at=_T0,
    )}
    attributes = PricingPipelineSensor(coord, _entry()).extra_state_attributes

    def unread(keys) -> list[str]:
        return [key for key in keys if re.search(rf"\b{re.escape(key)}\b", reader) is None]

    assert unread(attributes) == [], "pricing attributes the panel never reads"
    slot_fields = {field for slot in attributes["slots"] for field in slot}
    assert unread(slot_fields) == [], "pricing slot fields the panel never reads"
    assert "forecast" in slot_fields, "fixture must exercise the forecast flag"
