# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project aims to
follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Any behavior-affecting change bumps the `version` in
`custom_components/sun_sale/manifest.json` and adds an entry here — see
[`docs/RELEASING.md`](docs/RELEASING.md).

## [Unreleased]

## [0.12.4] — 2026-12-02

### Added
- **sunSale has its own icon.** A sun in the midday dip of hourly price bars (dear hours red, cheap hours green) now shows in Settings → Devices & services on Home Assistant 2026.3 and later. Older versions keep the placeholder.

## [0.12.3] — 2026-12-01

### Fixed
- **Installs updated to 0.12.2 failed to start.** The settings upgrade that folds the Load Reserve switch into Load Reserve Days read the old switch's saved state through a Home Assistant call that Home Assistant 2026.11 no longer has, so every sunSale entry showed "migration error" after the restart and nothing was planned or dispatched. The upgrade now reads the saved state in a way every supported Home Assistant version has. After updating, restart Home Assistant: an entry in migration error is not retried on its own, and it keeps its settings, so the upgrade then runs as intended (a switch that was off becomes 0 days, one that was on keeps its days). Home Assistant forgets the saved state of a switch that no longer exists after 7 days, so restart soon after updating.

## [0.12.2] — 2026-12-01

### Changed
- **The Load Reserve switch is gone; Load Reserve Days (0-6) alone turns the house reserve on and off.** 0 means no house reserve (the new default), 1 to 6 hold the house load of that many days after the end of the plan, as before. The range used to start at 3 and the switch had to be on. Existing installs are converted on the first start after the update: an install whose Load Reserve switch was off (or had no saved state) ends up at 0 days, and one whose switch was on keeps its saved days. The `switch.<device>_sunsale_load_reserve` entity is removed, so automations that used it must set the Load Reserve Days number instead. The debug view's `schedule_policy` no longer has `load_reserve_enabled`.

## [0.12.1] — 2026-11-30

