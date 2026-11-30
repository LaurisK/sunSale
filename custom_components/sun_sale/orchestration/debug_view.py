"""HTTP diagnostic view for sunSale — exposes a JSON snapshot of all coordinator state."""
from __future__ import annotations

import dataclasses
from datetime import UTC, datetime
from typing import Any

from aiohttp import web
from homeassistant.components.http import HomeAssistantView

from ..contract.const import (
    CONF_NORDPOOL_ENTITY,
    CONF_SOLAR_FORECAST_DEVICE_IDS,
    CONF_SOLAR_FORECAST_ENTITIES,
    CONF_SOLAR_FORECAST_ENTITY,
    CONF_SOLAR_FORECAST_ENTITY_2,
    DEFAULT_EXPORT_LIMIT_W,
    DOMAIN,
)
from ..contract.models import EnergyAlertStatus, PriceLevel
from ..pipeline.price_level import price_level_status


class SunSaleDebugView(HomeAssistantView):
    """Auth-gated HTTP endpoint serving a JSON snapshot of every sunSale coordinator."""

    url = "/api/sun_sale/debug"
    name = "api:sun_sale:debug"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        """Handle GET /api/sun_sale/debug; return JSON snapshot of all coordinators.

        Two halves, because the snapshot is large (tens of thousands of samples)
        and building and encoding it takes about a second: the event loop only
        captures the live reads (:func:`_capture_entry`, anything that touches
        ``hass``, the driver or a coordinator method), and the executor builds
        and encodes the reply from those captured values
        (:func:`_build_reply_body`).

        Args:
            request: Incoming aiohttp request.

        Returns:
            JSON response containing a list of coordinator state dicts.
        """
        from homeassistant.loader import async_get_integration

        hass = request.app["hass"]
        integration = await async_get_integration(hass, DOMAIN)
        version = str(integration.version) if integration.version is not None else None
        now = datetime.now(UTC)
        captures = [
            _capture_entry(entry_id, coordinator, version, now)
            for entry_id, coordinator in hass.data.get(DOMAIN, {}).items()
        ]
        body = await hass.async_add_executor_job(_build_reply_body, captures)
        return web.Response(body=body, content_type="application/json")


@dataclasses.dataclass(frozen=True, slots=True)
class _EntryCapture:
    """Everything the debug reply needs from one coordinator, read on the event loop.

    The builder (:func:`_build_entry`) reads only these values, so it can run in
    an executor thread without touching ``hass``, the driver or the coordinator.
    ``data`` is a shallow copy of the cycle's data dict (its values are replaced
    wholesale each cycle, never edited in place); ``config`` and ``knobs`` are
    copies because the coordinator edits them in place.
    """

    entry_id: str
    version: str | None
    now: datetime
    data: dict
    yesterday_buckets: Any
    config: dict
    automation_enabled: bool
    control_path: Any
    export_guard: Any
    soc_floor_guard: Any
    mode_override: str | None
    time_zone: str
    holiday_country: Any
    round_trip_efficiency: Any
    price_source: Any
    currency: Any
    forecast_base_entities: list
    inverter_entity_ids: Any
    grid_import_power_entity_id: Any
    grid_export_power_entity_id: Any
    pv_power_entity_id: Any
    solar_energy_today_entity_id: Any
    ac_port_power_entity_id: Any
    backup_power_entity_id: Any
    grid_status_entity_ids: list
    grid_available: bool | None
    tariff_config: Any
    energy_alert: EnergyAlertStatus
    knobs: Any
    export_limit_w: float
    effective_caps: dict | None
    last_dispatched_action: Any
    last_dispatched_at: datetime | None


def _capture_entry(
    entry_id: str, coordinator: Any, version: str | None, now: datetime,
) -> _EntryCapture:
    """Read one coordinator's live state on the event loop; never builds the reply.

    Args:
        entry_id: Config entry id the coordinator belongs to.
        coordinator: SunSaleCoordinator instance.
        version: sunSale version from the manifest, or None when unknown.
        now: Capture time, also the evaluation time of the energy alert.

    Returns:
        The captured values for :func:`_build_entry`.
    """
    sun_sale_config = coordinator._sun_sale_config  # noqa: SLF001
    mode_override = coordinator.mode_override
    data = dict(coordinator.data or {})
    yesterday_store = getattr(coordinator, "_yesterday_store", None)
    return _EntryCapture(
        entry_id=entry_id,
        version=version,
        now=now,
        data=data,
        yesterday_buckets=yesterday_store.value if yesterday_store is not None else None,
        config=dict(coordinator._config),  # noqa: SLF001
        automation_enabled=coordinator.automation_enabled,
        control_path=getattr(coordinator, "control_path", None),
        export_guard=getattr(coordinator, "export_guard_status", None),
        soc_floor_guard=getattr(coordinator, "soc_floor_status", None),
        mode_override=mode_override.value if mode_override is not None else None,
        time_zone=str(getattr(sun_sale_config, "local_tz", UTC)),
        holiday_country=getattr(sun_sale_config, "holiday_country", None),
        round_trip_efficiency=getattr(coordinator.battery_config, "round_trip_efficiency", None),
        price_source=getattr(sun_sale_config, "price_source", "nordpool"),
        currency=getattr(sun_sale_config, "currency", "EUR"),
        forecast_base_entities=list(getattr(coordinator, "_forecast_base_entities", []) or []),
        inverter_entity_ids=getattr(coordinator, "_inverter_entity_ids", {}),
        grid_import_power_entity_id=getattr(coordinator, "_grid_import_power_entity_id", ""),
        grid_export_power_entity_id=getattr(coordinator, "_grid_export_power_entity_id", ""),
        pv_power_entity_id=getattr(coordinator, "_pv_power_entity_id", ""),
        solar_energy_today_entity_id=getattr(coordinator, "_solar_energy_today_entity_id", ""),
        ac_port_power_entity_id=getattr(coordinator, "_ac_port_power_entity_id", ""),
        backup_power_entity_id=getattr(coordinator, "_backup_power_entity_id", ""),
        grid_status_entity_ids=list(coordinator.grid_status_entity_ids),
        grid_available=coordinator.grid_available,
        tariff_config=coordinator.tariff_config,
        energy_alert=coordinator.energy_alert_status(now),
        knobs=dataclasses.replace(coordinator.knobs),
        export_limit_w=getattr(coordinator, "_export_limit_w", DEFAULT_EXPORT_LIMIT_W),
        effective_caps=_effective_caps_block(coordinator, data),
        last_dispatched_action=coordinator.last_dispatched_action,
        last_dispatched_at=coordinator.last_dispatched_at,
    )


