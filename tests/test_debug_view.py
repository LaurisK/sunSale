"""Tests for the /api/sun_sale/debug view."""
from __future__ import annotations

import inspect
import json
import sys
import time
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.sun_sale.contract.const import DOMAIN
from custom_components.sun_sale.contract.models import (
    BaseLoadProfile,
    BaseLoadSlot,
    BatteryState,
    BuyOrder,
    BuyOrderPlan,
    CalculationResult,
    ConsumptionDailyBuckets,
    ConsumptionDayRecord,
    DerivedPowerHistory,
    DerivedPowerSample,
    DischargeGate,
    EnergyAlert,
    EnergyAlertStatus,
    ExcessReason,
    ExcessTrigger,
    FeedInFloor,
    GenerationSeries,
    HouseReserve,
    Precharge,
    PriceSeries,
    RunningBuyAverage,
    RunningSellAverage,
    Schedule,
    ScheduleSlot,
    SlotDecision,
    StorageMode,
    TariffConfig,
    TerminalValuation,
)
from custom_components.sun_sale.inbound.pricing import build_price_series
from custom_components.sun_sale.orchestration import debug_view
from custom_components.sun_sale.orchestration.cycle_steps import ScheduleKnobs
from custom_components.sun_sale.orchestration.debug_view import (
    SunSaleDebugView,
    _build_entry,
    _build_reply_body,
    _capture_entry,
)
from tests.conftest import BASE_DT, default_tariff_config, make_price

BASE = datetime(2026, 4, 26, 10, 0, 0, tzinfo=UTC)
NOW = BASE_DT


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_slot(hour_offset: int = 0, mode: StorageMode = StorageMode.SelfUse) -> ScheduleSlot:
    start = BASE + timedelta(hours=hour_offset)
    return ScheduleSlot(
        start=start,
        end=start + timedelta(hours=1),
        mode=mode,
        power_kw=0.0,
        expected_soc_after=0.5,
        expected_profit_eur=0.0,
        reason="test",
    )


def _make_price_series() -> PriceSeries:
    prices = [make_price(h, 0.10) for h in range(4)]
    return build_price_series(prices, default_tariff_config(), now=NOW)


def _make_gen_series() -> GenerationSeries:
    return GenerationSeries(slots=())


def _make_calculation(price_series: PriceSeries) -> CalculationResult:
    slots = tuple(
        SlotDecision(
            start=s.start, end=s.end,
            expected_solar_kwh=0.0,
        )
        for s in price_series.slots
    )
    return CalculationResult(slots=slots, computed_at=NOW)


def make_coordinator(
    *,
    automation_enabled: bool = True,
    include_schedule: bool = True,
    last_dispatched_action: str | None = "idle",
    last_dispatched_at: datetime | None = None,
    use_standby: bool = True,
    allow_grid_charging: bool = True,
    allow_feed_in: bool = True,
    allow_discharge_to_grid: bool = True,
    mode_change_penalty_eur_per_kwh: float = 0.005,
    profitability_tilt_alpha: float = 0.5,
    terminal_value_discount: float = 0.5,
    load_reserve_enabled: bool = False,
    terminal: TerminalValuation | None = None,
    discharge_gate_enabled: bool = False,
    gate: DischargeGate | None = None,
    precharge: Precharge | None = None,
    feed_in_floor: FeedInFloor | None = None,
    house_reserve: HouseReserve | None = None,
    buy_order_plan: BuyOrderPlan | None = None,
    buy_order: BuyOrder | None = None,
    feed_in_floor_enabled: bool = False,
    grid_available: bool | None = None,
    grid_status_entity_ids: tuple[str, ...] = (),
    alert_status: EnergyAlertStatus | None = None,
) -> MagicMock:
    coord = MagicMock()
    coord.energy_alert_status.return_value = alert_status or EnergyAlertStatus()
    coord.grid_available = grid_available
    coord.grid_status_entity_ids = grid_status_entity_ids
    coord.automation_enabled = automation_enabled
    coord.last_dispatched_action = last_dispatched_action
    coord.last_dispatched_at = last_dispatched_at or BASE
    coord.knobs = ScheduleKnobs(
        use_standby=use_standby,
        allow_grid_charging=allow_grid_charging,
        allow_feed_in=allow_feed_in,
        allow_discharge_to_grid=allow_discharge_to_grid,
        mode_change_penalty_eur_per_kwh=mode_change_penalty_eur_per_kwh,
        profitability_tilt_alpha=profitability_tilt_alpha,
        terminal_value_discount=terminal_value_discount,
        load_reserve_enabled=load_reserve_enabled,
        load_reserve_days=5,
        buy_order_hours=6.0,
        discharge_gate_enabled=discharge_gate_enabled,
        overfill_boost_pct=20.0,
        feed_in_floor_enabled=feed_in_floor_enabled,
        precharge_enabled=False,
        precharge_days=3,
        precharge_target_soc_pct=80.0,
        precharge_haircut_pct=10.0,
    )
    coord.battery_config.round_trip_efficiency = 0.9

    tariff_cfg: TariffConfig = default_tariff_config()
    coord.tariff_config = tariff_cfg

    schedule = Schedule(
        slots=[make_slot(0, StorageMode.GridCharge), make_slot(1, StorageMode.Discharge)],
        total_expected_profit_eur=0.42,
        degradation_cost_per_kwh=0.02,
        computed_at=BASE,
        terminal=terminal,
        gate=gate,
        precharge=precharge,
        feed_in_floor=feed_in_floor,
        house_reserve=house_reserve,
        buy_order=buy_order_plan,
    ) if include_schedule else None

    ps = _make_price_series()
    gs = _make_gen_series()
    calc = _make_calculation(ps)

    coord.data = {
        "pricing": ps,
        "forecast": gs,
        "calculation": calc,
        "schedule": schedule,
        "battery_state": BatteryState(soc=0.62, estimated_capacity_kwh=9.8),
        "degradation_cost": 0.018,
        "estimated_capacity": 9.8,
        "prices": [],
        "grid_power_kw": 0.1,
        "buy_order": buy_order,
    }
    return coord


