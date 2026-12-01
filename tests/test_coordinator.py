"""Tests for coordinator helpers and NordpoolTranslator parsing."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.sun_sale.contract.const import (
    CONF_NORDPOOL_ENTITY,
    CONF_SOLAR_FORECAST_ENTITY,
    SCHEDULE_SLOT_MINUTES,
    UPDATE_INTERVAL_MINUTES,
)
from custom_components.sun_sale.contract.models import (
    BaseLoadProfile,
    BaseLoadSlot,
    BatteryConfig,
    BatteryReading,
    BatteryState,
    BatteryStatus,
    EnergyAlert,
    EnergyAlertStatus,
    InverterPlatform,
    PriceLevelConfig,
    PriceSeries,
    PriceSlot,
    Schedule,
    ScheduleSlot,
    StorageMode,
    SunSaleConfig,
    TariffConfig,
)
from custom_components.sun_sale.inbound.pricing import NordpoolTranslator
from custom_components.sun_sale.inbound.telemetry import GenericCodec, SolisCodec
from custom_components.sun_sale.orchestration import coordinator as coordinator_module
from custom_components.sun_sale.orchestration.coordinator import SunSaleCoordinator
from tests import ha_surface

BASE = datetime(2024, 1, 15, 10, 0, 0, tzinfo=UTC)


def _make_coordinator():
    hass = ha_surface.make_hass()
    entry = ha_surface.make_config_entry()
    entry.data = {
        CONF_NORDPOOL_ENTITY: "sensor.nordpool",
        CONF_SOLAR_FORECAST_ENTITY: "sensor.solar",
    }
    coord = SunSaleCoordinator(hass, entry)
    coord._config = dict(entry.data)
    return coord, hass


def _make_translator(entity_id: str = "sensor.nordpool"):
    return NordpoolTranslator(entity_id=entity_id)


def _state(attrs: dict) -> MagicMock:
    s = MagicMock()
    s.attributes = attrs
    return s


def _hass_with(entity_id: str, attrs: dict) -> MagicMock:
    hass = MagicMock()
    hass.states.get.side_effect = lambda eid: _state(attrs) if eid == entity_id else None
    return hass


# ---------------------------------------------------------------------------
# NordpoolTranslator.parse — raw_today / raw_tomorrow format
# ---------------------------------------------------------------------------

def test_nordpool_empty_when_entity_missing():
    t = _make_translator()
    hass = MagicMock()
    hass.states.get.return_value = None
    result = t.parse(hass, now=BASE)
    assert result.entries == []


def test_nordpool_parses_raw_today():
    t = _make_translator()
    entry = {"start": "2024-01-15T10:00:00+00:00", "value": 0.10}
    hass = _hass_with("sensor.nordpool", {"raw_today": [entry], "raw_tomorrow": []})
    result = t.parse(hass, now=BASE)
    # At least one entry is parsed; zero-fill may add more to reach 48h coverage
    assert len(result.entries) >= 1
    real_entries = [e for e in result.entries if e.price_eur_kwh != 0.0]
    assert len(real_entries) == 1
    assert abs(real_entries[0].price_eur_kwh - 0.10) < 1e-9


def test_nordpool_resolution_detected():
    t = _make_translator()
    entries = [
        {"start": "2024-01-15T10:00:00+00:00", "value": 0.10},
        {"start": "2024-01-15T10:15:00+00:00", "value": 0.11},
    ]
    hass = _hass_with("sensor.nordpool", {"raw_today": entries, "raw_tomorrow": []})
    result = t.parse(hass, now=BASE)
    assert result.resolution == timedelta(minutes=15)


def test_nordpool_deduplicates_slots():
    t = _make_translator()
    dup = {"start": "2024-01-15T10:00:00+00:00", "value": 0.10}
    hass = _hass_with("sensor.nordpool", {"raw_today": [dup, dup], "raw_tomorrow": []})
    result = t.parse(hass, now=BASE)
    # Only one unique non-fill entry; the 48h fill adds zero-priced entries.
    real_entries = [e for e in result.entries if e.price_eur_kwh != 0.0]
    assert len(real_entries) == 1


def test_nordpool_includes_tomorrow():
    t = _make_translator()
    today_e = {"start": "2024-01-15T10:00:00+00:00", "value": 0.10}
    tomorrow_e = {"start": "2024-01-16T10:00:00+00:00", "value": 0.09}
    hass = _hass_with("sensor.nordpool", {"raw_today": [today_e], "raw_tomorrow": [tomorrow_e]})
    result = t.parse(hass, now=BASE)
    assert len(result.entries) == 2


def test_nordpool_slot_duration_15min():
    t = _make_translator()
    entries = [
        {"start": "2024-01-15T10:00:00+00:00", "value": 0.10},
        {"start": "2024-01-15T10:15:00+00:00", "value": 0.11},
    ]
    hass = _hass_with("sensor.nordpool", {"raw_today": entries, "raw_tomorrow": []})
    result = t.parse(hass, now=BASE)
    assert result.entries[0].end == result.entries[0].start + timedelta(minutes=15)


# ---------------------------------------------------------------------------
# NordpoolTranslator.parse — legacy flat list format
# ---------------------------------------------------------------------------

def test_nordpool_legacy_parses_today():
    t = _make_translator()
    hass = _hass_with("sensor.nordpool", {"today": [0.10, 0.12, 0.08], "tomorrow": []})
    result = t.parse(hass, now=BASE)
    real_entries = [e for e in result.entries if e.price_eur_kwh != 0.0]
    assert len(real_entries) == 3
    assert abs(real_entries[0].price_eur_kwh - 0.10) < 1e-9


def test_nordpool_legacy_skips_none_entries():
    t = _make_translator()
    hass = _hass_with("sensor.nordpool", {"today": [0.10, None, 0.08], "tomorrow": []})
    result = t.parse(hass, now=BASE)
    real_entries = [e for e in result.entries if e.price_eur_kwh != 0.0]
    assert len(real_entries) == 2


def test_nordpool_legacy_slot_spans_one_hour():
    t = _make_translator()
    hass = _hass_with("sensor.nordpool", {"today": [0.10], "tomorrow": []})
    result = t.parse(hass, now=BASE)
    today_entries = [e for e in result.entries if e.start.date().isoformat() == "2024-01-15"]
    assert today_entries[0].end == today_entries[0].start + timedelta(hours=1)


# ---------------------------------------------------------------------------
# _build_capacity_observation — anchor accumulator + counter energy
# ---------------------------------------------------------------------------

def _reading(
    soc: float, charge_kwh: float = 0.0, discharge_kwh: float = 0.0,
    power_kw: float = 0.0,
) -> BatteryReading:
    return BatteryReading(
        soc=soc, power_kw=power_kw, grid_power_kw=0.0, household_load_kw=0.2,
        charge_energy_today_kwh=charge_kwh, discharge_energy_today_kwh=discharge_kwh,
    )


def _set_anchor(coord, reading, at=BASE):
    coord._cap_anchor_reading = reading
    coord._cap_anchor_at = at


def test_capacity_obs_first_call_anchors_and_returns_none():
    coord, _ = _make_coordinator()
    assert coord._build_capacity_observation(_reading(0.30, 1.0, 0.5), BASE) is None
    assert coord._cap_anchor_reading is not None
    assert coord._cap_anchor_at == BASE


def test_capacity_obs_small_swing_holds_anchor():
    coord, _ = _make_coordinator()
    _set_anchor(coord, _reading(0.30, 1.0, 0.5))
    # +5% swing (< 10% emit threshold) → no obs, anchor unchanged.
    assert coord._build_capacity_observation(
        _reading(0.35, 1.6, 0.5), BASE + timedelta(minutes=20)) is None
    assert coord._cap_anchor_reading.soc == 0.30


def test_capacity_obs_missing_counters_reanchors_no_learning():
    coord, _ = _make_coordinator()
    _set_anchor(coord, _reading(0.30, 1.0, 0.5))
    no_counter = BatteryReading(
        soc=0.45, power_kw=0.0, grid_power_kw=0.0, household_load_kw=0.2)
    assert coord._build_capacity_observation(
        no_counter, BASE + timedelta(minutes=30)) is None


def test_capacity_obs_clean_charge_emits_counter_energy():
    coord, _ = _make_coordinator()
    _set_anchor(coord, _reading(0.28, charge_kwh=2.3, discharge_kwh=4.4))
    # +30% charge with the discharge counter frozen (pure), +7.3 kWh charged.
    obs = coord._build_capacity_observation(
        _reading(0.58, charge_kwh=9.6, discharge_kwh=4.4), BASE + timedelta(hours=6))
    assert obs is not None
    assert obs.direction == "charge"
    assert abs(obs.soc_start - 0.28) < 1e-9
    assert abs(obs.soc_end - 0.58) < 1e-9
    assert abs(obs.energy_kwh - 7.3) < 1e-9
    assert coord._cap_anchor_reading.soc == 0.58  # anchor advanced


def test_capacity_obs_clean_discharge_emits_counter_energy():
    coord, _ = _make_coordinator()
    _set_anchor(coord, _reading(0.38, charge_kwh=2.1, discharge_kwh=1.0))
    obs = coord._build_capacity_observation(
        _reading(0.26, charge_kwh=2.1, discharge_kwh=4.3),
        BASE + timedelta(hours=1, minutes=30))
    assert obs is not None
    assert obs.direction == "discharge"
    assert abs(obs.energy_kwh - 3.3) < 1e-9


def test_capacity_obs_counter_reset_reanchors():
    coord, _ = _make_coordinator()
    _set_anchor(coord, _reading(0.20, charge_kwh=10.1, discharge_kwh=14.6))
    # Midnight: counters reset to ~0 even though the SoC swing would qualify.
    obs = coord._build_capacity_observation(
        _reading(0.35, charge_kwh=0.0, discharge_kwh=0.1), BASE + timedelta(hours=1))
    assert obs is None
    assert coord._cap_anchor_reading.soc == 0.35


def test_capacity_obs_impure_window_discarded():
    coord, _ = _make_coordinator()
    _set_anchor(coord, _reading(0.30, charge_kwh=2.0, discharge_kwh=2.0))
    # +12% net charge but the discharge counter also advanced a lot (battery
    # oscillated): off (2.0) > 0.15 × on (3.0) → discard, advance past it.
    obs = coord._build_capacity_observation(
        _reading(0.42, charge_kwh=5.0, discharge_kwh=4.0), BASE + timedelta(hours=2))
    assert obs is None
    assert coord._cap_anchor_reading.soc == 0.42


def test_capacity_obs_stale_window_reanchors():
    coord, _ = _make_coordinator()
    _set_anchor(coord, _reading(0.30, charge_kwh=2.0, discharge_kwh=2.0))
    # Window older than CAPACITY_OBS_MAX_WINDOW_S (12 h) → abandon, re-anchor.
    obs = coord._build_capacity_observation(
        _reading(0.60, charge_kwh=9.0, discharge_kwh=2.0), BASE + timedelta(hours=13))
    assert obs is None
    assert coord._cap_anchor_reading.soc == 0.60


# ---------------------------------------------------------------------------
# Pipeline stage keys in coordinator.data (built manually, no coordinator run)
# ---------------------------------------------------------------------------

def _make_pipeline_data() -> dict:
    from custom_components.sun_sale.contract.models import GenerationSeries
    from custom_components.sun_sale.inbound.pricing import build_price_series
    from custom_components.sun_sale.pipeline.battery import degradation_cost_per_kwh
    from custom_components.sun_sale.pipeline.calculation import calculate
    from custom_components.sun_sale.pipeline.schedule import optimize_schedule
    from tests.conftest import (
        default_battery_config,
        default_battery_state,
        default_tariff_config,
        make_price,
    )

    now = BASE
    prices = [make_price(h, 0.10) for h in range(4)]
    ps = build_price_series(prices, default_tariff_config(), now=now)
    gen = GenerationSeries(slots=())
    bs = default_battery_state()
    calc = calculate(ps, gen, now)
    bc = default_battery_config()
    deg = degradation_cost_per_kwh(bc, bs)
    schedule = optimize_schedule(ps, calc, bc, bs, deg, now)
    return {"pricing": ps, "forecast": gen, "calculation": calc, "schedule": schedule}


def test_pipeline_keys_present_in_coordinator_data():
    data = _make_pipeline_data()
    for key in ("pricing", "forecast", "calculation", "schedule"):
        assert key in data


def test_pipeline_pricing_is_price_series():
    from custom_components.sun_sale.contract.models import PriceSeries
    assert isinstance(_make_pipeline_data()["pricing"], PriceSeries)


def test_pipeline_forecast_is_generation_series():
    from custom_components.sun_sale.contract.models import GenerationSeries
    assert isinstance(_make_pipeline_data()["forecast"], GenerationSeries)


def test_pipeline_calculation_is_calculation_result():
    from custom_components.sun_sale.contract.models import CalculationResult
    assert isinstance(_make_pipeline_data()["calculation"], CalculationResult)


def test_pipeline_schedule_is_schedule():
    from custom_components.sun_sale.contract.models import Schedule
    assert isinstance(_make_pipeline_data()["schedule"], Schedule)


# ---------------------------------------------------------------------------
# dispatch_mode_override — lightweight panel-button dispatch path
# ---------------------------------------------------------------------------

async def test_dispatch_mode_override_noop_before_control_module():
    """Returns quietly when the control module isn't built yet (early setup)."""
    coord, _ = _make_coordinator()
    coord._control_module = None
    await coord.dispatch_mode_override()  # must not raise


