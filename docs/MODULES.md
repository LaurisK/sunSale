# sunSale Module Reference

Per-module reference for `custom_components/sun_sale/`. Companion to `ARCHITECTURE.md` (layer-level prose). The interaction diagram below (§2) is the maintained source — kept inline as Mermaid, no external diagram file.

Each module entry has:
- **Description** — ≤3 sentences on what it does.
- **Exposes** — primary type(s) / class(es) it produces.
- **Depends on** — internal `sun_sale` modules it imports (external deps omitted).
- **Tests** — covering test file(s).

Status legend used in the diagram below: 🟩 has dedicated reference doc · 🟨 covered by tests + this entry only · 🟦 external · ⬜ pure-data / no behaviour.

---

## Contents

1. [Status summary](#1-status-summary)
2. [Interaction diagram](#2-interaction-diagram)
3. [contract/](#3-contract)
4. [inbound/](#4-inbound)
5. [pipeline/](#5-pipeline)
6. [outbound/](#6-outbound)
7. [orchestration/](#7-orchestration)
8. [HA root entry points](#8-ha-root-entry-points)
9. [Open follow-ups](#9-open-follow-ups)

---

## 1. Status summary

| Status | Notes |
|---|---|
| dedicated reference doc | `inbound/{pricing,forecast,battery}.py`, `pipeline/base_load.py`; the inbound telemetry seam (`docs/telemetry_seam.md`); the control loop (`docs/control_loop.md`) and Solis register design (`docs/solis_control.md`). `inbound/generation.py` moved into `inbound/observer/generation.py`; `docs/inbound_generation.md` documents its logic (the path header notes the move). |
| inline-documented here | everything else under `custom_components/sun_sale/` |

---

## 2. Interaction diagram

```mermaid
flowchart TB
    classDef root      fill:#FFF8E1,stroke:#F9A825,color:#5D4037
    classDef orch      fill:#E1BEE7,stroke:#6A1B9A,color:#311B92
    classDef inbound   fill:#C8E6C9,stroke:#2E7D32,color:#1B5E20
    classDef pipe      fill:#BBDEFB,stroke:#1565C0,color:#0D47A1
    classDef out       fill:#FFCCBC,stroke:#D84315,color:#BF360C
    classDef contract  fill:#ECEFF1,stroke:#455A64,color:#263238
    classDef ext       fill:#ffffff,stroke:#9E9E9E,color:#424242,stroke-dasharray:4 3

    HA["Home Assistant<br/>hass.states / services / registry"]:::ext
    SOLIS["solis_modbus<br/>(external integration)"]:::ext

    subgraph ROOT["HA root entry points + shared helpers"]
        R_init["__init__.py<br/>setup / unload / remove entry, services, panel"]:::root
        R_cfg["config_flow.py + setup_flow/<br/>ConfigFlow / OptionsFlow, menu tree"]:::root
        R_sens["sensor.py<br/>SunSale*Sensor entities"]:::root
        R_bsens["binary_sensor.py<br/>cheap / expensive price"]:::root
        R_sw["switch.py<br/>Automation + policy switches"]:::root
        R_sel["select.py<br/>ModeOverrideSelect"]:::root
        R_num["number.py<br/>policy number knobs"]:::root
        R_hastate["ha_state.py<br/>HA-edge reads + unit norm"]:::root
        R_curr["currency.py<br/>display-currency labels"]:::root
    end

    subgraph ORCH["orchestration/"]
        ORCH_coord["coordinator.py<br/><b>SunSaleCoordinator</b>"]:::orch
        ORCH_steps["cycle_steps.py<br/>CycleStep list + ScheduleKnobs"]:::orch
        ORCH_dbg["debug_view.py<br/>SunSaleDebugView"]:::orch
        ORCH_store["persistent_store.py<br/>PersistentStore"]:::orch
        ORCH_hist["history_stores.py<br/>HistoryStoreSpec"]:::orch
        ORCH_codecs["store_codecs.py<br/>SingletonStoreSpec"]:::orch
        ORCH_bf["price_backfill.py<br/>setup-time price + weather fetch"]:::orch
        ORCH_wd["price_feed_watchdog.py"]:::orch
    end

    subgraph INBOUND["inbound/  —  HA-state → typed readings"]
        I_price["pricing.py<br/>price-feed translators<br/>(Nordpool/ENTSO-e/Octopus/Amber/Fixed)"]:::inbound
        I_tariff["tariff.py<br/>buy/sell formula + config parsing"]:::inbound
        I_fc["forecast.py<br/>SolarTranslator"]:::inbound
        I_fcr["forecast_resolver.py<br/>devices + sensor detection"]:::inbound
        I_weather["weather.py<br/>WeatherTranslator + detection"]:::inbound
        I_bat["battery.py<br/>BatteryTranslator"]:::inbound
        I_btsrc["battery_source.py<br/>BatterySource (BMS/inverter)"]:::inbound
        I_mode["inverter_mode.py"]:::inbound
        I_cons["consumption_daily.py"]:::inbound
        I_snap["pre_rollover_snapshot.py<br/>yesterday_total_resolver.py"]:::inbound
        I_misc["slot_spacing.py<br/>holiday_calendar.py"]:::inbound
        I_disc["inverter_discovery.py<br/>platform_profiles.py"]:::inbound
        I_solis["solis_entity_resolver.py<br/>inverter_entity_resolver.py"]:::inbound
        I_srcs["inverter_sources.py<br/>setup-time source detection"]:::inbound
        subgraph TELE["telemetry/  —  read-side seam"]
            I_tbind["binding.py<br/>TelemetrySignal / SignalBinding"]:::inbound
            I_tcodec["codec.py<br/>TelemetryCodec (sign/unit)"]:::inbound
            I_trdr["reader.py<br/>HaTelemetryReader"]:::inbound
        end
        subgraph OBS["observer/  —  observed-series engine"]
            I_eng["engine.py<br/>ObservedSeriesEngine"]:::inbound
            I_gen["generation.py<br/>Pv/Generation translators"]:::inbound
            I_grid["grid.py<br/>directional observers"]:::inbound
            I_der["derived.py<br/>AcPort/Backup + cons/losses"]:::inbound
            I_bake["bake_in.py"]:::inbound
            I_trade["battery_trade.py<br/>realized trade prices"]:::inbound
            I_resamp["recorder_resample.py"]:::inbound
        end
    end

    subgraph PIPE["pipeline/  —  pure-Python DAG"]
        P_engine["dag_engine.py<br/>DagEngine / DagNode / NodeContext"]:::pipe
        subgraph NODES["nodes/  —  DAG nodes"]
            P_t1["tier1.py<br/>Pricing / BatteryState /<br/>BatteryStatus / BaseLoadProfile"]:::pipe
            P_t2["tier2.py<br/>PriceLevel / Generation / Observed{Gen,<br/>Grid,Consumption,Losses} / Degradation /<br/>BatteryRuntime / Profitability"]:::pipe
            P_t3["tier3.py<br/>Calculation / ForecastError /<br/>MonthlyBill / PriceForecast"]:::pipe
            P_t4["tier4.py<br/>ScheduleNode"]:::pipe
        end
        P_bat["battery.py<br/>CapacityEstimator"]:::pipe
        P_calc["calculation.py"]:::pipe
        P_phys["slot_physics.py<br/>simulate_slot"]:::pipe
        P_bl["base_load.py"]:::pipe
        P_sched["schedule.py<br/>SoC-bucketed DP, 6 numbered stages"]:::pipe
        P_gate["discharge_gate.py<br/>precharge.py"]:::pipe
        P_acc["forecast_error.py"]:::pipe
        P_prof["profitability.py"]:::pipe
        P_mb["monthly_bill.py"]:::pipe
        P_lvl["price_level.py<br/>energy_alert.py"]:::pipe
        P_pf["price_forecast.py<br/>price_fill.py"]:::pipe
        P_shape["online_shape.py<br/>solar_geometry.py / clear_sky.py"]:::pipe
    end

    subgraph OUT["outbound/  —  HA-write + actuation"]
        O_drv["driver.py<br/>InverterDriver / InverterControlDriver"]:::out
        O_fac["driver_factory.py<br/>make_inverter_driver (dispatch)"]:::out
        O_icm["inverter_control_module.py<br/>observe→plan→act→verify→reconcile"]:::out
        O_solisdrv["solis_driver.py<br/>SolisDriver (register-level)"]:::out
        O_disp["solis_dispatch_driver.py<br/>SolisDispatchDriver (44100 block)"]:::out
        O_hb["heartbeat.py<br/>driver-owned liveness timer"]:::out
        O_spec["storage_mode_specs.py<br/>build_specs / decode_mode"]:::out
        O_inv["inverter.py<br/>InverterController (Solis read/write)"]:::out
        O_entity["entity_control.py<br/>EntityControlDriver"]:::out
        O_vendors["{huawei,solax,sungrow,<br/>goodwe,deye}_driver.py<br/>(+ notes-only fronius/sma/kostal)"]:::out
        O_guard["export_guard.py<br/>ExportGuard / SocFloorWatch"]:::out
    end

    subgraph CONTRACT["contract/  —  vocabulary, no internal deps"]
        C_const["const.py — CONF_* / DOMAIN / defaults"]:::contract
        C_models["models.py — every dataclass + StorageMode, InverterPlatform"]:::contract
        C_caps["install_capabilities.py"]:::contract
    end

    %% --- HA boundary ---
    HA -->|states| I_price & I_fc & I_trdr & I_weather
    SOLIS -.->|registry scan| I_solis
    O_inv & O_entity -->|service calls| HA
    R_init --> HA
    R_cfg --> HA

    %% --- HA root → orchestration ---
    R_init --> ORCH_coord & ORCH_dbg
    R_sens & R_bsens & R_sw & R_sel & R_num --> ORCH_coord
    R_cfg --> I_disc & I_srcs & I_fcr & I_weather & I_price & I_tariff

    %% --- coordinator: the hub ---
    ORCH_coord --> INBOUND
    ORCH_coord --> P_engine
    ORCH_coord --> P_t1 & P_t2 & P_t3 & P_t4
    ORCH_coord --> O_fac & O_icm & O_guard
    ORCH_coord --> ORCH_steps & ORCH_store & ORCH_hist & ORCH_codecs & ORCH_bf & ORCH_wd
    ORCH_steps --> ORCH_store & ORCH_hist & ORCH_codecs

    %% --- DAG node → helper deps ---
    P_t1 --> P_bl & I_bat & I_price & P_pf
    P_t2 --> P_bat & P_prof & P_lvl & I_fc & OBS
    P_t3 --> P_calc & P_acc & P_mb & P_pf
    P_t4 --> P_sched & P_gate & I_trade
    P_t1 & P_t2 & P_t3 & P_t4 --> P_engine

    %% --- intra-pipeline deps ---
    P_sched --> P_phys & P_gate
    P_pf --> P_shape & I_tariff

    %% --- telemetry seam ---
    I_trdr --> I_tbind & I_tcodec
    I_bat --> I_btsrc
    I_gen & I_grid & I_der & I_resamp --> I_trdr
    I_solis --> I_disc
    I_fc --> I_fcr
    I_price --> I_tariff

    %% --- driver seam dispatch ---
    O_fac --> O_solisdrv & O_disp & O_entity
    O_solisdrv --> O_inv & O_spec & O_hb
    O_disp --> O_solisdrv
    O_icm --> O_drv
    O_solisdrv & O_entity -. implement .-> O_drv
    O_vendors --> O_entity
    O_inv --> I_trdr

    %% --- everyone uses contract ---
    CONTRACT -. types/const .-> ORCH_coord & INBOUND & PIPE & OUT & ROOT
```

**Structural facts (read off the diagram):**

- **Layer order is one-way and tested.** `contract` < `ha_state`/`currency` < `inbound` < `pipeline`/`outbound` < `orchestration`/`setup_flow` < the HA entry points. A unit imports only lower ranks; `pipeline` and `outbound` do not import each other; the module graph has no cycle. `tests/test_architecture.py` enforces all three (see `ARCHITECTURE.md` §2).
- **Coordinator is the only hub.** Every translator, every node tier, the driver factory + control module, the cycle steps and the persistent stores fan out from `SunSaleCoordinator`.
- **Pipeline is layered by derived tier.** `dag_engine.py` derives tiers from `consumes`/`consumes_optional` at wire-time; the nodes in `nodes/tier{1..4}.py` import helpers, contract types and the inbound assembly functions they wrap (`inbound/{pricing,forecast,battery,observer/*,holiday_calendar}`); the tier file a node sits in carries no meaning.
- **Both vendor seams are symmetric.** The **outbound** control path goes through `driver.py` (`InverterDriver` / `InverterControlDriver`), dispatched by `driver_factory.make_inverter_driver`; the **inbound** read path goes through `telemetry/` (`HaTelemetryReader` + per-vendor `TelemetryCodec`) and the `inverter_discovery` / `platform_profiles` registry. The control module and the observer translators name a `StorageMode` / `TelemetrySignal`, never a register or a vendor entity.
- **`storage_mode_specs.py` is Solis register detail in the outbound driver layer** — imported only by `outbound/{solis_driver,solis_dispatch_driver,inverter}.py`. `pipeline/slot_physics.py` *mirrors* its per-mode export caps independently (no import).
- **Readers define the protocol, writers satisfy it.** `inbound/battery_source.py:InverterTelemetrySource` (satisfied by `InverterController`) and `inbound/inverter_mode.py:ModeObserver` (satisfied by `InverterControlDriver`) keep `inbound` from importing `outbound`. The one cross-rank dependency in the other direction is `outbound/inverter.py` → `inbound/telemetry` (the writer reads through the telemetry seam).
- **Tariff is inbound.** The price formula and the parsing of the stored price configuration live in `inbound/tariff.py`, below `pipeline`, because `inbound/pricing.py`, the setup forms and the pipeline's price-fill and price-forecast all use it.
- **Outbound roles:** `inverter.py` (low-level Solis register read/write + telemetry getters), `solis_driver.py` (the register-level `InverterControlDriver`), `solis_dispatch_driver.py` (forced modes through Remote Dispatch), `entity_control.py` + the `*_driver.py` modules (entity-driven vendors), `inverter_control_module.py` (observe→plan→act→verify→reconcile after the DAG), `export_guard.py` (monitor-only state machines).
- **`contract/` is a sink** — it imports nothing outside itself and is depended on by every other layer. It holds `const.py`, `models.py` and `install_capabilities.py`.

---

## 3. contract/

The shared vocabulary: data types, constants and pure rules. Imports nothing outside `contract/` and no Home Assistant. Frozen unless explicitly mutated by the coordinator.

### `contract/const.py`
Configuration key names, storage keys, defaults, retention windows. Pure constants, no logic.
- **Exposes:** `DOMAIN`, the `STORAGE_KEY_*` names and `RETIRED_STORAGE_KEYS`, the `CONF_*` keys, `SLOT_BOUNDARY_MINUTES`, retention constants, Solis defaults, scheduler-policy defaults.
- **Depends on:** none.
- **Tests:** referenced indirectly through every other test.

### `contract/models.py`
Flat catalogue of every dataclass and enum shared across layers — configs, primary types, secondary types, the `StorageMode` and `InverterPlatform` vocabularies. New node-level types are added here rather than per-feature submodules.
- **Exposes (selected):** `SunSaleConfig`, `BatteryConfig`, `TariffConfig`, `PriceFormula`, `SchedulePolicy`, `PriceEntry`, `PriceSlot`, `PriceSeries`, `PriceFeedData`/`NordpoolData` (alias), `YesterdayPrices`, `SolarData`, `GenerationSeries`, `ObservedGenerationSeries`, `ObservedGridSeries`, `ObservedConsumptionSeries`, `ObservedLossesSeries`, `DerivedPowerSample`, `BatteryReading`, `BatteryState`, `BatteryStatus`, `EstimatedCapacity`, `DegradationCost`, `CalculationResult`, `Schedule`, `ScheduleSlot`, `TerminalValuation`, `DischargeGate`, `Precharge`, `FeedInFloor`, `RunningSellAverage`, `RunningBuyAverage`, `StorageMode`, `InverterPlatform`, `InverterModeReading`, `InverterModeHistory`, `InverterCapability`, the `*History` types, `MonthlyBillState`/`MonthlyBillResult`, `BaseLoadProfile`, `BatteryRuntimeEstimate`, `ForecastErrorSeries`, `PriceLevelSeries`, `PriceForecast`, `PriceCurveHistory`, `OnlineShapeState`, `DailyPeak`, `PriceHistory`, `ProfitabilityScore`, baked/consumption-daily types, … (single source of truth — see file).
- **Depends on:** `contract.const`.
- **Tests:** `tests/test_models.py`.

### `contract/install_capabilities.py`
The capability flags of an installation (`prices`, `inverter`, `solar_forecast`) the setup flow stores under `CONF_INSTALL_CAPABILITIES` and the coordinator reads to decide which optional seams to build. An entry without the key is inferred (all on), so no migration is needed.
- **Exposes:** `resolve_install_capabilities`, `CAP_PRICES`, `CAP_INVERTER`, `CAP_SOLAR_FORECAST`, `INSTALL_CAPABILITY_KEYS`.
- **Depends on:** `contract.const`.
- **Tests:** `tests/test_install_capabilities.py`.

---

## 4. inbound/

Translators read HA state; helpers normalise translator output into pipeline-ready shapes; `tariff.py` parses the stored price configuration. Translators do not import `homeassistant` — they accept a duck-typed `hass`. `inbound` imports only `contract` and `ha_state` (and its own modules).

### `inbound/pricing.py` 🟩
Multi-region price-source seam (`build_price_translator` → `Nordpool`/`Entsoe`/`OctopusAgile`/`Amber`/`FixedPrice`, all emitting `PriceFeedData`; `NordpoolData` is a back-compat alias), price-sensor detection (`detect_price_sensors`, `price_source_of`) + 72h `PriceSeries` assembly with the tariff applied and the unpriced grid padded. → **[inbound_pricing.md](inbound_pricing.md)**.
- **Depends on:** `contract.{const, models}`, `inbound.{tariff, slot_spacing}`.

### `inbound/tariff.py`
The buy/sell price model. `buy_price` / `sell_price` evaluate one `PriceFormula` for a slot (energy ± markup ± the active grid fee, with VAT), `active_tariff` picks the grid-fee tariff from the season / day-type schedule at the slot's local minute-of-day (wrapping past midnight), and `tariff_from_config` / `price_config` / `formula_from_config` parse the stored entry into a `TariffConfig`, converting the legacy flat-fee keys on read (`legacy_price_config`, identical per-slot prices, no migration). Also serves the setup forms (`schedule_keys`, `tariff_count`, `default_formula_config`) and `pipeline/{price_fill,price_forecast}.py`.
- **Exposes:** `buy_price`, `sell_price`, `active_tariff`, `grid_fee`, `season_of`, `day_type_of`, `needs_market_price`, `tariff_from_config`, `price_config`, `formula_from_config`, `legacy_price_config`, `schedule_keys`, `tariff_count`, `HolidayPredicate`.
- **Depends on:** `contract.{const, models}`.
- **Tests:** `tests/test_tariff.py`, `tests/test_pricing.py`.

### `inbound/forecast.py` 🟩
`SolarTranslator` + `GenerationSeries` assembly resampled onto the price grid. → **[inbound_forecast.md](inbound_forecast.md)**.
- **Depends on:** `contract.models`, `inbound.slot_spacing`.

### `inbound/battery.py` 🟩
`BatteryTranslator` (reads SoC/power via the `BatterySource` seam and grid power through an `InverterTelemetrySource`, plus the household-load sensor inline) + `BatteryStatus` snapshot. → **[inbound_battery.md](inbound_battery.md)**.
- **Depends on:** `contract.models`, `ha_state`, `inbound.battery_source`.

### `inbound/battery_source.py`
`BatterySource` Protocol decoupling battery telemetry (SoC / signed power / today's charge-discharge energy) from the inverter — `InverterBatterySource` (1:1 inverter delegate), `JkBmsBatterySource`, and `ChainedBatterySource` (per-field BMS-primary / inverter-fallback). See `CLAUDE.md` and [`telemetry_seam.md`](telemetry_seam.md).
- **Exposes:** `BatterySource`, `InverterTelemetrySource` (the inverter reads the sources and the translator need; `outbound.inverter.InverterController` satisfies it structurally), `InverterBatterySource`, `JkBmsBatterySource`, `ChainedBatterySource`.
- **Depends on:** `ha_state`.
- **Tests:** `tests/test_battery_source.py`.

### `inbound/telemetry/` (binding.py, codec.py, reader.py)
Vendor-neutral read seam mirroring `outbound/driver.py`. `binding.py` is the pure vocabulary (`TelemetrySignal`, `SignalRole`, `SignalBinding`); `codec.py` is the pure per-vendor sign/unit transform (`TelemetryCodec` → `SolisCodec` / `GenericCodec`, `signed_polarity`); `reader.py` is the live freshness-aware read (`HaTelemetryReader`) + `resolve_bindings`. Reused by `observer/recorder_resample.py` so live and historical reads share one transform. → **[telemetry_seam.md](telemetry_seam.md)**.
- **Exposes:** `TelemetrySignal`, `SignalRole`, `SignalBinding`, `TelemetryCodec`, `SolisCodec`, `GenericCodec`, `TelemetryReader`, `HaTelemetryReader`, `resolve_bindings`, `signed_polarity`.
- **Depends on:** `ha_state`.
- **Tests:** `tests/test_telemetry_codec.py`, `tests/test_telemetry_reader.py`.

### `inbound/forecast_resolver.py`
Two ways to name a solar array without hunting for entities. `discover_forecast_entries` lists the installed forecast **integrations** and `resolve_forecast_entities` turns each chosen config entry into the base "today" sensor `SolarTranslator` consumes (best-effort per-domain registry scan). `detect_forecast_sensors` covers the long tail no integration does — recognising a sensor by the per-slot data the translator actually parses (`is_forecast_sensor`: a `watts` dict or a `forecast` list, never `wh_period`) and only offering "today" sensors, since the other days are reached by substituting that word. Sensors a chosen device already resolves to are excluded, so an array is never offered twice. `combine_forecast_entities` merges both paths for the runtime.
- **Exposes:** `discover_forecast_entries`, `resolve_forecast_entities`, `detect_forecast_sensors`, `is_forecast_sensor`, `DetectedForecast`, `manual_forecast_entities`, `combine_forecast_entities`.
- **Depends on:** `contract.const`, HA entity registry directly.
- **Tests:** `tests/test_forecast_resolver.py`, `tests/test_config_flow.py`.

### `inbound/weather.py`
`WeatherTranslator` reads one HA `weather` entity's **daily** forecast (wind, temperature, cloud cover where published) for the week-ahead price model — no new cloud dependency, no API key, and whatever source the user already trusts. Hourly forecasts are deliberately unused: the published targets are daily statistics and hourly coverage is typically ~48 h. `detect_weather_entity` picks an entity when none is configured (`weather.forecast_home` → `weather.home` → first available); `detect_weather_entities` lists them all for the setup page, marking the auto-detected one. Every failure path yields empty data rather than raising, since weather is an optional accuracy input.
- **Exposes:** `WeatherTranslator` → `WeatherForecastData`, `detect_weather_entity`, `detect_weather_entities`, `DetectedWeather`, `parse_daily_forecast`.
- **Depends on:** `contract.models`, `ha_state`.
- **Tests:** `tests/test_weather_inbound.py`.

### `inbound/inverter_sources.py`
Finds the candidates for the inverter's **optional** sources (PV / AC-port / backup / per-direction grid power, the daily and yesterday energy counters) so the setup pages offer the sensors on the user's inverter instead of every sensor in HA. Locates the inverter's device(s) from whatever its platform's discovery already resolved then classifies the rest against one `SourceSpec` per source: device class, a counter state class for today's counters, and a today/yesterday split on the name (the only signal separating two otherwise identical counters). Candidates are **ranked, never filtered**, so an oddly named sensor stays reachable; the pre-selection is stored value → platform-resolved → best hint, except for sources marked `guess=False` (per-direction grid power), where an empty row is correct and a wrong pick would be saved by Confirm. `BMS_SPECS` + `detect_bms_sources` serve the dedicated battery BMS, which is picked as its own device rather than found on the inverter. Advisory only: `inverter_entity_resolver.py` still decides what the runtime reads.
- **Exposes:** `detect_inverter_sources`, `detect_bms_sources`, `device_of`, `role_candidates`, `default_source`, `SourceSpec`, `SourceOptions`, `DetectedSource`, `SOURCE_SPECS`, `SPEC_BY_KEY`, `BMS_SPECS`.
- **Depends on:** `contract.{const, models}` (`InverterPlatform`), `inbound.inverter_discovery`, HA entity registry directly.
- **Tests:** `tests/test_inverter_sources.py`, `tests/test_config_flow.py`.

### `inbound/consumption_daily.py`
Finalises per-day house-drain and house-load buckets (`derived.house_drain_kw`: consumption plus inverter losses, and `derived.consumption_kw` alone, over the same samples where the battery or the sun supplies the house; grid-trade samples and idle-inverter-on-grid samples are left out as uncovered spans) from the derived-power history (and backfills from it), feeding `BaseLoadProfileNode`. The persisted payload carries `basis: house_load_drain`; a payload without it loads empty.
- **Exposes:** `try_finalise_yesterday_consumption`, `backfill_from_derived_history`, `try_finalise_dates`.
- **Depends on:** `contract.{const, models}`, `inbound.observer.derived`.
- **Tests:** `tests/test_consumption_daily.py`.

### `inbound/inverter_mode.py`
`InverterModeTranslator` reads and decodes the inverter's current `StorageMode` per cycle via `observe` on a `ModeObserver` (satisfied by `InverterControlDriver`; Solis: register 43110 readback + currents + RC setpoint) — it carries no register knowledge of its own. Unreadable fields become `None` → `StorageMode.UNKNOWN`.
- **Exposes:** `InverterModeTranslator` → `InverterModeReading`, `ModeObserver`.
- **Depends on:** `contract.models`.
- **Tests:** `tests/test_inverter_mode_translator.py`.

### `inbound/pre_rollover_snapshot.py` + `inbound/yesterday_total_resolver.py`
Capture the daily-resetting counters just before local midnight (`maybe_capture_snapshots`) and resolve an authoritative yesterday-total (`resolve_yesterday_total`, preferring a dedicated HA entity, falling back to the pre-rollover snapshot) for the observed-series bake-in.
- **Exposes:** `maybe_capture_snapshots`, `resolve_yesterday_total`.
- **Depends on:** `contract.{const, models}`, `ha_state`.
- **Tests:** `tests/test_pre_rollover_snapshot.py`, `tests/test_yesterday_total_resolver.py`.

### `inbound/inverter_discovery.py` + `inbound/platform_profiles.py`
Vendor-pluggable entity discovery. `inverter_discovery.py` is the registry — `InverterEntityDiscovery` strategies registered via `register_discovery`, selected by `discovery_for(platform)`; built-ins are `SolisEntityDiscovery` and `GenericEntityDiscovery`. `platform_profiles.py` makes the entity-driven vendors (Huawei / SolaX / Sungrow / GoodWe / Deye) **declarative**: each is a `ControlProfile` of `RoleSpec` rows that one generic resolver + one `ProfileEntityDiscovery` serve, and the config-flow manual form reads off the same profile.
- **Exposes:** `InverterEntityDiscovery`, `discovery_for`, `register_discovery`, `GenericEntityDiscovery`; `ControlProfile`, `RoleSpec`, `ProfileEntityDiscovery`.
- **Depends on:** `contract.{const, models}`, `inbound.solis_entity_resolver` (the registry's built-in), HA entity registry directly.
- **Tests:** `tests/test_inverter_discovery.py`, `tests/test_platform_profiles.py`.

### `inbound/solis_entity_resolver.py` + `inbound/inverter_entity_resolver.py`
`SolisEntityDiscovery` / `resolve_solis_entities` scans the HA entity registry for entities of a solis_modbus config entry (matched by `unique_id` pattern), driving the Solis auto-detection path (single entry → auto-selected, multiple → picker, none → manual mapping). The StandBy roles (`power_state_switch`, `power_state`) resolve apart from the tables, unique_id first and entity_id second, because the switch and its raw sensor share the `_power_state` tail; a manual Solis mapping has neither and keeps the 0 A hold. `inverter_entity_resolver.py` is the **vendor-neutral front door** — it no longer branches on platform, delegating per-role discovery to `discovery_for(platform)`.
- **Exposes:** `resolve_solis_entities`, `SolisEntityDiscovery`, `resolve_inverter_entities`, `ResolvedInverterEntities`.
- **Depends on:** `contract.{const, models}`, `inbound.inverter_discovery`, HA entity registry directly.
- **Tests:** `tests/test_solis_entity_resolver.py`, `tests/test_inverter_entity_resolver.py`, `tests/test_config_flow.py`.

### `inbound/slot_spacing.py` + `inbound/holiday_calendar.py`
Two small pure helpers. `dominant_spacing` reads a series' slot spacing from the most common gap between starts, so one missing leading slot or one odd gap cannot decide the resolution of a whole feed. `holiday_predicate` builds the `is_holiday(date)` predicate from the `holidays` package for the configured country (every failure degrades to "no holidays"); `preload_holidays` warms the calendar off the event loop. The predicate feeds the tariff's day-type selection and the profitability day classes.
- **Exposes:** `dominant_spacing`; `holiday_predicate`, `preload_holidays`.
- **Depends on:** none.
- **Tests:** `tests/test_holiday_calendar.py`; `dominant_spacing` through `tests/test_pricing.py` and `tests/test_forecast.py`.

### `inbound/observer/`
Shared observed-series subpackage (generation / grid / derived-power bake-in).
- **`engine.py`** — `ObservedSeriesEngine` + `Side` spec; builds per-slot kWh from per-side sample streams by time-weighted averaging (each sample holds until the next; bisect finds a slot's samples). `held_mean_over_window` also takes an extractor returning `None` for a sample with no value; its held span is uncovered, not held over.
- **`generation.py`** — `PvPowerTranslator` + `GenerationTranslator` + `build_observed_generation_series` → `ObservedGenerationSeries`.
- **`grid.py`** — `GridImport/ExportPowerObserver` (directional power, signed-net fallback) + `GridImport/ExportTotalTranslator` + `build_observed_grid_series` → `ObservedGridSeries` (gross split per sample).
- **`derived.py`** — `AcPortPowerTranslator` + `BackupPowerTranslator` + `build_observed_{consumption,losses}_series` from the synthetic `DerivedPowerSample`; `house_drain_kw` (consumption + losses) and `is_house_drain_sample` (False for a grid trade above `TRADE_KW` and for an idle inverter with the house on the grid) define what the base-load profile learns.
- **`bake_in.py`** — `try_bake_yesterday` finalises a (date, side) once via proportional scaling against the authoritative counter total.
- **`battery_trade.py`** — `realized_trade_prices` turns the `DerivedPowerHistory` stream into the kWh-weighted buy and sell prices of the slots in which the battery really traded with the grid (`bought_kw` / `sold_kw`: `min(battery, grid_net)` per sample); the input of the running averages. `bought_kwh_between` integrates `bought_kw` over a window of the same samples (each sample held to the next, a carry-in capped at 15 minutes): the counter of the buy order. `bought_kw` / `sold_kw` are also the trade rule of `derived.is_house_drain_sample`.
- **`recorder_resample.py`** — `RecorderResampler` lifts every observer stream to the inverter's native update rate by replaying the HA recorder's state changes through the shared `TelemetryCodec`, merged into each stream's primary before the DAG runs (incremental fetch; see `CLAUDE.md`).
- **Tests:** `tests/test_observed_engine.py`, `tests/test_generation_inbound.py`, `tests/test_grid_inbound.py`, `tests/test_grid_directional_observers.py`, `tests/test_derived_observer.py`, `tests/test_observed_bake_in.py`, `tests/test_baked_observed_check.py`, `tests/test_battery_trade.py`, `tests/test_recorder_resample.py`.

---

## 5. pipeline/

Pure-Python DAG engine + node logic + helpers. All testable without an HA harness. `pipeline` imports `contract` and, for the inbound assembly functions its nodes wrap and for `inbound/tariff.py`, `inbound`; never `homeassistant`, never `outbound`, never `orchestration`.

### `pipeline/dag_engine.py`
`DagNode`, `DagEngine`, `NodeContext`, `run_translators`. Tiers are **derived** from `consumes`/`consumes_optional` at construction; a cycle raises `DependencyCycleError`. All ready nodes within a tier run concurrently with `asyncio.gather`.
- **Exposes:** `DagEngine`, `DagNode`, `NodeContext`, `MissingDependencyError`, `DependencyCycleError`, `run_translators`.
- **Depends on:** `contract.models`.
- **Tests:** `tests/test_dag_engine.py`, `tests/test_coordinator.py`.

### `pipeline/nodes/` (tier1.py … tier4.py)
The 18 registered `DagNode` subclasses. Each declares `output_type`, `consumes`, and optionally `consumes_optional`; `DagEngine` derives the tier from those declarations, so the `tierN.py` file a node sits in is only an editing convenience (`PriceForecastNode` is in `tier3.py` and runs at tier 2). The Tier column is the derived tier.

| Tier | Node | `output_type` | `consumes` (+ optional) |
|---|---|---|---|
| 1 | `PricingNode` | `PriceSeries` | `PriceFeedData`, `YesterdayPrices` |
| 1 | `BatteryStateNode` | `BatteryState` | `BatteryReading`, `EstimatedCapacity` |
| 1 | `BatteryStatusNode` | `BatteryStatus` | `BatteryReading` |
| 1 | `BaseLoadProfileNode` | `BaseLoadProfile` | `ConsumptionDailyBuckets` |
| 2 | `PriceLevelNode` | `PriceLevelSeries` | `PriceSeries` |
| 2 | `PriceForecastNode` | `PriceForecast` | `PriceSeries` |
| 2 | `GenerationNode` | `GenerationSeries` | `SolarData`, `PriceSeries` |
| 2 | `ObservedGenerationNode` | `ObservedGenerationSeries` | `PvPowerHistory`, `PriceSeries`, `BakedObservedHistory` |
| 2 | `ObservedGridNode` | `ObservedGridSeries` | `GridImportPowerHistory`, `GridExportPowerHistory`, `PriceSeries`, `BakedObservedHistory` |
| 2 | `ObservedConsumptionNode` | `ObservedConsumptionSeries` | `DerivedPowerHistory`, `PriceSeries`, `BakedObservedHistory` |
| 2 | `ObservedLossesNode` | `ObservedLossesSeries` | `DerivedPowerHistory`, `PriceSeries`, `BakedObservedHistory` |
| 2 | `DegradationNode` | `DegradationCost` | `BatteryState` |
| 2 | `BatteryRuntimeNode` | `BatteryRuntimeEstimate` | `BatteryStatus`, `BaseLoadProfile` |
| 2 | `ProfitabilityNode` | `ProfitabilityScore` | `PriceSeries`, `PriceHistory` |
| 3 | `CalculationNode` | `CalculationResult` | `PriceSeries`, `GenerationSeries` |
| 3 | `ForecastErrorNode` | `ForecastErrorSeries` | `GenerationSeries`, `ObservedGenerationSeries` |
| 3 | `MonthlyBillNode` | `MonthlyBillResult` | `PriceSeries`, `ObservedGridSeries` |
| 4 | `ScheduleNode` | `Schedule` | `PriceSeries`, `CalculationResult`, `GenerationSeries`, `BatteryState`, `DegradationCost`, `BaseLoadProfile`, `SchedulePolicy` (+ optional `ProfitabilityScore`; also read with `ctx.get`: `InverterModeReading`, `RunningSellAverage`, `RunningBuyAverage`, `DerivedPowerHistory`) |

`ScheduleNode` runs the DP solve in a worker thread (`asyncio.to_thread`). Dispatch happens post-DAG via `InverterControlModule.tick()`, not via events.

- **Depends on:** `pipeline.{base_load, battery, calculation, discharge_gate, forecast_error, monthly_bill, online_shape, precharge, price_fill, price_forecast, price_level, profitability, schedule}`, `inbound.{battery, forecast, holiday_calendar, observer, pricing}`, `contract.models`.
- **Tests:** each node's logic is tested in its helper module's test file; `tests/test_dag_engine.py`, `tests/test_coordinator.py`.

### `pipeline/battery.py`
`CapacityEstimator` (counter-anchored learner, serialisable through coordinator persistence) plus `degradation_cost_per_kwh`.
- **Exposes:** `CapacityEstimator`, `degradation_cost_per_kwh`.
- **Tests:** `tests/test_battery.py`.

### `pipeline/calculation.py`
Attributes the forecast's expected solar energy to each plannable price slot (one `SlotDecision` per slot). Iterates `PriceSeries.plannable_slots` — real prices **plus** the forecast-filled ones (see `price_fill.py`) — so a plan still exists past the day-ahead auction edge and through a price-feed outage. A bare placeholder still gets no `SlotDecision`, which is what keeps fabricated prices out of dispatch.
- **Exposes:** `calculate(prices, generation, now) → CalculationResult`.
- **Tests:** `tests/test_calculation.py`, `tests/test_price_fill.py`.

### `pipeline/price_fill.py`
Owns the lifecycle of a slot the market has not priced. `fill_from_forecast` replaces the placeholder zero with the shape engine's frozen prediction for that day, run through the same tariff formula a real slot gets, and marks it `forecast=True` (still `priced=False`). `bank_fill_errors` retires the fill the moment real prices arrive: the day's hourly forecast-vs-actual error is banked into `PriceCurveHistory.errors` there and then — the afternoon the auction publishes, not at the next midnight when the day settles.
- **Exposes:** `fill_from_forecast`, `bank_fill_errors`, `SOURCE_FORECAST`.
- **Depends on:** `contract.models`, `pipeline.online_shape`, `inbound.tariff`.
- **Wired by:** `PricingNode` (Tier 1, fill) and `SunSaleCoordinator._save_price_curve_history` (banking).
- **Tests:** `tests/test_price_fill.py`.

> **Who may act on an unpriced slot.** `priced_slots` = real market prices, and nothing else may book a fact (monthly bill, price level, profitability, the forecast's own settled-day statistics). `plannable_slots` = priced **or** forecast-filled, for calculation and schedule, which only ever produce a plan the next cycle revises. `slots` = everything, for consumers that need the grid rather than the money (generation/observed resampling, the panel).

### `pipeline/slot_physics.py`
Single source of truth for "what does StorageMode X do over one slot, given starting SoC, expected solar/baseload, and buy/sell prices" — `simulate_slot` returns the energy flows (grid in/out, battery charge/discharge, curtailed, …). Both the DP scheduler and any diagnostics route through it so their models agree. A slot takes the house load H (`baseload_kwh`, what the grid supplies when the battery does not) and `load_cover_eff` (= H / D, capped at the round-trip efficiency; `None` = the round-trip efficiency): the battery covering the house drains `H / load_cover_eff` storage, battery energy exported to the grid drains at the round-trip efficiency. `SlotOutcome.storage_drained_kwh` is the sum, and what SoC and wear read.
- **Exposes:** `simulate_slot`, `SlotOutcome`, `spillover_kwh` (the one definition of a slot's spillover: `curtailed_kwh`, plus `grid_out_kwh` when the sell price is <= 0 and the mode is not Discharge; reported as `ScheduleSlot.spillover_kwh`, read by no dispatch code).
- **Depends on:** `contract.models`. (Per-mode export caps mirror `outbound/storage_mode_specs.build_specs` by convention — no import; the seam stays pure.)
- **Tests:** `tests/test_slot_physics.py`.

### `pipeline/schedule.py`
SoC-bucketed **backward dynamic programming** over the price horizon → per-slot `StorageMode`. Action set `{SelfUse, NoExport, StandBy, GridCharge, Discharge, FeedIn}`; per-slot physics delegated to `slot_physics.simulate_slot`; terminal battery value tilted by `ProfitabilityScore`, with a mode-change penalty scaled by battery throughput.

  **StandBy** (`UseStandbySwitch` → `SchedulePolicy.use_standby`, default **off** for a new entry) is the inverter's own power-off, so the planner offers it only at night: in slots whose start and end have the sun below the horizon at the home location (`_night_slots`, from `pipeline/solar_geometry.solar_elevation_deg`, never the forecast), at any SoC. StandBy has the lowest priority: the DP takes it only when its total beats every other choice by more than `_STANDBY_WIN_EUR` (1e-9), so a tie keeps the inverter on, and it is never pinned (pins are GridCharge / Discharge), so every later stage may re-pick its slot. Entering StandBy costs no mode-change penalty (its throughput is 0) and leaving it costs the penalty times the next slot's throughput, about EUR 0.0002 at the default, so the penalty does not stop it. In the bottom SoC bucket (`min_soc`) of a night slot the battery gives the house nothing either way, so there a tie goes to StandBy (rule F is a tie-break, not a closure: every other allowed choice stays open, so forecast solar keeps its value); in daylight StandBy is closed. A stage that closes StandBy (stage 4's window) leaves the other modes open. The driver says only whether it can power off: `InverterCapability.power_off_available` (Solis: its power switch and power-state readback are both mapped), through `ScheduleKnobs` → `SchedulePolicy` → `optimize_schedule(power_off_available=…, latitude=…, longitude=…)`, the location from `hass.config` through `SunSaleConfig` (tier 4 passes it as tier 3 does). Without `power_off_available`, without a home location, or with Use Standby off StandBy is not offered, so such an install plans exactly as with Use Standby off (bit for bit the plan before StandBy existed). Physics (`slot_physics._simulate_standby`): no PV (all curtailed), battery 0, the house from the grid, no export; the inverter's own off-state draw is not modelled. The degenerate SoC envelope (`min_soc == max_soc`) plans StandBy in the night slots and SelfUse elsewhere. The gate inputs are exposed as `schedule_policy.effective.power_off_available` / `latitude` / `longitude` / `min_soc`; `check_schedule` flags a `stand_by` slot whose start or end has the sun above the horizon, one planned with Use Standby off, no power-off or no location, and a night slot at the minimum SoC that is not StandBy or GridCharge (not inside a buy-order window, not a stage-tagged slot). No other driver reports `power_off_available`, so there StandBy is not planned and its old battery-hold plan serves only the manual override.

  **GridCharge only buys.** `_run_dp` offers GridCharge only in a cell where it can charge (below the full bucket, charge leg above 0); a slot an earlier stage pinned to GridCharge falls back to the free choices in a cell that cannot charge. On a full battery GridCharge charges nothing (`slot_physics._simulate_grid_charge`: no headroom) and only holds the battery idle while the grid feeds the house; with that hold offered, filling up early (midday) to reach the idle state was worth more than buying in the cheapest slot (live 2026-11-29: 12:20 at 0.277 €/kWh instead of 22:00 at 0.234-0.248). Without it a full battery feeds the house through the inverter or, with Use Standby on, is powered off in a night slot where that beats keeping the inverter on (StandBy's own gate, below). `check_schedule` flags a `grid_charge` slot planned at 0 kW (≤ `_BUY_MIN_POWER_KW`), with no exception.

  **Load reserve** (opt-in, `LoadReserveDaysNumber` → `SchedulePolicy.load_reserve_days`; 0 = off, the default). The terminal value has two tiers: the first `R` storage kWh above the planning floor are worth `max(eff × median plannable buy [capped at cheapest buy + wear when grid charging is allowed], flat value)`, everything above `R` the flat value. `R` = Σ over the next `load_reserve_days` days' hours of (house load not covered by same-hour forecast solar) ÷ that hour's cover efficiency `min(eff, H / D)` (`estimate_load_reserve_kwh` returns it as `LoadReserve.storage_kwh`, with `house_kwh` — the grid kWh the house would buy for the same hours), with day totals beyond tomorrow shaped by tomorrow's slots. A day with no forecast total (a 0 from a short-horizon provider, or past d6) is skipped, never guessed. Days (3–6, default 3) are the `LoadReserveDays` number. That price holds in stages 1 and 2 only; from stage 3 on the reserve is priced at what it saves the house (stage 3 below), and stage 3 buys what the plan so far leaves short of it. It can only make the planner hold more, never less. The figures ride on `Schedule.terminal` (`TerminalValuation`) to `outputs.schedule.terminal`, and `check_schedule` recomputes them. Rationale: the 2026-09-28 backtest found a 3-day winter reserve at buy price worth €10–27 per winter at ≤ €3 summer cost.

  **Stages** (the opt-in features below are the numbered stages of one `optimize_schedule`; `_run_stages` runs an ordered step list, one inner function per stage, each docstring opening `Stage n, <name>. Target: <target>.`). Each stage solves the DP again and *appends* to the plan before it: the GridCharge / Discharge slots earlier stages chose are **pinned** in the next stage's DP (`_run_dp(pinned=…)`, read off the plan's real-forecast roll by `_pins_of`), so a stage fills only the free slots and never takes one back — except a pinned GridCharge that can no longer charge, which falls back to the free choices (`_run_dp`, see *GridCharge only buys*) and is tagged by the stage whose plan gave it its new mode — while the solar-routing modes (SelfUse, FeedIn, …) are re-picked around the pins. A stage can also close modes for the slots it may fill (`_run_dp(closed=…)`). Every GridCharge / Discharge slot carries the number of the stage that chose it, `ScheduleSlot.stage` (`None` for solar-routing slots), to `outputs.schedule.slots[].stage`; `check_schedule` fails a grid slot without a stage 1–6. The stages run on a base plan with the grid modes closed (made when the gate, an armed stock-up, a load reserve with GridCharge allowed, or a buy order with a window asks for one); with every switch off stage 6 alone runs and is the plain DP, bit for bit the plan the planner always produced. The entity names are unchanged: the Precharge switch and numbers are stage 2. The numbers are fixed once, so no stage renumbers another:
    1. **Overfill** (the discharge gate). Target: make room for the sun surplus that would otherwise be exported cheaply.
    2. **Stock-up** (the Precharge switch). Target: buy what is cheap now to sell beyond the horizon, up to the precharge target.
    3. **House reserve** (the Load Reserve Days number, above 0). Target: the house load of the next days does not run on expensive power.
    4. **Buy order** (the `BuyOrderEnergyNumber` / `BuyOrderHoursNumber`). Target: the stakeholder's X kWh bought within N hours.
    5. **Sell bar** (the discharge gate). Target: sell stored energy only at good prices.
    6. **Profit.** Target: round trips inside the known prices without ending emptier. With the gate off it is the whole plan, solved plain.

  **Stage 3, house reserve** (Load Reserve Days above 0). The reserve's value from this stage on is `max(saving ratio × median plannable buy − wear, flat)` (`_house_reserve_value_per_kwh`): a stored kWh saves `saving ratio` kWh of a later house buy, less the discharge-leg wear the DP does not charge beyond the horizon. The saving ratio is learned per install, `LoadReserve.house_kwh / storage_kwh` = Σ H over Σ H ÷ `min(eff, H / D)` of the reserve's hours (the energy-weighted consumption ÷ (consumption + inverter losses) over the battery-supplying samples; `eff` when the profile has no house-load split or the reserve is empty; measured 0.59 at one install, 0.35 at another). The DP charges every bought storage kWh its price plus wear, so a slot is bought exactly when `buy + 2 × wear < saving ratio × median buy`; at a low ratio stage 3 buys almost never. The reserve tier is repriced to that value (not the capped price of stages 1–2) whether or not stage 3 buys, so stages 5 and 6 do not sell the reserve for less than it saves the house, and do sell it for more. When the plan so far (the real-forecast roll) ends with less energy above the floor than the reserve and GridCharge is allowed, one DP runs on the real forecast with the earlier stages' slots pinned, Discharge closed and that valuation; its new GridCharge slots priced under `value − wear` are tagged 3 (a dearer one is an in-horizon trade, tagged 6) and the plan buys the remainder to within one GridCharge lump (the tier sits at the horizon end, so nothing is forced). The result rides on `Schedule.house_reserve` (`HouseReserve`: `reserve_kwh`, `house_kwh`, `saving_ratio`, `value_eur_kwh`, `end_kwh_before` — `None` when the stage did not look at a plan — `remainder_kwh`, `active` — the buy solve ran; `None` while Load Reserve is off) to `outputs.schedule.house_reserve`; `check_schedule` recomputes `house_kwh`, the ratio and the value from the base-load profile, the forecast and the prices, and fails a stage-3 slot priced above `value − wear`.

  **Stage 4, buy order** (`BuyOrder`, persisted under `STORAGE_KEY_BUY_ORDER`, one record owned by the coordinator: `placed_kwh`, `placed_at`, `deadline`, `remaining_kwh`, `counted_until`). The stakeholder enters the energy to buy (kWh, `BuyOrderEnergyNumber`) and the hours it is due in (1–48, `BuyOrderHoursNumber`); the deadline is `placing time + hours` and fixed — changing the hours moves an open order's deadline to now + the new hours, a new energy replaces the order, 0 cancels it, and what is left at the deadline lapses. The remaining kWh counts down by the energy the battery really charged from the grid (`BuyOrderStep`; the grid leg caps what counts, so charging from the sun does not) and the counter needs the derived-power samples, which exist only while all five of their inputs are mapped and readable; without them nothing counts down and the order lapses at its deadline. Stage 4 buys the remaining kWh **on top of what the window reaches without buying**, in the cheapest slots before the deadline: the DP gets a waypoint tier (`_Waypoint`, added by `_run_dp(waypoint=…)` to the value layer of the last slot boundary at or before the deadline, the plan's end when the deadline is later) worth `price × min(energy, size)` for the energy held there, where `price` is the dearest buy of the window + wear + 0.01 (so every window slot qualifies and the cheapest fill first) and `size` is the baseline plus the remaining kWh. The **baseline** is the boundary energy of a first solve under the same waypoint (size = capacity) with GridCharge and Discharge closed (the earlier stages' slots stay pinned): what the window reaches by storing the most sun on the same actions, so neither stored sun nor the drain of the slots StandBy no longer idles changes what is bought. StandBy is closed in the window (both solves) — idling the battery is not a purchase, and the counter would never see it — and GridCharge is closed after it; Discharge is closed. The new GridCharge slots, cheapest first until they hold the remaining kWh, carry tag 4; a further new slot is the profit stage's and carries 6. The waypoint is **not** carried into stages 5 and 6 (they plan on top of the plan with no grid trading and may sell or export what stage 4 stored); the slots stage 4 added are pinned into them as usual. Nothing is valued after the boundary: the bought energy is ordinary stored energy that stages 5 and 6 may sell, and the order is not held. No order, a spent one, a deadline before the first slot's end, or GridCharge not allowed means no stage 4 (the last two report `active: false`). The result rides on `Schedule.buy_order` (`BuyOrderPlan`) to `outputs.schedule.buy_order`, the order itself to `inputs.buy_order`; `check_schedule` holds the stage-4 slots to the window, their kWh to the remaining kWh plus one slot, the price to the dearest window buy, and recomputes the remaining kWh from `inputs.derived_power_history`. It replaces the Load Reserve "Extra kWh" number.

  **Discharge gate** (opt-in, `DischargeGateSwitch` → `SchedulePolicy.discharge_gate_enabled`, default off). Stages 1, 5 and 6. The **running sell average** (`RunningSellAverage`, persisted under `STORAGE_KEY_SELL_AVERAGE`, folded once per local day by `ScheduleNode` as `0.9 × previous + 0.1 × yesterday's realized sell price` — the kWh-weighted `sell_eur_kwh` of the slots the battery really discharged to the grid in, from `inbound/observer/battery_trade.py` — a day with no such slot leaves it unchanged, a fresh start with no history begins at the highest known sell price, and the coordinator saves it when the object changed) is the bar of stage 5.
    - **Stage 1, overfill.** The DP's policy is built on every future slot's solar × (1 + `OverfillBoostNumber` %); Discharge is open down to the cycle cost, GridCharge closed. The base plan's end SoC on that boosted sun is held in a terminal tier (`TerminalValuation.hold_kwh` / `hold_eur_kwh`, priced at the dearest sell, used only inside the stages and never reported), so selling the energy the base plan ends with costs more than it fetches — the room for the surplus is made in the best-priced slots, under the bar included. The hold does not protect what the base plan spends inside the horizon (the house overnight, at a poor cover efficiency), so stage 1 is kept only when its boosted-sun roll stores the storage kWh it sells, short by at most one SoC bucket (`_Bucketer.step_soc`) and at most the refill, as PV the base plan's boosted-sun roll does not store: refill = the SoC rises outside Discharge slots (`_stored_kwh`) of the stage-1 roll minus the base roll's, sold = the SoC drops in its Discharge slots (`_sold_kwh`); with GridCharge closed in both, every rise is stored PV. With no overfill nothing is sold. Both plans are scored on the boosted sun under that hold (`_plan_value`) and stage 1 is kept only above `_STAGE_MIN_GAIN_EUR` and with the refill; the gain rides on `DischargeGate.overfill_gain_eur` (0 when declined).
    - **Stage 5, sell bar.** Discharge is open in the slots selling at or above the bar (and the cycle cost), GridCharge closed, on the real forecast with the terminal valuation (flat, reserve, precharge tiers): it sells down to what the DP and the reserves keep.
    - **Stage 6, profit.** Discharge opens down to the cycle cost, GridCharge opens, and the end SoC of the plan so far is held in the hold tier; buy→sell and sell→buy pairs inside the known prices get slots even when every sell is under the bar, while the plan cannot finish below what it had. Both plans are scored under the hold and stage 6 is kept only above `_STAGE_MIN_GAIN_EUR`; the gain rides on `DischargeGate.round_trip_gain_eur`. With the gate off stage 6 has no hold and is the whole plan.

    The result rides on `Schedule.gate` (`DischargeGate`: the average, `active`, `overfill_gain_eur`, `round_trip_gain_eur`) to `outputs.schedule.gate`; `check_schedule` verifies that no Discharge slot sells below the average unless one of the gains is > 0, and none below the cycle cost.
  **Feed-in floor** (opt-in, `FeedInFloorSwitch` → `SchedulePolicy.feed_in_floor_enabled`, default off, independent of the discharge gate). FeedIn is removed from every slot selling below `_feed_in_floor_per_kwh` = `running sell average × round_trip_efficiency − 2 × wear` (the same `RunningSellAverage` the gate reads; no new persisted fact), through the `feed_in_blocked` mask `_run_dp` takes beside `discharge_blocked`, in every stage. SelfUse is always in the action set and stores first, so surplus solar goes to the battery and only what does not fit is exported. The stages run with the mask first; if the final plan's peak SoC reaches `max_soc` (within `_FULL_SOC_EPS`) the surplus has to be exported anyway, so they run again without the mask (`overfill`). No average, or FeedIn not in the action set, means no floor. The result rides on `Schedule.feed_in_floor` (`FeedInFloor`: `floor_eur_kwh`, `active`, `overfill`; `None` while the switch is off) to `outputs.schedule.feed_in_floor`; `check_schedule` recomputes the floor and verifies that no FeedIn slot sells below it while `active`.
  **Precharge** (opt-in, `PrechargeSwitch` → `SchedulePolicy.precharge_enabled`, default off; contract in `pipeline/precharge.py`). Stage 2, stock-up (the Precharge switch). Target: buy what is cheap now to sell beyond the horizon, up to the precharge target. `ScheduleNode` hands `optimize_schedule` a `Precharge` that is *armed* when the forecast sun alone (`sun_only_peak_soc`, counting `1 − haircut` of it — `PrechargeHaircutNumber`, default 0 %) stays under the target and a confirmed slot ahead buys below the running buy average (`RunningBuyAverage`: the kWh-weighted `buy_eur_kwh` of the slots the battery really charged from the grid in, folded like the sell one; a fresh start begins at the lowest known buy price). `optimize_schedule` then rolls the plan so far on `solar × (1 − haircut)`; if its peak SoC (and the walk's) is under `target_soc` and GridCharge is allowed, the deficit (`target − peak`) is bought in the cheapest unused slots that are under the buy average, as far as the plan keeps it to the horizon end — energy the house would drain before then is not bought, so the peak can stay under the target. Nothing is forced; the DP picks the slots by planning with the terminal valuation's second tier: `(end SoC so far − floor + target − peak) × cap` storage kWh (`TerminalValuation.precharge_kwh` / `precharge_eur_kwh`), priced `max(buy average + wear, flat)` — the wear is there because the DP already charges every bought kWh its wear, so a slot under the average is exactly what clears the bar. Where it overlaps the load-reserve tier the higher price applies (`_terminal_value`). Stage 2 runs *before* stage 6 (profit), so purchases stage 6 would make anyway do not count toward the target. A plan so far that already peaks at the target is left alone. The result rides on `Schedule.precharge` to `outputs.schedule.precharge`.
- **Exposes:** `optimize_schedule(...) → Schedule`, `estimate_load_reserve_kwh(...) → LoadReserve`, `sun_only_peak_soc(...)`.
- **Depends on:** `contract.{const, models}`, `pipeline.slot_physics`, `pipeline.discharge_gate`.
- **Tests:** `tests/test_schedule.py`, `tests/test_discharge_gate.py`, `tests/test_precharge.py`, `tests/test_house_reserve.py`, `tests/test_buy_order.py`, `tests/test_feed_in_floor.py`, `tests/test_schedule_export_guards.py`, `tests/test_dp_outcome_cache.py`.

### `pipeline/discharge_gate.py`
Pure helper for the discharge gate: `fold_running` (the once-a-day `0.9 / 0.1` update of a `RunningSellAverage` or `RunningBuyAverage`; returns the stored object unchanged while the day is current so the caller can skip the save). Not a DAG node — `ScheduleNode` calls it, and the deep check lives in `tools/checks/schedule.py` with the rest of the schedule output.
- **Exposes:** `fold_running` (the once-a-day fold, for the sell and the buy average alike), `fold_daily_value` (its arithmetic), `RUNNING_AVERAGE_KEEP`, `PRICE_EPS`.
- **Depends on:** `contract.models`.
- **Tests:** `tests/test_discharge_gate.py`.

### `pipeline/precharge.py`
Pure helper for the precharge, the buy-side twin of the discharge gate. The buy average is the same once-a-day `0.9 / 0.1` fold as the sell average (`discharge_gate.fold_running`), on the **buy** price (`RunningBuyAverage`, `STORAGE_KEY_BUY_AVERAGE`, saved by the coordinator when `Schedule.precharge.average` is not the stored object). `plan_precharge` makes the decision: the forecast sun alone (`schedule.sun_only_peak_soc`, an hourly solar-minus-baseload walk over `precharge_days`, stopping at the first day without a forecast total) must peak below `target_soc`, **and** a confirmed (`priced_slots`, never forecast-filled) slot still ahead must buy below the average. Not a DAG node — `ScheduleNode` calls it; the deep check is `tools/checks/schedule.py:_check_precharge`.
- **Exposes:** `plan_precharge`.
- **Depends on:** `contract.models`, `pipeline.discharge_gate`, `pipeline.schedule`.
- **Tests:** `tests/test_precharge.py`.

> `storage_mode_specs.py` is **not** a pipeline module — it is Solis register detail in the outbound driver layer (`outbound/storage_mode_specs.py`, §6).

### `pipeline/base_load.py` 🟩
24h house-load profile (mean house drain per local-hour bucket) + battery-runtime estimate. → **[pipeline_base_load.md](pipeline_base_load.md)**.

### `pipeline/forecast_error.py`
Per-slot delta between `GenerationSeries` (forecast) and `ObservedGenerationSeries` (measured) → `ForecastErrorSeries` (sign `observed − forecast`). Slots that ran under a no-export mode and under-generated are marked `censored` (kept for the chart, left out of the aggregates). A slot with no observation, and the slot still running (its observation is partial), carry the `-1` pending sentinel and stay out of the aggregates. The series feeds the panel's forecast-error overlay.
- **Exposes:** `build_forecast_error_series`.
- **Tests:** `tests/test_forecast_error.py`.

### `pipeline/profitability.py`
Day-class-normalised rolling 30d percentile of daily peaks (weekday / weekend / holiday). Wired as `ProfitabilityNode` (Tier 2); `PriceHistory` is supplied by the coordinator from a persistent store of `DailyPeak`s. Holidays come from `inbound/holiday_calendar.py` (the `holidays` package for `hass.config.country`, carried as `SunSaleConfig.holiday_country`); stored WEEKDAY peaks the calendar marks as holidays are promoted on read (`promote_holidays`), so older history needs no migration.
- **Exposes:** `compute_profitability_score`, `classify_day`.
- **Tests:** `tests/test_profitability.py`.

### `pipeline/monthly_bill.py`
Builds a per-price-slot cost series for the live window `[yday_start, now)` and keeps the month's bill as a **per-day ledger** (`MonthlyBillState.finalized_days`): every completed local day still inside the price window is (re)priced each cycle and written over its previous entry, so it converges onto its bake-in-corrected total; once the window rolls past a day its entry freezes. The carry is the sum of the current month's ledger entries before the live window, the previous-month total the sum of the previous month's; older entries are pruned. Per-slot import/export comes from `ObservedGridSeries`, priced as `import_kwh*buy − export_kwh*sell` (no floor on `sell`). The slot still running holds only the energy observed up to the series' timestamp, so a window ending there bills it whole; a window edge inside a finished slot prorates by the share of the slot's observed span it covers.
- **Exposes:** `compute_bill_slots`, `build_monthly_bill_result` (the types `MonthlyBillResult` / `MonthlyBillState` are in `contract/models.py`).
- **Depends on:** `contract.models`.
- **Tests:** `tests/test_monthly_bill.py`.

### `pipeline/price_level.py`
Classes every price slot cheap / normal / expensive by ranking its **buy** price within its **local** day (`cheap_share` / `expensive_share`, optional absolute limits overriding the rank, a boundary tie group joining a class only if at least half of it is inside the share). Wired as `PriceLevelNode`; published by `sensor.sunsale_price_level` and the cheap / expensive binary sensors, which also call `price_level_status` / `next_start_of`. sunSale controls nothing with it.
- **Exposes:** `classify_price_levels`, `config_from_entry`, `day_thresholds`, `level_for`, `next_start_of`, `price_level_status`.
- **Depends on:** `contract.{const, models}`.
- **Tests:** `tests/test_price_level.py`, `tests/test_price_level_entities.py`, `tests/test_price_level_check.py`.

### `pipeline/energy_alert.py`
The **excess** and **emergency** states of `sensor.sunsale_price_level` — five states in all, `emergency` over `excess` over the cheap / normal / expensive class; the two binary sensors and the sensor's attributes keep describing the class only. A pure function, not a DAG node: `coordinator.energy_alert_status(now)` assembles its inputs from the last cycle's data plus the live `grid_available`, and `PriceLevelSensor` and the debug view both call it, so they agree. Re-evaluated whenever the sensor writes (every plan, each quarter-hour, on a grid-status change).
- **View:** the slots with confirmed prices (`PriceSeries.priced_slots`); there is no hours setting. The walk starts at the plan slot covering `now`; the first slot of the plan starts at the measured SoC, every later start is the previous slot's `expected_soc_after`.
- **Excess, path 1:** SoC at or above `excess_mark_soc` (default 50 %) and a slot with `ScheduleSlot.spillover_kwh > 0` reached before a slot starts below the mark. **Path 2:** a slot with buy price < 0 in view and every slot start up to it above `min_soc`; inside the current slot only the price counts, so it stays on through the negative slots.
- **Emergency:** `grid_available is False` (unknown never counts) and `estimate_battery_runtime` — the battery-runtime sensor's walk — fed the **learned** capacity (`BatteryState.estimated_capacity_kwh`, not the configured size) is under `emergency_hours` (default 24 h). Base load hour by hour from `BaseLoadProfile`, solar ignored. The limit is capped at the walk's horizon, `DEFAULT_HORIZON_HOURS` = 48 h (`MAX_PRICE_LEVEL_EMERGENCY_HOURS`); a runtime that outlasts the horizon is `None`, never an emergency.
- **Absent inputs:** no plan, prices or SoC leaves excess absent; no SoC, capacity or base-load profile leaves emergency absent; the state then falls back to the price class.
- **Exposes:** `energy_alert`, `excess_trigger`; the result types `EnergyAlert`, `ExcessReason`, `ExcessTrigger`, `EnergyAlertStatus` are in `contract/models.py`. Settings `price_level_excess_soc` / `price_level_emergency_hours` on the `price_levels` page (`PriceLevelConfig.excess_mark_soc` / `emergency_hours`).
- **Debug view:** `pipeline.energy_alert` (state, minimum SoC, excess trigger, emergency runtime / limit / horizon), beside `pipeline.price_level` because emergency needs no prices; `tools/checks/price_level.py` recomputes it.
- **Depends on:** `contract.models`, `pipeline.base_load`.
- **Tests:** `tests/test_energy_alert.py`, `tests/test_price_level_entities.py`, `tests/test_price_level_check.py`, `tests/test_coordinator.py`.

### `pipeline/price_forecast.py` + `pipeline/online_shape.py` (+ `solar_geometry.py`, `clear_sky.py`)
The week-ahead price forecast. `online_shape.py` is the learner: it predicts a day's price **curve in clock order** (a running level and silhouette per day type — workday, Saturday, Sunday — plus effectors such as wind and solar, each with its own 24-hour weight profile) and learns online, one settled day at a time (`absorb`); `solar_geometry.solar_elevation_deg` and `clear_sky.clear_sky_dni_wm2` draw the solar effector's relative shape when no weather integration publishes one. `price_forecast.py` reads the four published statistics per local day (mean of the highest and lowest 1 h and 4 h) off the predicted curve, reports days the auction has settled verbatim, withholds a day the engine cannot yet speak for, owns the settled-day history the engine trains on (`settle_days`, `build_day_record`, `train_shape_state`) and the skill measurement. Wired as `PriceForecastNode`; `price_fill.py` uses the same engine for unpriced slots.
- **Exposes:** `compute_price_forecast`, `settle_days`, `build_day_record`, `train_shape_state`, `advance_shape_state`, `measured_skill`, `capture_feature_vintage`, `capture_prediction`, `day_price_stats`, `slots_for_local_day`; `absorb`, `predict_curve`, `initial_state`, `is_ready`, `bucket_of`, `build_inputs`, `DayInputs`, `solar_profile`, `wind_power_index`; `solar_elevation_deg`; `clear_sky_dni_wm2`.
- **Depends on:** `contract.{const, models}`, `inbound.tariff`, `pipeline.{online_shape, clear_sky, solar_geometry}`.
- **Tests:** `tests/test_price_forecast.py`, `tests/test_price_forecast_check.py`, `tests/test_online_shape.py`, `tests/test_sensor_price_estimates.py`, `tests/test_solar_geometry.py`, `tests/test_clear_sky.py`, `tests/test_price_curve_history_cycle.py`.

---

## 6. outbound/

HA-write + actuation. Platform-specific control lives behind the `InverterControlDriver` seam (`driver.py`); only `inverter.py`, `solis_dispatch_driver.py` and the entity-driven drivers call HA services. `inverter_control_module.py` is the driver-neutral post-DAG observer/dispatcher. `outbound` imports `contract`, `ha_state` and `inbound/telemetry`; never `pipeline` or `orchestration`.

### `outbound/driver.py`
The platform-neutral control seam. `InverterDriver` — minimal surface (`apply_mode`, `hold`, `wake(fresh=False, adopt=False)` (power the inverter back on if sunSale powered it off, or if `adopt` says an outside power-off is sunSale's to undo; `fresh` treats a power readback not reported since sunSale started as unknown, the start wake; `True` when on, just commanded on, or nothing to undo, `False` when the power state is unknown and nothing was written), `shutdown`, read grid power, `grid_available` / `grid_status_entities`: whether the grid is present, `None` = unknown, never an outage by default — Solis decodes bit 0 of the grid fault bits, the entity-driven drivers a `GridStatusSource` each; the coordinator follows every such entity, or the user's `inverter_entity_grid_status` binary sensor when set, into `coordinator.grid_available`); `InverterControlDriver` — adds what the control module orchestrates against (`spec_for` / `declared_spec` / `control_surface` / `capability` / `decode_observed` / `observe` / `observed_raw_state`). `capability` also carries `power_off_available` (whether the driver can power the inverter off for StandBy; `False` = no power-off control) and the battery's live acceptance (`battery_charge_limit_kw` / `battery_discharge_limit_kw`, `None` = not exposed or unreadable, `0.0` = a real reading taken literally); it reduces only the planner's battery legs in `coordinator.read_schedule_knobs`, never a commanded target. `ControlRow` is the neutral intended-vs-observed panel row. No register/entity knowledge — both concrete drivers conform structurally. Battery telemetry is deliberately excluded (lives in `inbound/battery_source.py`). **Liveness is a driver concern:** the protocol says only `hold` ("still the target"); no keep-alive cadence or flag appears here, and the timer machinery lives in `heartbeat.py` so this contract module stays free of HA imports.

**Power rule** (Solis power-off, register 43007; the full text is in `docs/control_loop.md`). `InverterController` is the only writer of 43007: `set_power` writes when the readback or its own last command differs from the wanted state, and never on an unknown readback; `restore_power(adopt, fresh)` powers on only while sunSale owes it (its own power-off, not yet read back on) or `adopt` is set. `apply_mode`, `hold` and `wake` use `restore_power`, so an inverter somebody else powered off is left alone inside a slot. The power row (`driver.POWER_ROW_NAME`) counts in the verify loop and not in the in-slot drift check; the control module repairs an outside power change only at a slot change (automation on, no override).
- **Exposes:** `InverterDriver`, `InverterControlDriver`, `ControlRow`.
- **Depends on:** `contract.models`.
- **Tests:** exercised via `tests/test_solis_driver.py`, `tests/test_entity_control_drivers.py`, `tests/test_inverter_control_module.py`.

### `outbound/driver_factory.py`
`make_inverter_driver(...)` — the single platform dispatch point. Solis → `SolisDispatchDriver` when the install supports Remote Dispatch, else `SolisDriver`; Huawei / SolaX / Sungrow / GoodWe / Deye → `EntityControlDriver` (lazy-imported per platform); notes-only / unknown → telemetry-only `SolisDriver` wrapper (no-op `apply_mode`). Adding a platform is a new row here plus its `*_driver.py`.
- **Exposes:** `make_inverter_driver`.
- **Depends on:** `outbound.{driver, entity_control, inverter, solis_driver, solis_dispatch_driver}`, the vendor `*_driver` modules (lazy), `contract.models`.
- **Tests:** `tests/test_solis_driver.py`, `tests/test_entity_control_drivers.py`.

### `outbound/heartbeat.py`
`Heartbeat` — the repeating timer a driver instantiates when its hardware deadman is faster than the coordinator cycle (Solis RC: ~5 min expiry vs a 5-min tick). Deliberately *not* in `driver.py`: that module is the neutral contract and stays HA-import-free, while this is concrete machinery only some drivers need. A failed beat is logged, never fatal — the timer survives to retry.
- **Exposes:** `Heartbeat`.
- **Depends on:** `homeassistant.helpers.event`.
- **Tests:** exercised via `tests/test_solis_driver.py`, `tests/test_entity_control_drivers.py`.

### `outbound/solis_dispatch_driver.py`
`SolisDispatchDriver` — wraps `SolisDriver` and routes the two **forced** modes (Discharge → `grid_export`, a meter-side PCC target; GridCharge → `battery_charge`, a battery-power target so solar fills the battery before the grid does) through the inverter's Remote Dispatch block (44100–44112) via `solis_modbus`'s `solis_dispatch` service. Why: the deadman becomes sunSale's to size (`failsafe_minutes`, refreshed by the ordinary holding tick) instead of racing a ~5-min RC expiry that 43282 cannot extend; the writes are raw registers, so neither the `number` entity's same-value short-circuit nor its declared ±10 kW applies; and mode + power + failsafe land atomically. RC is stood down (`rc_setpoint_w=0`) whenever dispatch drives — two mechanisms must never hold power at once. Passive modes and every read delegate to the wrapped driver; a forced mode powers the inverter on first (`SolisDriver.wake`), and a powered-down inverter decodes as StandBy ahead of any cached dispatch readback. Selection is gated by `dispatch_supported()` (service present **and** register 34502 = `0xAA55`), so unsupported installs keep the RC path silently.
- **Exposes:** `SolisDispatchDriver`, `dispatch_supported`, `SERVICE_DISPATCH`, `DISPATCH_CAPABLE_MAGIC`.
- **Depends on:** `outbound.{driver, solis_driver, storage_mode_specs}`, `contract.models`, HA services.
- **Tests:** `tests/test_solis_dispatch_driver.py`; the upstream service/entity contract is guarded by `tests/test_solis_modbus_contract.py`.
- **Caveat:** the 44100 block is a **single-writer resource** — SolisCloud's EMS drives the same registers.

### `outbound/inverter.py`
`InverterController`. Reads live SoC / battery power / grid power (via the telemetry reader / codec it owns; these getters are what `inbound`'s `InverterTelemetrySource` protocol describes), and — **for Solis** — writes the register 43110 storage-mode bitmask, charge/discharge currents, export limit, and RC setpoint through a shared `EntityActuator`. Used by `SolisDriver` for the actual register I/O. With the power-off roles mapped (`power_state_switch` register 43007 write, `power_state` its 190 / 222 readback) `apply_mode` powers the inverter on before any mode but StandBy and off after StandBy's hold registers; `set_power` writes only on a readback known to be the opposite, so an unknown state is never written. The `InverterPlatform` enum it is selected by lives in `contract/models.py`.
- **Exposes:** `InverterController`, `RC_ADJUSTMENT_AC_PORT_VALUE`, `RC_TIMEOUT_MINUTES`.
- **Depends on:** `contract.models`, `outbound.{entity_control, storage_mode_specs}`, `inbound.telemetry` (reader/codec), `ha_state`.
- **Tests:** `tests/test_inverter_solis.py`.

### `outbound/solis_driver.py` + `outbound/storage_mode_specs.py`
`SolisDriver` is the register-level `InverterControlDriver` for Solis — it owns the StorageMode→register spec table, the always-populated intended-vs-observed `control_surface`, and `decode_observed`, wrapping an `InverterController` for the actual reads/writes. Its `capability` also reads the BMS charge / discharge current limitation sensors (resolver roles `battery_charge_limit_bms` / `battery_discharge_limit_bms`, amps times the nominal voltage); a manual Solis mapping has no such role and reports `None`. Its `capability` also reports `power_off_available` (`True` only with the power switch and its readback mapped; otherwise `False`, with the missing control point named in `degraded`), its `control_surface` ends with the `power_state` row (desired 222 for StandBy, 190 for any other mode, none when unmapped), `decode_observed` / `observe` read a powered-down inverter (readback 222) as StandBy, and `wake()` powers it on. `storage_mode_specs.py` holds the Solis register detail (`StorageModeSpec`, `build_specs(...)`, `decode_mode(...)`) — kept out of `contract/` so the shared vocabulary stays platform-neutral. See [`solis_control.md`](solis_control.md).
- **Exposes:** `SolisDriver`; `StorageModeSpec`, `build_specs`, `decode_mode`.
- **Depends on:** `outbound.{driver, heartbeat, inverter, storage_mode_specs}`, `contract.models`.
- **Tests:** `tests/test_solis_driver.py`, `tests/test_inverter_solis.py`, `tests/test_storage_mode_specs.py`.

### `outbound/entity_control.py` + the vendor `*_driver.py` modules
`entity_control.py` is the shared entity/service-driven control layer: `EntityWrite` / `ServiceWrite` primitives, `EntityActuator` (the idempotent number / select / switch write path, also used by `InverterController`), a per-mode `ControlPlan` token, and `EntityControlDriver` (a full `InverterControlDriver` built from a neutral `InverterContext`). The vendor modules (`huawei_driver.py`, `solax_driver.py`, `sungrow_driver.py`, `goodwe_driver.py`, `deye_driver.py`) each supply only *which* entities/services a mode touches — **implemented but untested against hardware**. `fronius_driver.py` / `sma_driver.py` / `kostal_driver.py` are **notes-only** (not implemented).
- **Exposes:** `EntityControlDriver`, `EntityActuator`, `EntityWrite`, `ServiceWrite`, `ControlPlan`, `InverterContext`, `number_write`; `make_<vendor>_driver` per vendor.
- **Depends on:** `outbound.{driver, heartbeat}`, `contract.models`, `ha_state`, HA service calls.
- **Tests:** `tests/test_entity_control_drivers.py`, `tests/test_entity_actuator_range.py`.

### `outbound/inverter_control_module.py`
`InverterControlModule.tick(...)` runs **observe → plan → act → verify → reconcile** once per cycle after the DAG, against the injected `InverterControlDriver` — it names no register (see `ARCHITECTURE.md §5` and [`control_loop.md`](control_loop.md)). Writes once on change; verifies the control surface took; reconciles a later drift; refreshes keepalive modes each cycle. A `select.sunsale_mode_override` button press routes straight to `dispatch_override`.
- **Exposes:** `InverterControlModule`.
- **Depends on:** `contract.models`, `outbound.driver`.
- **Tests:** `tests/test_inverter_control_module.py`, `tests/test_coordinator.py`.

### `outbound/export_guard.py`
Two pure, monitor-only state machines the coordinator feeds. `ExportGuard` trips when more power leaves to the grid than the panels produce (`export − PV`) while a passive mode is commanded — no passive mode ever asks the battery to feed the grid — with a persistence window to trip and a clear-after window to release. `SocFloorWatch` flags a battery still discharging at or below `min_soc` under a passive mode. Neither writes anything: the coordinator logs, raises a notification and exposes `export_guard_status` / `soc_floor_status`. Rationale and the incident in [`battery_export_guard.md`](battery_export_guard.md).
- **Exposes:** `ExportGuard`, `ExportGuardEpisode`, `SocFloorWatch`, `TRANSITION_TRIPPED`, `TRANSITION_CLEARED`, the `STATE_*` constants.
- **Depends on:** `contract.models`.
- **Tests:** `tests/test_export_guard.py`.

> Dispatch is not event-driven: the module reads the `Schedule`'s per-slot `StorageMode` directly.

---

## 7. orchestration/

Glue: schedule, persistent stores, type↔string bridge to sensors. Imports every lower layer; nothing below imports it.

### `orchestration/coordinator.py`
`SunSaleCoordinator(DataUpdateCoordinator)`, driven by a wall-clock-aligned tick (no `update_interval`). `async_setup` builds the config objects, translators, node list, `DagEngine`, `InverterControlModule` and the stores, warms the shape learner once (`price_backfill`), assembles the cycle steps and arms the subscriptions last. Each cycle runs the translators, the price-feed watchdog, the `CycleStep` list, the `DagEngine`, `InverterControlModule.tick()` (and `dispatch_mode_override` on a button press), the guarded post-DAG bookkeeping (bake-in, running averages, bill, price history and curve) and builds the string-keyed sensor dict. The user-set schedule knobs live in one `ScheduleKnobs` object, `coordinator.knobs`, written by the switch and number entities; `read_schedule_knobs()` returns the per-cycle copy. `energy_alert_status(now)` assembles the excess / emergency verdict (the live `grid_available`, the cycle's plan, prices, battery and base load) for `PriceLevelSensor` and the debug view. It feeds the export-guard and SoC-floor monitors and shuts down cleanly if setup fails.
- **Exposes:** `SunSaleCoordinator`.
- **Depends on:** `inbound` (translators, resolvers, `tariff`, `telemetry`, `observer`), `pipeline.{battery, dag_engine, energy_alert, nodes, online_shape, price_fill, price_forecast, price_level, profitability}`, `outbound.{driver_factory, entity_control, export_guard, inverter, inverter_control_module}`, `orchestration.{cycle_steps, history_stores, persistent_store, price_backfill, price_feed_watchdog, store_codecs}`, `contract.{const, install_capabilities, models}`, `ha_state`.
- **Tests:** `tests/test_coordinator.py`, `tests/test_capability_seam.py`, `tests/test_mode_history_persistence.py`.

### `orchestration/cycle_steps.py`
The ordered pre-DAG steps that assemble the cycle's `primary` dict, and `ScheduleKnobs`. Each `CycleStep` has an infallible, I/O-free `seed` that deposits its fallback primary values, and a best-effort `persist` the coordinator runs inside `_guarded()`, so a failed disk write logs and the DAG (and the inverter dispatch) still gets every key. Steps: yesterday rotation, sample histories, derived sample, recorder resample, buy order, pre-rollover snapshot, weather, stored primaries, consumption-daily, capacity, `SchedulePolicy`. The yesterday-rotation step writes its store only when the slice changed; the coordinator's bill and price-history saves do the same. `BuyOrderStep` counts the buy order down: in `seed` (pure) it takes the grid→battery energy of the merged derived-power history since `counted_until` (`battery_trade.bought_kwh_between`, the held-sample integral of `bought_kw`) off `BuyOrder.remaining_kwh`, drops the remainder to 0 at the deadline, and injects the order as a primary; `persist` saves it when it changed. `ScheduleKnobs` is the `slots=True` dataclass of user-set knobs (defaults only from `contract.const`) that `SchedulePolicyStep` clamps into a `SchedulePolicy`.
- **Exposes:** `ScheduleKnobs`, `CycleStep`, and one step class per step (`YesterdayRotationStep`, `SampleHistoryStep`, `DerivedSampleStep`, `RecorderResampleStep`, `BuyOrderStep`, `PreRolloverSnapshotStep`, `WeatherStep`, `StoredPrimariesStep`, `ConsumptionDailyStep`, `CapacityStep`, `SchedulePolicyStep`).
- **Depends on:** `contract.{const, models}`, `inbound.{consumption_daily, observer, pre_rollover_snapshot, weather}`, `orchestration.{history_stores, persistent_store, store_codecs}`, `pipeline.battery`.
- **Tests:** `tests/test_cycle_steps.py`, `tests/test_schedule_knobs.py`, `tests/test_unchanged_saves.py`.

### `orchestration/persistent_store.py`
Typed wrapper around HA's `Store` with optional list append-and-trim semantics. `load` starts an undecodable payload empty with a warning (after keeping one copy of it in the sibling `<key>_rejected` store), but raises `StoreReadError` when the storage layer cannot read the file at all (the message names the cause), so setup retries instead of an empty start overwriting good data. `decode_rows` drops (and counts) the rows of a stored list that cannot be decoded. `flush` writes the cached value only while a delayed save is pending, so an unload or a failed-setup retry rewrites nothing that is already on disk. `remove_stores` deletes the per-entry files of a list of base keys (retired keys at setup, every store when the entry is removed).
- **Exposes:** `PersistentStore[T]` (`load`, `save`, `flush`), `StoreReadError`, `rejected_storage_key`, `decode_rows`, `remove_stores`, `entry_storage_key`.
- **Depends on:** `contract.const`.
- **Tests:** `tests/test_store_corruption.py`, `tests/test_retired_stores.py`, `tests/test_store_keys.py`, indirectly via `tests/test_coordinator.py`, `tests/test_history_stores.py`.

### `orchestration/history_stores.py`
Declarative registry (`HistoryStoreSpec`) for the rolling sample-history stores (PV power, both grid-power directions, derived cross-stream sample). Captures the identical serialize/trim/inject shape once so a new series costs one table entry.
- **Exposes:** `HistoryStoreSpec`, `PV_POWER_SPEC`, `GRID_IMPORT_POWER_SPEC`, `GRID_EXPORT_POWER_SPEC`, `DERIVED_POWER_SPEC`, `ALL_HISTORY_SPECS`, `append_and_inject`.
- **Depends on:** `contract.{const, models}`, `orchestration.persistent_store`.
- **Tests:** `tests/test_history_stores.py`.

### `orchestration/store_codecs.py`
Declarative registry (`SingletonStoreSpec`, `SINGLETON_STORE_SPECS`) for the singleton stores — one value per store: yesterday prices, consumption-daily buckets, price-peak history, price-curve history (with the learned shape state), monthly-bill state, inverter-mode history, counter snapshots, baked-observed history, the running sell and buy averages. Each entry holds the codec pair and an optional empty-value factory; payload shapes are pinned by golden fixtures. The capacity store stays bespoke in the coordinator (its codec closes over runtime config).
- **Exposes:** `SingletonStoreSpec`, `SINGLETON_STORE_SPECS`, `YesterdayBuckets`, `rotate_yesterday_buckets`.
- **Depends on:** `contract.{const, models}`, `orchestration.persistent_store`, `pipeline.online_shape`.
- **Tests:** `tests/test_store_roundtrip.py`, `tests/test_store_corruption.py`.

### `orchestration/price_backfill.py`
One-shot setup fetch of settled day-ahead prices (Elering for the Baltic zones and Finland, Energy-Charts for the continental bidding zones) and the weather as it was forecast a day ahead (Open-Meteo previous-runs, the realised archive as fallback), replayed through the shape learner's own learning loop so a new install starts warm instead of learning for a season. The one place the integration talks to the internet; all-or-nothing and silent — a failure, a timeout or an unmapped market leaves the engine to cold-start; nothing is retried or scheduled.
- **Exposes:** `backfill`, `build_history`, `fetch_prices`, `fetch_weather`, `zone_for`, `TIMEOUT_S`, `DEFAULT_DAYS`.
- **Depends on:** `contract.models`, `pipeline.online_shape`.
- **Tests:** `tests/test_online_shape.py`.

### `orchestration/price_feed_watchdog.py`
Recovers a price sensor whose integration dropped it and never retries — the HACS nordpool failure mode seen live on 2026-09-20 (no DNS at boot) and 2026-09-23 (upstream HTTP 502): it fetches inside `async_added_to_hass` and lets the exception escape, so the entity is never added and stays `restored`/`unavailable` forever while its config entry still reports `loaded`. After a 15-minute grace the watchdog reloads the *owning* config entry, up to 3 times 10 minutes apart, and if the sensor is still dead raises a non-fixable repair issue (`price_feed_dead`, one per sunSale entry). Recovery retracts the issue and resets the budget. `decide()` is pure and holds all the timing logic; the class holds the HA calls. State is in memory only — a restart is itself a recovery attempt.
- **Exposes:** `PriceFeedWatchdog`, `decide`, `WatchdogState`, the `ACTION_*` constants.
- **Depends on:** `contract.{const, install_capabilities}`, `ha_state`, HA `entity_registry` + `issue_registry`.
- **Wired by:** `SunSaleCoordinator._async_update_data`, guarded, right after the translators run.
- **Never reloads:** sunSale's own entry (that would restart the loop doing the watching), a sensor with no registry-backed config entry, a fixed-price install, or one with prices switched off — the first two go straight to the repair issue, the last two are not watched at all.
- **Tests:** `tests/test_price_feed_watchdog.py`.

### `orchestration/debug_view.py`
HTTP view at `/api/sun_sale/debug` exposing the most recent `primary`, `secondary`, inputs, and outputs as JSON for `tools/integration_check.py`. It is the check harness's only source: every pipeline output a deep check validates must be serialised here.
- **Exposes:** `SunSaleDebugView`. Each entry of the reply list carries `version` (the manifest version, from `homeassistant.loader.async_get_integration`).
- **Two halves:** `get` runs on the event loop and only captures (`_capture_entry`: every read that touches `hass`, the driver or a coordinator method, plus copies of `coordinator.data`, the config and the knobs); `_build_reply_body` builds each entry (`_build_entry`, which takes the capture and nothing else) and JSON-encodes the list in one `hass.async_add_executor_job`. A new field that needs a live read goes into `_EntryCapture`, never into the builder.
- **Depends on:** `contract.{const, models}`, `pipeline.price_level`.
- **Tests:** `tests/test_debug_view.py`.

---

## 8. HA root entry points

The root modules rank above everything else: they import `contract`, `ha_state`/`currency`, `orchestration` (and `setup_flow` for the config flow) and may import HA; none imports another. `www/` holds the panel (`sun-sale-panel.js`) and the vendored `echarts.min.js` (ECharts 5.5.1, Apache-2.0; attribution in `NOTICE`), served by the integration under `/sun_sale` so the panel needs no CDN and retries the load every 15 s.

### `__init__.py`
`async_setup_entry` / `async_unload_entry` / `async_remove_entry`, per-entry sidebar panels, the debug view, and the `force_recalculate` + `force_verify_inverter_mode` services. A failure after the coordinator starts shuts it down again and takes the entry's sidebar panel down before the error propagates (the update and start-up listeners are registered last, after the platforms are forwarded, so no failed setup leaves one behind); while HA is still starting the first refresh is deferred to `EVENT_HOMEASSISTANT_STARTED`. `async_remove_entry` deletes every store file of the entry (and the retired keys) — only on removal, never on unload or reload. Serves `www/` at `/sun_sale`.
- **Depends on:** `contract.const`, `orchestration.{coordinator, debug_view, history_stores, persistent_store, store_codecs}`.
- **Tests:** `tests/test_init.py`, `tests/test_retired_stores.py`, `tests/panel/` (node tests of the panel).

### `config_flow.py`
Binds the setup menu tree to HA: `SunSaleConfigFlow` (root step `hub`, creates the entry) and `SunSaleOptionsFlow` (root step `init`, seeds from the entry and writes options). All steps come from `setup_flow.SetupHub`.
- **Exposes:** `SunSaleConfigFlow`, `SunSaleOptionsFlow` (re-exports `INVERTER_PLATFORMS`, `IMPLEMENTED_INVERTER_PLATFORMS`).
- **Depends on:** `setup_flow`, `contract.const`.
- **Tests:** `tests/test_config_flow.py`.

### `setup_flow/`
The setup menu tree (root → section menus → one-module pages), shared by both flows. Imports `contract` and `inbound` only.
- `fields.py` — shared selectors, `req`/`opt`/`suggest`, the Confirm dropdown (`go_to`, `with_next`), `missing_required`, and the detected-source list (`detected_selector`, `detected_options`, the reserved `OTHER` / `NONE` rows).
- `prices.py`, `tariffs.py`, `inverter.py`, `forecast.py` — each section's form schemas, validators and placeholder defaults (no flow state). `tariffs.py` holds the buy / sell formula, grid-fee and schedule forms.
- `sections.py` — section / page ids, labels, `BACK_NAMES` window names, optional-page hints.
- `core.py` — `HubCore`: accumulated data, confirmed pages, status lines, menu navigation, Solis / profile auto-detect (`hass.config_entries.async_entries`), device-name lookup.
- `price_steps.py`, `inverter_steps.py` — per-section step handlers as `HubCore` mixins. A second sunSale entry is refused for an inverter another entry already controls (compared by the vendor config entry; a manual entity mapping is not checked).
- `hub.py` — `SetupHub`: the mixins composed, plus installation name, solar forecast and Finish.
- **Source pickers.** Wherever a page names a data source it offers what was found rather than every entity: detected price sensors and export feeds (`inbound.pricing`), forecast integrations and sensors (`inbound.forecast_resolver`), weather entities (`inbound.weather`), the inverter's optional sources and a battery BMS (`inbound.inverter_sources`). Each degrades to a plain entity picker when nothing is detected, and keeps an **Other** escape to the whole system.
- **Depends on:** `contract.{const, install_capabilities, models}`, `inbound.{forecast_resolver, inverter_sources, platform_profiles, pricing, tariff, weather}`.
- **Tests:** `tests/test_config_flow.py`, `tests/test_install_capabilities.py`.

### `sensor.py`
All HA sensor entities; reads from the string-keyed `coordinator.data` dict. The sensors the panel reads (`DashboardSensor`, `ScheduleSensor`, `PricingPipelineSensor`, `PriceForecastSensor`, `MonthlyBillSensor`) publish only the attributes the panel reads (`tests/test_panel_attributes.py`); `PricingPipelineSensor` carries only each slot's `start`, `buy_eur_kwh`, `sell_eur_kwh` and `forecast`.
- **Depends on:** `contract.{const, models}`, `currency`, `inbound.observer.derived`, `orchestration.coordinator`, `pipeline.price_level`.
- **Tests:** `tests/test_sensor.py`, `tests/test_panel_attributes.py`, `tests/test_sensor_price_estimates.py`.

### `binary_sensor.py`
`CheapPriceBinarySensor` / `ExpensivePriceBinarySensor` — the price level's two binary views, re-evaluated on every quarter-hour boundary (`SLOT_BOUNDARY_MINUTES`); they publish the same `price_level_status()` class as `sensor.sunsale_price_level`, so the three agree on the class; they never show `excess` / `emergency` (`pipeline/energy_alert.py`), which only the level sensor adds.
- **Depends on:** `contract.{const, models}`, `orchestration.coordinator`, `pipeline.price_level`.
- **Tests:** `tests/test_price_level_entities.py`.

### `switch.py`
`AutomationSwitch` (master kill-switch; when off the scheduler path issues no commands) plus the scheduler-policy switches `UseStandby` / `AllowGridCharging` / `AllowFeedIn` / `AllowDischargeToGrid` / `DischargeGate` / `FeedInFloor` / `Precharge`, each writing a field of `coordinator.knobs`.
- **Depends on:** `contract.const`, `orchestration.coordinator`.
- **Tests:** `tests/test_switch.py`.

### `select.py`
`ModeOverrideSelect` — `select.sunsale_mode_override`, the single source of operator mode intent (dispatchable `StorageMode` values + the `sunsale` sentinel). A button press calls `coordinator.dispatch_mode_override` for instant actuation.
- **Tests:** `tests/test_select.py`.

### `number.py`
Scheduler-policy number knobs: `ModeChangePenalty`, `ProfitabilityTiltAlpha`, `TerminalValueDiscount`, `MaxDischargeToGridKw`, `LoadReserveDays` (0-6, 0 = no house reserve), `BuyOrderHours`, `OverfillBoost`, `PrechargeDays`, `PrechargeTargetSoc`, `PrechargeHaircut` — each writes a field of `coordinator.knobs`. `BuyOrderEnergyNumber` is no knob: it is a view of the buy order the coordinator owns (`coordinator.buy_order`; setting it calls `place_buy_order`, 0 cancels), reads the remaining kWh, and restores nothing; `BuyOrderHours` writes `coordinator.set_buy_order_hours`, which also moves an open order's deadline to now + hours.
- **Tests:** `tests/test_number.py`.

### `ha_state.py`
Shared HA-edge state-reading and unit-normalisation helpers used by every translator and the inverter controller. Centralises the "not-a-reading" guard (`is_usable_state`: unmapped / missing / `unavailable` / `unknown` / blank) and the raw→canonical rescale (W/mW/MW→kW, Wh/MWh→kWh). Deliberately imports nothing from the sunSale package (types `hass` as `Any`) so it is usable from `inbound`, `outbound`, and `orchestration` without an import cycle.
- **Exposes:** `is_usable_state`, `available_state`, `read_float_state`, `read_power_kw` (freshness-aware), `read_energy_kwh`, `read_soc_fraction`, `normalize_power_to_kw`, `power_unit_scale`, `normalize_energy_to_kwh`.
- **Tests:** `tests/test_ha_state.py`, `tests/test_daily_counter_units.py`.

### `currency.py`
Display-currency resolution and label/icon helpers. The optimisation math is currency-neutral (every monetary figure is a per-kWh quantity in the price source's own unit); this module only affects presentation — the unit labels/icons on sensors and number entities and the panel axis/tooltip text. Kept separate from `ha_state.py`, which by contract imports nothing from the sunSale package.
- **Exposes:** `resolve_currency`, `currency_unit`, `per_kwh_unit`, `currency_icon`.
- **Depends on:** `contract.const`.
- **Tests:** `tests/test_currency.py`.

---

## 9. Open follow-ups

### Hardware verification of the entity-driven vendors
The Huawei / SolaX / Sungrow / GoodWe / Deye drivers (`outbound/entity_control.py` + the `*_driver.py` modules) and their telemetry codecs / discovery profiles are implemented and unit-tested against synthetic states, but **not verified on real hardware**. First-connect verification of each vendor's role patterns, option labels, and service shapes is the remaining work before they can be recommended.

### Candidates for the next reference-doc pass
1. `pipeline/schedule.py` + `pipeline/slot_physics.py` — the DP and its per-slot physics are the central business logic and deserve a dedicated doc.
2. `pipeline/monthly_bill.py` — carry/live split + month-rollover semantics.
3. `pipeline/profitability.py` — day-class normalisation + the rolling daily-peak percentile.

> The Solis register state machine is documented in [`solis_control.md`](solis_control.md); the driver-neutral dispatch contract that realises it (Schedule slot → verified writes) is in [`control_loop.md`](control_loop.md); the read-side seam is in [`telemetry_seam.md`](telemetry_seam.md).