def _entry_dict(entry_id: str, coordinator: MagicMock, version: str | None = "9.9.9") -> dict:
    """Capture then build one entry, the two halves ``get`` runs on the loop and in the executor."""
    return _build_entry(_capture_entry(entry_id, coordinator, version, NOW))


# ---------------------------------------------------------------------------
# _entry_dict shape tests
# ---------------------------------------------------------------------------

def test_required_top_level_keys_present():
    coord = make_coordinator()
    result = _entry_dict("entry_abc", coord)

    for key in ("entry_id", "timestamp", "automation_enabled", "inputs",
                "pipeline", "outputs", "last_dispatched_action", "last_dispatched_at"):
        assert key in result, f"missing top-level key: {key}"


def test_entry_id_matches():
    coord = make_coordinator()
    result = _entry_dict("my_entry", coord)
    assert result["entry_id"] == "my_entry"


def test_automation_enabled_propagated():
    result_on = _entry_dict("e", make_coordinator(automation_enabled=True))
    result_off = _entry_dict("e", make_coordinator(automation_enabled=False))
    assert result_on["automation_enabled"] is True
    assert result_off["automation_enabled"] is False


def test_schedule_slots_serialised():
    coord = make_coordinator(include_schedule=True)
    result = _entry_dict("e", coord)

    schedule = result["outputs"]["schedule"]
    assert schedule is not None
    assert len(schedule["slots"]) == 2

    slot = schedule["slots"][0]
    for key in ("start", "end", "mode", "power_kw", "expected_profit_eur", "reason"):
        assert key in slot, f"missing slot key: {key}"

    assert slot["mode"] == "grid_charge"
    assert isinstance(slot["start"], str)


def test_schedule_slot_spillover_serialised():
    coord = make_coordinator(include_schedule=True)
    coord.data["schedule"].slots[0] = replace(
        coord.data["schedule"].slots[0], spillover_kwh=1.23456,
    )
    slots = _entry_dict("e", coord)["outputs"]["schedule"]["slots"]
    assert slots[0]["spillover_kwh"] == 1.2346
    assert slots[1]["spillover_kwh"] == 0.0


def test_schedule_slot_stage_serialised():
    coord = make_coordinator(include_schedule=True)
    coord.data["schedule"].slots[0] = replace(coord.data["schedule"].slots[0], stage=5)
    slots = _entry_dict("e", coord)["outputs"]["schedule"]["slots"]
    assert slots[0]["stage"] == 5
    assert slots[1]["stage"] is None


def test_schedule_none_when_no_schedule():
    coord = make_coordinator(include_schedule=False)
    result = _entry_dict("e", coord)
    assert result["outputs"]["schedule"] is None


def test_pipeline_pricing_present():
    coord = make_coordinator()
    result = _entry_dict("e", coord)
    pricing = result["pipeline"]["pricing"]
    assert pricing is not None
    assert "slot_count" in pricing
    assert "slots" in pricing
    assert len(pricing["slots"]) == 4
    slot = pricing["slots"][0]
    for key in ("start", "buy", "sell", "spot"):
        assert key in slot, f"missing pricing slot key: {key}"


def test_pipeline_forecast_present():
    coord = make_coordinator()
    result = _entry_dict("e", coord)
    forecast = result["pipeline"]["forecast"]
    assert forecast is not None
    assert forecast["slots"] == []


def test_pipeline_calculation_present():
    coord = make_coordinator()
    result = _entry_dict("e", coord)
    calc = result["pipeline"]["calculation"]
    assert calc is not None
    assert calc["slot_count"] == len(calc["slots"]) == 4
    assert set(calc["slots"][0]) == {"start", "expected_solar_kwh"}