async def test_dispatch_mode_override_forwards_to_control_module():
    """Forwards override + schedule to dispatch_override without a full refresh."""
    from unittest.mock import AsyncMock

    from custom_components.sun_sale.contract.models import StorageMode

    coord, _ = _make_coordinator()
    module = MagicMock()
    module.dispatch_override = AsyncMock()
    coord._control_module = module
    coord.mode_override = StorageMode.Discharge
    coord.automation_enabled = False
    schedule = _make_pipeline_data()["schedule"]
    coord.data = {"schedule": schedule}
    coord.async_request_refresh = AsyncMock()
    coord.async_update_listeners = MagicMock()

    await coord.dispatch_mode_override()

    module.dispatch_override.assert_awaited_once()
    kwargs = module.dispatch_override.await_args.kwargs
    assert kwargs["mode_override"] == StorageMode.Discharge
    assert kwargs["schedule"] is schedule
    assert kwargs["automation_enabled"] is False
    # The lightweight path must not trigger a full DAG refresh...
    coord.async_request_refresh.assert_not_awaited()
    # ...but must push fresh state to the panel.
    coord.async_update_listeners.assert_called_once()


# ---------------------------------------------------------------------------
# Accounting isolation — a bookkeeping failure must never abort the cycle or
# block the inverter dispatch (_guarded + best-effort _persist_secondary_outputs)
# ---------------------------------------------------------------------------