def _build_reply_body(captures: list[_EntryCapture]) -> bytes:
    """Build every entry and JSON-encode the list; runs in an executor thread.

    Args:
        captures: One capture per coordinator, from :func:`_capture_entry`.

    Returns:
        The reply body as UTF-8 JSON bytes (HA's encoder, as ``HomeAssistantView.json`` uses).
    """
    from homeassistant.helpers.json import json_bytes

    return json_bytes([_build_entry(capture) for capture in captures])


def _serialize_consumption_daily_buckets(buckets: Any) -> dict | None:
    """Serialise a ConsumptionDailyBuckets primary into a JSON-safe dict.

    Args:
        buckets: ConsumptionDailyBuckets instance or None.

    Returns:
        Dict with record_count + per-record date / hourly arrays, or None.
    """
    if buckets is None:
        return None
    return {
        "record_count": len(buckets.records),
        "records": [
            {
                "local_date":         r.local_date.isoformat(),
                "finalised_at":       r.finalised_at.isoformat(),
                "hour_kwh":           [round(v, 4) for v in r.hour_kwh],
                "hour_load_kwh":      [round(v, 4) for v in r.hour_load_kwh],
                "hour_completeness":  [round(v, 3) for v in r.hour_completeness],
            }
            for r in buckets.records
        ],
    }