def test_battery_state_in_inputs():
    coord = make_coordinator()
    result = _entry_dict("e", coord)
    battery = result["inputs"]["battery"]
    assert battery is not None
    assert abs(battery["soc"] - 0.62) < 1e-9
    assert battery["estimated_capacity_kwh"] is not None


def test_tariff_config_serialised():
    coord = make_coordinator()
    result = _entry_dict("e", coord)
    tc = result["inputs"]["tariff_config"]
    assert tc is not None
    assert list(tc["buy"]["grid_fees"]) == [0.03]
    assert tc["sell"]["energy_mode"] == "dynamic"


def test_last_dispatched_fields():
    coord = make_coordinator(
        last_dispatched_action="charge_from_grid",
        last_dispatched_at=BASE,
    )
    result = _entry_dict("e", coord)
    assert result["last_dispatched_action"] == "charge_from_grid"
    assert result["last_dispatched_at"] == BASE.isoformat()


def test_last_dispatched_at_none_is_null():
    coord = make_coordinator(last_dispatched_at=None)
    coord.last_dispatched_at = None
    result = _entry_dict("e", coord)
    assert result["last_dispatched_at"] is None


# ---------------------------------------------------------------------------
# Schedule-policy block — reflects coordinator toggle + knob state.
# ---------------------------------------------------------------------------


def test_schedule_policy_present_and_default():
    coord = make_coordinator()
    policy = _entry_dict("e", coord)["pipeline"]["schedule_policy"]
    assert policy["use_standby"] is True
    assert policy["allow_grid_charging"] is True
    assert policy["allow_feed_in"] is True
    assert policy["allow_discharge_to_grid"] is True
    assert policy["mode_change_penalty_eur_per_kwh"] == pytest.approx(0.005)
    assert policy["profitability_tilt_alpha"] == pytest.approx(0.5)
    assert policy["terminal_value_discount"] == pytest.approx(0.5)


def test_schedule_policy_reflects_disabled_flags():
    coord = make_coordinator(
        use_standby=False,
        allow_grid_charging=False,
        allow_feed_in=False,
        allow_discharge_to_grid=False,
        mode_change_penalty_eur_per_kwh=0.02,
        profitability_tilt_alpha=0.0,
        terminal_value_discount=0.25,
    )
    policy = _entry_dict("e", coord)["pipeline"]["schedule_policy"]
    assert policy["use_standby"] is False
    assert policy["allow_grid_charging"] is False
    assert policy["allow_feed_in"] is False
    assert policy["allow_discharge_to_grid"] is False
    assert policy["mode_change_penalty_eur_per_kwh"] == pytest.approx(0.02)
    assert policy["profitability_tilt_alpha"] == pytest.approx(0.0)
    assert policy["terminal_value_discount"] == pytest.approx(0.25)


# ---------------------------------------------------------------------------
# SunSaleDebugView: verify url / auth attributes
# ---------------------------------------------------------------------------

def test_view_url_and_auth():
    view = SunSaleDebugView()
    assert view.url == "/api/sun_sale/debug"
    assert view.requires_auth is True
    assert view.name == "api:sun_sale:debug"


# ---------------------------------------------------------------------------
# Load reserve — terminal valuation and the check's inputs.
# ---------------------------------------------------------------------------


def test_schedule_terminal_serialised():
    """The two-tier terminal valuation reaches outputs.schedule.terminal."""
    coord = make_coordinator(
        load_reserve_enabled=True,
        terminal=TerminalValuation(
            reserve_kwh=12.5, reserve_eur_kwh=0.21, flat_eur_kwh=0.065,
        ),
    )
    result = _entry_dict("e", coord)
    schedule = result["outputs"]["schedule"]
    assert schedule["terminal"] == {
        "reserve_kwh": 12.5, "reserve_eur_kwh": 0.21, "flat_eur_kwh": 0.065,
        "precharge_kwh": 0.0, "precharge_eur_kwh": 0.0,
    }
    assert schedule["computed_at"] == BASE.isoformat()
    assert result["pipeline"]["schedule_policy"]["load_reserve_enabled"] is True
    assert result["pipeline"]["schedule_policy"]["load_reserve_days"] == 5
    assert result["pipeline"]["schedule_policy"]["buy_order_hours"] == 6.0
    assert result["config"]["round_trip_efficiency"] == 0.9


def test_schedule_terminal_none_when_not_applied():
    """A degenerate schedule carries no terminal block."""
    result = _entry_dict("e", make_coordinator())
    assert result["outputs"]["schedule"]["terminal"] is None
    assert result["pipeline"]["schedule_policy"]["load_reserve_enabled"] is False