def test_guarded_swallows_exception():
    """A raising body inside _guarded does not propagate out of the with-block."""
    coord, _ = _make_coordinator()
    with coord._guarded("boom"):
        raise ValueError("simulated corrupt record")
    # Reaching this line means the exception was contained.


def test_guarded_passes_through_success():
    """_guarded does not interfere with a normally-completing body."""
    coord, _ = _make_coordinator()
    ran = []
    with coord._guarded("ok"):
        ran.append(1)
    assert ran == [1]


async def test_persist_secondary_outputs_isolates_block_failure():
    """A failing persistence block is contained; later blocks still run."""
    from unittest.mock import AsyncMock

    from custom_components.sun_sale.contract.models import (
        MonthlyBillResult,
        Schedule,
    )

    coord, _ = _make_coordinator()
    # Sell-average save blows up (e.g. disk error); the monthly-bill save
    # that follows must still be attempted — each block is guarded on its own.
    sell_store = MagicMock()
    sell_store.save = AsyncMock(side_effect=RuntimeError("disk full"))
    bill_store = MagicMock()
    bill_store.save = AsyncMock()
    coord._sell_average_store = sell_store
    coord._monthly_bill_store = bill_store

    schedule = MagicMock()
    bill = MagicMock()
    secondary = {Schedule: schedule, MonthlyBillResult: bill}

    # Must not raise despite the sell-average save failing.
    await coord._persist_secondary_outputs(primary={}, secondary=secondary, now=BASE)

    sell_store.save.assert_awaited_once()
    bill_store.save.assert_awaited_once()


async def test_dispatch_inverter_mode_noop_without_control_module():
    """Dispatch is a quiet no-op before the control module is built."""
    coord, _ = _make_coordinator()
    coord._control_module = None
    await coord._dispatch_inverter_mode(primary={}, secondary={}, now=BASE)  # must not raise


# ---------------------------------------------------------------------------
# _build_live_flow_sources — per-leg entity / scale / sign specs for the panel
# ---------------------------------------------------------------------------

def _coord_for_flow_sources(platform, ids, pv="", ac_port="", backup="", units=None):
    """Build a coordinator with the flow-source attrs + a unit-returning hass."""
    coord, hass = _make_coordinator()
    coord._inverter_platform = platform
    coord._telemetry_codec = (
        SolisCodec() if platform == InverterPlatform.SOLIS else GenericCodec()
    )
    coord._inverter_entity_ids = ids
    coord._pv_power_entity_id = pv
    coord._ac_port_power_entity_id = ac_port
    coord._backup_power_entity_id = backup
    unit_map = units or {}
    hass.states.get.side_effect = (
        lambda eid: _state({"unit_of_measurement": unit_map[eid]}) if eid in unit_map else None
    )
    return coord