def _build_entry(capture: _EntryCapture) -> dict:
    """Serialise one coordinator's captured state into a JSON-safe dict.

    Args:
        capture: Values read on the event loop by :func:`_capture_entry`.

    Returns:
        The entry dict, ``version`` included.
    """
    data = capture.data

    schedule = data.get("schedule")
    battery_state = data.get("battery_state")
    pricing = data.get("pricing")
    forecast = data.get("forecast")
    calculation = data.get("calculation")
    baked_history = data.get("baked_observed_history")
    snapshot_history = data.get("counter_snapshot_history")
    observed_gen = data.get("observed_generation")
    forecast_err = data.get("forecast_error")
    base_load_prof = data.get("base_load_profile")
    batt_status = data.get("battery_status")
    batt_runtime = data.get("battery_runtime")
    profitability = data.get("profitability_score")
    price_level = data.get("price_level")
    price_forecast = data.get("price_forecast")
    monthly_bill = data.get("monthly_bill")
    grid_import_power_history = data.get("grid_import_power_history")
    grid_export_power_history = data.get("grid_export_power_history")
    pv_power_history = data.get("pv_power_history")
    derived_power_history = data.get("derived_power_history")
    buy_order = data.get("buy_order")
    observed_grid = data.get("observed_grid")
    observed_consumption = data.get("observed_consumption")
    observed_losses = data.get("observed_losses")
    yesterday_buckets = capture.yesterday_buckets
    cfg = capture.config
    return {
        "entry_id": capture.entry_id,
        "version": capture.version,
        "timestamp": capture.now.isoformat(),
        "automation_enabled": capture.automation_enabled,
        # Which write path the driver picked for the forced modes (Solis:
        # ``dispatch`` = Remote Dispatch block, ``rc`` = Remote-Control
        # registers). Chosen once at setup from what the install supports, so
        # without this a support question has no way to tell which control path
        # a capture came from.
        "control_path": capture.control_path,
        # Monitor-only battery-export guard + SoC-floor watch (see
        # docs/battery_export_guard.md). ``None`` on builds without them.
        "export_guard": capture.export_guard,
        "soc_floor_guard": capture.soc_floor_guard,
        "mode_override": capture.mode_override,
        "config": {
            # Local timezone (IANA name) used for all day-bucketing. Lets the
            # integration check mirror the coordinator's local-date logic for
            # the profitability peak cross-check.
            "time_zone": capture.time_zone,
            # Country whose public holidays form the profitability HOLIDAY class
            # (None → no holidays); the check mirrors today's class with it.
            "holiday_country": capture.holiday_country,
            # Battery round-trip efficiency — the check needs it to recompute
            # the schedule's terminal valuation.
            "round_trip_efficiency": capture.round_trip_efficiency,
            "nordpool_entity": cfg.get(CONF_NORDPOOL_ENTITY, ""),
            "price_source": capture.price_source,
            # Display-only currency code; the panel reads it for axis/tooltip
            # labels. Never affects the (currency-neutral) optimisation math.
            "currency": capture.currency,
            "solar_forecast_entity": cfg.get(CONF_SOLAR_FORECAST_ENTITY, ""),
            "solar_forecast_entity_2": cfg.get(CONF_SOLAR_FORECAST_ENTITY_2, ""),
            "solar_forecast_entities": list(cfg.get(CONF_SOLAR_FORECAST_ENTITIES) or []),
            # Device-based forecast selection: chosen forecast-integration
            # config-entry IDs and the base "today" sensors they resolved to.
            "solar_forecast_device_ids": cfg.get(CONF_SOLAR_FORECAST_DEVICE_IDS, []),
            "solar_forecast_base_entities": capture.forecast_base_entities,
            # Resolved entity-ID map that feeds InverterController. Useful to
            # confirm whether the Solis auto-detect path actually landed on the
            # expected entities (vs. falling through to a legacy manual mapping).
            "inverter_entity_ids": capture.inverter_entity_ids,
            "grid_import_power_entity_id": capture.grid_import_power_entity_id,
            "grid_export_power_entity_id": capture.grid_export_power_entity_id,
            "pv_power_entity_id": capture.pv_power_entity_id,
            "solar_energy_today_entity_id": capture.solar_energy_today_entity_id,
            "ac_port_power_entity_id": capture.ac_port_power_entity_id,
            "backup_power_entity_id": capture.backup_power_entity_id,
            # The entity ``inputs.grid_available`` is read from ("" when none).
            "grid_status_entity_ids": capture.grid_status_entity_ids,
        },
        "inputs": {
            "nordpool_prices": [
                {"start": p.start.isoformat(), "end": p.end.isoformat(), "price": p.price_eur_kwh}
                for p in data.get("prices", [])
            ],
            "battery": {
                "soc": battery_state.soc,
                "power_kw": data.get("battery_power_kw"),
                "estimated_capacity_kwh": data.get("estimated_capacity"),
                # Per-observation breakdown of the capacity learner — implied
                # capacity, accept/reject, and weight per stored sample — so the
                # estimate can be audited against the nominal capacity.
                "capacity_estimator": data.get("capacity_observations"),
            } if battery_state is not None else None,
            "grid_power_kw": data.get("grid_power_kw"),
            # Utility grid present (True), lost (False) or unknown (None) — the
            # driver's own status, or the user's grid-status sensor when set.
            "grid_available": capture.grid_available,
            "grid_import_power_history": {
                "sample_count": len(grid_import_power_history.samples),
                "samples": [
                    {"timestamp": s.timestamp.isoformat(), "power_kw": round(s.power_kw, 4)}
                    for s in grid_import_power_history.samples
                ],
            } if grid_import_power_history is not None else None,
            "grid_export_power_history": {
                "sample_count": len(grid_export_power_history.samples),
                "samples": [
                    {"timestamp": s.timestamp.isoformat(), "power_kw": round(s.power_kw, 4)}
                    for s in grid_export_power_history.samples
                ],
            } if grid_export_power_history is not None else None,
            "pv_power_history": {
                "sample_count": len(pv_power_history.samples),
                "samples": [
                    {"timestamp": s.timestamp.isoformat(), "power_w": round(s.power_w, 2)}
                    for s in pv_power_history.samples
                ],
            } if pv_power_history is not None else None,
            "derived_power_history": {
                "sample_count": len(derived_power_history.samples),
                "samples": [
                    {
                        "timestamp":         s.timestamp.isoformat(),
                        "ac_port_kw_signed": round(s.ac_port_kw_signed, 4),
                        "backup_kw":         round(s.backup_kw, 4),
                        "grid_net_kw_signed": round(s.grid_net_kw_signed, 4),
                        "solar_kw":          round(s.solar_kw, 4),
                        "battery_kw_signed": round(s.battery_kw_signed, 4),
                    }
                    for s in derived_power_history.samples
                ],
            } if derived_power_history is not None else None,
            # The stakeholder's order and how much of it is still to buy; the
            # check recomputes ``remaining_kwh`` from ``derived_power_history``.
            "buy_order": {
                "placed_kwh": round(buy_order.placed_kwh, 4),
                "placed_at": buy_order.placed_at.isoformat(),
                "deadline": buy_order.deadline.isoformat(),
                "remaining_kwh": round(buy_order.remaining_kwh, 4),
                "counted_until": buy_order.counted_until.isoformat(),
            } if buy_order is not None else None,
            "tariff_config": (
                dataclasses.asdict(capture.tariff_config)
                if capture.tariff_config is not None else None
            ),
            "yesterday_solar": {
                "date": yesterday_buckets.yesterday_date if yesterday_buckets else None,
                "entries": [
                    {
                        "start": e.start.isoformat(),
                        "end": e.end.isoformat(),
                        "kwh": e.expected_kwh,
                    }
                    for e in (yesterday_buckets.yesterday_solar if yesterday_buckets else ())
                ],
            },
            "counter_snapshot_history": {
                "record_count": len(snapshot_history.records),
                "records": [
                    {
                        "side_id":         r.side_id,
                        "captured_at":     r.captured_at.isoformat(),
                        "today_total_kwh": round(r.today_total_kwh, 4),
                    }
                    for r in snapshot_history.records
                ],
            } if snapshot_history is not None else None,
            "consumption_daily_buckets": _serialize_consumption_daily_buckets(
                data.get("consumption_daily_buckets"),
            ),
        },
        "pipeline": {
            "pricing": {
                "slot_count": len(pricing.slots),
                "resolution_s": int(pricing.resolution.total_seconds()),
                "computed_at": pricing.computed_at.isoformat(),
                "negative_sell_count": sum(
                    1 for s in pricing.priced_slots if s.sell_eur_kwh <= 0
                ),
                "priced_slot_count": len(pricing.priced_slots),
                "slots": [
                    {
                        "start": s.start.isoformat(),
                        "buy": round(s.buy_eur_kwh, 4),
                        "sell": round(s.sell_eur_kwh, 4),
                        "spot": round(s.spot_eur_kwh, 4),
                        "export": (
                            round(s.export_eur_kwh, 4)
                            if s.export_eur_kwh is not None else None
                        ),
                        "priced": s.priced,
                        "forecast": s.forecast,
                    }
                    for s in pricing.slots
                ],
            } if pricing is not None else None,
            "price_level": _price_level_block(price_level),
            "energy_alert": _energy_alert_block(capture.energy_alert),
            "forecast": {
                "slot_count": len(forecast.slots),
                **forecast.daily_totals_kwh(4),
                **(price_forecast.daily_price_stats(4) if price_forecast is not None else {}),
                "today_remaining_kwh": round(forecast.today_remaining_kwh, 4),
                "slots": [
                    {
                        "start": s.start.isoformat(),
                        "expected_kwh": round(s.expected_kwh, 4),
                    }
                    for s in forecast.slots
                ],
            } if forecast is not None else None,
            "price_forecast": {
                "computed_at": (
                    price_forecast.computed_at.isoformat()
                    if price_forecast.computed_at is not None else None
                ),
                "history_days": price_forecast.history_days,
                "shape_days": price_forecast.shape_days,
                "day_count": len(price_forecast.days),
                "days": [d.as_dict(4) for d in price_forecast.days],
            } if price_forecast is not None else None,
            "calculation": {
                "slot_count": len(calculation.slots),
                "computed_at": calculation.computed_at.isoformat(),
                "slots": [
                    {
                        "start": s.start.isoformat(),
                        "expected_solar_kwh": round(s.expected_solar_kwh, 4),
                    }
                    for s in calculation.slots
                ],
            } if calculation is not None else None,
            "degradation_cost_per_kwh": data.get("degradation_cost"),
            "observed_generation": {
                "slot_count": len(observed_gen.slots),
                "total_yesterday_kwh": round(observed_gen.total_yesterday_kwh, 4),
                "total_today_so_far_kwh": round(observed_gen.total_today_so_far_kwh, 4),
                "computed_at": observed_gen.computed_at.isoformat(),
                "slots": [
                    {
                        "start": s.start.isoformat(),
                        "end": s.end.isoformat(),
                        "generated_kwh": round(s.generated_kwh, 4),
                    }
                    for s in observed_gen.slots
                ],
            } if observed_gen is not None else None,
            "observed_grid": {
                "slot_count": len(observed_grid.slots),
                "total_yesterday_imported_kwh": round(observed_grid.total_yesterday_imported_kwh, 4),
                "total_yesterday_exported_kwh": round(observed_grid.total_yesterday_exported_kwh, 4),
                "total_today_imported_kwh": round(observed_grid.total_today_imported_kwh, 4),
                "total_today_exported_kwh": round(observed_grid.total_today_exported_kwh, 4),
                "computed_at": observed_grid.computed_at.isoformat(),
                "slots": [
                    {
                        "start": s.start.isoformat(),
                        "end": s.end.isoformat(),
                        "imported_kwh": round(s.imported_kwh, 4),
                        "exported_kwh": round(s.exported_kwh, 4),
                    }
                    for s in observed_grid.slots
                ],
            } if observed_grid is not None else None,
            "observed_consumption": {
                "slot_count": len(observed_consumption.slots),
                "total_yesterday_kwh": round(observed_consumption.total_yesterday_kwh, 4),
                "total_today_so_far_kwh": round(observed_consumption.total_today_so_far_kwh, 4),
                "computed_at": observed_consumption.computed_at.isoformat(),
                "slots": [
                    {
                        "start": s.start.isoformat(),
                        "end": s.end.isoformat(),
                        "consumed_kwh": round(s.consumed_kwh, 4),
                    }
                    for s in observed_consumption.slots
                ],
            } if observed_consumption is not None else None,
            "observed_losses": {
                "slot_count": len(observed_losses.slots),
                "total_yesterday_kwh": round(observed_losses.total_yesterday_kwh, 4),
                "total_today_so_far_kwh": round(observed_losses.total_today_so_far_kwh, 4),
                "computed_at": observed_losses.computed_at.isoformat(),
                "slots": [
                    {
                        "start": s.start.isoformat(),
                        "end": s.end.isoformat(),
                        "losses_kwh": round(s.losses_kwh, 4),
                    }
                    for s in observed_losses.slots
                ],
            } if observed_losses is not None else None,
            "baked_observed_history": {
                "record_count": len(baked_history.records),
                "records": [
                    {
                        "date":               r.date_str,
                        "side_id":            r.side_id,
                        "counter_total_used": round(r.counter_total_used, 4),
                        "source_kind":        r.source_kind,
                        "baked_sum":          round(r.baked_sum, 4),
                        "baked_at":           r.baked_at.isoformat(),
                        "slot_count":         len(r.baked_slots),
                        "slots": [
                            {
                                "start": s.start.isoformat(),
                                "end":   s.end.isoformat(),
                                "kwh":   round(s.kwh, 4),
                            }
                            for s in r.baked_slots
                        ],
                    }
                    for r in baked_history.records
                ],
            } if baked_history is not None else None,
            "forecast_error": {
                "slot_count": len(forecast_err.slots),
                "matched_slot_count": forecast_err.matched_slot_count,
                "total_forecast_kwh": round(forecast_err.total_forecast_kwh, 4),
                "total_observed_kwh": round(forecast_err.total_observed_kwh, 4),
                "censored_slot_count": sum(1 for s in forecast_err.slots if s.censored),
                "total_error_kwh": round(forecast_err.total_error_kwh, 4),
                "mean_absolute_error_kwh": round(forecast_err.mean_absolute_error_kwh, 4),
                "bias_kwh": round(forecast_err.bias_kwh, 4),
                "mean_absolute_percentage_error": (
                    round(forecast_err.mean_absolute_percentage_error, 4)
                    if forecast_err.mean_absolute_percentage_error is not None else None
                ),
                "computed_at": forecast_err.computed_at.isoformat(),
                "slots": [
                    {
                        "start": s.start.isoformat(),
                        "forecast_kwh": round(s.forecast_kwh, 4),
                        "observed_kwh": round(s.observed_kwh, 4),
                        "error_kwh": round(s.error_kwh, 4),
                        "relative_error": (
                            round(s.relative_error, 4) if s.relative_error is not None else None
                        ),
                        "censored": s.censored,
                    }
                    for s in forecast_err.slots
                ],
            } if forecast_err is not None else None,
            "base_load_profile": {
                "fallback_kw": round(base_load_prof.fallback_kw, 4),
                "overall_p10_kw": round(base_load_prof.overall_p10_kw, 4),
                "overall_median_kw": round(base_load_prof.overall_median_kw, 4),
                "confidence": (
                    round(base_load_prof.confidence, 4)
                    if base_load_prof.confidence is not None else None
                ),
                "sample_count": base_load_prof.sample_count,
                "distinct_days": base_load_prof.distinct_days,
                "computed_at": base_load_prof.computed_at.isoformat(),
                "slots": [
                    {
                        "hour": s.hour,
                        "baseload_kw": round(s.baseload_kw, 4),
                        "house_load_kw": (
                            round(s.house_load_kw, 4) if s.house_load_kw is not None else None
                        ),
                        "sample_count": s.sample_count,
                        "is_fallback": s.is_fallback,
                    }
                    for s in base_load_prof.slots
                ],
            } if base_load_prof is not None else None,
            "battery_status": {
                "total_capacity_kwh": round(batt_status.total_capacity_kwh, 4),
                "max_charge_power_kw": round(batt_status.max_charge_power_kw, 4),
                "max_discharge_power_kw": round(batt_status.max_discharge_power_kw, 4),
                "soc": round(batt_status.soc, 4),
                "remaining_capacity_kwh": round(batt_status.remaining_capacity_kwh, 4),
            } if batt_status is not None else None,
            "battery_runtime": {
                "remaining_kwh_usable": round(batt_runtime.remaining_kwh_usable, 4),
                "avg_drain_kw_next_hour": round(batt_runtime.avg_drain_kw_next_hour, 4),
                "runtime_minutes": (
                    round(batt_runtime.runtime_minutes, 1)
                    if batt_runtime.runtime_minutes is not None else None
                ),
                "until": batt_runtime.until.isoformat() if batt_runtime.until is not None else None,
                "horizon_hours": batt_runtime.horizon_hours,
                "computed_at": batt_runtime.computed_at.isoformat(),
            } if batt_runtime is not None else None,
            "profitability_score": {
                "score": (
                    round(profitability.score, 4)
                    if profitability.score is not None else None
                ),
                "today_peak_eur_kwh": round(profitability.today_peak_eur_kwh, 4),
                "today_class": profitability.today_class.value,
                "class_medians": {
                    k.value: round(v, 4)
                    for k, v in profitability.class_medians.items()
                },
                "window_days": profitability.window_days,
                "computed_at": profitability.computed_at.isoformat(),
            } if profitability is not None else None,
            "monthly_bill": {
                "slot_count": len(monthly_bill.slots),
                "carry_eur": round(monthly_bill.carry_eur, 4),
                "yday_to_now_eur": round(monthly_bill.yday_to_now_eur, 4),
                "total_month_eur": round(monthly_bill.total_month_eur, 4),
                "today_cost_eur": round(monthly_bill.today_cost_eur, 4),
                "yesterday_cost_eur": round(monthly_bill.yesterday_cost_eur, 4),
                "month_str": monthly_bill.month_str,
                "previous_month_str": monthly_bill.previous_month_str,
                "previous_month_eur": round(monthly_bill.previous_month_eur, 4),
                "finalized_days": {
                    ds: round(cost, 6)
                    for ds, cost in monthly_bill.updated_state.finalized_days
                },
                "computed_at": monthly_bill.computed_at.isoformat(),
                "slots": [
                    {
                        "start": s.start.isoformat(),
                        "end": s.end.isoformat(),
                        "imported_kwh": round(s.imported_kwh, 4),
                        "exported_kwh": round(s.exported_kwh, 4),
                        "buy_eur_kwh": round(s.buy_eur_kwh, 4),
                        "sell_eur_kwh": round(s.sell_eur_kwh, 4),
                        "net_cost_eur": round(s.net_cost_eur, 6),
                    }
                    for s in monthly_bill.slots
                ],
            } if monthly_bill is not None else None,
            "schedule_policy": {
                "use_standby":             bool(capture.knobs.use_standby),
                "allow_grid_charging":     bool(capture.knobs.allow_grid_charging),
                "allow_feed_in":           bool(capture.knobs.allow_feed_in),
                "allow_discharge_to_grid": bool(capture.knobs.allow_discharge_to_grid),
                "load_reserve_enabled":    bool(capture.knobs.load_reserve_enabled),
                "load_reserve_days":       int(capture.knobs.load_reserve_days),
                "buy_order_hours":         round(float(capture.knobs.buy_order_hours), 2),
                "discharge_gate_enabled":  bool(capture.knobs.discharge_gate_enabled),
                "overfill_boost_pct":      round(float(capture.knobs.overfill_boost_pct), 2),
                "feed_in_floor_enabled":   bool(capture.knobs.feed_in_floor_enabled),
                "precharge_enabled":       bool(capture.knobs.precharge_enabled),
                "precharge_days":          int(capture.knobs.precharge_days),
                "precharge_target_soc_pct": round(float(capture.knobs.precharge_target_soc_pct), 2),
                "precharge_haircut_pct":   round(float(capture.knobs.precharge_haircut_pct), 2),
                "mode_change_penalty_eur_per_kwh": round(
                    float(capture.knobs.mode_change_penalty_eur_per_kwh), 6,
                ),
                "profitability_tilt_alpha": round(
                    float(capture.knobs.profitability_tilt_alpha), 4,
                ),
                "terminal_value_discount": round(
                    float(capture.knobs.terminal_value_discount), 4,
                ),
                "max_discharge_to_grid_kw": capture.knobs.max_discharge_to_grid_kw,
                "export_limit_kw": (
                    capture.export_limit_w / 1000.0
                ),
                # The caps above are as *configured*; these are what the DP
                # actually received after the driver's live capability reduced
                # them. A gap between the two is a hardware shortfall, not a
                # config error — see docs/capability_seam.md.
                "effective": capture.effective_caps,
            },
        },
        "outputs": {
            "schedule": {
                "slots": [
                    {
                        "start": s.start.isoformat(),
                        "end": s.end.isoformat(),
                        "mode": s.mode.value,
                        "power_kw": s.power_kw,
                        "expected_soc_after": round(s.expected_soc_after, 4),
                        "expected_profit_eur": s.expected_profit_eur,
                        "spillover_kwh": round(s.spillover_kwh, 4),
                        "stage": s.stage,
                        "reason": s.reason,
                    }
                    for s in schedule.slots
                ],
                "total_expected_profit_eur": schedule.total_expected_profit_eur,
                "computed_at": schedule.computed_at.isoformat(),
                "terminal": {
                    "reserve_kwh": round(schedule.terminal.reserve_kwh, 4),
                    "reserve_eur_kwh": round(schedule.terminal.reserve_eur_kwh, 6),
                    "flat_eur_kwh": round(schedule.terminal.flat_eur_kwh, 6),
                    "precharge_kwh": round(schedule.terminal.precharge_kwh, 4),
                    "precharge_eur_kwh": round(schedule.terminal.precharge_eur_kwh, 6),
                } if schedule.terminal is not None else None,
                "gate": {
                    "active": schedule.gate.active,
                    "average_eur_kwh": (
                        round(schedule.gate.average.value_eur_kwh, 6)
                        if schedule.gate.average is not None else None
                    ),
                    "average_day": (
                        schedule.gate.average.day.isoformat()
                        if schedule.gate.average is not None else None
                    ),
                    "round_trip_gain_eur": round(schedule.gate.round_trip_gain_eur, 4),
                    "overfill_gain_eur": round(schedule.gate.overfill_gain_eur, 4),
                } if schedule.gate is not None else None,
                "precharge": {
                    "active": schedule.precharge.active,
                    "target_soc": round(schedule.precharge.target_soc, 4),
                    "peak_soc": (
                        round(schedule.precharge.peak_soc, 4)
                        if schedule.precharge.peak_soc is not None else None
                    ),
                    "shortfall_kwh": round(schedule.precharge.shortfall_kwh, 4),
                    "average_eur_kwh": (
                        round(schedule.precharge.average.value_eur_kwh, 6)
                        if schedule.precharge.average is not None else None
                    ),
                    "average_day": (
                        schedule.precharge.average.day.isoformat()
                        if schedule.precharge.average is not None else None
                    ),
                } if schedule.precharge is not None else None,
                "house_reserve": {
                    "active": schedule.house_reserve.active,
                    "reserve_kwh": round(schedule.house_reserve.reserve_kwh, 4),
                    "house_kwh": round(schedule.house_reserve.house_kwh, 4),
                    "saving_ratio": round(schedule.house_reserve.saving_ratio, 4),
                    "value_eur_kwh": round(schedule.house_reserve.value_eur_kwh, 6),
                    "end_kwh_before": (
                        round(schedule.house_reserve.end_kwh_before, 4)
                        if schedule.house_reserve.end_kwh_before is not None else None
                    ),
                    "remainder_kwh": round(schedule.house_reserve.remainder_kwh, 4),
                } if schedule.house_reserve is not None else None,
                "buy_order": {
                    "active": schedule.buy_order.active,
                    "remaining_kwh": round(schedule.buy_order.remaining_kwh, 4),
                    "deadline": schedule.buy_order.deadline.isoformat(),
                    "boundary": (
                        schedule.buy_order.boundary.isoformat()
                        if schedule.buy_order.boundary is not None else None
                    ),
                    "price_eur_kwh": round(schedule.buy_order.price_eur_kwh, 6),
                    "planned_kwh": round(schedule.buy_order.planned_kwh, 4),
                } if schedule.buy_order is not None else None,
                "feed_in_floor": {
                    "active": schedule.feed_in_floor.active,
                    "overfill": schedule.feed_in_floor.overfill,
                    "floor_eur_kwh": (
                        round(schedule.feed_in_floor.floor_eur_kwh, 6)
                        if schedule.feed_in_floor.floor_eur_kwh is not None else None
                    ),
                } if schedule.feed_in_floor is not None else None,
            } if schedule is not None else None,
            "inverter_mode": _inverter_mode_block(data, capture.automation_enabled),
        },
        "last_dispatched_action": capture.last_dispatched_action,
        "last_dispatched_at": (
            capture.last_dispatched_at.isoformat()
            if capture.last_dispatched_at is not None else None
        ),
    }