def test_pricing_slots_carry_forecast_flag():
    """The check rebuilds plannable_slots from priced ∪ forecast rows."""
    result = _entry_dict("e", make_coordinator())
    assert all("forecast" in s for s in result["pipeline"]["pricing"]["slots"])


def test_schedule_gate_serialised():
    """The discharge gate's average and active flag reach outputs.schedule.gate."""
    coord = make_coordinator(
        discharge_gate_enabled=True,
        gate=DischargeGate(
            average=RunningSellAverage(value_eur_kwh=0.1234567, day=date(2024, 1, 15)),
            active=True,
            round_trip_gain_eur=0.123456,
            overfill_gain_eur=0.0123456,
        ),
    )
    result = _entry_dict("e", coord)
    assert result["outputs"]["schedule"]["gate"] == {
        "active": True,
        "average_eur_kwh": 0.123457,
        "average_day": "2024-01-15",
        "round_trip_gain_eur": 0.1235,
        "overfill_gain_eur": 0.0123,
    }
    policy = result["pipeline"]["schedule_policy"]
    assert policy["discharge_gate_enabled"] is True
    assert policy["overfill_boost_pct"] == 20.0


def test_schedule_gate_none_for_a_hand_built_schedule():
    """A schedule built without the gate (degenerate paths of old callers) reports None."""
    result = _entry_dict("e", make_coordinator())
    assert result["outputs"]["schedule"]["gate"] is None
    assert result["pipeline"]["schedule_policy"]["discharge_gate_enabled"] is False


def test_schedule_feed_in_floor_serialised():
    """The floor, whether it shaped the plan and the overfill fallback reach the debug view."""
    coord = make_coordinator(
        feed_in_floor_enabled=True,
        feed_in_floor=FeedInFloor(floor_eur_kwh=0.1983456, active=False, overfill=True),
    )
    result = _entry_dict("e", coord)
    assert result["outputs"]["schedule"]["feed_in_floor"] == {
        "active": False, "overfill": True, "floor_eur_kwh": 0.198346,
    }
    assert result["pipeline"]["schedule_policy"]["feed_in_floor_enabled"] is True


def test_schedule_feed_in_floor_none_while_switched_off():
    """No floor block is reported when the planner was not asked for one."""
    result = _entry_dict("e", make_coordinator())
    assert result["outputs"]["schedule"]["feed_in_floor"] is None
    assert result["pipeline"]["schedule_policy"]["feed_in_floor_enabled"] is False


def test_schedule_house_reserve_serialised():
    """Stage 3's reserve, saving ratio, value and what it bought for reach outputs.schedule."""
    coord = make_coordinator(
        load_reserve_enabled=True,
        house_reserve=HouseReserve(
            reserve_kwh=6.00004, house_kwh=3.6, saving_ratio=0.6, value_eur_kwh=0.1234567,
            end_kwh_before=2.5, remainder_kwh=3.50004, active=True,
        ),
    )
    result = _entry_dict("e", coord)
    assert result["outputs"]["schedule"]["house_reserve"] == {
        "active": True, "reserve_kwh": 6.0, "house_kwh": 3.6, "saving_ratio": 0.6,
        "value_eur_kwh": 0.123457, "end_kwh_before": 2.5, "remainder_kwh": 3.5,
    }


def test_schedule_house_reserve_none_while_load_reserve_is_off():
    result = _entry_dict("e", make_coordinator())
    assert result["outputs"]["schedule"]["house_reserve"] is None


def test_schedule_buy_order_serialised():
    """Stage 4's window, price and planned kWh reach outputs.schedule.buy_order."""
    plan = BuyOrderPlan(
        remaining_kwh=3.25004, deadline=NOW + timedelta(hours=8), boundary=NOW + timedelta(hours=8),
        price_eur_kwh=0.4630666, planned_kwh=3.00004, active=True,
    )
    result = _entry_dict("e", make_coordinator(buy_order_plan=plan))
    assert result["outputs"]["schedule"]["buy_order"] == {
        "active": True, "remaining_kwh": 3.25, "deadline": (NOW + timedelta(hours=8)).isoformat(),
        "boundary": (NOW + timedelta(hours=8)).isoformat(), "price_eur_kwh": 0.463067,
        "planned_kwh": 3.0,
    }


def test_schedule_buy_order_without_a_window_reports_no_boundary():
    plan = BuyOrderPlan(remaining_kwh=2.0, deadline=NOW - timedelta(hours=1))
    block = _entry_dict("e", make_coordinator(buy_order_plan=plan))["outputs"]["schedule"]["buy_order"]
    assert block["boundary"] is None
    assert block["active"] is False


def test_schedule_buy_order_none_while_there_is_no_order():
    result = _entry_dict("e", make_coordinator())
    assert result["outputs"]["schedule"]["buy_order"] is None