def test_live_flow_sources_solis_signed_roles():
    """Solis prefers signed battery/grid roles; net sensors flip vs as-is."""
    coord = _coord_for_flow_sources(
        InverterPlatform.SOLIS,
        ids={"battery_power_signed": "sensor.bp", "grid_power": "sensor.gp"},
        pv="sensor.pv", ac_port="sensor.acp", backup="sensor.bk",
        units={
            "sensor.bp": "W", "sensor.gp": "kW", "sensor.pv": "W",
            "sensor.acp": "W", "sensor.bk": "W",
        },
    )
    src = coord._build_live_flow_sources()
    # Solis battery net sensor is discharge-positive → flipped to +charging.
    assert src["battery"] == {"entity_id": "sensor.bp", "scale": 0.001, "sign": -1}
    # Grid net already matches +import → no flip; unit kW → scale 1.0.
    assert src["grid"] == {"entity_id": "sensor.gp", "scale": 1.0, "sign": 1}
    # Source-only legs carry a clamp_min of 0; ac_port stays signed.
    assert src["solar"] == {"entity_id": "sensor.pv", "scale": 0.001, "sign": 1, "clamp_min": 0.0}
    assert src["ac_port"] == {"entity_id": "sensor.acp", "scale": 0.001, "sign": 1}
    assert src["backup"] == {"entity_id": "sensor.bk", "scale": 0.001, "sign": 1, "clamp_min": 0.0}


def test_live_flow_sources_solis_fallback_roles():
    """Without the net roles, Solis falls back to magnitude / ac-port with the right signs."""
    coord = _coord_for_flow_sources(
        InverterPlatform.SOLIS,
        ids={"battery_power": "sensor.bmag", "grid_power_fallback": "sensor.acgrid"},
        units={"sensor.bmag": "W", "sensor.acgrid": "W"},
    )
    src = coord._build_live_flow_sources()
    # Magnitude battery has no direction → read as-is (+1).
    assert src["battery"] == {"entity_id": "sensor.bmag", "scale": 0.001, "sign": 1}
    # ac-port grid fallback is inverter→grid positive → flipped on Solis.
    assert src["grid"] == {"entity_id": "sensor.acgrid", "scale": 0.001, "sign": -1}


def test_live_flow_sources_generic_platform_no_flip():
    """A non-Solis platform applies no sign flips to signed/fallback roles."""
    coord = _coord_for_flow_sources(
        InverterPlatform.GENERIC,
        ids={"battery_power_signed": "sensor.bp", "grid_power_fallback": "sensor.acgrid"},
        units={"sensor.bp": "kW", "sensor.acgrid": "kW"},
    )
    src = coord._build_live_flow_sources()
    assert src["battery"]["sign"] == 1
    assert src["grid"]["sign"] == 1


def test_live_flow_sources_solar_unit_rule():
    """Solar uses the PV translator's unit rule: only an exact 'W' is watts."""
    coord = _coord_for_flow_sources(
        InverterPlatform.SOLIS, ids={}, pv="sensor.pv", units={"sensor.pv": "kW"},
    )
    assert coord._build_live_flow_sources()["solar"]["scale"] == 1.0


def test_live_flow_sources_none_when_unmapped():
    """No mapped power entity → None, so the panel falls back to live_flows."""
    coord = _coord_for_flow_sources(InverterPlatform.SOLIS, ids={})
    assert coord._build_live_flow_sources() is None


# --- Wall-clock-aligned cycle tick ---


def test_no_free_running_update_interval():
    """The base class's phase-drifting interval timer is disabled."""
    coord, _ = _make_coordinator()
    assert coord.update_interval is None


def test_aligned_tick_minutes_hit_every_slot_boundary():
    """Every schedule-slot boundary is a tick minute, so no slot activates late."""
    minutes = SunSaleCoordinator._aligned_tick_minutes()
    assert set(range(0, 60, SCHEDULE_SLOT_MINUTES)) <= set(minutes)
    assert set(range(0, 60, UPDATE_INTERVAL_MINUTES)) <= set(minutes)
    assert minutes == sorted(set(minutes))
    assert all(0 <= m < 60 for m in minutes)


def test_start_aligned_tick_subscribes_on_the_utc_minute(monkeypatch):
    """The tick is registered against UTC wall-clock minutes at second 0."""
    captured = {}

    def _fake_track(hass, action, minute=None, second=None):
        captured.update(hass=hass, action=action, minute=minute, second=second)
        return lambda: None

    monkeypatch.setattr(coordinator_module, "async_track_utc_time_change", _fake_track)
    coord, hass = _make_coordinator()
    coord._start_aligned_tick()

    assert captured["hass"] is hass
    assert captured["action"] == coord._on_aligned_tick
    assert captured["second"] == 0
    assert captured["minute"] == SunSaleCoordinator._aligned_tick_minutes()
    assert coord._unsub_aligned_tick is not None


async def test_aligned_tick_refreshes_without_the_debouncer():
    """The tick refreshes immediately — a debounced request would re-add lag."""
    coord, _ = _make_coordinator()
    coord.async_refresh = AsyncMock()
    coord.async_request_refresh = AsyncMock()

    await coord._on_aligned_tick(BASE)

    coord.async_refresh.assert_awaited_once()
    coord.async_request_refresh.assert_not_awaited()


class _CycleProbe:
    """Stands in for the cycle's first step and records how many cycles overlap."""

    def __init__(self) -> None:
        self.running = 0
        self.peak = 0
        self.started = 0
        self.release = asyncio.Event()

    async def __call__(self, *args, **kwargs):
        self.started += 1
        self.running += 1
        self.peak = max(self.peak, self.running)
        try:
            await self.release.wait()
        finally:
            self.running -= 1
        raise RuntimeError("probe cycle ends here")


def _coordinator_running_probe_cycles(monkeypatch):
    """Return a coordinator whose cycle blocks in the probe, and the probe."""
    coord, _ = _make_coordinator()
    coord._sun_sale_config = MagicMock()
    coord._capacity_estimator = MagicMock()
    coord._engine = MagicMock()
    probe = _CycleProbe()
    monkeypatch.setattr(coordinator_module, "run_translators", probe)
    return coord, probe