def _price_level_block(series: Any) -> dict | None:
    """Serialise the PriceLevelSeries: config, per-day thresholds, per-slot levels.

    ``current`` is the same status dict the HA entities publish, so a check can
    confirm the entities and the series agree.

    Args:
        series: The coordinator's ``PriceLevelSeries`` (or None without prices).

    Returns:
        JSON-safe dict, or None when there is no series.
    """
    if series is None:
        return None
    cfg = series.config
    counts = {level.value: 0 for level in PriceLevel}
    for s in series.slots:
        counts[s.level.value] += 1
    return {
        "config": {
            "cheap_share": cfg.cheap_share,
            "expensive_share": cfg.expensive_share,
            "cheap_below": cfg.cheap_below,
            "expensive_above": cfg.expensive_above,
            "excess_mark_soc": cfg.excess_mark_soc,
            "emergency_hours": cfg.emergency_hours,
        },
        "computed_at": series.computed_at.isoformat(),
        "current": price_level_status(series, datetime.now(UTC)),
        "counts": counts,
        "days": [
            {
                "date": d.date.isoformat(),
                "slot_count": d.slot_count,
                "cheap_threshold": d.cheap_threshold,
                "expensive_threshold": d.expensive_threshold,
            }
            for d in series.days
        ],
        "slots": [
            {
                "start": s.start.isoformat(),
                "day": s.day.isoformat(),
                "buy": s.buy_eur_kwh,
                "level": s.level.value,
                "rank": round(s.rank, 4),
            }
            for s in series.slots
        ],
    }