def test_inputs_carry_the_buy_order_the_check_recomputes_the_remainder_from():
    order = BuyOrder(
        placed_kwh=5.0, placed_at=NOW, deadline=NOW + timedelta(hours=12),
        remaining_kwh=3.25004, counted_until=NOW + timedelta(minutes=5),
    )
    result = _entry_dict("e", make_coordinator(buy_order=order))
    assert result["inputs"]["buy_order"] == {
        "placed_kwh": 5.0, "placed_at": NOW.isoformat(),
        "deadline": (NOW + timedelta(hours=12)).isoformat(), "remaining_kwh": 3.25,
        "counted_until": (NOW + timedelta(minutes=5)).isoformat(),
    }


def test_inputs_buy_order_none_while_no_order_was_placed():
    result = _entry_dict("e", make_coordinator())
    assert result["inputs"]["buy_order"] is None


def test_schedule_precharge_serialised():
    """The precharge decision and its buy average reach outputs.schedule.precharge."""
    coord = make_coordinator(
        precharge=Precharge(
            average=RunningBuyAverage(value_eur_kwh=0.1234567, day=date(2024, 1, 15)),
            active=True, target_soc=0.8, peak_soc=0.35, shortfall_kwh=11.25,
        ),
        terminal=TerminalValuation(
            reserve_kwh=0.0, reserve_eur_kwh=0.0, flat_eur_kwh=0.05,
            precharge_kwh=14.0, precharge_eur_kwh=0.1234567,
        ),
    )
    result = _entry_dict("e", coord)
    schedule = result["outputs"]["schedule"]
    assert schedule["precharge"] == {
        "active": True,
        "target_soc": 0.8,
        "peak_soc": 0.35,
        "shortfall_kwh": 11.25,
        "average_eur_kwh": 0.123457,
        "average_day": "2024-01-15",
    }
    assert schedule["terminal"]["precharge_kwh"] == 14.0
    policy = result["pipeline"]["schedule_policy"]
    assert policy["precharge_enabled"] is False
    assert policy["precharge_days"] == 3
    assert policy["precharge_target_soc_pct"] == 80.0
    assert policy["precharge_haircut_pct"] == 10.0


def test_schedule_precharge_none_for_a_hand_built_schedule():
    """A schedule built without the precharge block reports None."""
    result = _entry_dict("e", make_coordinator())
    assert result["outputs"]["schedule"]["precharge"] is None


def test_base_load_profile_and_day_records_expose_the_house_load_beside_the_drain():
    """The deep check reads both means from the debug data."""
    coord = make_coordinator()
    coord.data["base_load_profile"] = BaseLoadProfile(
        slots=tuple(
            BaseLoadSlot(
                hour=h, baseload_kw=0.30, sample_count=9, is_fallback=False, house_load_kw=0.18,
            )
            for h in range(24)
        ),
        fallback_kw=0.3, overall_p10_kw=0.3, overall_median_kw=0.3,
        confidence=1.0, sample_count=216, distinct_days=9, computed_at=NOW,
    )
    coord.data["consumption_daily_buckets"] = ConsumptionDailyBuckets(records=(
        ConsumptionDayRecord(
            local_date=date(2024, 1, 14), hour_kwh=(0.3,) * 24, hour_load_kwh=(0.18,) * 24,
            hour_completeness=(1.0,) * 24, finalised_at=NOW,
        ),
    ))

    entry = _entry_dict("e", coord)

    assert entry["pipeline"]["base_load_profile"]["slots"][5]["house_load_kw"] == 0.18
    record = entry["inputs"]["consumption_daily_buckets"]["records"][0]
    assert record["hour_load_kwh"] == [0.18] * 24


def test_inputs_yesterday_solar_carries_the_stored_yesterday_bucket():
    """The forecast check compares the module against this stored copy of yesterday."""
    from custom_components.sun_sale.contract.models import SolarEntry
    from custom_components.sun_sale.orchestration.store_codecs import YesterdayBuckets

    coord = make_coordinator()
    start = BASE.replace(hour=10)
    coord._yesterday_store.value = YesterdayBuckets(
        yesterday_date="2024-01-14",
        yesterday_solar=[SolarEntry(
            start=start, end=start + timedelta(hours=1), expected_kwh=1.25, source="x",
        )],
    )

    stored = _entry_dict("e", coord)["inputs"]["yesterday_solar"]

    assert stored["date"] == "2024-01-14"
    assert stored["entries"] == [{
        "start": start.isoformat(),
        "end": (start + timedelta(hours=1)).isoformat(),
        "kwh": 1.25,
    }]


def test_inputs_yesterday_solar_is_empty_before_the_store_has_loaded():
    coord = make_coordinator()
    coord._yesterday_store = None

    stored = _entry_dict("e", coord)["inputs"]["yesterday_solar"]

    assert stored == {"date": None, "entries": []}