async def _let_tasks_run() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def test_two_refreshes_requested_together_never_run_cycles_at_the_same_time(monkeypatch):
    """A manual refresh during a running cycle waits for it instead of overlapping."""
    coord, probe = _coordinator_running_probe_cycles(monkeypatch)

    first = asyncio.create_task(coord._async_update_data())
    second = asyncio.create_task(coord._async_update_data())
    await _let_tasks_run()
    probe.release.set()
    await asyncio.gather(first, second, return_exceptions=True)

    assert probe.peak == 1
    assert probe.started == 2


async def test_aligned_tick_skipped_while_a_manual_refresh_is_running(monkeypatch):
    """A cycle that overran its interval is not stacked on by the next tick."""
    coord, probe = _coordinator_running_probe_cycles(monkeypatch)
    coord.async_refresh = AsyncMock()
    manual = asyncio.create_task(coord._async_update_data())
    await _let_tasks_run()

    await coord._on_aligned_tick(BASE)

    coord.async_refresh.assert_not_awaited()
    probe.release.set()
    await asyncio.gather(manual, return_exceptions=True)


async def test_a_cycle_that_fails_does_not_block_the_next_refresh(monkeypatch):
    """After a failed cycle the next one still runs."""
    coord, probe = _coordinator_running_probe_cycles(monkeypatch)
    probe.release.set()

    await asyncio.gather(coord._async_update_data(), return_exceptions=True)
    await asyncio.gather(coord._async_update_data(), return_exceptions=True)

    assert probe.started == 2


async def test_aligned_tick_runs_again_after_a_failed_cycle():
    """A raising refresh must not stop the following ticks."""
    coord, _ = _make_coordinator()
    coord.async_refresh = AsyncMock(side_effect=[RuntimeError("boom"), None])

    with pytest.raises(RuntimeError):
        await coord._on_aligned_tick(BASE)
    await coord._on_aligned_tick(BASE)

    assert coord.async_refresh.await_count == 2


async def test_shutdown_cancels_the_aligned_tick():
    """Unload stops the tick — the base class only knows its own timer."""
    coord, _ = _make_coordinator()
    cancelled = []
    coord._unsub_aligned_tick = lambda: cancelled.append(True)

    await coord.async_shutdown()

    assert cancelled == [True]
    assert coord._unsub_aligned_tick is None


# ---------------------------------------------------------------------------
# Home location resolution (drives solar-position geometry)
# ---------------------------------------------------------------------------


def _location_stub(latitude, longitude):
    """Return a minimal stand-in exposing hass.config.latitude/longitude."""
    stub = MagicMock()
    stub.hass.config.latitude = latitude
    stub.hass.config.longitude = longitude
    return stub


@pytest.mark.parametrize("lat,lon,expected", [
    (54.9110344, 23.9253644, (54.9110344, 23.9253644)),   # configured site
    (0.0, 23.9, (0.0, 23.9)),                             # genuine equatorial site
    (54.9, 0.0, (54.9, 0.0)),                             # genuine prime-meridian site
    (-33.87, 151.21, (-33.87, 151.21)),                   # southern hemisphere
    (0.0, 0.0, (None, None)),                             # HA's "never configured"
    (None, None, (None, None)),                           # attribute absent
    ("nonsense", 23.9, (None, None)),                     # unparseable
    (91.0, 23.9, (None, None)),                           # out of range
    (54.9, 181.0, (None, None)),                          # out of range
])
def test_resolve_home_location(lat, lon, expected):
    """Only (0, 0) counts as unset — a single zero component is a real place.

    Treating latitude 0 alone as "unknown" would silently disable clear-sky
    calibration for every equatorial install.
    """
    resolved = SunSaleCoordinator._resolve_home_location(_location_stub(lat, lon))
    assert resolved == expected


# ---------------------------------------------------------------------------
# Setup ordering — nothing is subscribed until every store has loaded
# ---------------------------------------------------------------------------

def _setup_ready_coordinator():
    """Build a coordinator whose entry holds a minimal generic-platform install."""
    from custom_components.sun_sale.contract import const as c

    hass = ha_surface.make_hass()
    hass.async_add_executor_job = AsyncMock()
    entry = ha_surface.make_config_entry()
    entry.entry_id = "e1"
    entry.options = {}
    entry.data = {
        c.CONF_BATTERY_NOMINAL_CAPACITY: 10,
        c.CONF_BATTERY_PURCHASE_PRICE: 5000,
        c.CONF_BATTERY_RATED_CYCLE_LIFE: 6000,
        c.CONF_BATTERY_MAX_CHARGE_POWER: 5,
        c.CONF_BATTERY_MAX_DISCHARGE_POWER: 5,
        c.CONF_BATTERY_MIN_SOC: 10,
        c.CONF_BATTERY_MAX_SOC: 100,
        c.CONF_BATTERY_ROUND_TRIP_EFFICIENCY: 90,
        c.CONF_INVERTER_PLATFORM: "generic",
        c.CONF_INVERTER_ENTITY_BATTERY_SOC: "sensor.soc",
        c.CONF_INVERTER_ENTITY_BATTERY_POWER: "sensor.battery_power",
        c.CONF_INVERTER_ENTITY_GRID_POWER: "sensor.grid_power",
        c.CONF_INVERTER_ENTITY_CHARGE_CONTROL: "switch.charge",
    }
    return SunSaleCoordinator(hass, entry)


async def test_setup_failing_on_a_store_load_leaves_no_listener_or_tick(monkeypatch):
    """A store that cannot load must not leave state-change or tick subscriptions live."""
    coord = _setup_ready_coordinator()
    monkeypatch.setattr(coordinator_module, "remove_stores", AsyncMock())
    monkeypatch.setattr(
        coordinator_module.PersistentStore, "load",
        AsyncMock(side_effect=RuntimeError("store unreadable")),
    )
    track_state = MagicMock()
    track_tick = MagicMock()
    monkeypatch.setattr(coordinator_module, "async_track_state_change_event", track_state)
    monkeypatch.setattr(coordinator_module, "async_track_utc_time_change", track_tick)

    with pytest.raises(RuntimeError):
        await coord.async_setup()

    track_state.assert_not_called()
    track_tick.assert_not_called()