def _energy_alert_block(status: EnergyAlertStatus) -> dict:
    """Serialise the excess / emergency verdict the price-level sensor publishes.

    It sits beside ``price_level`` rather than inside it because the verdict
    exists without prices (emergency needs none). ``state`` is what the sensor
    shows when an alert holds, else None (the price class shows).

    Args:
        status: ``coordinator.energy_alert_status(now)``.

    Returns:
        JSON-safe dict carrying the state, the minimum SoC (exposed nowhere
        else), the emergency limit and walk horizon, the excess trigger and the
        runtime the emergency rested on.
    """
    excess = status.excess
    return {
        "state": status.alert.value if status.alert is not None else None,
        "computed_at": status.computed_at.isoformat() if status.computed_at is not None else None,
        "min_soc": status.min_soc,
        "excess": {
            "active": excess is not None,
            "reason": excess.reason.value if excess is not None else None,
            "slot_start": excess.slot_start.isoformat() if excess is not None else None,
            "start_soc": round(excess.start_soc, 4) if excess is not None else None,
        },
        "emergency": {
            "grid_available": status.grid_available,
            "limit_hours": status.emergency_limit_hours,
            "horizon_hours": status.horizon_hours,
            "remaining_kwh_usable": (
                round(status.remaining_kwh_usable, 4) if status.remaining_kwh_usable is not None else None
            ),
            "runtime_minutes": (
                round(status.runtime_minutes, 1) if status.runtime_minutes is not None else None
            ),
        },
    }