# ---------------------------------------------------------------------------
# Grid status
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("grid_available", [True, False, None])
def test_inputs_report_whether_the_grid_is_present(grid_available):
    result = _entry_dict("e", make_coordinator(grid_available=grid_available))
    assert result["inputs"]["grid_available"] is grid_available


def test_config_names_the_entities_grid_availability_is_read_from():
    coord = make_coordinator(grid_status_entity_ids=("sensor.grid_status", "sensor.run_mode"))
    config = _entry_dict("e", coord)["config"]
    assert config["grid_status_entity_ids"] == ["sensor.grid_status", "sensor.run_mode"]


def test_config_grid_status_entities_are_empty_when_there_are_none():
    assert _entry_dict("e", make_coordinator())["config"]["grid_status_entity_ids"] == []



# ---------------------------------------------------------------------------
# Energy alert (the sensor's excess / emergency verdict)
# ---------------------------------------------------------------------------

def test_energy_alert_block_is_empty_when_no_alert_holds():
    block = _entry_dict("e", make_coordinator())["pipeline"]["energy_alert"]
    assert block["state"] is None
    assert block["excess"]["active"] is False
    assert block["emergency"]["runtime_minutes"] is None


def test_energy_alert_block_reports_an_excess_trigger():
    trigger = ExcessTrigger(ExcessReason.SPILLOVER, BASE, 0.83333)
    status = EnergyAlertStatus(alert=EnergyAlert.EXCESS, excess=trigger, min_soc=0.1, computed_at=BASE)
    block = _entry_dict("e", make_coordinator(alert_status=status))["pipeline"]["energy_alert"]
    assert block["state"] == "excess"
    assert block["excess"] == {
        "active": True, "reason": "spillover", "slot_start": BASE.isoformat(), "start_soc": 0.8333,
    }
    assert block["min_soc"] == 0.1


def test_energy_alert_block_reports_the_emergency_runtime_and_its_cap():
    status = EnergyAlertStatus(
        alert=EnergyAlert.EMERGENCY, grid_available=False, min_soc=0.1, remaining_kwh_usable=23.0,
        runtime_minutes=1380.04, emergency_limit_hours=24.0, horizon_hours=48, computed_at=BASE,
    )
    block = _entry_dict("e", make_coordinator(alert_status=status))["pipeline"]["energy_alert"]
    assert block["state"] == "emergency"
    assert block["emergency"] == {
        "grid_available": False, "limit_hours": 24.0, "horizon_hours": 48,
        "remaining_kwh_usable": 23.0, "runtime_minutes": 1380.0,
    }


# ---------------------------------------------------------------------------
# GET handler: version in every entry, build and encode off the event loop
# ---------------------------------------------------------------------------

MANIFEST_VERSION: str = json.loads(
    (Path(__file__).parent.parent / "custom_components" / "sun_sale" / "manifest.json").read_text(),
)["version"]

# Budget for everything ``get`` does on the event loop; the reply used to stall it ~1.1 s.
LOOP_SIDE_BUDGET_S = 0.05
DERIVED_SAMPLE_COUNT = 30_000


class _FakeHass:
    """Hass stand-in whose executor runs the job inline and records where it ran."""

    def __init__(self, coordinators: dict[str, MagicMock]) -> None:
        self.data = {DOMAIN: coordinators}
        self.in_executor = False
        self.jobs: list = []
        self.loop_side_end_s: float | None = None

    async def async_add_executor_job(self, func, *args):
        self.loop_side_end_s = time.perf_counter()
        self.jobs.append(func)
        self.in_executor = True
        try:
            return func(*args)
        finally:
            self.in_executor = False


def _install_ha_fakes(monkeypatch: pytest.MonkeyPatch, hass: _FakeHass, encoded: list[bool]) -> None:
    """Fake ``homeassistant.loader`` (manifest version) and HA's JSON bytes helper."""
    async def async_get_integration(_hass, _domain):
        return SimpleNamespace(version=MANIFEST_VERSION)

    def json_bytes(data) -> bytes:
        encoded.append(hass.in_executor)
        return json.dumps(data, default=str).encode()

    loader = ModuleType("homeassistant.loader")
    loader.async_get_integration = async_get_integration
    json_helper = ModuleType("homeassistant.helpers.json")
    json_helper.json_bytes = json_bytes
    monkeypatch.setitem(sys.modules, "homeassistant.loader", loader)
    monkeypatch.setitem(sys.modules, "homeassistant.helpers.json", json_helper)
    # aiohttp is a stub under test; give the reply a body and content type to read back.
    monkeypatch.setattr(debug_view, "web", SimpleNamespace(Response=SimpleNamespace))


def _request(hass: _FakeHass) -> SimpleNamespace:
    return SimpleNamespace(app={"hass": hass})