async def test_setup_arms_the_tick_once_every_store_has_loaded(monkeypatch):
    """A complete setup arms the aligned tick, and shutdown releases it."""
    coord = _setup_ready_coordinator()
    monkeypatch.setattr(coordinator_module, "remove_stores", AsyncMock())
    monkeypatch.setattr(coordinator_module.PersistentStore, "load", AsyncMock(return_value=None))
    unsubscribe = MagicMock()
    track_tick = MagicMock(return_value=unsubscribe)
    monkeypatch.setattr(coordinator_module, "async_track_utc_time_change", track_tick)
    monkeypatch.setattr(coordinator_module, "async_track_state_change_event", MagicMock())

    await coord.async_setup()
    track_tick.assert_called_once()

    await coord.async_shutdown()
    unsubscribe.assert_called_once()


# ---------------------------------------------------------------------------
# Grid status — follows the driver's entity, or the user's binary sensor
# ---------------------------------------------------------------------------

class _GridDriver:
    """A driver double that answers the grid-status pair from a script."""

    def __init__(self, entity_id: str | tuple[str, ...] | None, value: bool | None) -> None:
        if entity_id is None:
            entity_id = ()
        self.entity_ids = (entity_id,) if isinstance(entity_id, str) else entity_id
        self.value = value

    def grid_status_entities(self) -> tuple[str, ...]:
        return self.entity_ids

    def grid_available(self) -> bool | None:
        return self.value


class _Tracker:
    """Records state-change subscriptions made through the coordinator module."""

    def __init__(self, monkeypatch) -> None:
        self.entity_ids: list[list[str]] = []
        self.callbacks: list = []
        self.unsubscribed = 0
        monkeypatch.setattr(coordinator_module, "async_track_state_change_event", self._track)

    def _track(self, _hass, entity_ids, callback):
        self.entity_ids.append(list(entity_ids))
        self.callbacks.append(callback)

        def unsubscribe() -> None:
            self.unsubscribed += 1

        return unsubscribe


def _grid_coordinator(monkeypatch, driver: _GridDriver, picked: str = ""):
    coord, hass = _make_coordinator()
    coord._inverter_driver = driver
    coord._grid_status_picked_entity_id = picked
    coord.async_update_listeners = MagicMock()
    return coord, hass, _Tracker(monkeypatch)


def test_grid_status_change_updates_grid_available_and_notifies_once(monkeypatch):
    driver = _GridDriver("sensor.solis_grid_fault_status_bits", True)
    coord, _, track = _grid_coordinator(monkeypatch, driver)
    coord._subscribe_grid_status()
    assert coord.grid_available is True
    coord.async_update_listeners.assert_not_called()

    driver.value = False
    track.callbacks[0](MagicMock())

    assert coord.grid_available is False
    coord.async_update_listeners.assert_called_once()


def test_grid_status_event_with_an_unchanged_value_does_not_notify(monkeypatch):
    driver = _GridDriver("sensor.solis_grid_fault_status_bits", True)
    coord, _, track = _grid_coordinator(monkeypatch, driver)
    coord._subscribe_grid_status()

    track.callbacks[0](MagicMock())
    track.callbacks[0](MagicMock())

    assert coord.grid_available is True
    coord.async_update_listeners.assert_not_called()


def test_grid_status_going_unreadable_reads_unknown_not_down(monkeypatch):
    driver = _GridDriver("sensor.solis_grid_fault_status_bits", True)
    coord, _, track = _grid_coordinator(monkeypatch, driver)
    coord._subscribe_grid_status()

    driver.value = None
    track.callbacks[0](MagicMock())

    assert coord.grid_available is None
    coord.async_update_listeners.assert_called_once()


def test_grid_status_subscribes_to_the_drivers_entity(monkeypatch):
    driver = _GridDriver("sensor.solis_grid_fault_status_bits", None)
    coord, _, track = _grid_coordinator(monkeypatch, driver)
    coord._subscribe_grid_status()
    assert track.entity_ids == [["sensor.solis_grid_fault_status_bits"]]


def test_grid_status_subscribes_to_every_source_the_driver_names(monkeypatch):
    # SolaX: a change of the run_mode fallback must be seen as soon as one of grid_status.
    driver = _GridDriver(("sensor.solax_grid_status", "sensor.solax_run_mode"), True)
    coord, _, track = _grid_coordinator(monkeypatch, driver)
    coord._subscribe_grid_status()
    assert track.entity_ids == [["sensor.solax_grid_status", "sensor.solax_run_mode"]]

    driver.value = False
    track.callbacks[0](MagicMock())
    assert coord.grid_available is False


def test_no_grid_status_entity_means_no_subscription_and_unknown(monkeypatch):
    coord, _, track = _grid_coordinator(monkeypatch, _GridDriver(None, None))
    coord._subscribe_grid_status()
    assert track.entity_ids == []
    assert coord.grid_available is None
    assert coord._unsub_grid_status is None


async def test_shutdown_unsubscribes_the_grid_status_listener(monkeypatch):
    driver = _GridDriver("sensor.solis_grid_fault_status_bits", True)
    coord, _, track = _grid_coordinator(monkeypatch, driver)
    coord._subscribe_grid_status()

    await coord.async_shutdown()

    assert track.unsubscribed == 1
    assert coord._unsub_grid_status is None


async def test_grid_status_event_after_shutdown_is_ignored(monkeypatch):
    driver = _GridDriver("sensor.solis_grid_fault_status_bits", True)
    coord, _, track = _grid_coordinator(monkeypatch, driver)
    coord._subscribe_grid_status()
    await coord.async_shutdown()

    driver.value = False
    track.callbacks[0](MagicMock())

    assert coord.grid_available is True
    coord.async_update_listeners.assert_not_called()


def test_a_driver_that_raises_reads_as_unknown_grid_status(monkeypatch):
    class _Raising(_GridDriver):
        def grid_available(self):
            raise RuntimeError("entity registry gone")

    coord, _, track = _grid_coordinator(monkeypatch, _Raising("sensor.x", None))
    coord._subscribe_grid_status()
    assert coord.grid_available is None