def _effective_caps_block(coordinator: Any, data: dict) -> dict | None:
    """Build the ``schedule_policy.effective`` capability sub-block.

    Exposes the driver's live per-leg ceilings (read now) alongside the caps the
    DP was actually handed. The battery legs come from the cycle's own
    ``SchedulePolicy`` (``data["schedule_policy"]``), not from a fresh capability
    read, so the integration check compares what the plan used against what the
    battery reports now and an operator can see which leg is binding.

    Args:
        coordinator: SunSaleCoordinator instance.
        data: The cycle's data dict, captured on the event loop.

    Returns:
        The capability dict, or ``None`` when no driver is set up yet or its
        capability could not be resolved.
    """
    capability = coordinator._current_capability()
    if capability is None:
        return None
    knobs = coordinator.read_schedule_knobs()
    config = getattr(coordinator, "_sun_sale_config", None)
    cycle_policy = data.get("schedule_policy")
    schedule = data.get("schedule")
    entity_ids = getattr(coordinator, "_inverter_entity_ids", None) or {}
    return {
        "max_battery_charge_kw":  capability.max_battery_charge_kw,
        "max_battery_discharge_kw": capability.max_battery_discharge_kw,
        "max_export_kw":          capability.max_export_kw,
        "max_grid_discharge_kw":  capability.max_grid_discharge_kw,
        # The battery's live acceptance (BMS current limitation x nominal
        # voltage), planner-only; None where the platform does not expose it.
        "battery_charge_limit_kw":    capability.battery_charge_limit_kw,
        "battery_discharge_limit_kw": capability.battery_discharge_limit_kw,
        "battery_charge_limit_entity": entity_ids.get("battery_charge_limit_bms") or None,
        "battery_discharge_limit_entity": (
            entity_ids.get("battery_discharge_limit_bms") or None
        ),
        "battery_nominal_voltage_v": _as_float(
            getattr(coordinator.battery_config, "nominal_voltage_v", None),
        ),
        "resolved_at":            capability.resolved_at.isoformat(),
        "degraded":               list(capability.degraded),
        # What the DP received, i.e. post-reduction.
        "planned_max_discharge_to_grid_kw": knobs.max_discharge_to_grid_kw,
        "planned_export_limit_kw":          knobs.export_limit_kw,
        # What the DP received for StandBy, beside the use_standby switch:
        # whether the driver can power the inverter off, and the home location
        # the night gate (sun below the horizon) is computed at (None: no StandBy).
        "power_off_available":              knobs.power_off_available,
        "min_soc":                          _as_float(
            getattr(coordinator.battery_config, "min_soc", None),
        ),
        "latitude":                         _as_float(getattr(config, "latitude", None)),
        "longitude":                        _as_float(getattr(config, "longitude", None)),
        # What the schedule node planned with this cycle: the policy's battery
        # legs (hardware ceiling x the BMS limit read at plan time) reduced
        # against BatteryConfig, as ScheduleNode does. None before the first
        # plan, or when the cycle had no policy.
        "planned_at": (
            schedule.computed_at.isoformat() if schedule is not None else None
        ),
        "planned_max_battery_charge_kw": (
            _reduced(
                getattr(coordinator.battery_config, "max_charge_power_kw", None),
                cycle_policy.max_battery_charge_kw,
            ) if cycle_policy is not None else None
        ),
        "planned_max_battery_discharge_kw": (
            _reduced(
                getattr(coordinator.battery_config, "max_discharge_power_kw", None),
                cycle_policy.max_battery_discharge_kw,
            ) if cycle_policy is not None else None
        ),
    }


