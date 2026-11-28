# sunSale Architecture

End-to-end description of the tiered DAG that drives every sunSale update cycle.

| | |
|---|---|
| **Status** | Implemented |
| **Pattern** | Translation layer + inbound normalisers + tiered DAG + post-DAG inverter control module |
| **HA boundary** | HA imports confined to the root entry points (`__init__.py`, `config_flow.py`, `sensor.py`, `binary_sensor.py`, `switch.py`, `select.py`, `number.py`), `orchestration/`, and the outbound writers. Inbound **translators** do not import HA — each accepts a duck-typed `hass` at runtime to read `hass.states`. The inbound **resolvers** (entity/device-registry scans, setup-time detection) and the outbound writers do, and `tests/test_architecture.py:HA_IMPORT_ALLOWLIST` pins exactly which. `contract/` and `pipeline/` never import HA. |

## Contents

1. [Overview](#1-overview)
2. [Package layout](#2-package-layout)
3. [Layer 1 — Translation (inbound)](#3-layer-1--translation-inbound)
4. [Layer 2 — DAG engine and nodes (pipeline)](#4-layer-2--dag-engine-and-nodes-pipeline)
5. [Layer 3 — Inverter control module and output adapters (outbound)](#5-layer-3--inverter-control-module-and-output-adapters-outbound)
6. [Orchestration and update cycle](#6-orchestration-and-update-cycle)
7. [Node reference](#7-node-reference)
8. [Data contracts](#8-data-contracts)
9. [Key design decisions](#9-key-design-decisions)

---

## 1. Overview

```
HA state machine
      │  (read once per cycle, in parallel)
      ▼
┌─ Translation Layer — inbound/**
│   PriceFeedTranslator                     → PriceFeedData
│     (Nordpool / ENTSO-e / Octopus / Amber / FixedPrice; NordpoolData = alias)
│   SolarTranslator                         → SolarData
│   WeatherTranslator                       → WeatherForecastData (optional)
│   BatteryTranslator (via BatterySource)   → BatteryReading
│   Generation / PvPower    (observer/)     → GenerationReading / PvPowerReading
│   GridImport/ExportPowerObserver          → GridPowerReading
│   GridImport/ExportTotalTranslator        → Grid*TodayReading
│   AcPort / Backup         (observer/)     → DerivedPowerSample parts
│   InverterModeTranslator (via driver)     → InverterModeReading
│     reads flow through the telemetry seam: inbound/telemetry/** —
│     HaTelemetryReader + per-vendor TelemetryCodec (canonical unit/sign)
└──────────────────────────────────────────────────────────────────────
      │  typed primary data (dict[type, Any])
      │  + coordinator-injected primaries (orchestration/cycle_steps.py):
      │    YesterdayPrices, EstimatedCapacity, SchedulePolicy, the sample
      │    histories (PvPower, GridImportPower, GridExportPower, DerivedPower),
      │    BakedObservedHistory, ConsumptionDailyBuckets, CounterSnapshotHistory,
      │    MonthlyBillState, PriceHistory, PriceCurveHistory, InverterModeHistory,
      │    RunningSellAverage, RunningBuyAverage
      ▼
┌─ DAG Engine — pipeline/dag_engine.py · nodes/tier{1..4}.py
│   T1  Pricing · BatteryState · BatteryStatus · BaseLoadProfile
│   T2  PriceLevel · PriceForecast · Generation · ObservedGeneration ·
│       ObservedGrid · ObservedConsumption · ObservedLosses · Degradation ·
│       BatteryRuntime · Profitability
│   T3  Calculation · ForecastError · MonthlyBill
│   T4  Schedule  (SoC-bucketed dynamic programming, solved off the event loop)
│   (tiers are derived from `consumes`; the `tierN.py` file a node sits in is
│    only an editing convenience, e.g. PriceForecastNode is in tier3.py but runs at T2)
│
│   Helpers used by the nodes:
│     inbound/pricing.py            (PriceSeries assembly)
│     inbound/tariff.py             (buy/sell formula + config parsing)
│     inbound/forecast.py           (GenerationSeries assembly)
│     inbound/observer/**           (observed-series engine: gen/grid/derived)
│     pipeline/battery.py           (capacity + degradation)
│     pipeline/calculation.py       (expected solar per plannable slot)
│     pipeline/slot_physics.py      (per-slot StorageMode physics)
│     pipeline/schedule.py          (SoC-bucketed DP, six numbered stages → StorageMode/slot)
│     pipeline/discharge_gate.py    (running sell average)
│     pipeline/precharge.py         (precharge decision, running buy average)
│     pipeline/profitability.py     (rolling daily-peak percentile)
│     pipeline/monthly_bill.py      (running bill = carry + live)
│     pipeline/base_load.py         (P10 baseload profile)
│     pipeline/forecast_error.py    (forecast-vs-observed MAE/bias/MAPE)
│     pipeline/price_level.py       (cheap / normal / expensive per slot)
│     pipeline/energy_alert.py      (excess / emergency over the class; read-time, pure)
│     pipeline/price_forecast.py    (week-ahead price statistics)
│     pipeline/online_shape.py      (price-shape learner under the forecast)
│     pipeline/price_fill.py        (forecast fill for unpriced slots)
└──────────────────────────────────────────────────────────────────────
      │  Schedule (with StorageMode per slot)
      ▼
┌─ InverterControlModule — outbound/inverter_control_module.py
│   observe → plan → act → verify → reconcile
│   (act gated by the automation switch; a mode override bypasses the gate)
│   → InverterControlDriver  (outbound/driver.py)
│       selected by outbound/driver_factory.make_inverter_driver:
│         Solis      → SolisDriver, or SolisDispatchDriver where Remote Dispatch exists
│         entity-driven vendors → EntityControlDriver (entity_control.py)
│         notes-only / unknown   → telemetry-only SolisDriver wrapper (no-op write)
│   Monitors fed by the coordinator: outbound/export_guard.py
└──────────────────────────────────────────────────────────────────────
```

The coordinator (`orchestration/coordinator.py`) owns the update schedule, feeds the three layers in order, manages all persistent stores via `orchestration/persistent_store.py`, the declarative `orchestration/history_stores.py` and `orchestration/store_codecs.py` registries, assembles the DAG's primary inputs through the ordered steps in `orchestration/cycle_steps.py`, and collects results into `coordinator.data` for sensor entities.

---

## 2. Package layout

```
custom_components/sun_sale/
├── __init__.py                  HA entry point (setup/unload/remove entry, panels, debug view, services)
├── config_flow.py               Config + options flow classes (bind setup_flow.SetupHub to HA)
├── sensor.py                    HA sensor entities
├── binary_sensor.py             Cheap / expensive price-level binary sensors (price class only; the level sensor in `sensor.py` adds `excess` / `emergency`)
├── switch.py                    Automation + scheduler-policy switches
├── select.py                    Mode-override select (operator intent)
├── number.py                    Scheduler-policy number knobs
├── currency.py                  Display-currency labels/icons (optimisation stays currency-neutral)
├── ha_state.py                  Shared HA-edge state reads + unit normalisation (no sun_sale imports)
├── www/                         Panel: sun-sale-panel.js + vendored echarts.min.js (ECharts 5.5.1)
│
├── contract/                    Vocabulary: types, constants, pure rules — imports nothing internal
│   ├── const.py                 Storage keys, conf keys, defaults, retention windows
│   ├── models.py                All dataclasses and enums (configs, primary/secondary types, StorageMode, InverterPlatform)
│   └── install_capabilities.py  Capability flags of an installation (prices / inverter / solar forecast)
│
├── inbound/                     HA-read translators, config parsing + pure-Python normalisers
│   ├── pricing.py               Price-feed translators (Nordpool/ENTSO-e/Octopus/Amber/Fixed) + detection + 72h PriceSeries assembly
│   ├── tariff.py                Buy/sell price formula, tariff schedules, entry-dict → TariffConfig parsing (legacy keys converted on read)
│   ├── forecast.py              SolarTranslator + GenerationSeries assembly
│   ├── forecast_resolver.py     Forecast integrations → base sensor, plus sensor-level detection
│   ├── weather.py               WeatherTranslator (daily forecast) + weather-entity detection
│   ├── battery.py               BatteryTranslator (reads via BatterySource) + BatteryStatus
│   ├── battery_source.py        BatterySource seam (Inverter/JkBms/Chained) + InverterTelemetrySource protocol
│   ├── consumption_daily.py     Finalise per-day consumption buckets from derived history
│   ├── inverter_mode.py         InverterModeTranslator (decoded StorageMode, via driver.observe)
│   ├── pre_rollover_snapshot.py Capture daily counters just before local midnight
│   ├── yesterday_total_resolver.py Authoritative yesterday-total (entity or snapshot)
│   ├── slot_spacing.py          dominant_spacing — slot spacing read from a whole series
│   ├── holiday_calendar.py      Public-holiday predicate for the tariff / profitability day class
│   ├── inverter_discovery.py    Vendor-pluggable entity-discovery registry (discovery_for)
│   ├── platform_profiles.py     Declarative role→pattern profiles for entity-driven vendors
│   ├── solis_entity_resolver.py SolisEntityDiscovery (auto-resolve solis_modbus entity IDs)
│   ├── inverter_entity_resolver.py Vendor-neutral front door — delegates to discovery_for()
│   ├── inverter_sources.py      Setup-time candidates for the inverter's optional sources + BMS
│   ├── telemetry/               Read-side seam mirroring outbound/driver.py
│   │   ├── binding.py           TelemetrySignal / SignalRole / SignalBinding (pure vocabulary)
│   │   ├── codec.py             TelemetryCodec — per-vendor sign/unit transforms (pure)
│   │   └── reader.py            HaTelemetryReader + resolve_bindings (live, freshness-aware)
│   └── observer/                Observed-series engine (shared by gen/grid/derived)
│       ├── engine.py            ObservedSeriesEngine + Side spec (time-weighted averaging)
│       ├── generation.py        Pv/Generation translators + ObservedGenerationSeries
│       ├── grid.py              Directional power observers + daily totals + ObservedGridSeries
│       ├── derived.py           AcPort/Backup translators + consumption/losses series
│       ├── bake_in.py           Once-per-day yesterday finalisation (proportional scaling)
│       ├── battery_trade.py     Realized buy/sell prices of the battery's grid trades in a day
│       └── recorder_resample.py Lift observer streams to native rate via the HA recorder
│
├── pipeline/                    Pure-Python DAG engine + node logic (no HA)
│   ├── dag_engine.py            DagNode, DagEngine, NodeContext, run_translators
│   ├── nodes/                   DAG nodes (the tierN.py split is an editing convenience; tiers are derived)
│   │   ├── tier1.py             Pricing / BatteryState / BatteryStatus / BaseLoadProfile
│   │   ├── tier2.py             PriceLevel / Generation / Observed{Generation,Grid,Consumption,Losses} /
│   │   │                        Degradation / BatteryRuntime / Profitability
│   │   ├── tier3.py             ForecastError / MonthlyBill / Calculation / PriceForecast
│   │   └── tier4.py             ScheduleNode
│   ├── battery.py               CapacityEstimator, degradation_cost_per_kwh
│   ├── calculation.py           Expected solar per plannable slot (CalculationNode's logic)
│   ├── slot_physics.py          simulate_slot — one StorageMode over one slot
│   ├── schedule.py              SoC-bucketed DP, six numbered stages → StorageMode per slot
│   ├── discharge_gate.py        Running sell average + the once-a-day fold
│   ├── precharge.py             Precharge decision + running buy average
│   ├── profitability.py         Rolling 30d daily-peak percentile (day-class normalised)
│   ├── monthly_bill.py          Running monthly bill = persistent carry + live slot costs
│   ├── base_load.py             24h P10 baseload profile + battery runtime estimate
│   ├── forecast_error.py        Forecast vs observed per-slot deltas (curtailment-censored)
│   ├── price_level.py           Cheap / normal / expensive class per slot
│   ├── energy_alert.py          Excess / emergency verdict over the class (pure; read at sensor write)
│   ├── price_forecast.py        Week-ahead price forecast: daily peak/trough statistics, skill, settlement
│   ├── online_shape.py          Price-shape learner under the week-ahead forecast
│   ├── price_fill.py            Forecast fill for unpriced slots, and its settlement
│   ├── solar_geometry.py        Solar elevation for a site (feeds the shape learner)
│   └── clear_sky.py             Clear-sky beam irradiance (feeds the shape learner)
│
├── outbound/                    HA-write adapters + post-DAG actuation
│   ├── driver.py                InverterDriver / InverterControlDriver protocols + ControlRow
│   ├── driver_factory.py        make_inverter_driver — the platform dispatch seam
│   ├── inverter.py              InverterController (Solis register read/write + battery/grid telemetry getters)
│   ├── solis_driver.py          SolisDriver — register-level InverterControlDriver
│   ├── solis_dispatch_driver.py SolisDispatchDriver — forced modes via the Remote Dispatch block (44100)
│   ├── storage_mode_specs.py    StorageModeSpec / build_specs / decode_mode (Solis register detail)
│   ├── heartbeat.py             Driver-owned liveness timer for platforms with a volatile hold
│   ├── entity_control.py        EntityControlDriver + EntityActuator — entity/service-driven control for non-Solis
│   ├── {huawei,solax,sungrow,goodwe,deye}_driver.py  entity-driven vendor drivers (untested vs HW)
│   ├── {fronius,sma,kostal}_driver.py  notes-only (not implemented; telemetry-only fallback)
│   ├── export_guard.py          ExportGuard + SocFloorWatch — monitor-only state machines the coordinator feeds
│   └── inverter_control_module.py  observe → plan → act → verify → reconcile per cycle (driver-neutral)
│
├── orchestration/               Glue: schedule, persistence, sensor dict mapping
│   ├── coordinator.py           SunSaleCoordinator (DataUpdateCoordinator subclass); owns `knobs`
│   ├── cycle_steps.py           Ordered pre-DAG primary-assembly steps + ScheduleKnobs
│   ├── persistent_store.py      PersistentStore[T] — typed wrapper around HA Store; undecodable payload starts empty, unreadable file raises StoreReadError
│   ├── history_stores.py        HistoryStoreSpec — declarative rolling-history registry
│   ├── store_codecs.py          SingletonStoreSpec — declarative registry of the singleton stores
│   ├── price_backfill.py        One-shot setup fetch of settled prices + weather to warm the shape learner
│   ├── price_feed_watchdog.py   Reload / repair-issue recovery for a dead price sensor
│   └── debug_view.py            HTTP view exposing cycle inputs/outputs as JSON
│
└── setup_flow/                  Setup menu tree: root → sections → pages (shared by both flows)
    ├── hub.py                   SetupHub — mixins composed, root rows, forecast page, Finish
    ├── core.py                  HubCore — flow state, status lines, navigation
    ├── sections.py              Section / page ids, labels, BACK_NAMES
    ├── fields.py                Shared selectors, req/opt/suggest, the Confirm dropdown
    ├── prices.py                Price-feed and price-level forms
    ├── tariffs.py               Buy / sell formula, grid-fee and schedule forms
    ├── inverter.py              Inverter / battery / mapping / source forms
    ├── forecast.py              Solar-forecast form
    ├── price_steps.py           Prices-section step handlers (HubCore mixin)
    └── inverter_steps.py        Inverter-section step handlers (HubCore mixin)
```

**Layer order.** A unit is a top-level package or module; it may import only units of a lower rank (and itself). `tests/test_architecture.py:UNIT_RANK` pins this for every unit, and a second test pins that the module graph has no cycle, function-level imports included.

| Rank | Units | Role |
|---|---|---|
| 0 | `contract` | vocabulary; imports nothing internal and no HA |
| 1 | `ha_state`, `currency` | shared helpers over `contract` |
| 2 | `inbound` | HA-edge readers, translators, config parsing |
| 3 | `pipeline`, `outbound` | pure computation / inverter writers; peers, neither imports the other |
| 4 | `orchestration`, `setup_flow` | runtime glue / setup UI; peers |
| 5 | `__init__`, `config_flow`, `sensor`, `binary_sensor`, `switch`, `select`, `number` | HA entry points; none imports another |

Where a reader needs something a lower rank must not name, the reader defines the protocol and the writer satisfies it structurally: `inbound/battery_source.py:InverterTelemetrySource` is what `outbound.inverter.InverterController` provides, `inbound/inverter_mode.py:ModeObserver` is what `outbound.driver.InverterControlDriver` provides. The vocabulary shared across ranks lives in `contract` (`InverterPlatform`, `StorageMode`, the types).

---

## 3. Layer 1 — Translation (inbound)

**Files:** everything under `inbound/` and `inbound/observer/`.

Translators are the primary HA-state readers. `hass.states` is also read by the setup-time resolvers and detectors (`forecast_resolver`, `inverter_sources`, the price-sensor detection in `pricing`), by the telemetry reader, by the outbound writers that read back what they write (`outbound/inverter.py`, `entity_control.py`, `solis_dispatch_driver.py`), and by the coordinator. All remaining modules are pure Python. The shared `ha_state.py` helpers centralise the unavailable/unknown guard (`is_usable_state`) and unit normalisation used by every reader.

Each translator lives in its own module — there is no monolithic `translators.py`. Translator modules do **not** import the `homeassistant` package — they accept `hass: Any` and call methods on it at runtime, which keeps them unit-testable without an HA harness. Each has a synchronous `.parse(hass, now)` (or equivalent) and an asynchronous `.translate(...)` wrapper called by the coordinator, and declares an `output_type` class attribute used by `run_translators` to key the primary dict.

**Telemetry seam (`inbound/telemetry/**`).** The scalar inverter signals (PV/grid/battery power, daily counters, SoC, …) are read through a vendor-neutral seam that mirrors the outbound driver: `resolve_bindings` maps each `TelemetrySignal` to an ordered chain of entity `SignalBinding`s; a per-vendor `TelemetryCodec` (`SolisCodec` / `GenericCodec`) performs the one canonical sign/unit transform; and `HaTelemetryReader.read(...)` does the freshness-aware live read. The same codec is reused by `observer/recorder_resample.py`, so live and historical reads cannot diverge. Battery telemetry (SoC / signed power / today's charge-discharge energy) stays behind `inbound/battery_source.py` (`BatterySource`: `InverterBatterySource`, `JkBmsBatterySource`, `ChainedBatterySource`) so a dedicated BMS can supersede the inverter's view per-field; the inverter-backed source and `BatteryTranslator` are typed against the `InverterTelemetrySource` protocol defined beside them, which `outbound.inverter.InverterController` satisfies, so `inbound` does not import `outbound`. Entity discovery is a registry (`inverter_discovery.py` + the declarative `platform_profiles.py`); the front door `inverter_entity_resolver.py` is vendor-neutral and delegates to `discovery_for(platform)`. See [`telemetry_seam.md`](telemetry_seam.md).

| Translator | Output type | Module | Source |
|---|---|---|---|
| `NordpoolTranslator` (+ `Entsoe`/`OctopusAgile`/`Amber`/`FixedPrice`) | `PriceFeedData` (`NordpoolData` alias) | `pricing.py` | Selected by `build_price_translator` per `CONF_PRICE_SOURCE`. Nordpool prefers `raw_today`/`raw_tomorrow` (15-min or hourly; resolution auto-detected), falls back to legacy `today`/`tomorrow`; the others read their integration's documented schema. |
| `SolarTranslator` | `SolarData` | `forecast.py` | Open-Meteo `watts` dict preferred; Forecast.Solar / Solcast `forecast` attribute fallback. Sums multi-panel / today+tomorrow sources. |
| `BatteryTranslator` | `BatteryReading` | `battery.py` | `BatterySource` for SoC/power (BMS-or-inverter); grid via the telemetry reader; household-load sensor read inline (with default fallback). |
| `PvPowerTranslator` / `GenerationTranslator` | `PvPowerReading` / `GenerationReading` | `observer/generation.py` | Instantaneous PV power + daily-resetting generation counter. |
| `GridImport/ExportPowerObserver` | `GridPowerReading` | `observer/grid.py` | Per-direction grid power (directional sensor, or signed net projected onto a side). |
| `GridImport/ExportTotalTranslator` | `Grid*TodayReading` | `observer/grid.py` | Daily-resetting cumulative import/export kWh counters. |
| `AcPortPowerTranslator` / `BackupPowerTranslator` | `DerivedPowerSample` parts | `observer/derived.py` | AC-port and backup-load power for the synthetic consumption/losses series. |
| `InverterModeTranslator` | `InverterModeReading` | `inverter_mode.py` | Reads + decodes the live mode via `observe` on a `ModeObserver` (satisfied by `InverterControlDriver`; Solis: register 43110 + currents + RC setpoint → `StorageMode`); carries no register knowledge itself. |
| `WeatherTranslator` | `WeatherForecastData` | `weather.py` | One `weather` entity's **daily** forecast (wind / temperature / cloud cover) for the week-ahead price model. Optional: every failure path yields empty data, and the entity is auto-detected when unset. |

All translators run in parallel via `asyncio.gather` (`run_translators` in `pipeline/dag_engine.py`) before the DAG starts.

### Inbound normalisers (pure Python, no HA)

Several files in `inbound/` are not translators — they are pure assembly functions called by DAG nodes or by the coordinator:

- **`inbound/pricing.py`** — `build_price_series_72h(feed, yesterday, config, now, local_tz, source, is_holiday)` combines `YesterdayPrices.entries + feed.entries` (`feed: PriceFeedData`), applies the tariff from `inbound/tariff.py`, pads the window to the full yesterday→tomorrow grid (unpriced slots marked `priced=False`), and uses `feed.resolution` as the source of truth. Function `PricingNode` calls. This module is also the multi-region **price-source seam** (`build_price_translator` → one of 5 translators, all emitting `PriceFeedData`).
- **`inbound/tariff.py`** — the buy/sell `PriceFormula` evaluation (`buy_price`, `sell_price`, `active_tariff`) and the parsing of the stored entry into a `TariffConfig` (`tariff_from_config`, `price_config`, `legacy_price_config`); also used by the setup forms and `pipeline/price_fill.py` / `price_forecast.py`.
- **`inbound/forecast.py`** — `build_generation_series(solar, price_series, now)` resamples `SolarData.entries` onto the `PriceSeries` grid to produce a continuous 72h `GenerationSeries` plus per-day totals. Function `GenerationNode` calls.
- **`inbound/battery.py`** — `build_battery_status(reading, config)` combines configured limits with observed SoC into an immutable `BatteryStatus`. Function `BatteryStatusNode` calls.
- **`inbound/observer/**`** — the shared `ObservedSeriesEngine` builds per-slot kWh series from rolling sample histories; `bake_in.py` finalises yesterday once per (date, side); `derived.py` composes the synthetic consumption/losses series; `battery_trade.py` reads the realized buy/sell prices of the battery's grid trades (the running averages' input); `consumption_daily.py` finalises per-day consumption buckets; `slot_spacing.py` reads a series' slot spacing from the whole series.

See `docs/MODULES.md` for per-module reference (description, exposed type, dependencies, test coverage).

---

## 4. Layer 2 — DAG engine and nodes (pipeline)

**Files:** `pipeline/dag_engine.py`, `pipeline/nodes/tier{1,2,3,4}.py` (re-exported through `pipeline/nodes/__init__.py`).

### DagNode contract

Every node declares its output and dependency types as class attributes:

```python
class SomeNode(DagNode):
    output_type: type                 # the type this node deposits into NodeContext.secondary
    consumes: list[type]              # primary/secondary types the node requires (gates readiness)
    consumes_optional: list[type] = []  # types read via ctx.get; raise the tier but don't gate readiness
```

Tiers are **not** declared. At construction the engine derives each node's tier by longest-path layering over the `consumes` **+** `consumes_optional` / `output_type` graph (`_assign_tiers`): a node's tier is one more than the deepest tier among the nodes producing the secondary types it consumes (optional or not), or `0` when it consumes only primary inputs. Adding a node is a non-decision — its tier falls out of what it consumes. A cycle (a node transitively consuming its own output) has no finite layering, so construction raises `DependencyCycleError`.

`consumes_optional` exists for nodes that read a *secondary* output via `ctx.get` but must still run when that producer fails — e.g. `ScheduleNode` reads `ProfitabilityScore` optionally: listing it under `consumes` would make a failed `ProfitabilityNode` skip the whole schedule, but it must still force `ScheduleNode`'s tier above its producer.

### Readiness and tier execution

After `_compute()` returns, `run()` deposits the result in `ctx.secondary[output_type]`. A node is "ready" for a tier when every type in `consumes` is present in `ctx.primary` or `ctx.secondary`. Because each tier runs to completion before the next begins, every lower-tier output a node depends on is present by the time its tier is evaluated.

```python
for tier_num in sorted(nodes_by_tier):
    ready = [n for n in nodes_by_tier[tier_num] if n.all_secondary_deps_satisfied(ctx)]
    results = await asyncio.gather(*[n.run(ctx) for n in ready])
```

All ready nodes in a tier run concurrently. Coordinator-injected primaries are always pre-populated and never block readiness.

### NodeContext

```python
@dataclass
class NodeContext:
    primary:   dict[type, Any]    # translator + coordinator-injected primary data
    secondary: dict[type, Any]    # node outputs — accumulated tier by tier
    config:    SunSaleConfig      # tariff + battery config
    now:       datetime

    def require(self, t) -> Any   # raises MissingDependencyError if absent
    def get(self, t) -> Any | None  # returns None if absent (optional deps)
```

---

## 5. Layer 3 — Inverter control module, driver seam, and output adapters (outbound)

**Files:** `outbound/inverter_control_module.py`, `outbound/driver.py`, `outbound/driver_factory.py`, `outbound/solis_driver.py`, `outbound/solis_dispatch_driver.py`, `outbound/heartbeat.py`, `outbound/entity_control.py`, `outbound/storage_mode_specs.py`, `outbound/inverter.py`, `outbound/export_guard.py`, the `*_driver.py` vendor modules.

**The driver seam.** Platform-specific control lives behind two protocols in `outbound/driver.py`:

- `InverterDriver` — the minimal platform-neutral surface: `apply_mode`, `hold`, `shutdown`, read grid power, report grid presence (`grid_available`, `grid_status_entities`).
- `InverterControlDriver` — adds what the control module orchestrates against: `spec_for` / `declared_spec` / `control_surface` / `capability` / `decode_observed` / `observe` / `observed_raw_state`. **All per-platform register knowledge lives behind these** — the control module's verify/reconcile loop never names a register. Liveness is a driver concern: the module only calls `hold` each holding cycle, and a driver whose hold is volatile runs its own `Heartbeat` (`outbound/heartbeat.py`).

`outbound/driver_factory.make_inverter_driver` is the single dispatch point: Solis returns `SolisDriver` (which wraps `InverterController` for register reads/writes and owns the `build_specs` / `decode_mode` table in `storage_mode_specs.py`), or `SolisDispatchDriver` (wrapping it, forced modes through the Remote Dispatch block) where the inverter supports it; Huawei / SolaX / Sungrow / GoodWe / Deye return an `EntityControlDriver` (`entity_control.py`) built from a neutral entity/service map (implemented, **untested against hardware**); every notes-only (Fronius / SMA / Kostal) or unknown platform falls back to a telemetry-only `SolisDriver` wrapper whose `apply_mode` no-ops, preserving "read but don't write". (Battery telemetry is deliberately *not* on these interfaces — it lives in `inbound/battery_source.py`; see §3.)

**The control module is driver-neutral.** Dispatch is **not** event-driven and DAG nodes emit nothing — the `Schedule` already encodes the target `StorageMode` per slot. After the DAG run the coordinator calls `InverterControlModule.tick(...)` once per cycle, which runs **observe → plan → act → verify → reconcile** against the injected `InverterControlDriver`:

1. **Observe.** Read the live mode via `driver.observe`, compare against the last entry of the rolling `InverterModeHistory`. On a decoded change, append an `InverterModeChange` and prune samples older than start-of-yesterday (local time).
2. **Plan.** Look up the current `Schedule` slot and resolve its target mode into the driver's opaque spec via `driver.spec_for(mode)`.
3. **Act (write once, on change).** `driver.apply_mode` runs only on the cycle the resolved target *differs* from `last_commanded_mode` (a button press or a slot boundary). An unchanged engaged target re-asserts nothing beyond `driver.hold`, which is a no-op for a driver whose mode is a written setting and a re-assert for one whose hold is volatile (Solis RC: refreshes the RAM-only registers so the inverter does not expire the function).
4. **Verify.** After a commanded change the module re-reads the driver's control surface on a short schedule (+2 s, then every 5 s up to ~30 s), retries once on mismatch, and settles on `ok` / `mismatch`.
5. **Reconcile.** While the schedule holds the same mode, a *later* drift (inverter changed at its own screen, register slipped) is re-commanded after a debounce; a `mismatch` that later reads clean self-heals back to `ok`.

A **mode override** (`select.sunsale_mode_override`) is the single source of operator intent. When set, the dispatcher resolves the override as the target regardless of the automation switch; the switch only gates the *scheduler* path. A button press routes straight to `dispatch_override` (plan → act → verify) without a full coordinator refresh. The full state-machine contract is in [`control_loop.md`](control_loop.md); the Solis register details are in [`solis_control.md`](solis_control.md).

**Monitors.** `outbound/export_guard.py` holds two pure state machines, `ExportGuard` (battery export the schedule did not ask for) and `SocFloorWatch` (discharge at or below the minimum SoC under a passive mode). The coordinator feeds them from state-change events and the cycle, logs and notifies; they write nothing (see [`battery_export_guard.md`](battery_export_guard.md)).

---

## 6. Orchestration and update cycle

**Files:** `orchestration/coordinator.py`, `orchestration/cycle_steps.py`, `orchestration/persistent_store.py`, `orchestration/history_stores.py`, `orchestration/store_codecs.py`, `orchestration/price_backfill.py`, `orchestration/price_feed_watchdog.py`, `orchestration/debug_view.py`

`SunSaleCoordinator` is a `DataUpdateCoordinator` subclass with no `update_interval`: a wall-clock-aligned tick (`async_track_utc_time_change`, every `UPDATE_INTERVAL_MINUTES` plus every schedule-slot boundary) drives `async_refresh`, so the cycle that activates a slot runs at the boundary. A tick that finds a cycle still running is skipped with a warning and queues one more cycle (one at most, however many ticks are skipped) that runs as soon as the running one ends, so a slot boundary that fell inside a long cycle is still dispatched at once.

`async_setup()` (once at integration load):

1. Build `TariffConfig` (`inbound/tariff.py`), `BatteryConfig` and `SunSaleConfig` from the config entry.
2. Resolve the inverter entities (`inverter_entity_resolver`), instantiate `InverterController`, select the `BatterySource`, and build the `InverterControlDriver` via `driver_factory.make_inverter_driver` (Solis register driver / dispatch driver / entity-driven vendor driver / telemetry-only fallback).
3. Build the translator list, DAG node list, `DagEngine`, and `InverterControlModule` (injected with the driver). The export-guard and SoC-floor monitors are created with the coordinator.
4. Load every store. A payload the codec cannot decode starts that store empty with a warning, after one copy of the raw payload is written to the sibling `<key>_rejected` store (`decode_rows` drops and counts undecodable rows of a stored list); a file the storage layer cannot read at all raises `StoreReadError`, which setup turns into `ConfigEntryNotReady`, so an empty start can never overwrite good data. `async_shutdown` first waits (bounded, 30 s) for the cycle that is running, then flushes every store's pending delayed save, so a reload loses nothing and a deleted entry's files are not rewritten after removal; a cycle that resumes after unload began returns before it dispatches or saves. The rolling sample histories (PV power, both grid-power directions, derived cross-stream sample) are declared once in `history_stores.py:HistoryStoreSpec`; the singleton stores (yesterday prices, consumption-daily buckets, price-peak history, price-curve history, monthly-bill state, inverter-mode history, counter snapshots, baked-observed history, the sell and buy running averages) are declared in `store_codecs.py:SINGLETON_STORE_SPECS`; the capacity estimator is bespoke. Store keys retired by a release (`RETIRED_STORAGE_KEYS`) are deleted at setup; `async_remove_entry` (in `__init__.py`) deletes every store file of an entry the user removes, and only then.
5. Fetch settled prices and past weather once to warm the shape learner (`price_backfill.py`; the only internet client; silent on failure).
6. Assemble the cycle steps (`cycle_steps.py`) and, last, arm the subscriptions (mode-register changes, export-guard inputs) and the aligned tick: nothing that can fail runs after a listener exists, and a failed setup shuts the coordinator down again (`__init__.py`).

The user-set schedule knobs live in one object, `coordinator.knobs` (`ScheduleKnobs`, a `slots=True` dataclass so a misspelt field raises); the switch and number entities write it by field name, and `read_schedule_knobs()` returns the per-cycle copy that `SchedulePolicyStep` clamps into `SchedulePolicy`.

`_async_update_data()` (every cycle):

1. **Translate** — `run_translators(...)` runs all translators in parallel; collect the `primary` dict.
2. **Price-feed watchdog** — guarded; reloads the owning integration of a dead price sensor, or raises a repair issue (`price_feed_watchdog.py`).
3. **Assemble primaries** — for each `CycleStep` in order: `seed` (infallible) fills its primary values from the stores, then `persist` (guarded: a failure logs and the cycle continues) appends/rotates/saves. Steps: yesterday rotation, sample histories, derived sample, recorder resample, pre-rollover snapshots, weather, stored primaries (baked history, monthly-bill state, price history, price-curve history, mode history, sell/buy averages), consumption-daily buckets, capacity estimation, `SchedulePolicy`.
4. **DAG run** — `DagEngine.run(primary, config, now)` executes the tiers; returns the `secondary` dict. The schedule's DP solve runs in a worker thread (`asyncio.to_thread`) so the event loop keeps serving Home Assistant.
5. **Inverter control tick** — `InverterControlModule.tick(...)` (observe → plan → act → verify → reconcile). A dispatch failure is logged and never blanks the sensor set.
6. **Post-DAG bookkeeping** — guarded, after the dispatch: bake yesterday's observed series once per (date, side) (`observer/bake_in.py`), fold the running averages, save the monthly bill, price history and price curve.
7. **Build sensor dict** — map type-keyed `secondary` entries to the string-keyed dict the sensors read (`"pricing"`, `"forecast"`, `"calculation"`, `"schedule"`, `"battery_state"`, `"battery_status"`, `"battery_runtime"`, `"degradation_cost"`, `"estimated_capacity"`, `"profitability_score"`, `"price_level"`, `"price_forecast"`, `"observed_generation"`, `"observed_grid"`, `"observed_consumption"`, `"observed_losses"`, `"forecast_error"`, `"monthly_bill"`, `"today_*_live_kwh"`, the history entries, …).

The coordinator contains no domain computation — it owns the schedule, the stores, and the string↔type bridge to sensors. The verify loop runs on `async_call_later` *between* ticks and pushes an `on_state_change` callback so the panel tracks it in real time.

`debug_view.py` registers an HTTP view at `/api/sun_sale/debug` exposing the most recent `primary` / `secondary` / inputs / outputs as JSON for `tools/integration_check.py`.

**Panel.** `__init__.py` registers one sidebar panel per entry and serves the integration's `www/` directory under `/sun_sale` (`sun-sale-panel.js` and the vendored `echarts.min.js`, ECharts 5.5.1; the panel loads it from there, not from a CDN, and retries the load every 15 s). The panel reads only the attributes the sensors publish for it (`tests/test_panel_attributes.py`).

---

## 7. Node reference

The Tier column is illustrative — tiers are derived from the `consumes` (+ `consumes_optional`) / `output_type` graph at construction (§4), not declared on the node.

| Node | Tier | Consumes | Produces |
|---|---|---|---|
| `PricingNode` | 1 | `PriceFeedData`, `YesterdayPrices` | `PriceSeries` (72h) |
| `BatteryStateNode` | 1 | `BatteryReading`, `EstimatedCapacity` | `BatteryState` |
| `BatteryStatusNode` | 1 | `BatteryReading` | `BatteryStatus` |
| `BaseLoadProfileNode` | 1 | `ConsumptionDailyBuckets` | `BaseLoadProfile` |
| `PriceLevelNode` | 2 | `PriceSeries` | `PriceLevelSeries` |
| `PriceForecastNode` | 2 | `PriceSeries` | `PriceForecast` |
| `GenerationNode` | 2 | `SolarData`, `PriceSeries` | `GenerationSeries` |
| `ObservedGenerationNode` | 2 | `PvPowerHistory`, `PriceSeries`, `BakedObservedHistory` | `ObservedGenerationSeries` |
| `ObservedGridNode` | 2 | `GridImportPowerHistory`, `GridExportPowerHistory`, `PriceSeries`, `BakedObservedHistory` | `ObservedGridSeries` |
| `ObservedConsumptionNode` | 2 | `DerivedPowerHistory`, `PriceSeries`, `BakedObservedHistory` | `ObservedConsumptionSeries` |
| `ObservedLossesNode` | 2 | `DerivedPowerHistory`, `PriceSeries`, `BakedObservedHistory` | `ObservedLossesSeries` |
| `DegradationNode` | 2 | `BatteryState` | `DegradationCost` |
| `BatteryRuntimeNode` | 2 | `BatteryStatus`, `BaseLoadProfile` | `BatteryRuntimeEstimate` |
| `ProfitabilityNode` | 2 | `PriceSeries`, `PriceHistory` | `ProfitabilityScore` |
| `CalculationNode` | 3 | `PriceSeries`, `GenerationSeries` | `CalculationResult` |
| `ForecastErrorNode` | 3 | `GenerationSeries`, `ObservedGenerationSeries` | `ForecastErrorSeries` |
| `MonthlyBillNode` | 3 | `PriceSeries`, `ObservedGridSeries` | `MonthlyBillResult` |
| `ScheduleNode` | 4 | `PriceSeries`, `CalculationResult`, `GenerationSeries`, `BatteryState`, `DegradationCost`, `BaseLoadProfile`, `SchedulePolicy` (+ optional `ProfitabilityScore`; read with `ctx.get`: the primaries `InverterModeReading`, `RunningSellAverage`, `RunningBuyAverage`, `DerivedPowerHistory`) | `Schedule` |

There is no `ChargingProfileNode` — the SoC-bucketed DP in `ScheduleNode` subsumes the old solar-disposition stage. Dispatch happens post-DAG via `InverterControlModule.tick()`, not via events.

---

## 8. Data contracts

All types are dataclasses in `contract/models.py`. Frozen unless they're mutated in place by the coordinator.

### Primary data (selected; in `NodeContext.primary`)

| Type | Origin | Key fields |
|---|---|---|
| `PriceFeedData` (`NordpoolData` alias) | price-feed translator | `entries: list[PriceEntry]`, `resolution: timedelta` |
| `YesterdayPrices` | Coordinator | `entries: tuple[PriceEntry, ...]` (empty when stored date ≠ yesterday) |
| `SolarData` | `SolarTranslator` | `entries` |
| `BatteryReading` | `BatteryTranslator` | `soc`, `power_kw`, `grid_power_kw`, `household_load_kw` |
| `EstimatedCapacity` | Coordinator (`CapacityEstimator`) | `value_kwh: float` |
| `*History` / `BakedObservedHistory` / `DerivedPowerHistory` / `ConsumptionDailyBuckets` / `CounterSnapshotHistory` / `PriceCurveHistory` / `MonthlyBillState` | Coordinator (`cycle_steps.py`) | rolling persisted samples and records re-injected each cycle |
| `RunningSellAverage` / `RunningBuyAverage` | Coordinator (stores) | the persisted realized-price averages the planner's gate and precharge read |
| `WeatherForecastData` | `WeatherTranslator` (cached by `WeatherStep`) | daily wind / temperature / cloud cover for the price forecast |
| `SchedulePolicy` | Coordinator (`coordinator.knobs`, switches/numbers) | mode-change penalty, profitability tilt, terminal-value discount, allow-* flags, gate / floor / precharge / load-reserve settings |

### Secondary data (in `NodeContext.secondary`)

| Type | Produced by | Key fields |
|---|---|---|
| `PriceSeries` | `PricingNode` | `slots: tuple[PriceSlot, ...]` (72h), `resolution`, `computed_at`; helpers `slot_at(t)`, `window(t1, t2)` |
| `BatteryState` | `BatteryStateNode` | `soc`, `estimated_capacity_kwh` |
| `BatteryStatus` | `BatteryStatusNode` | `total_capacity_kwh`, `max_charge/discharge_power_kw`, `soc`, `remaining_capacity_kwh` |
| `GenerationSeries` | `GenerationNode` | `slots: tuple[GenerationSlot, ...]`, `primary`, `overlays`, `computed_at` |
| `DegradationCost` | `DegradationNode` | `value_kwh` |
| `CalculationResult` | `CalculationNode` | `slots` (`SlotDecision`: `start`, `end`, `expected_solar_kwh`), `computed_at` |
| `Schedule` | `ScheduleNode` | `slots: list[ScheduleSlot]` (each carries target `StorageMode`), `total_expected_profit_eur`, `degradation_cost_per_kwh`, `computed_at`, and the optional `terminal`, `gate`, `precharge`, `feed_in_floor` records of the planning stages |
| `ObservedGenerationSeries` | `ObservedGenerationNode` | per-slot kWh; yesterday baked-in, today raw |
| `ObservedGridSeries` | `ObservedGridNode` | per-slot gross `import_kwh` / `export_kwh`, today totals |
| `ObservedConsumptionSeries` / `ObservedLossesSeries` | `ObservedConsumption/LossesNode` | synthetic per-slot kWh from the derived cross-stream sample |
| `BatteryRuntimeEstimate` | `BatteryRuntimeNode` | hours of household runtime from current SoC against the P10 baseload |
| `BaseLoadProfile` | `BaseLoadProfileNode` | 24 hourly P10 kW buckets from consumption-daily buckets |
| `ProfitabilityScore` | `ProfitabilityNode` | `score ∈ [0, 1]` (None until enough history), `today_peak_eur_kwh`, `today_class` |
| `PriceLevelSeries` | `PriceLevelNode` | per-slot cheap / normal / expensive class, per-day thresholds, `config` |
| `PriceForecast` | `PriceForecastNode` | per-day peak / trough statistics (`days`), `predicted_slots`, `error_slots`, `history_days`, `shape_days` |
| `ForecastErrorSeries` | `ForecastErrorNode` | per-slot `forecast_kwh` / `observed_kwh` / `error_kwh` (sign `observed − forecast`, curtailment-suspect slots `censored`), MAE / bias / MAPE, `matched_slot_count` |
| `MonthlyBillResult` | `MonthlyBillNode` | `slots` (live window), `carry_eur`, `yday_to_now_eur`, `total_month_eur`, `previous_month_eur` |

`PriceSlot` carries `buy_eur_kwh`, `sell_eur_kwh` (can be negative or zero), `spot_eur_kwh`, `sources` for diagnostics, and the provenance flags `priced` (a real market price) and `forecast` (a placeholder filled from the shape engine). `PriceSeries.priced_slots` is what anything that books money iterates; `plannable_slots` (priced or forecast-filled) is what the calculation and schedule use; `slots` is the whole grid. Sellability (the strict `> 0` check) lives downstream in `slot_physics` / `schedule`.

---

## 9. Key design decisions

**HA boundary.** HA imports are confined to the root entry points (`__init__.py`, `config_flow.py`, `sensor.py`, `binary_sensor.py`, `switch.py`, `select.py`, `number.py`), `orchestration/`, and the outbound writers (`outbound/inverter.py`, `entity_control.py`, `heartbeat.py`, `inverter_control_module.py`, `solis_driver.py`, `solis_dispatch_driver.py`). Inbound translators read `hass.states` but never import `homeassistant` — they work on a duck-typed `hass`. The inbound resolvers that scan the entity / device registry (`forecast_resolver`, `inverter_discovery`, `inverter_entity_resolver`, `inverter_sources`, `platform_profiles`, `solis_entity_resolver`, `observer/recorder_resample`) are the deliberate exceptions, allowlisted in `tests/test_architecture.py`. `contract/` and `pipeline/` never import HA. Every other module is pure Python and testable with plain `pytest`.

**One layer order, enforced.** `contract` < `ha_state`, `currency` < `inbound` < `pipeline`, `outbound` < `orchestration`, `setup_flow` < the HA entry points (§2). A unit imports only lower ranks, peers do not import each other, and the module graph has no cycle; `tests/test_architecture.py` checks all three over every import statement, function-level and `TYPE_CHECKING` ones included, and fails on a unit it has no rank for. Where a reader needs a writer's surface it defines the protocol (`InverterTelemetrySource`, `ModeObserver`) instead of importing the writer.

**Inbound owns the 72h pricing assembly.** The price translators emit today + tomorrow only; the coordinator supplies yesterday as `YesterdayPrices`; `inbound/pricing.build_price_series_72h` combines them and applies the tariff from `inbound/tariff.py`, which also owns the parsing of the stored price configuration.

**Tiers derived at construction, cycles caught there.** Tiers are computed by topological longest-path layering over the `consumes`/`consumes_optional`/`output_type` graph (`DagEngine._assign_tiers`), not hand-assigned. A dependency cycle raises `DependencyCycleError` at startup.

**Dispatch is post-DAG and event-free.** Pipeline nodes emit nothing; the `Schedule` carries the target `StorageMode` per slot and `InverterControlModule.tick()` actuates after the DAG.

**Write-once → verify → reconcile, not blind re-assert.** The control module writes only when the resolved target changes, then verifies the registers took and reconciles a later drift — instead of re-asserting the same mode every cycle (which wears flash and never confirmed engagement). RC-backed modes are the one exception, refreshed each cycle so the inverter doesn't expire them. See [`control_loop.md`](control_loop.md).

**Platform-neutral driver seam, both sides.** The control module speaks only `InverterControlDriver` (`outbound/driver.py`); the read path speaks only `TelemetrySignal` through the `inbound/telemetry/**` seam. Per-vendor register/entity knowledge is confined to a closed tuple — `{ Driver, Codec, bindings, Discovery, BatterySource? }` — registered at one dispatch point each (`driver_factory` / `discovery_for`). A new vendor is a reviewable checklist, not a per-file porting exercise. Solis (register-level) is the only hardware-verified platform; the entity-driven vendors are implemented but untested against hardware. See [`telemetry_seam.md`](telemetry_seam.md).

**SoC-bucketed dynamic programming.** The scheduler is backward DP over `(slot, soc_bucket)` cells with per-slot physics delegated to `slot_physics.simulate_slot`, so the planner and any diagnostics agree on energy flows for the same `(mode, slot)` pair. It replaced the earlier greedy pair-match + charging-profile stage.

**Coordinator-injected primary data.** `YesterdayPrices`, `EstimatedCapacity`, `SchedulePolicy`, the running averages, and every `*History` primary are stateful values the coordinator owns across cycles (loaded from `PersistentStore[T]`, appended-and-trimmed each cycle by the ordered `CycleStep`s) and deposited into `primary` before `DagEngine.run()`. This keeps DAG nodes stateless and the engine free of cross-cycle state.