### Changed
- **Use Standby is switched off once when an existing install upgrades.** Use Standby used to default on, and its saved state would otherwise opt every existing install into the inverter power-off. The first start after this update turns it off; switch it on again to use it. A new entry starts off. The planner no longer holds the battery idle: in 0.12.0 StandBy held it (no discharge, solar charging allowed) at any hour, but with Use Standby off the battery now feeds the house whenever it has charge, and with it on the inverter powers off at night instead.
- **The manual `stand_by` override exists only while Use Standby is on.** The mode override offers `stand_by` only then, switching Use Standby off releases an active `stand_by` override back to sunSale's schedule, and a saved `stand_by` override comes back as sunSale while Use Standby is off.
- **The start wake only trusts a power state reported since sunSale started**, so a value restored from before the start never causes a power write; it is retried each tick until one is reported.
- **Backup / EPS behaviour while the inverter is powered off is unverified.** Do not enable Use Standby where the backup port feeds loads that must stay powered.
- **StandBy is now the inverter's power-off, and the planner offers it at night, at any charge.** StandBy is planned only in slots where the sun is below the horizon at the start and the end (computed at the Home Assistant home location, never from the solar forecast), at any battery charge, and only where powering off beats keeping the inverter on by more than a rounding error, so a tie keeps it on. It is modelled as a power-off: no solar, the battery untouched, the house on the grid. At the minimum charge, where the battery gives the house nothing either way, a night slot powers off unless keeping the inverter on earns something (forecast solar still counts), and not inside a buy-order window. In daylight the planner never picks StandBy. If the driver cannot power the inverter off, there is no home location, or Use Standby is off, StandBy is not planned and the plan is the one without it. The debug view shows `schedule_policy.effective.power_off_available`, `latitude`, `longitude` and `min_soc`, and the schedule deep check flags a `stand_by` slot with the sun above the horizon.
- **On Solis, StandBy now powers the inverter off, and sunSale powers it back on.** StandBy writes the hold registers (0 A discharge, export 0, after releasing any running dispatch) and then shuts the inverter down through its power switch (register 43007); once sunSale has powered the inverter off, any other mode boots it before its own writes, a forced charge or discharge before the dispatch block. The power state is a verified control row (`power_state`: 222 off, 190 on) and a powered-down inverter reads back as StandBy. Nothing is ever written to the power switch while its state reads unknown or unavailable. While Use Standby is on, a manual `stand_by` override powers the inverter off at any time and charge. Other brands and a manually mapped Solis have no power control: their StandBy stays the 0 A hold, is never planned, and serves only the override.
- **sunSale powers the inverter back on only if it powered it off itself; an outside power-off is left alone until the next slot change.** On the first start, on every cycle in which it issues no command (automation off with no override, or no plan slot) and before the entry unloads or Home Assistant stops or restarts (best effort, bounded to 10 s, before it waits for a running cycle), sunSale powers the inverter on only if it powered it off itself; at a start it also does so when Use Standby is on or a `stand_by` override is active, since sunSale cannot know what powered it off before the restart. A power-off made from outside (the inverter's own screen, SolisCloud) is not repaired inside a slot, by a replan or by an override press; at the next slot change with automation on and no override it is powered on, or StandBy is re-sent if the plan says StandBy and the inverter is on. A power-on that sunSale sent and the inverter dropped is re-sent every cycle until the inverter reads on, and a power command follows sunSale's last command when the readback lags (StandBy right after a wake, or SelfUse right after StandBy). Nothing is written while the power state is unknown or unavailable. An HA outage while the inverter is powered down leaves it off until sunSale runs again.
- **Use Standby is off for a new entry.**

### Fixed
- **Discharge gate: the overfill stage no longer sells battery energy the sun will not refill.** It used to sell energy the battery would otherwise spend on the house inside the planning horizon, on installs where the battery covers the house at a poor efficiency, even with no sun to bring it back (live 2026-11-28: a 00:30 sale at 0.140 €/kWh between grid purchases at 0.29-0.30). It now keeps a sale only when, on the boosted sun, the plan stores the energy it sells as extra solar, short by at most one SoC step, and never with no solar refill.
- **The planner no longer buys from the grid early to keep a full battery idle.** It could plan grid charging on a full battery, where it buys nothing and only holds the battery while the grid feeds the house; reaching that idle state made filling up at midday look better than buying in the cheaper evening slots (live 2026-11-29: a midday buy at 0.277 €/kWh while 22:00-24:00 cost 0.234-0.248). Grid charging is now planned only where the battery can take a charge (not full, charge limit above 0), so the buy lands in the cheapest slots the planner sees, to within one SoC step. An armed precharge can now stop short of its target where keeping the energy to the end of the plan would only feed the house. A full battery covers the house through the inverter, or, with Use Standby on, is powered off in a night slot where that beats keeping the inverter on. The schedule deep check now flags a grid-charge slot planned at 0 kW.
- **Solis Remote Dispatch:** after a Home Assistant restart or entry reload during a forced charge or discharge, the next passive mode now stops the dispatch still running on the inverter instead of leaving it to the 20-minute failsafe. sunSale now stops any running dispatch when it commands a passive mode, including one started by SolisCloud.

## [0.12.0] — 2026-11-28

### Added
- **Buy order.** Enter the energy to buy (kWh) and within how many hours. sunSale buys it
  in the cheapest slots before then, on top of what the battery reaches without buying
  (the sun it stores, the house reserve), and the energy number
  counts down as the battery really charges from the grid. Once bought it is ordinary
  stored energy, which the planner may sell later.
- **The planner plans charging and discharging at what the battery accepts right now,
  re-read every cycle.** Solis reads the BMS charge and discharge current limits
  (amps times the nominal voltage) and the plan never budgets more than the smaller of
  that, the inverter's own ceiling and the configured power. The inverter is still
  commanded at the configured power. Other brands keep the configured power until their
  limit can be read; a manually mapped Solis has no such sensor and does the same.
  While the battery reports it accepts no discharge (0 A, typically near empty), the
  plan schedules no discharge until it reports more. The debug view shows the limits
  and the battery legs the last plan used under `pipeline.schedule_policy.effective`,
  and the capability deep check verifies the plan's legs against the BMS limits.
- **With Load Reserve on, the planner buys the energy the next days' house load needs
  whenever a slot is cheaper than what that energy saves the house later.** The saving
  is learned per install: it is lower than the battery's efficiency, because the
  inverter draws its own ~0.1 kW only while it supplies the house. It no longer sells
  that reserve for less than that saving. The debug view shows the stage under
  `outputs.schedule.house_reserve`, tags the slots it chose with stage 3, and the
  schedule deep check recomputes it.
- **The debug JSON names the sunSale version in each entry.** `GET /api/sun_sale/debug`
  entries carry `version`, the integration's manifest version.
- **The price level sensor can read "excess" and "emergency".** Five states now, in
  this order of precedence: `emergency`, `excess`, then the cheap / normal / expensive
  class. Excess means the battery will soon have more energy than it can use:
  either the battery is at or above a mark (default 50 % SoC) and the plan expects
  solar it can neither store nor sell for money before its SoC drops below the mark,
  or a negative buy price is ahead and the plan stays above the minimum SoC until it.
  Emergency means the inverter reports the grid down and the battery, on its learned
  capacity and the household's base load hour by hour (solar ignored), lasts less than a
  limit (default 24 h, at most 48 h, the length of the runtime estimate). Only slots
  with confirmed prices are looked at; there is no hours setting. The mark and the
  limit are on the Price level page. The Cheap price and Expensive price binary
  sensors and the sensor's attributes keep describing the price class. Emergency
  needs a grid-status signal (see below); with none, it never shows. The debug view
  carries the verdict as `pipeline.energy_alert` and the price-level deep check
  recomputes it.
- **The panel serves its chart library from the integration.** ECharts 5.5.1 is
  bundled with sunSale instead of loaded from the jsdelivr CDN, so the charts draw
  without internet access, and a failed load is retried every 15 s.
- **A second sunSale entry is refused for an inverter another entry already
  controls.** Two entries dispatching to one inverter fight over its registers. The
  check compares the vendor integration entry; a manually mapped set of entities is
  not checked, and an existing entry stays editable.
- **An optional "grid status" sensor on the inverter's power-sensors page.** Pick a
  binary sensor that is on while the grid is present and off when it is lost; sunSale
  follows it and shows it in the debug view as `inputs.grid_available`. Left empty
  (the default), sunSale uses the inverter's own status where its integration has one
  (Solis grid-fault bit 0, Huawei, SolaX, GoodWe, Sungrow, Deye) and otherwise never
  reports an outage. The price level's emergency state reads it.
- **The manual Solis form has the remote-control grid-adjustment select and
  timeout.** Both can be set by hand when the entities are not auto-detected.
- **The debug view names, for every charge-from-grid and discharge-to-grid slot, the
  stage that chose it.** `outputs.schedule.slots[].stage` is 1 (overfill), 2 (stock-up),
  3 (house reserve), 4 (buy order), 5 (sell bar) or 6 (profit), and `null` for every other slot. The schedule deep check
  fails a grid slot that carries none of them.

### Changed
- **The planner's house load is the hourly average of what the house and the inverter
  draw while the battery supplies them** (consumption plus inverter losses), no longer
  the quietest-days floor, which ran 2-4x below the battery's real overnight drain.
  Hours when the battery trades with the grid, or sits idle with the house on the grid,
  are not learned from. The plan, the load reserve, the precharge sun walk, the battery
  runtime sensor and the emergency level all use it. The learned history restarts
  once: for about a week the load is a single flat figure, until seven days are learned.
  The planner counts the inverter's own draw (about 0.1 kW) only while the battery
  supplies the house: when the house runs on the grid it buys only the house's load,
  and a stored kWh that supplies the house covers only the house's share of what it
  drains, so self-supply is valued at what it saves.
- **The schedule solve no longer stalls Home Assistant.** The planner's 0.2–0.6 s
  of CPU per cycle runs in a worker thread instead of on the event loop. It is
  also about 35 % faster with the discharge gate, feed-in floor and precharge on
  (passes now share the per-slot simulation results); plans are unchanged.
- **Three stores are no longer rewritten every cycle with identical content.** The
  yesterday/today price and solar buckets (about 38 KB per write), the monthly bill
  ledger and the daily price peaks are saved only when their value changes.
- **The dashboard, monthly-bill and pricing sensors publish only what the panel
  reads.** The dashboard drops `generated_at`, `battery_power_kw`,
  `solar_energy_entity_id` and `inverter_mode_now`, and the per-slot `forecast_w`,
  predicted-price `spot_eur_kwh` and price-error `error_eur_kwh`; the monthly bill
  drops `slot_count`, `computed_at` and each slot's `end`, `buy_eur_kwh` and
  `sell_eur_kwh`; the pricing sensor drops `resolution_s`, `computed_at`,
  `negative_sell_count`, `priced_slot_count`, `forecast_slot_count`, `min_buy`,
  `max_buy`, `min_sell`, `max_sell` and each slot's `end` and `spot_eur_kwh`. About
  8 KB of the dashboard, 15 KB of the bill (192 slots) and 6 KB of the pricing
  sensor no longer go to the recorder-excluded state and every open browser on each
  write.
- **The planner knobs live in one object.** The switches and numbers write one
  `ScheduleKnobs` instance on the coordinator, with defaults from one place; a
  misspelt knob name now fails instead of silently doing nothing. Entity ids and
  behaviour are unchanged, and restored states land as before.
- **The expected-profit sensor and the monthly bill's `last_reset` follow the local
  day and month.** They used the UTC date, so between local midnight and 02:00-03:00
  the profit figure covered the previous day, and the bill's statistics reset up to
  three hours after the local month turned. At the update the bill's reset moves once
  from the UTC to the local month start, so Home Assistant's long-term statistics may
  count the month-to-date bill once more at that moment; the sensor's own state is
  right, and later months reset on the local month start.
- **A deleted sunSale entry takes its store files with it** (all stored histories, the
  learned capacity and the running averages); they used to stay in `.storage`.
- **The planner's steps are numbered 1-6, each with its stated purpose in the
  documentation.** 1 Overfill, 2 Stock-up (the Precharge switch), 3 House reserve,
  4 Buy order, 5 Sell bar, 6 Profit. Plans are unchanged.

### Fixed
- **The debug endpoint no longer freezes Home Assistant for about a second while it
  builds its reply.** The event loop only captures the live readings; the reply is built
  and JSON-encoded in an executor job.
- **The week-ahead price forecast used a solar profile shifted by the UTC offset.**
  The sun's elevation for each local hour was computed as if the clock showed UTC, so
  the solar curve sat 2 h (winter) or 3 h (summer) off in Lithuania. The learned price
  shape was trained on that curve and retrains once from the stored price history on
  the first start after the update.
- **The panel tooltip no longer shows "24:15" after midnight.** In some browser
  languages the hour after midnight read as hour 24.
- **The manual-mapping forms for Huawei, SolaX, Sungrow, GoodWe and Deye show
  readable labels** instead of the raw field keys.
- **A failed start no longer leaves a second coordinator running.** The state-change
  listeners and the cycle tick were armed before the stores loaded and nothing shut
  them down when setup failed or the first refresh was retried, so each retry added a
  live coordinator cycling against the same inverter and files. They are armed last,
  and any failure after the coordinator starts shuts it down.
- **A store file in a shape this release cannot decode no longer stops sunSale from
  loading.** The entry used to stay in a setup error until the file was deleted by
  hand. Such a store now starts empty with a warning in the log, and a copy of the
  payload is kept beside it (`<name>_rejected`) so a downgrade can restore it; a bad
  row inside a stored list is dropped (and counted in a warning) instead of taking the
  whole list with it. A file the system cannot read at all (an I/O error) is not
  treated as empty: setup is retried and the file is left alone.
- **Deleting an entry within 30 seconds of a cycle no longer brings its store files
  back,** and reloading the entry no longer loses the last 30 seconds of saved state.
  Unloading now writes the saves still waiting.
- **A manual refresh no longer overlaps a running cycle.** The refresh service and the
  start-up refresh waited for nothing, so two cycles could run on the same stores and
  inverter at once; they now wait for the running cycle. A slot boundary that falls
  inside a running cycle is served by one more cycle right after it, instead of
  waiting for the tick five minutes later.
- **Unloading or reloading the entry waits for a cycle that is running** (up to 30 s)
  and stops it before it dispatches or saves. A cycle that was mid-way at unload used
  to carry on afterwards, restart the inverter's remote-control keep-alive against a
  plan the reloaded entry no longer held, and re-arm store writes after the flush.
- **Unload and failed setup retries no longer rewrite every store file.** Only a store
  with a save still pending is written; each unload used to write all stores twice, and
  a setup stuck on an unreadable store rewrote the files loaded before it on every
  retry. The retry message now names the unreadable store and the cause.
- **A failed setup no longer leaves the sidebar panel or the update and start-up
  listeners behind.**
- **An inverter whose sunSale entry switched platform is no longer counted as held
  by that entry.** The duplicate-inverter check ignored which platform the other
  entry uses, so the vendor key it kept from its old platform could refuse the same
  inverter for a second entry.
- **Saving the price-forecast page with no weather integration installed no longer
  turns the weather correction off for good.** Only picking "None" while weather
  entities exist does. A weather entity added later is picked up automatically. An
  "off" that an old release stored from the empty picker is healed by confirming the
  price-forecast page again while no weather entity exists (the empty picker); once a
  weather entity exists, pick it on that page instead.
- **The planner's base-load profile weights each hour by time.** It averaged the
  recorder's change-only rows per hour, so a burst of changes outweighed a value that
  stayed put (a test hour came out at 2.96 kWh against 0.75 kWh true). Hours are also
  judged complete by the time they cover, not by how many rows fell in them.
- **An empty price feed no longer doubles the slot length when a stored slot is
  missing;** the most common spacing is used.
- **The panel chart redraws at least every quarter hour,** also when nothing else on
  the dashboard changed (a prices-only install kept a stale now-line and bill line).
- **A setup failure after the panel registration no longer leaves the platforms set
  up** (the retry was refused until Home Assistant restarted); the platforms are
  forwarded last.
- **The deep check of the forecast no longer compares against an empty "yesterday".**
  The debug view's stored-yesterday input read attributes that no longer existed.
- **The price forecast no longer loses its memory at every local midnight.** The first
  cycle of each day rebuilt the stored price history and dropped the frozen
  prediction, the banked forecast-vs-actual errors and the learned shape state. The
  error chart lost its history, the forecast's confidence restarted from 1.0, the
  shape was relearned from the whole stored history, and a feed outage at midnight
  left no forecast to fill the day's unpriced slots.
- **A fresh install that starts on a weekend no longer predicts a free Monday.** A
  day type the forecast had not yet seen read as all zeros (0 EUR/kWh for 24 hours),
  which the planner took as free energy; it now borrows the first day type it has
  learned (workday, then Saturday, then Sunday).
- **The running bill no longer dips and jumps every quarter-hour.** The slot in
  progress was scaled down a second time (1.0 kWh imported in the first 10 minutes
  of a quarter-hour was billed as 0.667 kWh); today's cost, yesterday-to-now and
  the month total now count the energy observed so far in that slot.
- **The forecast-error strip no longer draws a spurious bar on the current slot.**
  The slot in progress was graded on its partial observation against its full
  forecast; it is now shown as pending until it ends, and stays out of the
  accuracy statistics until then.
- **A day with no priced slot no longer reads as the cheapest day.** During a price
  feed outage (or before the first fetch) the profitability score was 0.0, which
  applied the largest end-of-horizon charge-holding bias; it is now "no score", the
  neutral bias.
- **"No weather" on the price-forecast page now stays off.** The week-ahead price
  forecast still auto-detected a weather entity after "None" was picked; an install
  that never visited the page still auto-detects.
- **Observed generation, grid, consumption and losses per slot are time-weighted.**
  A value held for most of a quarter-hour now counts for as long as it was held,
  instead of once per recorded change (a burst of tiny changes used to outweigh a
  long steady load). The averaging is also much faster on long sample histories
  (≈ 5.6 s → 0.14 s for three days of about 100,000 samples). The running sell and
  buy averages of the discharge gate and precharge are computed from the same
  engine, so their daily fold now uses time-weighted prices too; the bar they set
  shifts slightly from the next daily fold when those switches are on.
- **The integration deep checks of observed generation and grid use the same
  time-weighted rule.** They flagged every past slot of an irregular sample stream
  each morning before the day's bake-in, and the generation check never compared
  energy at all (its slots carried no `end`; the debug view now publishes it).
- **A failing recorder no longer loses data for good.** After a recorder error the
  next cycle reads from where the last successful read ended, however long the
  outage; before, only about ten minutes were re-read.
- **Daily energy counters and "yesterday" totals in Wh or MWh are converted to kWh**
  (kWh sensors read as before).
- **A missing first slot in a price or solar forecast feed no longer changes the
  slot length of the whole series**; the most common spacing is used.

### Removed
- **The Load Reserve Extra (EV) number.** The buy order replaces it; automations that
  set it must move to the buy order. Its entity registry entry is removed at the next
  start.
- **`sensor.sunsale_forecast` and `sensor.sunsale_calculation`**, and the lockout
  windows, negative-sale kWh and notes only they published. Nothing in sunSale read
  them; the planner uses only the expected solar per slot, which stays. Their entity
  registry entries are removed at the next start.
- **Three history stores nothing read** (the inverter's generation counter and the
  grid import and export counters, about 80 KB written every cycle). Their files, and
  the files of the pre-rename average stores, are deleted at the next start.
- **The one-off grid-power backfill from the recorder at start-up.** The per-cycle
  recorder resampling covers the same window and sensors, including installs with only
  a signed grid sensor, on the first cycle after a restart.
- **The unread `day_class` of the week-ahead price statistics** (the debug view and
  the `price_today` … `price_d6` attributes no longer carry it).
- **The negative-price exposure figures of the week-ahead price forecast**
  (`negative_hours`, `negative_generation_kwh`, `absorbable_kwh`, `surplus_kwh` on
  each day of `price_today` … `price_d6` and the debug view) and everything that
  only fed them: the regression behind them, the forecast's battery-size and
  baseload inputs, the per-day solar total and the deep-check parts. Nothing in
  the planner or the panel read them. The daily peak and trough bands, confidence
  and the hourly predicted curve are unchanged.
- **Six per-day fields of the stored price history that nothing read back** (day
  class, the 1 h and 4 h peak and trough, the daily mean), plus the stored negative
  hours, negative generation and solar total. A stored history that still carries
  those keys loads as before and is rewritten without them.
- **The Forecast Quality section of the panel** (below Net Billing) and everything
  that only fed it: the running forecast-accuracy statistics by clear-sky level,
  sun height, sun bearing and days ahead; the fitted array size and orientation;
  and the array health verdict. Their data was never used by the planner. The
  matching dashboard-sensor attributes (`forecast_quality`, `array_calibration`,
  `solar_health`), the debug entries and the deep checks go with them. The
  per-slot forecast-vs-observed error overlay on the main chart stays. The two stores
  that held that data (`sun_sale_forecast_quality`, `sun_sale_array_calibration`) are
  no longer read or written; their files are deleted on the first start after the
  update.
- **The unused forecast reserve and forecast-correction settings**
  (`forecast_reserve_enabled`, `apply_forecast_correction`): no setup page ever
  offered them and the plan with them off is unchanged.


## [0.11.0] — 2026-10-27

### Added
- **Precharge Forecast Haircut number** (`number.sunsale_precharge_forecast_haircut`,
  0–50 %, default 0 = trust the forecast; a row in the panel's schedule drawer).
  The percentage the forecast sun is assumed to run high by when the precharge
  decides and buys: the sun-only walk counts `1 − haircut` of it, and the precharge
  pass plans on the same figure — the opposite bet of the overfill boost.
  `outputs.pipeline.schedule_policy.precharge_haircut_pct`.

### Changed
- **The planner's opt-in features are now four passes that append to one another**
  instead of masks on one DP plus re-solves from scratch. Each pass solves the DP
  again with the GridCharge / Discharge slots earlier passes chose *pinned*
  (`_run_dp(pinned=…)`), so it fills only the free slots and never takes one back,
  while the solar-routing modes are re-picked around them. Order: **1 overfill**,
  **2 precharge**, **3 sell bar**, **4 profit**. The DP still sizes every group of
  slots — nothing is forced by a rule, which is what broke the first gate on
  2026-10-11/12. With every switch off the plan is bit-identical to before.
  - **Overfill (discharge gate).** Stored energy is sold in the best-priced slots —
    under the running sell average too — as long as the boosted sun brings it back
    by the horizon end, so the room for a surplus that would be exported cheaply is
    made where it pays, and nothing the sun would not refill is sold. Reported as
    `outputs.schedule.gate.overfill_gain_eur`.
  - **Profit (discharge gate).** With the gate on, buy→sell and sell→buy pairs
    inside the known prices get slots even when the day's best sell sits just
    under the bar (live 2026-10-22, both installs: buy 0.151 at 22:45, sell 0.220
    at 09:00 against a 0.241 bar, a flat all-`self_use` plan before). Discharge
    opens down to the cycle cost and the plan so far's end SoC is held at the
    dearest sell, so a sale of stored energy with no cheaper way back is still
    withheld; a pass is kept only for a gain above €0.01. Replay of the live
    snapshots: the 64 kWh install is unchanged (+€0.409, same slots), the 42 kWh
    install ends one lump fuller (SoC 0.478 vs 0.400, ≈ €0.22 better under the hold)
    — the spread is thin, this is not a large number. Reported as
    `outputs.schedule.gate.round_trip_gain_eur`.
  - **Precharge now runs before the profit pass**, against the plan with no grid
    trades yet, so purchases the profit pass would make anyway no longer count
    toward the target: it buys the whole gap first and holds more at the end (test
    geometry: end SoC 0.73 vs 0.51, −€0.32 for the horizon). `precharge.peak_soc`
    is the peak before the pass. Precharge also plans on `solar × (1 − haircut)`;
    before, with the discharge gate on, its second DP planned on the *boosted* sun.
  - **The feed-in floor's overfill guard judges the final plan.** The passes run
    with the floor first and again without it when the final plan fills the
    battery — so energy a precharge bought counts as filling it.
  - `check_schedule` allows a below-average Discharge slot only when the overfill
    or the profit gain is positive (never below the battery cycle cost), and flags
    a negative gain or one reported with the gate off.
  A solve costs ≈ 0.2 s on 288 slots; gate + floor + precharge run ≈ 0.6 s (was
  ≈ 0.4 s). Contract in `CLAUDE.md` → *Discharge gate*, *Precharge*.

## [0.10.0] — 2026-10-16

### Added
- **Feed-in Above Average switch** (`switch.sunsale_feed_in_above_average`, off by
  default; a row in the panel's schedule drawer). With it on the planner offers
  FeedIn only in slots selling at or above `running sell average × round-trip
  efficiency − 2 × wear` — what a kWh stored now fetches when sold at the average.
  Below that, surplus solar goes into the battery (SelfUse stores first and
  exports only what does not fit) instead of being fed in at a few cents, because
  the plan cannot see past its horizon and a stored kWh can meet a better price.
  When the plan with the floor would fill the battery anyway, the surplus has to
  be exported regardless and the plain plan is kept (`overfill`). Live replay of
  2026-10-15 (39 kWh install): 15.2 kWh of midday feed-in at 0.063–0.15 €/kWh
  becomes stored energy, plan profit −€1.6 for the horizon, worth it if a stored
  kWh later sells above ~0.12 €/kWh. Reuses the running sell average (nothing new
  is persisted); reported on `outputs.schedule.feed_in_floor`, checked by
  `check_schedule`. Contract in `CLAUDE.md` → *Feed-in floor*.

## [0.9.1] — 2026-10-15

### Changed
- **The running buy / sell averages are now the prices the battery really traded
  at.** Both were the mean of *every* slot's price, so the buy average sat far
  above, and the sell average far below, anything the battery actually paid or
  earned (live 2026-10-15: buy 0.380 against sell 0.058, with the day's own
  means at 0.380 / 0.177). Each local day they now fold in *yesterday's*
  realized price: the kWh-weighted buy (sell) price — the formula price the
  chart shows, not the raw spot — of the slots in which the battery charged from
  the grid (discharged to it), read from the persisted battery and grid power
  samples (`inbound/observer/battery_trade.py`). A day with no such slot leaves
  the average alone. With no history at all they start from the lowest known buy
  price and the highest known sell price. The storage keys changed
  (`…_realized_sell_average`, `…_realized_buy_average`), so the previous values —
  means of every slot — are dropped on upgrade and relearned from yesterday at
  once. Needs the derived-power inputs (AC port + backup + PV sensors); without
  them there is no history and the averages stay at the seed. With the gate on
  every realized sale is at or above the sell average, so it can only drift up
  (and the buy one down under Precharge); `CLAUDE.md` records this.

## [0.9.0] — 2026-10-15

### Added
- **Running buy / sell averages on the panel.** A new line between the battery
  status and the generation forecast shows the two running price averages the
  plan was built with — the buy one Precharge buys under, the sell one Discharge
  Above Average sells above. Dashboard sensor attributes `buy_average_eur_kwh` /
  `sell_average_eur_kwh`, read off `Schedule.precharge` / `Schedule.gate`.
- **"Precharge Below Average" (opt-in, off by default).** For the dark months:
  when the forecast sun over the next **Precharge Days** (1–7) would not lift
  the battery to the **Precharge Target SoC**, the plan's own charging stops
  short of it, and a *confirmed* price slot still ahead buys below the running
  buy-price average, the planner buys the deficit (target minus the plan's
  peak) in the cheapest slots the plan left unused, as long as they are under
  the average — a plan that already peaks at the target is left exactly as it
  was. Like the discharge gate it forces no slot: the deficit is one more
  terminal tier in the single DP (`TerminalValuation.precharge_kwh` /
  `precharge_eur_kwh`, beside the load reserve; where the two overlap the
  higher price applies), so the DP picks the slots. The average is a
  second persisted figure, folded once per local day like the sell one
  (`0.9 × previous + 0.1 × today's mean buy`, `STORAGE_KEY_BUY_AVERAGE`). An
  estimated (forecast-filled) price never triggers it. New entities:
  `switch.sunsale_precharge_below_average`, `number.sunsale_precharge_days`,
  `number.sunsale_precharge_target_soc`; `outputs.schedule.precharge` and
  `outputs.schedule.terminal.precharge_*` in the debug view, with a deep check.

## [0.8.1] — 2026-10-12

### Fixed
- **"Discharge Above Average" no longer sells energy it then buys back, and
  makes room for the sun in the best-priced slots.** The second pass of v0.8.0
  forced Discharge into the highest-priced slots left over *before the first
  sunny slot*, with the planner free to refill the battery afterwards. On the
  night of 2026-10-11/12 that sold at 0.080 €/kWh at 23:05 and grid-charged at
  0.129 from 23:50, then shed the morning in the 06:45–07:30 slots
  (0.075–0.165) while 08:15–09:00 (0.157–0.193) stayed feed-in only; and the
  plan flipped at midnight, when "tomorrow" moved to the next day. The gate is
  now one DP: Discharge is still offered only at or above the running sell
  average, and the planner's policy is built on **every future slot's solar ×
  (1 + the Overfill Generation Boost)**, so it leaves room for a stronger sun by
  charging less from the grid and selling in the best-priced slots, on its own
  arithmetic. The reported SoC and profit still use the real forecast.
  `outputs.schedule.gate` loses `overfill_kwh` / `overfill_slots`.

## [0.8.0] — 2026-10-09

### Added
- **A "Discharge Above Average" switch: sell stored energy only at the better
  prices, and make room for tomorrow's sun.** Off by default. When on, the
  planner runs twice. *Pass 1* offers Discharge-to-grid only in slots whose sell
  price is at or above a **running sell-price average** — one persisted figure
  that moves once per local day to `0.9 × previous + 0.1 × today's mean sell
  price` (seeded from today's mean on a cold start). *Pass 2* takes tomorrow's
  generation forecast **plus the "Overfill Generation Boost" (default 20 %)**,
  subtracts the house load, and compares that surplus with the room the battery
  will have when the sun starts filling it (read from pass 1's SoC). What does
  not fit is the *overfill*; it is shed by turning the highest-priced slots pass
  1 left unused (before the sun arrives, above the battery cycle cost) into
  Discharge slots until their combined output covers it, limited to what the
  battery holds above its floor. A Discharge slot runs at the dispatcher's fixed
  discharge power, so the overfill is spread over *as many slots as it takes*,
  not given a smaller power per slot. The figure and the forced slots are in
  `outputs.schedule.gate` (and `check_schedule` verifies that no other Discharge
  slot sells below the average).

### Fixed
- **The setup pages no longer pre-select a sensor that only has a similar name
  for the grid-export / grid-import power rows.**
  On a solis_modbus install the *Inverter power sensors* page opened with
  `sensor.…_export_calibration` (the export offset register, always 0 W)
  pre-selected as the grid-export meter, and Confirm saved it. A directional
  grid-power sensor replaces the signed grid flow with no runtime fallback, so
  the export side read 0 W for as long as it was stored: Sodas showed 57 kWh
  exported on the inverter counter against 0.0 kWh in sunSale, a frozen export
  chart and a bill with no export revenue. Those two rows are now filled in
  only from a stored value or the platform's own resolution — an empty export /
  import row is correct and simply uses the signed flow — and the export
  offset and backflow limit rank last in the list like the other control
  registers. **An install that already saved the wrong sensor keeps it** (a
  stored pick is never changed behind the user's back): open *Inverter → Inverter
  power sensors* and set *Grid export power* to *Not set*.

### Removed
- **The "Household consumption counter today" source.** Nothing acted on it: the
  setup page stored it, a translator read it, and the value went no further than
  the debug view and the integration-check tool (baseload and the observed
  consumption series are derived from the power readings instead). The row is
  gone from *Inverter → Energy counters*, along with the translator, its
  `HouseholdConsumptionReading`, the `inputs.consumption_today_kwh` debug field
  and the `household_consumption` deep check. An install that had picked one
  keeps the stored key, which is simply never read.

## [0.7.2] — 2026-10-06

### Fixed
- **Grid charging put the grid ahead of solar and shed the panels.** GridCharge
  was a fixed *meter* import (Remote Dispatch `grid_import`): the inverter commits
  the grid to that import whatever the sun does, so PV could only ride on top of it
  and was shed. On sodas (2026-10-06) PV fell from 690 W to 59 W in one 20 s step
  — string at open-circuit voltage — as the import took hold, and was back at
  1.5 kW 8 s after the release. GridCharge is now a *battery* power target
  (`battery_charge`): solar fills the battery first and the grid imports only the
  difference. The planner's slot physics matches — solar covers baseload and then
  the battery, the grid tops up, and only solar beyond baseload plus the charge
  target is curtailed (it used to curtail all of it). Only affects installs
  driving the forced modes through Remote Dispatch; the RC register fallback is
  unchanged. **Verify on first engagement:** the battery must charge and PV must
  keep producing — the mode-2 sign is taken from `solis_modbus`'s mapping and
  pinned by its contract test, but has not been measured on hardware.
- **Grid charge commanded more than the inverter can carry, so nothing charged.**
  The GridCharge setpoint (RC / Remote Dispatch power target) was the battery's
  configured charge power, regardless of the inverter rating. On an 18 kW battery
  bank behind a 15 kW inverter the −18 kW target read back as 0 W on every
  poll — the mode and SoC window stuck, the write-through readbacks echoed the
  command, and the inverter sat in `grid_charge` for 8 h with the SoC flat. The
  setpoint is now the lower of the battery's charge power and the configured
  inverter rating (as Discharge already was). **Installs that left the inverter
  rating at its 10 kW default now grid-charge at ≤ 10 kW — set the real rating
  under Inverter → Platform.**

## [0.7.1] — 2026-09-29

### Fixed
- **Panel: Load reserve controls showed "entity not found".** The 0.7.0 load
  reserve entities are registered with the device name in front of the slug
  (`switch.<device>_sunsale_load_reserve`), and the panel only matched ids that
  start with `sunsale_`. Entity lookup and per-entry scoping now accept
  `sunsale_` anywhere in the id.

## [0.7.0] — 2026-09-29

### Added
- **Load reserve — stop selling at the evening peak what the house buys back
  overnight.** Charge left at the end of the plan used to be worth one flat
  figure (half the median sell price, ~6.5 c/kWh), so any evening sale beat
  keeping it. The DP then drained to the minimum at the last peak it could see,
  and the house bought its night and next-day load at 0.17–0.45 €/kWh. In winter
  that leaves the battery empty for roughly half of all hours.

  With the new **sunSale Load Reserve** switch on (default **off**), charge up to
  the household load that forecast solar will not cover over the next few days
  is valued at what buying that load would cost. **Load Reserve Days** (3–6,
  default 3) sets how many days, and **Load Reserve Extra** (kWh, default 0)
  adds energy on top of the house load — e.g. an EV charge the house-load
  profile never sees. A day the solar forecast does not cover is skipped, not
  guessed. When grid charging is allowed,
  that value is capped at the cheapest refill plus wear, so an evening sale
  followed by a cheap night charge still happens. Charge above the reserve keeps
  the old flat value, and the reserve can only make the planner hold more,
  never less. A backtest over last winter's prices recovered €10–27 per winter
  at ≤ €3 summer cost (docs/load_reserve_plan.md).

  The debug view shows the figures under `outputs.schedule.terminal`, and the
  integration check recomputes them. Pricing debug rows now carry the
  `forecast` flag, and `config` carries `round_trip_efficiency`.

## [0.6.3] — 2026-09-23

### Added
- **sunSale now recovers a dead price feed by itself.** Some price integrations
  — the HACS nordpool one among them — fetch inside `async_added_to_hass` and
  let the exception escape, so a single transient failure at Home Assistant
  startup aborts the entity add and the sensor stays `restored`/`unavailable`
  forever: no retry, no `ConfigEntryNotReady`, and the config entry still
  reporting `loaded`. It happened twice in three days on the author's own
  install (2026-09-20, no DNS at boot; 2026-09-23, an upstream HTTP 502), each
  time leaving the inverter with no plan for the rest of the day.

  `orchestration/price_feed_watchdog.py` watches the configured price sensor.
  After 15 minutes of an unavailable sensor it reloads the config entry that
  owns it — the one-step fix — up to three times, ten minutes apart. If the
  sensor is still dead it stops and raises a repair issue instead of retrying
  silently. Recovery retracts the issue and restores the full budget for next
  time. sunSale's own entry is never reloaded, and a fixed-price install or one
  with prices switched off is not watched at all.

### Changed
- **An unpriced slot is now filled from the price forecast instead of a
  fabricated zero**, and marked as such. `pipeline/price_fill.py` takes the
  shape engine's frozen prediction for the day, runs it through the same tariff
  formula a real slot gets, and writes it onto the placeholder with
  `forecast=True` (`priced` stays `False`). Three audiences, three views of the
  series: `priced_slots` for anything that books a fact (monthly bill, price
  level, profitability, the forecast's settled-day statistics), the new
  `plannable_slots` for calculation and schedule, and all `slots` for whoever
  needs the grid rather than the money.

  The practical effect is that the optimiser keeps producing a plan past the
  day-ahead auction edge and through a price-feed outage. Through the
  2026-09-23 outage both live systems sat on an empty schedule for the whole
  day, because the only thing calculation would look at was prices that were
  not there.
- **The forecast error is banked when the real prices override a fill**, not at
  the next local midnight when the day settles into the history. Tomorrow's
  error therefore appears the afternoon its auction publishes. The banked set
  is persisted, survives the prediction it came from, and feeds back into the
  forecast: a modelled day's confidence is now the horizon decay scaled by
  measured skill (mean absolute error as a share of the price level it was
  predicting), floored so a bad fortnight discounts the engine rather than
  erasing it.
- The pricing sensor publishes `forecast: true` on filled slots, plus
  `priced_slot_count` / `forecast_slot_count`; the panel draws a filled stretch
  on the dashed line rather than the solid one.

### Reverted
- **The 0.6.2 change that published only priced slots on the pricing sensor.**
  It cured the symptom — tomorrow's flat zero filler drawn as a real price —
  by dropping the slots entirely, which on 2026-09-23 left the chart with
  nothing but a dashed line from "now" onwards once the price feed died. The
  filler itself is the bug, and the forecast fill above removes it at source.
- **The 0.6.2 change pairing frozen predictions with live prices inside
  `_error_slots`.** The same result now comes from banking the error at the
  override, which also persists it and feeds it back to the engine.

The 0.6.2 inverter-mode-history fix (registry scans skipping disabled
entities) is unaffected and stays.

## [0.6.2] — 2026-09-23

### Fixed
- **Observed inverter mode read `unknown` forever on a newly added Solis
  inverter**, so its panel drew no mode history (self-use / discharge / …
  bands). solis_modbus registers its hidden 43110 readback *disabled* rather
  than not at all; the resolver matched that stateless entity and so never
  reached the enabled 33132 mirror fallback. Registry scans (Solis, the
  declarative platform profiles and the solar-forecast resolver) now skip
  disabled entities.
- **The next-day price forecast never appeared on the chart before the
  auction.** The pricing sensor published tomorrow's zero-spot placeholder
  slots as if they were prices, so the solid line ran to the end of tomorrow
  as a flat filler and the dashed forecast (which starts where the priced line
  ends) was dropped. The sensor now publishes only priced slots, and its
  min/max/negative-sell stats ignore the filler too.
- **Price forecast error now shows as soon as tomorrow's auction publishes**,
  pairing the frozen prediction with the live prices, instead of only after
  midnight when the day is settled into the history.

## [0.6.1] — 2026-09-22

### Added
- **The week-ahead price forecast is now an online shape engine, warm from the
  first cycle.** `pipeline/online_shape.py` predicts each day *in clock order*
  — a running level and silhouette per day type (workday / Saturday / Sunday),
  corrected by wind, solar, temperature, local holidays and neighbouring-zone
  holidays, each carrying its own 24-hour weight profile and a learned
  three-knot response curve — and the four published statistics are read off
  that one curve, so a predicted trough can no longer come out above its own
  peak. It learns from every settled day in `settle_days`: no batch fit, no
  solver, under 400 floats of state. Measured on 910 days of real Lithuanian
  day-ahead history with the daily-resolution weather a Home Assistant weather
  entity actually provides: **+23.8 % at D+1, +17.6 % at D+3, +12.3 % at D+7**
  against a trailing day-class climatology. No hourly forecast is needed —
  supplying one is worth 0.06 c/kWh — because the per-hour weight profiles
  carry the timing and irradiance is modelled from the site's coordinates.
- **Settled price history is backfilled at setup**, so a new install publishes
  a full week ahead immediately instead of after its first settled day.
  `inbound/price_backfill.py` fetches up to two years of day-ahead prices
  (Elering for LT/LV/EE/FI, Energy-Charts for the continental zones a country
  identifies unambiguously) and the matching day-ahead weather vintage from
  Open-Meteo, then replays them through the same learning loop. It runs once,
  only when the store is empty, and is silent-failing by design: an uncovered
  market or a failed request leaves the engine to learn as days settle. This is
  the only place the integration talks to the internet.

- **The dashboard draws the predicted day-ahead price, and its error once the
  auction settles.** While tomorrow is unpriced, the engine's own hourly curve
  appears as dashed buy and sell lines picking up where the settled ones stop
  (`forecast_price_slots`, tariff already applied). Once the auction publishes,
  each hour gets a translucent green/red rect spanning forecast → actual
  (`price_error_slots`), read exactly like the solar forecast error above it.
  The prediction is frozen when it is made and never re-run in hindsight, so
  the error shown is the forecast that was actually published. Both series are
  for visualisation only — nothing in the pipeline reads either.

### Removed
- **The band-by-band ridge model and its skill gate are gone.** Fitting four
  rank statistics independently, then repairing the contradictions and gating
  the result on one pooled skill score, is replaced entirely by the curve the
  shape engine predicts. `PriceForecast.model_skill` / `.model_weight` and the
  `climatology` stat source are no longer published; `shape_days` — the settled
  days the engine has learned from — takes their place in the debug view, the
  sensor attributes and the integration check. The
  `PRICE_FORECAST_{MIN,FULL}_SKILL`, `_MAX_MODEL_WEIGHT`, `_SKILL_WINDOW_DAYS`,
  `_MIN_MODEL_DAYS`, `_TRAIN_DAYS`, `_MIN_CLIMATOLOGY_DAYS` and `_RIDGE_LAMBDA`
  constants are removed with it.

### Changed
- `PriceDayRecord` now stores each settled day's 24 hourly prices (~35 KB at
  the existing 400-day retention) and its forecast cloud cover; records written
  earlier carry `None` and are skipped rather than migrated.
  `PRICE_FORECAST_VINTAGE_LEAD_DAYS` moves from 2 to 1, because the engine
  trains on what it predicted a day ahead.

### Fixed
- **Remote Dispatch now names the inverter it is for, so forced modes work on a
  multi-inverter install.** `solis_modbus`'s `solis_dispatch` /
  `solis_dispatch_stop` services refuse to guess a target once more than one
  Solis config entry is loaded (`_resolve_controller`: *"Multiple Solis
  inverters configured — specify the 'host' field"*). sunSale called them
  unaddressed and swallowed the resulting `ServiceValidationError`, so the
  44100 block was never written: `apply_mode` fell through to the register
  path, whose Discharge composition (43110 = 64, RC stood down) is
  byte-identical to FeedIn. Both installs sat in Feed-in priority at 0 W with
  every register row reporting `match` — adding a second inverter silently
  stopped the first one discharging too. Each payload now carries the `host` /
  `slave` of the config entry the dispatch readbacks come from (a serial
  inverter is addressed by its `serial_port`, which is what its controller uses
  as a host); an install whose entry cannot be resolved still calls
  unaddressed, which is what single-inverter installs always did.
- **The Storage Control word is read again on newly added inverters.** The
  canonical 43110 readback sensor is `hidden: True` upstream, which makes it
  disabled by default, so a `solis_modbus` config entry created after that flag
  landed never registers an enabled entity for it — older entries keep theirs
  only as a registry leftover. The role resolved to nothing, leaving
  `raw_state = None`, an observed mode of `unknown` and a permanently
  unverifiable 43110 row. The resolver now falls back to register 33132's
  mirror of the same word, which is enabled and polled faster; where both
  exist the canonical sensor still wins.
- **A control register's read-back is no longer pre-selected as a grid meter.**
  `solis_modbus` mirrors its writable dispatch import / export limits back as
  `power` sensors with state class `measurement`, and their names — *Dispatch
  Import Limit* / *Dispatch Export Limit* — match the grid-import / grid-export
  name hints exactly, so `inbound/inverter_sources.py` offered them *first* and
  pre-filled them on the "Inverter power sensors" page. Confirming that page
  bound the per-direction grid-power observers to a register sentinel
  (6 553 500 W = 6553.5 kW, identical on both directions), which put 1638.375
  kWh into every 15-minute slot of both directions and 11 696 € into one day of
  the monthly bill. A candidate whose name says *limit*, *setpoint*, *target*,
  *dispatch* or *threshold* now sorts last, is never pre-selected, and is
  labelled *a limit or setpoint, not a meter* — still offered, because the
  detection ranks and never filters.
  - Existing entries are not migrated: an install that already stored one keeps
    it (a visit to the page must never silently change a reading), so clear the
    row to fall back to the signed `grid_power_net` projection.
- **A dead price feed no longer takes the whole dashboard down with it.** The
  `PriceSeries` slot grid is what the generation and every observed series are
  resampled onto, so when the price sensor produced nothing the grid shrank to
  whatever days were left — on a permanently unavailable sensor, the persisted
  *yesterday* alone. Everything else followed it down: no forecast for today or
  tomorrow, an empty schedule, no price level, and charts showing yesterday and
  nothing since. The grid is now always padded out to the full local
  yesterday→tomorrow window, with the slots the feed had no price for marked
  `priced=False`.
  Found after a host restart with no working DNS left the Nordpool integration's
  sensor permanently `unavailable` (its entity raises on its first fetch inside
  `async_added_to_hass`, so it is never added and never retries — reloading the
  entry brings it back).
- **Nothing trades or bills on a price that was never published.** `priced=False`
  slots are skipped by `calculation` — the single choke point in front of the
  optimiser — and by the monthly bill, price level, profitability and price
  forecast. This also covers tomorrow before the day-ahead auction publishes:
  `_zero_fill_tomorrow`'s placeholders used to be priced as a real 0.00 €/kWh
  spot, which on a 15-min grid put 96 fabricated slots — two thirds of the
  horizon — into the optimiser's plan.
- **A 4× energy overstatement whenever the feed was empty.** `PriceSeries.resolution`
  was taken from the price feed even when that feed had no entries, so it
  reported the translator's unused 1 h default against a 15-min grid. The
  schedule and the price forecast both read it as `slot_hours`. It is now
  re-derived from the slots that exist. `tools/checks/pricing.py` gained a
  declared-resolution-vs-slot-spacing check so this cannot slip through again.
- **sunSale no longer holds up Home Assistant's startup.** `async_setup_entry`
  awaited a full coordinator cycle — Modbus reads plus a recorder replay —
  before returning, which put `sun_sale` in core's "blocking … wrap-up" warning
  and, with a slow inverter link, stretched startup badly. While HA is still
  starting the blocking first refresh is skipped; the existing
  `EVENT_HOMEASSISTANT_STARTED` hook runs the first cycle, and every entity
  already renders a `None` `coordinator.data`. A later reload keeps the first
  refresh and its `ConfigEntryNotReady` retry.
- **The `holidays` import no longer blocks the event loop.** The first lookup
  imported the package — a disk read — from inside a DAG cycle, tripping HA's
  blocking-call detector. The per-country cache is now warmed from an executor
  during coordinator setup.
- **The recorder stops rejecting the panel sensors.** `sensor.sunsale_dashboard`
  (~40 kB) and `sunsale_monthly_bill` (~18 kB) carry a whole pipeline bundle in
  their attributes, past the recorder's 16 kB ceiling — logged and dropped every
  cycle. The bundle sensors now declare `_unrecorded_attributes`, keeping their
  *state* recorded (so long-term statistics still work) without the churn.

## [0.6.0] — 2026-09-20

### Added
- **Forecast sensors are detected, and what each integration resolved to is
  shown.** *Solar forecast* now has three disjoint pickers: the integrations
  (unchanged), a list of forecast sensors **no integration covers** — the long
  tail of an unrecognised integration or a hand-built sensor — and the by-hand
  picker for the rest. All three merge into one de-duplicated list, so an array
  can never count twice. `detect_forecast_sensors` recognises a sensor by the
  per-slot data `SolarTranslator` actually parses (a `watts` dict or a
  `forecast` list — *not* `wh_period`, which it cannot read) and only offers
  "today" sensors, since the other days are reached by substituting that word.
  The form also names each chosen integration's resolved sensor, and says so
  when one resolved to nothing — previously a silent log line, so an array
  could contribute no forecast at all without anyone noticing.
- **The inverter's optional sources are detected.** The old *Energy counters and
  BMS* page asked for each sensor out of every sensor in Home Assistant. It is
  now two pages — *Power sensors and BMS* and *Energy counters* — whose every
  row lists the sensors found **on the inverter's own device**, pre-selecting
  what the platform already resolved, else what the user stored, else the best
  name match. `inbound/inverter_sources.py` locates the device from the
  platform's resolved role map and classifies the rest by device class, counter state class and a
  today/yesterday split. Every same-kind sensor is still offered — the hints
  only rank — so an unusually named sensor stays reachable, and **Other** opens
  a by-hand picker over the whole system for any row that needs it. With
  nothing detected a row keeps its plain entity picker.
- **The price forecast's weather entity is now visible and selectable.** New
  optional *Price forecast weather* page in the **prices** section (not the solar
  forecast, which is hidden without an inverter — weather feeds only the
  week-ahead *price* model, and a prices-only install is exactly where that
  matters). `inbound/weather.py:detect_weather_entities` lists every weather
  entity and marks the auto-detected one **in use now**; *None* turns the
  weather correction off and, unlike before, stays off. `CONF_WEATHER_ENTITY`
  was previously read at runtime with no form field anywhere, so which entity
  fed a dispatch-affecting forecast could be neither seen nor changed.
- **A dedicated battery BMS is picked as a device.** New optional *Dedicated
  battery BMS* page: choose the battery device and sunSale resolves its state of
  charge and pack power (`detect_bms_sources` over `BMS_SPECS`), then asks you to
  confirm them — a two-step pick instead of
  hunting two loose sensors on the old *Energy counters and BMS* page. A device
  publishing no state of charge is refused with a reason, because SoC is what
  puts the BMS in front of the inverter at all; confirming with no device removes
  a BMS again. The stored keys are unchanged, so `inbound/battery_source.py` and
  the coordinator are untouched. That page is now *Inverter power sensors*.
- **Price sensors are detected.** *Price source and sensor* now lists the
  sensors on the system that a price translator can read — recognised by the
  attributes each translator parses (Nord Pool `raw_today` / `today` +
  `tomorrow_valid`, ENTSO-e `prices_today` / `prices`, Octopus `rates` /
  `all_rates`, Amber `forecasts`) — and pre-selects the stored one, or the first
  found. Picking one sets both the source and the sensor. **Other** opens a
  follow-up form to pick the source and sensor by hand (also the way to leave
  the sensor blank with both prices fixed); a stored sensor that isn't detected
  opens on Other. With nothing detected the form is unchanged. Detection of the
  non-Nord Pool sources follows their documented schemas and is untested.
- **Export-price feeds are detected too.** Octopus export-rate sensors
  (`is_export`) and Amber feed-in forecasts (`channel_type: feedIn`; the entity
  id as fallback) are kept out of the price-sensor list and offered in their own
  *Export-price feed* list (plus *None*), pre-selecting the feed from the chosen
  price sensor's integration. A feed from another integration is refused
  (`export_feed_mismatch`), since the translator only reads its own. The
  by-hand export sensor field can now be cleared (it used to snap back to its
  stored value), and the page summary shows the export sensor.
- **Price level published to Home Assistant.** Every price slot's buy price is
  ranked within its local day and classed cheap / normal / expensive — the
  cheapest `price_level_cheap_share` / dearest `price_level_expensive_share`
  (defaults 25 % / 25 %), with optional absolute per-kWh limits overriding the
  rank, and a boundary tie group joining a class only when at least half of it
  is inside the share. The level is exposed as
  `sensor.sunsale_price_level`, the `binary_sensor.sunsale_cheap_price` /
  `sunsale_expensive_price` pair and the debug view's `pipeline.price_level`,
  re-evaluated on every quarter-hour boundary. sunSale controls nothing with
  it — automations and other integrations consume it — so it works on any
  install with prices, including a monitoring-only one. The new
  `check_price_level` integration check recomputes the classes from
  `pipeline.pricing`.
- **Prices are optional.** Leaving *Electricity prices* out of the installation
  makes sunSale a monitoring-only install: the coordinator builds no price
  translator, so pricing and everything downstream skip. Placeholder zero
  tariff values are written so setup stays constructible.
- `CONF_INSTALL_CAPABILITIES` and `contract/install_capabilities.py`: what the
  installation has (prices, inverter, solar forecast), derived at Finish from
  the completed setup sections. Entries created before have no stored
  capabilities and read as having everything, so existing installs behave
  exactly as before — no migration.
- **Seven config keys that no form could reach.** These were read at runtime but
  written by no setup page, so unless the Solis resolver happened to auto-fill
  them the features behind them silently did nothing:
  `inverter_entity_ac_port_power` + `..._backup_power` (without both, the
  observed **consumption and losses** series never run),
  `inverter_entity_battery_charge_energy` + `..._discharge_energy` (the
  **battery-capacity estimate** had no input and stayed at nominal),
  `inverter_entity_grid_import_power` + `..._grid_export_power`, and the three
  `inverter_entity_*_yesterday` totals (the **end-of-day bake-in** fell back to
  the pre-rollover snapshot). All are now rows on the new pages, so these work
  on every platform rather than Solis alone.
- **Price estimates in the panel's generation row.** Each upcoming day's pill
  now shows the week-ahead price forecast next to its generation estimate —
  the cheapest–dearest 1 h and 4 h spot price (`≈ 1h 0.021–0.190 · 4h
  0.035–0.160 €`), with the forecast source in the tooltip. The 4 h pair is
  left out while that band has too little history. It shows only while that day's auction is unsettled, so tomorrow's
  estimate disappears once its actual prices are published. Carried in the
  dashboard sensor's new `forecast_daily_price` attribute.

### Removed
- **The HA↔inverter clock-skew tracker.** `inbound/inverter_time.py`,
  `InverterTimeTranslator`, `InverterTimeReading`, `InverterTimeStep`,
  `CONF_INVERTER_ENTITY_INVERTER_CLOCK`, the `INVERTER_TIME_*` constants and
  `maybe_capture_snapshots`' `clock_skew_seconds` argument are gone. **No
  behaviour change**: the key was writable by no form, so every install was
  already on HA-local timing.
  It could not have worked on Solis anyway — solis_modbus publishes the clock as
  six independently-updating integer sensors, not the single datetime the
  translator required, and their update stamps were measured up to 20 minutes
  apart. solis_modbus also syncs the inverter clock itself, and the observed
  ~4-6 min drift is far inside the 29-minute snapshot window, so the capture
  always precedes the counters' reset. `tests/test_pre_rollover_snapshot.py`
  now pins that margin instead of the shift.
- **`CycleScratch`.** The clock skew was its only occupant, so the scratchpad
  went with it: `CycleStep.seed` / `persist` are now `(primary, now)`. Steps
  communicate through `primary` under the real contract types the DAG consumes;
  a step wanting an earlier step's value in a shape the DAG does not model takes
  a constructor-injected collaborator instead of a side channel.

### Changed

- **Setup is one menu tree instead of a fixed step ladder.** Home Assistant's
  setup dialog has one button per form and none on a menu, so navigation lives
  in menu rows. The first screen lists every section — *Electricity prices →*,
  *Inverter and battery →*, *Solar forecast →* (once an inverter is set up),
  *Installation name →* — with its ✓ / · / ○ state, plus an always-present
  **✓ Finish configuration**. When something is missing, Finish stays on the
  menu and says what. Confirming a page of a section adds it to the
  installation, and **✕ Remove** inside the section takes it out again (its
  values are kept).
- Each section is a menu of one-module pages. Prices: price source and sensor,
  buy price, sell price, price level, price-forecast weather. Inverter:
  platform and power ratings, battery, entity mapping, dedicated BMS, power
  sensors, energy counters. Every form's button reads **Confirm** and returns
  to the menu it was opened from; every menu has a **← Back** row.
- **Every form has a way back** — its last field is a *Confirm dropdown*
  (HA allows a form only one button): **✓ save and go back** (the default) or
  **✕ discard and go back** to the menu it came from, with nothing on that page
  saved, instead of cancelling the whole setup. So that discarding is never
  blocked by HA's "fill in all required fields" check, fields with no
  pre-filled value (battery capacity / price, manual entity mapping) are
  checked by sunSale itself and marked "Fill in this field."
- Only pages without a working default are required: the price source (while a
  price follows the market), each direction's formula, its grid fees and every
  schedule its structure needs, and the inverter's platform + battery +
  mapping. Price level, the price-forecast weather, the BMS, both source pages
  and the solar forecast are optional and never block Finish.
- A single auto-detected solis_modbus / vendor inverter is mapped as soon as
  the platform is confirmed, and the *Entity mapping* row is hidden.
- **Config flow and options flow share one implementation**, replacing the two
  near-duplicate step ladders. The options flow is the same menu tree opened on
  the entry: existing entries open in **Configure** with their sections already
  ✓ and can be saved straight away, and editing one page keeps every other
  stored value (the flow is seeded from the entry's data + options). The stored
  config is unchanged; no migration.
- **Solar forecast takes any number of arrays.** One form with a multi-select
  of forecast devices *and* a multi-select of forecast sensors, replacing the
  device picker / two-sensor fallback split. All selected forecasts are summed.
  Once saved, the sensor list (`solar_forecast_entities`) supersedes the two
  legacy keys; entries saved before keep their exact previous behaviour.
- **Setup errors are specific and land on the offending field.** Separate
  messages for each battery field (cycle life, charge / discharge power,
  voltage, min / max SoC, inverted SoC range) and for the currency code; the
  price-sensor error names the chosen source, and the unsupported-platform
  error names the platform.
- Internal: the setup menus live in a `setup_flow/` package — per-section form
  modules, per-section step mixins and a small hub. `config_flow.py` only binds
  them to Home Assistant.
- **Electricity prices: one simple formula per direction.** The tariff is now two
  independently configured price formulas — buy `(energy + markup + grid fee) × (1 + VAT)`
  and sell `(energy − deduction − grid fee) × (1 − tax)`. The energy is the market price
  from the chosen source (Nord Pool, ENTSO-e, Octopus, Amber) or a fixed price; with both
  prices fixed no price sensor is read at all. The grid fee has 1, 2 or 4 tariffs; with
  more than one, a switch-point schedule ("from HH:MM → tariff", up to six rows, wrapping
  past midnight) says which applies when — for workdays, plus optional weekend and
  public-holiday schedules (the `holidays` calendar for Home Assistant's country) — and
  optionally separately for summer and winter (configurable start dates). A dynamic sell
  price uses the separate live export feed (Octopus Outgoing, Amber feed-in) where the slot
  has one. Setup: the prices section is *Price source and sensor* (now also the currency),
  *Buy price*, *Sell price* and *Price level*; each price menu holds *Price formula*,
  *Grid fees* and the schedules its structure needs.
- **Removed from the price setup:** the synthetic time-of-use price source, the `schedule`
  and `feed` sell modes and the weekday / weekend fee-band lists — all expressible in the
  new model. Existing entries need no migration: flat fees, fee bands, sell mode and TOU
  source are converted on read into formulas with the same per-slot prices (distinct band
  fees become tariffs; absolute TOU / avoided-cost prices become a fixed zero energy price
  carried by the grid fee), and saving the options once stores the formulas and drops the
  legacy keys. Debug view: `inputs.tariff_config` is now the `buy` / `sell` formulas; the
  pricing deep-check mirrors the new formula, holidays and seasons included. The
  week-ahead forecast's export break-even uses the cheapest sell grid-fee tariff, and no
  break-even at all for a fixed sell price.

## [0.5.1] — 2026-09-11

Fixes for the 2026-09-09/10 over-discharge incident (analysis:
[`docs/battery_export_guard.md`](docs/battery_export_guard.md)).

### Fixed
- **Planner no longer hides a battery below `min_soc`.** The schedule's forward
  roll started from `max(min_soc, soc)` and every slot clamped its end SoC up
  to `min_soc`, so at a real 3 % the planner planned from 6 % and could command
  Discharge (a 10 kW export target) into an over-discharged battery. It now
  starts from the measured SoC and only lifts it by energy actually charged.
- **No export modes below `min_soc`.** While the battery sits under the floor,
  the forward roll replaces Discharge / Feed-in with Self-use (No-export at a
  negative sell price) so solar refills the battery.
- **Observed mode during Remote Dispatch.** A dispatch-driven Discharge /
  GridCharge was decoded from register 43110 alone and recorded as `feed_in`;
  it is now reported as the forced mode while the dispatch block holds a power
  target.

### Changed
- **Discharge cycle-cost gate.** Discharge is never scheduled in a slot whose
  sell price is below the battery cycle cost `2 × degradation / efficiency`
  (≈ 2 c/kWh on the reference install), independent of any forecast refill.
  Feed-in is unaffected.
- **Remote Dispatch carries a SoC floor.** Every `solis_dispatch` command sends
  `soc_min` = `min_soc` (rounded up), so the inverter itself stops a forced
  discharge at the planner's floor instead of the service default 0 %.
- **Remote Dispatch honours "Allow grid charging".** Every non-GridCharge
  dispatch command sends `allow_grid_charge` mirroring the switch (read at write
  time); GridCharge always permits it. Previously the firmware default
  (grid charge allowed) applied.

### Added
- **Battery-export guard (monitor only).** Trips when grid export exceeds PV
  by ≥ 1 kW for 120 s while a passive mode is commanded — battery energy
  leaving without being asked for. On a trip it captures the inverter's raw
  state (incl. the undocumented 33122 working mode), logs a warning and raises
  a persistent notification; nothing is written. A companion SoC-floor watch
  flags discharge at/below `min_soc` in passive modes. State is exposed as
  `export_guard` / `soc_floor_guard` on the observed-inverter-mode sensor and
  in the debug view, and validated by the new `check_export_guard` deep-check.
  Solis roles `operating_mode` (33122) and `dispatch_running_status` (34504)
  are resolved for the capture.

## [0.5.0] — 2026-08-27

### Fixed
- **Forecast-quality EMA buckets measured the last ~30 minutes, not months.**
  `_update_quality` looped over every matched slot on *every* coordinator cycle
  with no already-ingested guard, so each slot was absorbed ~288×/day. On the
  reference install this was exact: `group2["1"].n = 30526` ÷ 2 per cycle
  = 15,263 cycles ÷ 288/day = **52.997 days**, matching the horizon buckets'
  `n = 53`. With α=0.1 (memory ≈10 updates) the effective window had collapsed
  to **0.6 min** for the busiest bucket — the module docstring's claim that
  quality "accumulates over months" was false. Symptoms visible in the stored
  state: `bias_wh == mae_wh` exactly in 17 buckets (EMA collapsed onto a single
  sample) and R² pinned at the −9.99 clamp in 11. `ForecastQualityStore` now
  carries `last_ingested_slot_utc`; slots at or before it are skipped.
  Pre-existing per-slot buckets are unrecoverable and are dropped on load.

### Added
- **Solar geometry** (`pipeline/solar_geometry.py`) — NOAA solar position from
  `hass.config` latitude/longitude. Verified against an independent
  implementation of the Astronomical Almanac formulae: max deviation 0.008°
  across 2108 daylight instants.
- **Clear-sky reference and index** (`pipeline/clear_sky.py`) — measured output
  as a fraction of cloudless potential, which divides season and time-of-day out
  of the accuracy metrics.
- **Array calibration** (`pipeline/array_calibration.py`) — fits effective kWp,
  tilt and azimuth from baked generation history, then runs the *forecast*
  through the same geometry to derive the capacity the forecast provider appears
  to be configured with. Their ratio (`correction_factor`) answers "is my
  forecast's array the right size?" — a one-time configuration fix worth more
  than any runtime bias correction. Exposed under `pipeline.array_calibration`;
  advisory only, gated behind `CONF_APPLY_FORECAST_CORRECTION` (default off).
- **Array health** (`pipeline/solar_health.py`) — detects soiling, snow, new
  shading and dead strings by comparing the array against *its own past self*:
  the recent 7-day ceiling of the clear-sky index against a 90th-percentile
  baseline. Uses ceilings rather than averages because cloud can only push the
  index down, so the ceiling tracks hardware while the mean tracks weather. Works
  even though the forecast has no skill — it needs the error distribution to be
  stationary, not centred. Exposed under `pipeline.solar_health`. Known
  limitation: a week with no clear spell at all reads as `degraded`.
- **Forecast reserve** (`CONF_FORECAST_RESERVE_ENABLED`, default **off**) — sizes
  a battery reserve from the measured d0/d1 day-ahead RMSE and raises the DP's
  SoC floor by it, so the planner cannot sell down on the strength of solar that
  may not arrive. A *planning* floor only: it never forces a charge, and is
  clamped to the current SoC so a battery already below it is not stranded.
  Capped at 25 % of usable capacity — uncapped, the reference install's ~25 kWh
  d0 RMSE against a ~26 kWh pack would reserve the whole battery.
- `matched_slot_count` on `ForecastErrorSeries`. `slot_count` counts the whole
  forecast window including future slots carrying the `-1.0` "no data" sentinel,
  while the aggregate statistics are computed over matched slots only; summing
  `observed_kwh` across `slots` previously yielded a large negative number for a
  window half in the future.
- `check_array_calibration` deep-check + TUI widget, covering the fitted geometry
  and the health verdict, and verifying `correction_factor` really equals the
  ratio of the two capacities it is derived from.
- [`docs/forecast_calibration.md`](docs/forecast_calibration.md) documenting the
  whole seam.
- **Week-ahead price forecast** (`pipeline/price_forecast.py`) — daily price
  statistics for the next seven days, published on the same day axis as the
  existing week-ahead generation forecast so the two read together. Per local
  day: the mean of the highest and lowest 1 h and 3 h (`peak_1h/3h`,
  `trough_1h/3h`), the 3 h spread, the hours at or below the export
  break-even, and the PV energy expected to land in those hours. Days the
  day-ahead auction already covers are reported verbatim (`source="actual"`);
  the rest are predicted.

  `negative_generation_kwh` splits into `absorbable_kwh` and `surplus_kwh`.
  Headroom is deliberately the best case — the whole battery plus the load
  running through those hours — so surplus is the PV that will be produced into
  loss-making prices *even if the battery is empty by then*. That makes it a
  lower bound on unavoidable spill, and a forward-looking reason to sell
  earlier: if D+2 will spill 40 kWh no matter what, arriving at it full is a
  loss, and today's mediocre price is the best exit available. The split is
  reported as a pair or not at all — an install whose battery size is unknown
  gets neither half rather than a guessed one.

  The trough bands are not decoration. Measured on 20 months of Lithuanian
  prices, the winter change is **not** a collapse in volatility — January's
  3 h spread (0.158) was *higher* than July's (0.135) — it is a 4–5× rise in
  the **trough**: 0.083–0.087 in Jan/Feb against 0.017–0.032 in summer. What
  makes winter different is that refilling gets expensive, not that arbitrage
  stops working.

- **Skill-weighted model with a climatology floor.** The prediction is a
  trailing day-class median; a weather-anomaly ridge regression (wind through a
  turbine power curve, temperature, the install's own PV forecast, plus a
  weekend interaction) contributes only in proportion to its own measured
  out-of-sample skill against that baseline.

  This is a correctness requirement for a multi-region integration, not a
  refinement. Running one model, one specification, across eight European
  bidding zones: it is worth +31 % in DE-LU, +27 % in BE and +21 % in LT, but
  **−16 % in NO2 and −2 % in FR** — where hydro reservoir water value and
  nuclear availability set the price, weather explains nothing and adding it
  actively degrades the forecast. Skill correlates +0.75 with a zone's
  wind+solar share. Rather than configure per region, each install measures its
  own skill and the blend weight collapses to zero when it earns none.

  The skill floor (`PRICE_FORECAST_MIN_SKILL`) is a deliberate dead zone:
  across 30 synthetic histories with *no* signal whatsoever, 12 still scored
  positive skill by chance (max +1.9 %). Trusting any positive number would be
  selecting on noise.

- **Feature vintages** (`DayFeatureVintage`). Each day's model features are
  frozen two days ahead — the shortest horizon the auction does not already
  cover — and the settled record is written from that frozen row, not from the
  day's realised weather. Training on realised weather would flatter the fit
  offline and degrade in production, since forecast error at the serving
  horizon is a large part of the real uncertainty.

- **Weather translator** (`inbound/weather.py`) — reads any Home Assistant
  `weather` entity's daily forecast (auto-detected, or set via
  `CONF_WEATHER_ENTITY`). No API key and no new cloud dependency, so the
  integration keeps its `local_polling` character and works wherever the user's
  existing weather integration does. Weather is optional throughout: without it
  the forecast publishes its climatology baseline.

- **Price-curve history store** (`sun_sale_price_curve_history`) — rolling 400
  days of settled daily statistics plus their frozen feature vintages. The
  existing `price_history` store keeps only daily peaks, which is enough for
  the profitability percentile and nothing else.

- **`sunSale Price Forecast` sensor** — state is tomorrow's expected 3 h peak;
  attributes carry every day plus `model_skill` / `model_weight`, so how much
  the forecast is trusting its weather model is visible rather than implicit.
  The same per-day block is appended to the existing forecast sensor's
  attributes and to `pipeline.price_forecast` in the debug API.

- **`check_price_forecast`** integration check — recomputes settled days from
  `pipeline.pricing`, validates band ordering and spread consistency, bounds
  negative-price generation by each day's forecast total, verifies the
  absorbable/surplus split partitions it exactly, and asserts the skill guard
  holds (no blend weight without positive skill). The TUI surfaces the week's
  total surplus in the check's title line.

### Changed
- **Accuracy buckets are keyed on physical axes.** The old axes binned by
  absolute forecast kWh and by slot-index within the solar day, which conflate
  "low because it is dawn" with "low because it is overcast" — unrelated failure
  modes with unrelated fixes. Replaced by clear-sky index (10 % bins plus a
  ≥100 % overflow, whose population is the signature of a mis-declared array),
  solar elevation (5° bands, isolating air-mass error) and solar azimuth
  (15° bands, where fixed obstructions appear as bearing-specific deficits).
  `group3` is renamed `horizon` and its data is preserved across the migration.
- **MAPE is no longer tracked.** On PV it is dominated by near-zero slots — a
  0.36 kWh dawn slot missed by 0.86 kWh reports 239 % — so the aggregate
  measured how many dim slots a window held rather than forecast quality.
- The forecast-horizon chart now marks d2–d6 as informational: the DP plans only
  ~32 h ahead (bounded by the price series), so only d0/d1 can affect dispatch.
- `tools/checks/forecast.py` fails the forecast-quality check when any per-slot
  bucket's `n` exceeds a plausible per-day ingestion rate, so a re-ingestion
  regression cannot return silently.

### Notes
- The reproducible multi-region study behind these numbers:
  `tools/research/price_forecast_study.py`.
- Nothing in this release affects dispatch. The forecast is published and
  measured only; wiring it into the schedule's terminal value (in particular a
  refill-cost term from `trough_3h`) is deliberately left for a later release,
  once it has a track record on real installs.

## [0.4.4] — 2026-08-13

### Fixed
- **A commanded discharge could start a full cycle (5 min) late, ~40 % of the
  time.** `solis_dispatch` writes the Remote Dispatch block as two register
  writes — `44100/44101` (enable + failsafe), then `44105/44106` (control mode +
  power target) — but writing the enable is what puts the inverter *into* the
  dispatch state, and entering that state initialises mode/target to its own
  defaults (`1`/`0`). Whether the second write survives is therefore a race
  against the firmware's initialisation: when it loses, dispatch reads back
  **running with a zero power target** and the inverter exports nothing until
  the next holding tick re-pushes the same block 5 minutes later. On the
  reference install 12 of 30 discharge starts between 2026-08-07 and 08-13 were
  delayed by 305–350 s (the rest engaged in 6–52 s), costing a third of each
  affected 15-minute slot at exactly the priced peaks; the loss was caught
  directly on 2026-08-12 05:03, where a poll landed between the two writes and
  read `active=1, mode=1, target=0`. A **commanded** dispatch (mode change,
  reconcile, verify retry — not a routine hold, which has no enable edge under
  it) is now re-sent once, unconditionally, 10 s later; a second write with
  dispatch already running has no edge to race and has always stuck. Worst-case
  lag drops from ~5 min to ~10 s.

  The verify loop could not have caught this and was not extended to try: the
  `sensor.*_dispatch_*` readbacks are `solis_modbus`'s **write-through cache**,
  so they echo the commanded value within a second of the write and the real
  register value only surfaces on the ~10-minute poll. Verify read its own
  optimistic echo and reported `ok` while the inverter delivered 0 kW — which is
  why the repair is a blind re-write rather than a comparison.

## [0.4.3] — 2026-08-05

### Fixed
- **Slot activation lagged the slot boundary by a constant 0–5 minutes.** The
  coordinator polled on `DataUpdateCoordinator`'s `update_interval`, which
  re-arms relative to the *end of the previous refresh*, so its phase against
  the wall clock is set by whenever Home Assistant last started and never
  self-corrects. Because the 15-minute slot grid is a multiple of the 5-minute
  interval, that phase offset applies identically to **every** boundary: the
  reference install was cycling at `hh:mm:48` with `mm ≡ 2 (mod 5)`, so each
  new slot's `StorageMode` reached the inverter 2 min 48 s into a 15-minute
  slot — 19 % of every slot spent executing the previous slot's decision, at
  exactly the moments (price steps) the schedule was built around. Cycles are
  now driven by a UTC wall-clock-aligned tick on the `:00/:05/:10/…` grid, which
  by construction includes every slot boundary, so a slot's mode is dispatched
  at the instant it activates. The tick is skipped (with a warning) if the
  previous cycle is still running, and refreshes directly rather than through
  the debouncer, whose cooldown would give part of the lag back.

## [0.4.2] — 2026-08-05

### Fixed
- **Remote Dispatch exported past the configured export cap.** The dispatch
  power target was composed from the *declared* spec — the inverter rating —
  to escape the RC `number` entity's declared ±10 kW, which bounds a register
  the dispatch path never writes. But that also escaped the **export cap**,
  which is a real configured limit, and the cap does not save the write
  inverter-side either: `solis_dispatch` writes `0xFFFF` ("no system caps") to
  the dispatch block's own import/export limit registers (44103/44104), so a PCC
  power target *overrides* register 43074 rather than being clipped by it. The
  reference install exported **13.7 kW against a configured 10 kW cap** while
  every control row — including `export_limit_w` reading 10000 — reported
  `match`. The magnitude is now `min(inverter rating, configured export cap)`,
  applied only when discharging: the cap governs grid export, so it says nothing
  about GridCharge's import, whose magnitude is already the battery's own charge
  limit. The battery discharge leg is deliberately still not applied —
  commanding above what the battery can deliver is harmless, exceeding an export
  cap is a compliance question.

## [0.4.1] — 2026-08-05

### Fixed
- **A dispatch-capable install could be pinned to the RC path by a startup
  race.** `SolisDispatchDriver` support was decided once, at driver
  construction — but both halves of the gate depend on `solis_modbus` being
  further along than sunSale, and Home Assistant sets custom integrations up
  concurrently: the `solis_dispatch` service is registered during *its* setup,
  and the capability sensor sits on a SLOW poll group. On the reference install
  register 34502 read `0xAA55` throughout and every dispatch role resolved, yet
  `control_path` still came up `rc` and would have stayed there until the next
  restart. Support is now resolved lazily and a negative answer is never cached
  (it may be "not yet"), while a positive one is latched. The wrapper is always
  built for Solis; `capability()` — called every cycle — is what picks the
  change up, and it keeps the RC leg until dispatch is confirmed so the planner
  never budgets export the fallback cannot deliver.

## [0.4.0] — 2026-08-05

### Added
- **Solis Remote Dispatch driver** for the two forced modes. Where the install
  supports it — `solis_modbus` exposes `solis_dispatch` *and* the inverter
  advertises the capability on input register 34502 (`0xAA55`) — Discharge and
  GridCharge are commanded through the Remote Dispatch block (44100–44112)
  instead of the Remote-Control registers, as `grid_export` / `grid_import`
  meter-side power targets. Three things this fixes that the RC path could not:
  the deadman is **sunSale's to size** (`failsafe_minutes`, refreshed by the
  ordinary holding tick, instead of racing a ~5-minute firmware expiry that
  43282 cannot extend without register 43135); the writes are **raw registers**,
  so neither the `number` entity's same-value short-circuit nor its declared
  ±10 kW ceiling applies; and mode + power + failsafe land as **two atomic block
  writes** rather than a sequence any one of which can be dropped. Because the
  ±10 kW is an entity bound rather than a physical one, `capability()` drops the
  RC leg on this path — **planned peak export rises accordingly**, bounded now by
  battery current and the export cap alone.
  Passive modes keep the register path unchanged, and the driver wraps rather
  than replaces `SolisDriver`, so every read delegates. Selection is gated, so an
  older `solis_modbus` or a non-dispatch inverter silently keeps the RC path;
  `sensor.sunsale_observed_inverter_mode` reports which is live as `control_path`.
  **The 44100 block is a single-writer resource** — SolisCloud's EMS drives the
  same registers. sunSale releases dispatch when a passive mode is commanded, and
  a foreign write during a held forced mode surfaces as drift and is
  re-commanded.
- **Upstream contract guard** (`tests/test_solis_modbus_contract.py`) plus a CI
  job running it against `solis_modbus` at both its latest release and `master`.
  sunSale calls another integration's services and resolves its entities by
  unique-id slug; neither is a versioned API, and a rename there fails *silently*
  at runtime because the write path logs and swallows a rejected call. The guard
  parses upstream's own `services.yaml` and `const.py` and asserts every service
  name, field, dispatch mode name, capability register and readback slug sunSale
  depends on still exists — including the `number` same-value short-circuit that
  `set_number(renew=True)` exists to defeat. It skips without a checkout, so a
  fresh clone still has a green suite.
- `control_path` on `sensor.sunsale_observed_inverter_mode` and in the debug API
  payload, reporting which write path the driver picked (`dispatch` / `rc`).
  Selection happens once at setup, so without it a support capture gives no way
  to tell which control path produced it.

## [0.3.0] — 2026-08-05

### Changed
- **Liveness is now a driver concern.** `needs_keepalive` and `refresh_rc` are
  gone from the `InverterDriver` / `InverterControlDriver` protocols — both were
  Solis vocabulary (`refresh_rc` is named after a Solis register group) leaking
  into the platform-neutral seam, and they forced `InverterControlModule` to own
  a keep-alive timer whose correct cadence only the platform knows. The protocol
  now says `hold(mode, spec)` — "this is still the target" — plus `shutdown()`,
  and each driver decides what holding costs. `SolisDriver` owns its 3-minute RC
  heartbeat, phased to each `apply_mode` and stopped when a passive mode is
  commanded; `EntityControlDriver` owns the equivalent for `keepalive` plans.
  The shared timer plumbing is `outbound/heartbeat.py`, deliberately separate
  from `outbound/driver.py` so the contract module stays free of Home Assistant
  imports. No behaviour change on any platform — the same writes happen at the
  same cadence, from a different owner. Groundwork for a Remote Dispatch driver
  whose inverter-side failsafe needs no heartbeat at all.

## [0.2.2] — 2026-08-04

### Fixed
- **Every RC deadman re-arm was a silent no-op.** `refresh_rc` re-wrote the RC
  timeout (43282) and setpoint (43128) with `force=True`, but `force` only
  bypasses *sunSale's* own readback comparison — one layer down,
  solis_modbus's `SolisNumberEntity.set_native_value` returns early when the
  value equals what the entity already holds, and "value unchanged" is exactly
  the steady state a keep-alive exists to hold. Only the 43132 selector write
  (whose `on_value` branch writes unconditionally) ever reached the wire. Number
  writes now take a `renew` flag that first writes an in-range neighbouring
  value, so the target write is a genuine change the integration forwards.
  This also re-reads the 2026-06-15 capture that concluded "setpoint rewrites
  don't re-arm the function": those rewrites had never been sent.
  A 2026-08-04 capture measured a held Discharge collapsing at exactly 5 min 08 s
  while 43110 / 43128 / 43132 all still read "engaged".
- **A command issued during an integration restart was never retried.** When the
  verify window closed with *every* targeted control point unreadable, the loop
  settled on `unknown` and stopped. But `EntityActuator` logs and swallows a
  service call against an unavailable entity, so a mode commanded seconds after
  an HA restart vanishes silently — and a total readback blackout is exactly the
  case where "unreadable" also implies "the write was lost". The verify loop now
  issues its one retry on a full blackout as well as on a mismatch. A partial
  outage (some rows matching) still does not retry: the write demonstrably
  reached the inverter.

## [0.2.1] — 2026-08-04

### Fixed
- **A commanded Discharge / GridCharge fell back to the base mode after a few
  minutes.** The RC deadman keep-alive (both the 3-min heartbeat and the
  per-tick refresh) only ran while `verify_state == "ok"`, i.e. only when
  *every* control point the mode targets read back matching. Any unrelated row
  that was stuck or unreadable therefore disabled the keep-alive entirely, and
  the inverter expired the RAM-only RC function within minutes while registers
  43110 / 43128 / 43132 all still read "engaged" — so the panel showed the mode
  engaged with nothing happening. Seen live in both shapes: pre-0.2.0 the
  battery-current rows were a permanent `mismatch` (the 200 A clamp), and from
  2026-08-03 a solis_modbus register-group outage left those same entities
  unavailable, pinning `verify_state` at `unknown`. The keep-alive is now
  conditioned only on the commanded mode needing one — `verify_state` says
  nothing about whether the volatile function is about to expire, and a
  mismatch is often the RC selector itself having reverted.
- **One unreadable control point disabled drift reconciliation.** The slow
  drift path required `verify_state == "ok"`, which is unreachable while any
  targeted entity is unavailable, so a genuine drift on a *readable* register
  (e.g. the RC selector reverting) was never re-commanded. Reconciliation now
  also runs from `unknown`; `pending` and the terminal `mismatch` stay excluded.

## [0.2.0] — 2026-08-03

### Fixed
- **Control loop could never verify a clamped write.** `apply_mode` wrote each
  number target clamped into the entity's advertised `min`/`max`, while
  `control_surface` compared the readback against the *unclamped* composed
  `StorageModeSpec`. Any target above an upstream bound therefore reported a
  permanent mismatch: two force-writes and an `ERROR` per slot boundary, then
  `verify_state: "mismatch"` forever. Live since solis_modbus v4.2.0 began
  honouring the declared 0–200 A ceiling on registers 43117/43118 against a
  292.97 A composed target. Drivers now return an **effective** spec
  (`effective_spec`), so the value written and the value verified are the same
  number; the unreduced composition stays available as `declared_spec`.
- **An unreadable control point was treated as register drift.** `ControlRow`
  collapsed "readback disagrees" and "no readback" into `match=False`, which
  pinned `_registers_drifted()` True for as long as an entity stayed
  unavailable — starving the stale-verdict self-heal. Rows now carry a
  four-state `status` (`match` / `mismatch` / `unknown` / `no_target`); only
  `mismatch` counts as drift. `match` is retained as a derived property so the
  panel, sensor attributes and debug API keep their shape.
- **`decode_mode` reported a confident StandBy for an unreadable inverter.**
  Under register 43110 = 1, `discharge_a` is the sole discriminator between
  StandBy and the SelfUse variants, and it was defaulted to 0 when `None`. An
  inverter whose current registers stopped publishing therefore read as StandBy
  while it may have been actively discharging. It now decodes to `UNKNOWN`.

### Added
- **Capability seam** (`docs/capability_seam.md`). `EntityActuator.limit_for()`
  is the single place sunSale reads an upstream entity's advertised bounds,
  resolved live each cycle because solis_modbus v4.2.2 derives them from BMS
  mirror registers after entity construction. It feeds the write clamp, the
  drivers' `effective_spec`, and a new `InverterCapability` projection.
- Verify state `unknown`, reported when every disagreeing control point is
  merely unreadable. No retry is issued — re-writing an invisible register
  proves nothing — and the panel renders those rows grey rather than red.

### Changed
- **The DP now plans against the hardware's live envelope.** `capability()`
  projects the control-point bounds into kW and the coordinator reduces the
  configured export / discharge-to-grid caps by it before the planner runs, so
  the schedule stops budgeting transfer rates the dispatcher would clamp.
  Discharge-to-grid takes the binding one of its three legs — battery current at
  the configured bus voltage, the RC active-power setpoint, and the export cap.
  On the reference install those are 10.24 kW, 10.0 kW and 20.0 kW, so planned
  peak export drops from the configured 15 kW to 10 kW. **This changes generated
  schedules.** `number.sunsale_max_discharge_to_grid` can now only ever *reduce*
  the planned rate.
- The battery legs are reduced too: `ScheduleNode` substitutes the resolved
  ceilings into `BatteryConfig`'s power limits, so the DP's per-slot energy
  envelope in `slot_physics` follows the hardware. Previously it stayed at the
  configured value — on the reference install budgeting 3.75 kWh of charge per
  15-min slot against an achievable 2.56 kWh. Grid-charge and solar-absorption
  planning shift as a result.
- Entity-driven platforms (Huawei / SolaX / Sungrow / GoodWe / Deye) get the
  same per-write reduction, so their verify loop is honest too. Their
  `capability()` reports no resolved bounds — there is no uniform role
  vocabulary across them to map legs from, and inventing one for drivers that
  have never been hardware-verified would feed the planner unchecked numbers.
  They therefore keep planning on configured caps, exactly as before.
- New `capability` integration check validating that the planner's caps equal
  `min(configured, capable)` per leg, wired into the TUI and exposed under
  `pipeline.schedule_policy.effective` in the debug view.

## [0.1.0] — 2026-08-03

First tagged release. Alpha: only the Solis platform (`solis_modbus`) is verified
against real hardware — see the status note in [`README.md`](README.md).

### Added
- CI pipeline: pytest with coverage, ruff, mypy, an import smoke test against
  real Home Assistant, plus hassfest and HACS validation.
- Packaged releases — pushing a `v*` tag builds `sun_sale.zip` (integration files
  at the archive root) and attaches it to a GitHub release, which HACS consumes
  via `zip_release`. Procedure in [`docs/RELEASING.md`](docs/RELEASING.md).
- Export-cap-aware scheduling: the DP planner now receives the configured
  inverter export limit (`SchedulePolicy.export_limit_kw`) and reserves battery
  headroom for over-cap PV, charging energy that would otherwise be curtailed.
  The effective cap is exposed in the debug view under `pipeline.schedule_policy`
  and validated by the schedule integration check.

### Changed
- Discharge-mode slot physics now respect the deployment export cap (matching the
  backflow limit the mode spec writes to the inverter): battery discharge
  throttles to what load plus the export budget can absorb, and over-cap solar
  curtails instead of exporting.
- The coordinator refresh is decomposed into ordered cycle steps
  (`orchestration/cycle_steps.py`), and the persistent-store codecs moved into a
  declarative registry (`orchestration/store_codecs.py`) covered by round-trip
  fixtures.

### Fixed
- The manifest declares `recorder` under `after_dependencies`, so Home Assistant
  starts the recorder before sunSale (the observer resampler replays recorder
  history) and hassfest validation passes.
- `LICENSE` carries the verbatim AGPL-3.0 text so GitHub and HACS can identify
  the license; the project-specific copyright notice moved to `NOTICE`.
- Mode dispatch no longer aborts when one register write is rejected. Number
  targets are clamped into the target entity's advertised `min`/`max` before the
  readback comparison, and a failed service call is logged instead of raised, so
  the writes that follow it — the Solis RC engage/release block in particular —
  always run. This unblocks installs on solis_modbus ≥ 4.2.0, where registers
  43117/43118 began enforcing their declared 0–200 A ceiling and a battery
  configured above that range (e.g. 15 kW at 51.2 V ⇒ 293 A) made every
  `apply_mode` fail before it reached the export limit and RC setpoint. A clamp
  logs a warning naming the entity and its bounds: the hardware will not deliver
  the throughput the planner assumed, so the configured battery limits need to
  match what the integration actually accepts.
- The dashboard battery card reads state of charge live from the mapped SoC
  sensor — resolved from the detected platform role rather than raw config, which
  auto-detected installs never write back — and shows the plan's projected peak
  for today.
- Forecast-accuracy statistics exclude curtailment-suspect slots: a slot that
  under-generated while a no-export regime was active is flagged `censored`, kept
  in the chart, and left out of the series-level statistics and every EMA quality
  bucket.

[Unreleased]: https://github.com/LaurisK/sunSale/compare/v0.12.4...HEAD
[0.12.4]: https://github.com/LaurisK/sunSale/compare/v0.12.3...v0.12.4
[0.12.3]: https://github.com/LaurisK/sunSale/compare/v0.12.2...v0.12.3
[0.12.2]: https://github.com/LaurisK/sunSale/compare/v0.12.1...v0.12.2
[0.12.1]: https://github.com/LaurisK/sunSale/compare/v0.12.0...v0.12.1
[0.12.0]: https://github.com/LaurisK/sunSale/compare/v0.11.0...v0.12.0
[0.11.0]: https://github.com/LaurisK/sunSale/compare/v0.10.0...v0.11.0
[0.10.0]: https://github.com/LaurisK/sunSale/compare/v0.9.1...v0.10.0
[0.9.1]: https://github.com/LaurisK/sunSale/compare/v0.9.0...v0.9.1
[0.9.0]: https://github.com/LaurisK/sunSale/compare/v0.8.1...v0.9.0
[0.8.1]: https://github.com/LaurisK/sunSale/compare/v0.8.0...v0.8.1
[0.8.0]: https://github.com/LaurisK/sunSale/compare/v0.7.2...v0.8.0
[0.7.2]: https://github.com/LaurisK/sunSale/compare/v0.7.1...v0.7.2
[0.7.1]: https://github.com/LaurisK/sunSale/compare/v0.7.0...v0.7.1
[0.7.0]: https://github.com/LaurisK/sunSale/compare/v0.6.3...v0.7.0
[0.6.3]: https://github.com/LaurisK/sunSale/compare/v0.6.2...v0.6.3
[0.6.2]: https://github.com/LaurisK/sunSale/compare/v0.6.1...v0.6.2
[0.6.1]: https://github.com/LaurisK/sunSale/compare/v0.6.0...v0.6.1
[0.6.0]: https://github.com/LaurisK/sunSale/compare/v0.5.1...v0.6.0
[0.5.1]: https://github.com/LaurisK/sunSale/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/LaurisK/sunSale/compare/v0.4.4...v0.5.0
[0.4.4]: https://github.com/LaurisK/sunSale/compare/v0.4.3...v0.4.4
[0.4.3]: https://github.com/LaurisK/sunSale/compare/v0.4.2...v0.4.3
[0.4.2]: https://github.com/LaurisK/sunSale/compare/v0.4.1...v0.4.2
[0.4.1]: https://github.com/LaurisK/sunSale/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/LaurisK/sunSale/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/LaurisK/sunSale/compare/v0.2.2...v0.3.0
[0.2.2]: https://github.com/LaurisK/sunSale/compare/v0.2.1...v0.2.2
[0.2.1]: https://github.com/LaurisK/sunSale/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/LaurisK/sunSale/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/LaurisK/sunSale/releases/tag/v0.1.0