def _as_float(value: Any) -> float | None:
    """Return ``value`` as a float, or ``None`` when it is not a real number.

    Guards the diagnostic block against a coordinator attribute that is absent or
    not numeric — the debug view must never raise, since it is the tool used to
    diagnose a broken coordinator.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _reduced(configured: Any, capable: float | None) -> float | None:
    """Return the binding value of a configured limit and a hardware ceiling."""
    conf = _as_float(configured)
    if conf is None:
        return capable
    if capable is None:
        return conf
    return min(conf, capable)


def _inverter_mode_block(data: dict, automation_enabled: bool) -> dict:
    """Build the ``outputs.inverter_mode`` JSON block.

    Args:
        data: Coordinator's per-cycle data dict.
        automation_enabled: The coordinator's automation flag.

    Returns:
        Dict with the observed history, the current cycle's reading, the
        forward plan derived from Schedule, and the automation flag.
    """
    history = data.get("inverter_mode_history")
    reading = data.get("inverter_mode_reading")
    schedule = data.get("schedule")

    history_block = (
        [
            {
                "t": s.timestamp.isoformat(),
                "mode": s.mode.value,
                "raw_state": s.raw_state,
            }
            for s in history.samples
        ]
        if history is not None
        else []
    )
    plan_block = (
        [
            {
                "start": s.start.isoformat(),
                "end": s.end.isoformat(),
                "mode": s.mode.value,
            }
            for s in schedule.slots
        ]
        if schedule is not None
        else []
    )
    reading_block = (
        {
            "timestamp": reading.timestamp.isoformat(),
            "mode": reading.mode.value,
            "raw_state": reading.raw_state,
            "charge_a": reading.charge_a,
            "discharge_a": reading.discharge_a,
            "rc_setpoint_w": reading.rc_setpoint_w,
            "rc_engaged": reading.rc_engaged,
        }
        if reading is not None
        else None
    )
    return {
        "history": history_block,
        "plan": plan_block,
        "reading": reading_block,
        "automation_enabled": automation_enabled,
    }