def _hass_states(hass, states: dict[str, str]) -> None:
    hass.states.get.side_effect = lambda eid: _state_of(states[eid]) if eid in states else None


def _state_of(value: str) -> MagicMock:
    s = MagicMock()
    s.state = value
    return s


@pytest.mark.parametrize(("picked_state", "expected"), [
    ("on", True), ("off", False), ("unavailable", None), ("unknown", None),
])
def test_the_picked_grid_sensor_wins_over_the_drivers_signal(monkeypatch, picked_state, expected):
    # The driver would say "present"; the picked sensor decides regardless.
    driver = _GridDriver("sensor.solis_grid_fault_status_bits", True)
    coord, hass, track = _grid_coordinator(monkeypatch, driver, picked="binary_sensor.grid_ok")
    _hass_states(hass, {"binary_sensor.grid_ok": picked_state})

    coord._subscribe_grid_status()

    assert coord.grid_available is expected
    assert track.entity_ids == [["binary_sensor.grid_ok"]]


def test_the_picked_grid_sensor_is_subscribed_even_when_the_driver_has_no_signal(monkeypatch):
    coord, hass, track = _grid_coordinator(
        monkeypatch, _GridDriver(None, None), picked="binary_sensor.grid_ok",
    )
    _hass_states(hass, {"binary_sensor.grid_ok": "off"})

    coord._subscribe_grid_status()
    assert coord.grid_available is False
    _hass_states(hass, {"binary_sensor.grid_ok": "on"})
    track.callbacks[0](MagicMock())

    assert coord.grid_available is True
    coord.async_update_listeners.assert_called_once()


def test_with_no_picked_sensor_the_drivers_signal_applies(monkeypatch):
    driver = _GridDriver("sensor.solis_grid_fault_status_bits", False)
    coord, _, _ = _grid_coordinator(monkeypatch, driver, picked="")
    coord._subscribe_grid_status()
    assert coord.grid_available is False


def test_grid_status_entity_ids_name_the_pick_alone_before_the_drivers_entities(monkeypatch):
    driver = _GridDriver("sensor.solis_grid_fault_status_bits", True)
    coord, _, _ = _grid_coordinator(monkeypatch, driver, picked="binary_sensor.grid_ok")
    assert coord.grid_status_entity_ids == ("binary_sensor.grid_ok",)
    coord._grid_status_picked_entity_id = ""
    assert coord.grid_status_entity_ids == ("sensor.solis_grid_fault_status_bits",)


async def _run_cycle_with(coord, monkeypatch) -> None:
    """Run one cycle on a coordinator whose every other stage is a no-op."""
    async def translators(*_args, **_kwargs):
        return {}

    monkeypatch.setattr(coordinator_module, "run_translators", translators)
    coord._sun_sale_config = MagicMock()
    coord._capacity_estimator = MagicMock()
    coord._price_feed_watchdog = MagicMock(async_tick=AsyncMock())
    coord._cycle_steps = ()
    coord._engine = MagicMock(run=AsyncMock(return_value={}))
    coord._control_module = MagicMock(tick=AsyncMock())
    coord._dispatch_inverter_mode = AsyncMock()
    coord._persist_secondary_outputs = AsyncMock()
    coord._build_sensor_dict = lambda _primary, _secondary: {}
    await coord._async_update_data()


async def test_a_cycle_repairs_a_grid_status_event_that_never_arrived(monkeypatch):
    driver = _GridDriver("sensor.solis_grid_fault_status_bits", True)
    coord, _, _ = _grid_coordinator(monkeypatch, driver)
    coord._subscribe_grid_status()
    assert coord.grid_available is True

    driver.value = False  # the inverter integration's event was missed
    await _run_cycle_with(coord, monkeypatch)

    assert coord.grid_available is False


async def test_a_cycle_without_a_grid_status_entity_leaves_it_unknown(monkeypatch):
    coord, _, _ = _grid_coordinator(monkeypatch, _GridDriver(None, None))
    await _run_cycle_with(coord, monkeypatch)
    assert coord.grid_available is None


async def test_setup_failing_on_a_store_load_leaves_no_grid_status_listener(monkeypatch):
    from custom_components.sun_sale.contract import const as c

    coord = _setup_ready_coordinator()
    coord._entry.data = {**coord._entry.data, c.CONF_INVERTER_ENTITY_GRID_STATUS: "binary_sensor.grid_ok"}
    monkeypatch.setattr(coordinator_module, "remove_stores", AsyncMock())
    monkeypatch.setattr(
        coordinator_module.PersistentStore, "load",
        AsyncMock(side_effect=RuntimeError("store unreadable")),
    )
    track = _Tracker(monkeypatch)

    with pytest.raises(RuntimeError):
        await coord.async_setup()

    assert track.entity_ids == []


async def test_setup_follows_the_picked_grid_sensor_and_shutdown_releases_it(monkeypatch):
    from custom_components.sun_sale.contract import const as c

    coord = _setup_ready_coordinator()
    coord._entry.data = {**coord._entry.data, c.CONF_INVERTER_ENTITY_GRID_STATUS: "binary_sensor.grid_ok"}
    coord.hass.states.get.side_effect = lambda eid: _state_of("off") if eid == "binary_sensor.grid_ok" else None
    monkeypatch.setattr(coordinator_module, "remove_stores", AsyncMock())
    monkeypatch.setattr(coordinator_module.PersistentStore, "load", AsyncMock(return_value=None))
    monkeypatch.setattr(coordinator_module, "async_track_utc_time_change", MagicMock())
    track = _Tracker(monkeypatch)

    await coord.async_setup()

    assert ["binary_sensor.grid_ok"] in track.entity_ids
    assert coord.grid_available is False

    await coord.async_shutdown()
    assert track.unsubscribed >= 1
    assert coord._unsub_grid_status is None