async def test_get_names_the_manifest_version_in_every_entry(monkeypatch):
    hass = _FakeHass({"a": make_coordinator(), "b": make_coordinator()})
    _install_ha_fakes(monkeypatch, hass, [])

    response = await SunSaleDebugView().get(_request(hass))

    entries = json.loads(response.body)
    assert [e["entry_id"] for e in entries] == ["a", "b"]
    assert [e["version"] for e in entries] == [MANIFEST_VERSION, MANIFEST_VERSION]


async def test_get_replies_with_a_json_list_body(monkeypatch):
    hass = _FakeHass({"a": make_coordinator()})
    _install_ha_fakes(monkeypatch, hass, [])

    response = await SunSaleDebugView().get(_request(hass))

    assert response.content_type == "application/json"
    assert isinstance(json.loads(response.body), list)


async def test_get_builds_and_encodes_the_reply_inside_the_executor_job(monkeypatch):
    hass = _FakeHass({"a": make_coordinator()})
    encoded: list[bool] = []
    built: list[bool] = []
    _install_ha_fakes(monkeypatch, hass, encoded)
    real_build_entry = debug_view._build_entry

    def build_entry_spy(capture):
        built.append(hass.in_executor)
        return real_build_entry(capture)

    monkeypatch.setattr(debug_view, "_build_entry", build_entry_spy)

    await SunSaleDebugView().get(_request(hass))

    assert built == [True], "the entry was built outside hass.async_add_executor_job"
    assert encoded == [True], "the reply was JSON-encoded outside hass.async_add_executor_job"


async def test_get_reads_the_live_state_on_the_loop_not_in_the_executor(monkeypatch):
    hass = _FakeHass({"a": make_coordinator()})
    _install_ha_fakes(monkeypatch, hass, [])
    reads_in_executor: list[bool] = []
    coord = hass.data[DOMAIN]["a"]
    coord.energy_alert_status.side_effect = lambda now: (
        reads_in_executor.append(hass.in_executor) or EnergyAlertStatus()
    )
    coord._current_capability.side_effect = lambda: reads_in_executor.append(hass.in_executor)

    await SunSaleDebugView().get(_request(hass))

    assert reads_in_executor == [False, False], "a coordinator or driver read ran in the executor"


@pytest.mark.parametrize("builder", [_build_entry, _build_reply_body])
def test_builder_takes_no_hass_coordinator_or_driver(builder):
    parameters = inspect.signature(builder).parameters
    assert not {"hass", "coordinator", "driver"} & set(parameters)
    assert "coordinator" not in str(inspect.signature(builder))


async def test_get_holds_the_event_loop_for_less_than_the_budget_with_a_large_history(monkeypatch):
    coord = make_coordinator()
    coord.data["derived_power_history"] = DerivedPowerHistory(samples=tuple(
        DerivedPowerSample(
            timestamp=BASE + timedelta(seconds=i),
            ac_port_kw_signed=0.1, backup_kw=0.2, grid_net_kw_signed=0.3,
            solar_kw=0.4, battery_kw_signed=0.5,
        )
        for i in range(DERIVED_SAMPLE_COUNT)
    ))
    hass = _FakeHass({"a": coord})
    _install_ha_fakes(monkeypatch, hass, [])
    started_s = time.perf_counter()

    await SunSaleDebugView().get(_request(hass))

    assert hass.loop_side_end_s is not None
    loop_side_s = hass.loop_side_end_s - started_s
    assert loop_side_s < LOOP_SIDE_BUDGET_S, f"event loop held {loop_side_s:.3f} s before the executor job"


def test_the_captured_knobs_do_not_follow_later_changes_to_the_live_knobs():
    coord = make_coordinator(use_standby=True)
    capture = _capture_entry("e", coord, None, NOW)

    coord.knobs.use_standby = False

    assert _build_entry(capture)["pipeline"]["schedule_policy"]["use_standby"] is True


# ---------------------------------------------------------------------------
# Capability block — the battery's live acceptance and what the DP was given.
# ---------------------------------------------------------------------------


def _caps_coordinator(*, register_leg_kw, bms_charge_kw, configured_kw=10.0):
    """Return a coordinator stand-in whose capability carries the given legs."""
    from custom_components.sun_sale.contract.models import (
        BatteryConfig,
        InverterCapability,
    )

    capability = InverterCapability(
        max_battery_charge_kw=register_leg_kw,
        max_battery_discharge_kw=register_leg_kw,
        max_export_kw=None,
        max_grid_discharge_kw=None,
        resolved_at=BASE,
        battery_charge_limit_kw=bms_charge_kw,
        battery_discharge_limit_kw=0.0,
    )
    battery = BatteryConfig(
        nominal_capacity_kwh=20.0, purchase_price_eur=5000.0, rated_cycle_life=6000,
        max_charge_power_kw=configured_kw, max_discharge_power_kw=configured_kw,
        min_soc=0.1, max_soc=0.95, round_trip_efficiency=0.9, nominal_voltage_v=51.2,
    )
    return SimpleNamespace(
        _current_capability=lambda: capability,
        read_schedule_knobs=lambda: ScheduleKnobs(),
        battery_config=battery,
        _inverter_entity_ids={
            "battery_charge_limit_bms": "sensor.inv_battery_charge_current_limitation_bms",
        },
    )


def _cycle_data(*, charge_kw, discharge_kw):
    """Return the cycle data the schedule node's policy and plan would leave."""
    from custom_components.sun_sale.contract.models import Schedule, SchedulePolicy

    return {
        "schedule_policy": SchedulePolicy(
            max_battery_charge_kw=charge_kw, max_battery_discharge_kw=discharge_kw,
        ),
        "schedule": Schedule(
            slots=[], total_expected_profit_eur=0.0, degradation_cost_per_kwh=0.0,
            computed_at=BASE,
        ),
    }


def test_capability_block_exposes_what_the_standby_night_gate_received():
    coord = _caps_coordinator(register_leg_kw=10.24, bms_charge_kw=3.072)
    coord.read_schedule_knobs = lambda: ScheduleKnobs(power_off_available=True)
    coord._sun_sale_config = SimpleNamespace(latitude=54.7, longitude=25.3)
    block = debug_view._effective_caps_block(coord, {})
    assert block["power_off_available"] is True
    assert block["latitude"] == 54.7
    assert block["longitude"] == 25.3
    assert block["min_soc"] == pytest.approx(0.1)

    unknown = _caps_coordinator(register_leg_kw=10.24, bms_charge_kw=3.072)
    block = debug_view._effective_caps_block(unknown, {})
    assert block["power_off_available"] is False
    assert block["latitude"] is None
    assert block["longitude"] is None


def test_capability_block_exposes_the_bms_limits_and_their_entities():
    block = debug_view._effective_caps_block(
        _caps_coordinator(register_leg_kw=10.24, bms_charge_kw=3.072), {},
    )
    assert block["battery_charge_limit_kw"] == pytest.approx(3.072)
    # A 0 A reading stays 0.0 in the JSON, never null.
    assert block["battery_discharge_limit_kw"] == 0.0
    assert block["battery_charge_limit_entity"] == (
        "sensor.inv_battery_charge_current_limitation_bms"
    )
    assert block["battery_discharge_limit_entity"] is None
    assert block["battery_nominal_voltage_v"] == pytest.approx(51.2)


def test_capability_block_plans_the_cycles_policy_legs_reduced_by_the_configured_power():
    block = debug_view._effective_caps_block(
        _caps_coordinator(register_leg_kw=10.24, bms_charge_kw=3.072),
        _cycle_data(charge_kw=3.072, discharge_kw=0.0),
    )
    assert block["planned_max_battery_charge_kw"] == pytest.approx(3.072)
    assert block["planned_max_battery_discharge_kw"] == 0.0
    assert block["planned_at"] == BASE.isoformat()


def test_capability_block_plans_the_configured_leg_when_the_policy_leg_is_higher():
    block = debug_view._effective_caps_block(
        _caps_coordinator(register_leg_kw=10.24, bms_charge_kw=25.0, configured_kw=5.0),
        _cycle_data(charge_kw=10.24, discharge_kw=10.24),
    )
    assert block["planned_max_battery_charge_kw"] == pytest.approx(5.0)


def test_capability_block_planned_legs_ignore_a_bms_limit_that_moved_since_the_plan():
    """The BMS now reports 3.072 kW, but the plan was made on 8 kW: report the plan's."""
    block = debug_view._effective_caps_block(
        _caps_coordinator(register_leg_kw=10.24, bms_charge_kw=3.072),
        _cycle_data(charge_kw=8.0, discharge_kw=8.0),
    )
    assert block["battery_charge_limit_kw"] == pytest.approx(3.072)
    assert block["planned_max_battery_charge_kw"] == pytest.approx(8.0)
    assert block["planned_max_battery_discharge_kw"] == pytest.approx(8.0)


def test_capability_block_plans_the_configured_power_when_the_policy_leaves_a_leg_unset():
    block = debug_view._effective_caps_block(
        _caps_coordinator(register_leg_kw=10.24, bms_charge_kw=3.072, configured_kw=7.0),
        _cycle_data(charge_kw=None, discharge_kw=None),
    )
    assert block["planned_max_battery_charge_kw"] == pytest.approx(7.0)


def test_capability_block_reports_no_planned_legs_before_the_first_cycle():
    block = debug_view._effective_caps_block(
        _caps_coordinator(register_leg_kw=10.24, bms_charge_kw=3.072), {},
    )
    assert block["planned_max_battery_charge_kw"] is None
    assert block["planned_max_battery_discharge_kw"] is None
    assert block["planned_at"] is None