async def test_setup_with_no_pick_and_no_driver_signal_follows_no_grid_entity(monkeypatch):
    coord = _setup_ready_coordinator()
    monkeypatch.setattr(coordinator_module, "remove_stores", AsyncMock())
    monkeypatch.setattr(coordinator_module.PersistentStore, "load", AsyncMock(return_value=None))
    monkeypatch.setattr(coordinator_module, "async_track_utc_time_change", MagicMock())
    _Tracker(monkeypatch)

    await coord.async_setup()

    assert coord._unsub_grid_status is None
    assert coord.grid_available is None


# ---------------------------------------------------------------------------
# energy_alert_status — the one assembler the price-level sensor and debug view read
# ---------------------------------------------------------------------------

_ALERT_NOW = datetime(2026, 11, 28, 12, 1, tzinfo=UTC)
_ALERT_BATTERY = BatteryConfig(
    nominal_capacity_kwh=100.0, purchase_price_eur=3000.0, rated_cycle_life=6000,
    max_charge_power_kw=5.0, max_discharge_power_kw=5.0, min_soc=0.1, max_soc=1.0,
    round_trip_efficiency=0.9,
)


def _alert_coordinator(*, grid: bool | None, learned_kwh: float = 46.0, soc: float = 0.6):
    """Return a coordinator holding a 1 kW flat base load and a battery at ``soc`` on ``learned_kwh``.

    The configured capacity is 100 kWh, so a verdict that used it would differ from the learned one.
    """
    coord, _ = _make_coordinator()
    coord._sun_sale_config = SunSaleConfig(
        tariff=MagicMock(spec=TariffConfig), battery=_ALERT_BATTERY,
        price_levels=PriceLevelConfig(excess_mark_soc=0.5, emergency_hours=24.0),
    )
    coord.grid_available = grid
    coord.data = {
        "battery_state": BatteryState(soc=soc, estimated_capacity_kwh=learned_kwh),
        "battery_status": BatteryStatus(
            total_capacity_kwh=100.0, max_charge_power_kw=5.0, max_discharge_power_kw=5.0,
            soc=soc, remaining_capacity_kwh=soc * 100.0,
        ),
        "base_load_profile": BaseLoadProfile(
            slots=tuple(BaseLoadSlot(hour=h, baseload_kw=1.0, sample_count=9, is_fallback=False) for h in range(24)),
            fallback_kw=1.0, overall_p10_kw=1.0, overall_median_kw=1.0, confidence=1.0,
            sample_count=216, distinct_days=9, computed_at=_ALERT_NOW,
        ),
    }
    return coord


def test_energy_alert_status_is_empty_before_setup_completes():
    coord, _ = _make_coordinator()
    assert coord.energy_alert_status(_ALERT_NOW) == EnergyAlertStatus()


def test_energy_alert_status_emergency_when_grid_down_and_learned_capacity_runs_short():
    # Learned 46 kWh x (0.6 - 0.1) = 23 h at 1 kW; the configured 100 kWh would read 50 h.
    status = _alert_coordinator(grid=False).energy_alert_status(_ALERT_NOW)
    assert status.alert is EnergyAlert.EMERGENCY
    assert status.runtime_minutes == pytest.approx(23 * 60, abs=1.0)


@pytest.mark.parametrize("grid", [True, None])
def test_energy_alert_status_no_emergency_unless_the_grid_is_reported_down(grid):
    assert _alert_coordinator(grid=grid).energy_alert_status(_ALERT_NOW).alert is None


def test_energy_alert_status_follows_the_live_grid_value_without_a_new_cycle():
    coord = _alert_coordinator(grid=True)
    assert coord.energy_alert_status(_ALERT_NOW).alert is None
    coord.grid_available = False
    assert coord.energy_alert_status(_ALERT_NOW).alert is EnergyAlert.EMERGENCY


def test_energy_alert_status_excess_reads_the_cycles_plan_and_prices():
    step = timedelta(minutes=15)
    start = _ALERT_NOW.replace(minute=0)
    coord = _alert_coordinator(grid=True, learned_kwh=46.0, soc=0.8)
    coord.data["pricing"] = PriceSeries(
        slots=(PriceSlot(start=start, end=start + step, buy_eur_kwh=0.1, sell_eur_kwh=0.0,
                         spot_eur_kwh=0.0, sources=("test",)),),
        resolution=step, computed_at=start,
    )
    coord.data["schedule"] = Schedule(
        slots=[ScheduleSlot(start=start, end=start + step, mode=StorageMode.SelfUse, power_kw=0.0,
                            expected_soc_after=1.0, expected_profit_eur=0.0, reason="t", spillover_kwh=1.5)],
        total_expected_profit_eur=0.0, degradation_cost_per_kwh=0.0, computed_at=start,
    )
    assert coord.energy_alert_status(_ALERT_NOW).alert is EnergyAlert.EXCESS


# ---------------------------------------------------------------------------
# reset_standby_override — Use Standby switched off releases a manual stand_by
# ---------------------------------------------------------------------------

async def test_reset_standby_override_releases_stand_by_and_dispatches_the_schedule_once():
    from unittest.mock import AsyncMock

    from custom_components.sun_sale.contract.models import StorageMode

    coord, _ = _make_coordinator()
    module = MagicMock()
    module.dispatch_override = AsyncMock()
    coord._control_module = module
    coord.mode_override = StorageMode.StandBy
    coord.data = {"schedule": _make_pipeline_data()["schedule"]}
    coord.async_update_listeners = MagicMock()

    await coord.reset_standby_override()

    assert coord.mode_override is None
    module.dispatch_override.assert_awaited_once()
    assert module.dispatch_override.await_args.kwargs["mode_override"] is None


async def test_reset_standby_override_leaves_every_other_override_alone():
    from unittest.mock import AsyncMock

    from custom_components.sun_sale.contract.models import StorageMode

    coord, _ = _make_coordinator()
    module = MagicMock()
    module.dispatch_override = AsyncMock()
    coord._control_module = module
    coord.mode_override = StorageMode.Discharge
    coord.async_update_listeners = MagicMock()

    await coord.reset_standby_override()

    assert coord.mode_override is StorageMode.Discharge
    module.dispatch_override.assert_not_awaited()
