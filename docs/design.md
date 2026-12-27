# Design

This is the design from [#1](https://github.com/groupsky/ev-journal/issues/1). The issues decide *what* gets built. This doc keeps the *why* and the contracts.

`ev-journal` turns the car data that the home automation stack ([homy](https://github.com/groupsky/homy)) already stores in InfluxDB into trips, journeys and outings, with places, km, kWh and a price. It also keeps a small store of places and routes with an HTTP API, and later gives a charging forecast and charging advice.


## Privacy rule

**The code is public. The data is private.** Places, place names, routes, GPS tracks, receipts, prices paid and voice commands are data. They live on the home server and never in this repo, its issues, PRs, test fixtures or screenshots. Tests use made-up places. Settings that carry data (the places seed, tokens) come from files or environment outside the repo.

## Inputs (all exist today)

- `ioniq_sessions` in InfluxDB (built by homy's `ioniq-sessions` bot): one row per `trip`, `charge` and `park`, with `start_ts`, `end_ts`, km, kWh, SoC, speed, `closed_by` and more.
- `ioniq` in InfluxDB: the raw car data, by `group` — `gps` (lat, lon, accuracy, provider), `bms/2101` (`soc`, `cum_in_kwh`, `cum_out_kwh`, `ignition`), odometer, gear, speed, ambient.
- `ioniq_charges` in InfluxDB (homy `energy-report`): one row per charge, home or away. For a home charge it has the kWh from the house charger meter and the cost with the day/night split. An away charge has only the car's own numbers.
- The house charger meter (`xymd1`, device `charger`).

Raw data in InfluxDB is kept forever. GPS: about 2,300 points per driving hour, about 6 % of them network fixes with 100–500 m accuracy.

## Four levels

| level | what | ends when |
|---|---|---|
| trip | one drive | the car is powered off, or a charge starts (built in homy) |
| stop | the time between two trips: parked, charging or both | — |
| journey | from A to B | a stop with **more than 30 min not charging** |
| outing | from home back to home, can span days | the car is home again |

- A charge on the way is part of the journey. Only the time *not charging* counts toward the 30 min. A 40 min DC charge plus a 15 min coffee stays inside the journey.
- A `charge` row of homy covers the **whole stop**, from the end of the trip to the next movement. The charging time is its `duration_sec`, and only when `duration_is_charge` is true ([#118](https://github.com/groupsky/ev-journal/issues/118)). Else the time is not known: mostly the car slept while it charged. This is also so when homy has only the time from plug in to plug out (`bounds` = `connector`) and the car slept for more than 30 min in it (`max_gap_sec`), because it may have stood plugged in all day. When the time is not known, none counts as charging, so a stop of more than 30 min ends the journey: a fast charge on the way keeps the car awake, so an unknown time is mostly a slow charge at a destination. The limit of this rule: when homy misses the time of a fast charge on the way, for example after a gap in the car's data, the journey ends there.
- A charge at the destination (the car stays parked after it) ends the journey on arrival. A home charge always ends the journey and the outing.
- A journey shows: km, drive time, waiting time, charge time, number of charges, kWh used, kWh charged on the way, and price.
- **Commute** = a journey between the home and work places (or along the saved route used for it) on a workday. Everything else is "other". A label can be changed by hand. A journey can be marked "not me", and the forecast then does not learn from it.

### Rules decided while building ([#3](https://github.com/groupsky/ev-journal/issues/3))

Accepted by the owner on 2026-11-01.

- A short stop at home **without** a charge does not end the journey.
- A stop at home **with** a charge always ends the journey and the outing, even under 30 min.
- An outing that is not home yet is not written.
- A trip end gets a place only from the trip's own GPS fix, at most 10 min before the end. Otherwise the place is unknown.
- A charge is at the place where the trip before it ended. A charge with no known place counts as `kwh_unknown`, not home or away.

## Distance

From the GPS track (real fixes only, accuracy 50 m or better), or from speed over time. The odometer (1 km steps) is a check: per month, the sum of trip km must be within 2 % of the odometer change. A trip whose start was filled (homy marks it) is marked "estimated".

## Price of a trip

- **Unit: battery kWh** from the lifetime counters `cum_in_kwh` / `cum_out_kwh`. In and out use the same meter, so charging losses go into the price by themselves.
- Price of a charge per battery kWh = money paid ÷ kWh into the battery. Home: the cost in `ioniq_charges`. Away: a receipt or the owner's answer (see the away-charges issue).
- **Average pool.** The battery is one pool with one average price. A charge mixes its kWh and cost in. A trip takes kWh out at the pool's price. At each charge the pool's kWh is set again from SoC × kWh per % (learned; about 0.30), so counter drift cannot build up.
- **Unknown share.** A charge without a price adds unknown kWh. A trip gets a price when the pool's unknown share is **10 % or less**: the known part sets the price and the trip is marked "estimated". Above 10 %: no price.
- Why not FIFO: FIFO only clears unknown energy faster. With about one charge a day, the unknown share falls under 10 % within about 3 charges anyway.
- Why not a price per %: SoC has 0.5 % steps, and the kWh in one % changes with temperature and age. Per % is the fallback only if the counters prove wrong.
- **Recompute from the whole history** on every run. The data is small (about 100 charges and 1,000 trips so far). A late receipt simply reprices everything.
- The month shows **spent** (charges paid) and **driving cost** (kWh used × price). They differ by the change in what the battery holds and by standby drain.

## Places, routes and the command log

- One store, used by the reports and by the car's voice assistant. The main copy is in `ev-journal`. The assistant keeps its own copy for offline use and syncs through a **regular HTTP API** with a token.
- **Place**: id, name, aliases, position, radius, kind (home, work, station, other), and an optional `destination` flag.
- **Route**: a name and an ordered list of place ids. A route is a plan, not history. A journey that follows a route gets the route's name. Route statistics (km, minutes, kWh by temperature) feed the forecast.
- **New places**: frequent stops without a name are offered for naming.
- **Command log**: the assistant POSTs each voice command, with an offline queue. A navigate or multi-stop command gives the journey's plan at its start.
- **Proxy for the car** (#70): the car asks ev-journal for road weather and Google Routes, so the Xweather and Google keys stay on the server. The Routes proxy returns the encoded polyline so the car can find weather points along the route. The car has its own token, which may call only the proxy and the GETs it reads. Proxy calls have a rate limit per token ([api.md](api.md#proxy-for-the-car)).
- **Road weather is asked once per forecast id** (#80): Xweather gives all points with the same `id` the same forecast, and each point costs quota. The store links each 100 m cell to its id. A wrong link could hide ice, so unknown cells, cells with two ids and links older than 7 days are always asked ([api.md](api.md#road-check)). A cell without road data is not asked for 7 days (#83). Xweather gives no id there, so the server cannot tell which cells are one road, and never treats a whole road as empty.

## Upkeep

- The car's **papers** run out on a date (technical inspection, insurance,
  vignette and so on). **Service items** are due after some months, some km,
  or both, whichever comes first ([#44](https://github.com/groupsky/ev-journal/issues/44)).
- They live in the same SQLite file (`upkeep_items`, with the sync rules of
  places, and `upkeep_log`, one row per "done"). The car app and the voice
  assistant read them through the API ([api.md](api.md#upkeep)); the run
  sends reminders as notices ([outputs.md](outputs.md#notices)).
- The km come from the last odometer reading in InfluxDB, read on each
  request. Status is `overdue`, `soon` (inside the first reminder days or
  the reminder km) or `ok`.
- The real items, dates and km are data. They are entered through the API
  and never go into the repo.

## Tyres

- The car can have more than one tyre set. A **swap** puts a set on at a
  date and an odometer km; the set on before comes off at the same moment
  ([#45](https://github.com/groupsky/ev-journal/issues/45)).
- They live in the same SQLite file (`tyre_sets`, with the sync rules of
  places, and `tyre_swaps`, the swap log). The km of a set are the sum of
  the odometer change over each time it was on; the set on now runs to the
  last odometer reading. A set with swaps is retired, not deleted, so its
  km stay.
- The age comes from the DOT date code (`WWYY`), counted from the Monday of
  that week. A set older than `EVJ_TYRE_MAX_AGE_YEARS` gets a warning.
- The **season hint** uses the car's outside temperature (`ioniq` groups
  `ambient` field `c` and `hvac` field `outdoor_c`), one mean per local day
  over the last 30 days (3 times `EVJ_TYRE_SWAP_DAYS` when that is longer). The car reads only while it runs, so a day with no
  reading is left out. The mean of the last 7 such days below 7 °C says
  "winter"; above says "summer". The same mean is used both ways: it is
  simple and one warm or cold day does not flip it.
- The real sets, DOT codes and swap dates are data, entered through the API.

### Tyre readings by day

`GET /tyres/daily` ([#101](https://github.com/groupsky/ev-journal/issues/101)):
per local day and wheel, from the `tpms` group (`<wheel>.psi` and
`<wheel>.c`; 1 bar = 14.5038 psi), to see a slow leak or a brake that drags.

- **The sensors send only while the wheels turn**, and the car keeps the last
  value of each wheel while it stands. So the first readings of a morning are
  the warm ones of the evening before, and each wheel gets its new value at
  another moment.
- `cold_bar`: homy's `derived/tire_<wheel>_bar_coldstart`, the first new
  pressure of a wheel after a park of 6 h or more, at most one per morning.
  homy checked this rule on the real data (104 such readings in 27 days) and
  its low-pressure alerts use it, so there is one meaning of "cold". `null` on
  a day without such a park, and before homy made this value.
- **While driving**: readings in a minute with a speed above 3 km/h. Over 30
  min without driving ends a drive. A wheel counts from the first reading of
  the drive that differs from the one the drive began with; before that it
  can be the old value. `temp_c_max` and `bar_max` are the highest of these.
- `warmer_c`: per reading with all four wheels new, this wheel's temperature −
  the median of the other three; then the median of the day. `null` with fewer
  than 5 such readings.
- Dropped as wrong: a pressure outside 1–4.5 bar, a temperature outside
  −40–100 °C. Such a reading is neither an old value nor a new one.
- **A set swap** changes all values, and must not look like a leak. Each row
  has `set_id`, the set on at the end of that day by the swap log. On the day
  of a swap (`swap` is true) the readings are of two sets, so all values are
  `null`. A client compares only days with the same `set_id`.
- **Checked on the real data** of 2026-07 to 2026-12, 154 days with a drive
  ([#103](https://github.com/groupsky/ev-journal/issues/103)); the limits stay.
  Each wheel has driving values (`temp_c_max`, `bar_max`, `warmer_c`) on 153
  days (99 %). homy makes the cold value since 2026-08: from then on 142 days
  have a drive, and each wheel has a `cold_bar` on 127–130 of them (89–92 %).
- The days are kept like the [health series](#health-series): a day before
  yesterday is read once. A request takes at most 400 days.

## Health series

The car app draws battery health trends from `/health/daily` and
`/health/fan` ([#49](https://github.com/groupsky/ev-journal/issues/49),
[api.md](api.md#health-series)).

- **Why from here:** the raw car data in InfluxDB is kept forever and covers
  every drive. The box in the car sees only what it read while it was on, and
  loses it on a reinstall. ev-journal already reads that InfluxDB, and the car
  app already uses this API with the same token. Not chosen: the box asking
  InfluxDB itself (it would need database passwords), and Grafana (not usable
  on the car screen, nor offline).
- **Rules per local day** (`ioniq` measurement, by `group`):
  - `soh_max`: the highest `soh` of `bms/2105`. The value moves on single
    frames, so the highest is the steady one.
  - `isolation_min_kohm`: the lowest `isolation_kohm` of `bms/2101`.
  - `cell_spread_mv`: the median of `cell_max_v − cell_min_v` over the
    `bms/2101` frames with |`hv_a`| below 5 A, so quiet frames are compared
    with quiet frames. `cell_spread_mv_max`: the highest, over all frames.
  - `module_temp_spread_c_max`: the highest `value` of homy's
    `derived/module_temp_spread_c`.
  - `soc_gap_pct` ([#98](https://github.com/groupsky/ev-journal/issues/98)):
    the median of `soc_display` (`bms/2105`, the % on the car's display)
    − `soc` (`bms/2101`, BMS %) over the day's pairs. A pair is a display
    reading and the BMS reading nearest to it, at most **10 s** apart: a
    50 kW charge moves the battery about 0.5 % in that time, one step of
    both values. One number per day is not enough, because the gap grows
    with the charge level: about 1 at 38.5 % and 4 at 84.5 %
    ([forecast.md](forecast.md)). So two days at different levels are not
    alike, and `soc_gap_pct_high` (pairs at 70 BMS % or more) and
    `soc_gap_pct_low` (40 or less) are the values to compare over time.
  - `weakest_cell`, `weakest_cell_share`
    ([#99](https://github.com/groupsky/ev-journal/issues/99)): from the 96
    voltages in `cells/1`, `cells/33` and `cells/65` (field `cells`, a JSON
    list of 32). A set is one reading of each group, at most 10 s apart (they
    are usually read within 0.3 s), all 96 plausible, with |`hv_a`| below 5 A
    in the `bms/2101` frame nearest to it, at most 5 s away. One voltage step
    is 20 mV, so many cells can share the lowest value. **A tie counts for
    each cell in it.** A set where all 96 are equal says nothing and is left
    out. The weakest cell is the one that is the lowest in the most sets;
    the share is that count ÷ the sets. Both are `null` with fewer than 5
    sets, with a share under 0.5, or when the next cell is less than 0.1
    behind: then no cell stands out.
  - The limits of these fields are **checked on the real data** of 2026-07 to
    2026-12, 161 days with car data
    ([#103](https://github.com/groupsky/ev-journal/issues/103)), and stay:
    - 157 days (98 %) have a pair within 10 s; 92 % of all display readings
      have one. `_high` has a value on 99 days (61 %) and `_low` on 74 (46 %),
      each on 3 days or more in every month. Inside a band of 10 BMS % nearly
      all gaps lie within 0.5 of the median, so the days can be compared.
    - 157 days have 5 or more full sets at low current, and 151 (94 %) have 5
      or more that tell cells apart. A cell stands out on 59 of these (39 %):
      the share is over 0.5 on all days, so the lead of 0.1 decides. It is the
      same cell on 58 of the 59, so the limits do not name cells by chance. But the median range of
      these sets is one step of 20 mV on every day: the cell reads lowest most
      often, and this does not show that it is weak.
  - `aux_12v_rest` is always `null`, and so is `aux_12v_night_drop`, the
    resting value in the evening − the one in the next morning
    ([#102](https://github.com/groupsky/ev-journal/issues/102)): **no
    reading is a true resting value.** The old rule used the first 12 V
    reading after a park of at least 6 h. A check across 88 days found
    values on 87 days. Of those, 63 were above 13.5 V, 23 were between
    12.0 and 13.5 V, and 1 was below 12.0 V. The 12 V charger was already
    on for most of those readings. The readings after the drive are no better:
    the logger stops about 30 s after the car locks, while the voltage still
    falls. Of 33 such readings in 45 days, 14 were under 12.2 V with a healthy
    battery. A value of 13.5 V or less does not prove rest either: the
    charger also lets the voltage fall to about 12.8 V under load. The fields
    get values when the car logs a reading while it sleeps
    ([homy#1485](https://github.com/groupsky/homy/issues/1485)).
  - Fan: per month and `fan_status` step 1–9, the frame count and the median
    `fan_feedback`.
- **Capacity per month** (`/health/capacity`,
  [#100](https://github.com/groupsky/ev-journal/issues/100)): an
  **estimate**. Per home charge, battery kWh ÷ BMS % gained (both from the
  car: `energy_in_kwh`, `soc_start` and `soc_end` of `ioniq_sessions`); the
  median of the month's charges × 100. It is the `kwh_per_pct` of
  [home-charge.md](home-charge.md#drift), so both pages show the same number.
  - Only charges with a gain of **20 % or more** count. The % has steps of
    0.5, so a smaller gain gives an error of more than 2.5 %.
  - A month with fewer than 3 such charges has `null`, with its `count`.
  - **Checked on the real data** ([#103](https://github.com/groupsky/ev-journal/issues/103)):
    the 6 months 2026-07 to 2026-12 gave 30.3, 30.4, 30.4, 30.9, 31.2 and
    31.9 kWh, with no known change of the battery. It rises as it gets colder,
    so compare a month with the same month of another year. 9–23 charges a
    month count (77 % of all home charges). Inside a month 80 % of
    them lie within 2 % of the median in 2026-08 to 2026-10, and from −4 to
    +8 % in the other three. The limits stay.
  - It is kWh for 0 to 100 BMS %, not what the driver can use: the display %
    has another scale. The number moves with temperature and with the power
    of the charge. Away charges and the OVMS charges are left out: fast
    charging is another condition, and the OVMS data has no kWh counter.
- **Garbage frames:** a value outside its physical bounds is dropped. Cell
  voltage 1–5 V and module temperatures −40–100 °C (so a spread of 0–140 °C)
  are the bounds of homy's `ioniq-cell-health` bot; a cell pair with max
  below min is dropped too, as there. The others are plain sanity limits:
  SoH 50–110 %, isolation 1–10 000 kΩ (0 means "not measured"),
  fan feedback 0–255. The numbers are in `health.py`.
- **Load and cache:** past days do not change, so each day before yesterday
  is read once, in one call per month (InfluxDB is read day by day inside it, and a day that hits the row limit is read in halves), and kept in the SQLite
  `day_rows` table (a day without car data too, as an empty row). Each row
  has the version of the rules that made it; when a rule changes, the
  version goes up and the kept days are made again on the next request.
  Yesterday and today are read on each request and not kept. Raw frames are
  read, not InfluxDB aggregates, so the rules stay in Python and the tests
  check them with made-up frames.

## Consumption

From [#97](https://github.com/groupsky/ev-journal/issues/97), to see what the
outside temperature and the speed do to kWh/100 km.

- **Outside temperature of a journey** (`outside_temp_c`): the median of the
  readings of `ambient` (`c`) and `hvac` (`outdoor_c`) inside its trips, so not
  of the stops. Both groups read the same sensor. Readings outside −39–60 °C
  are dropped (a wrong frame reads −40). `null` when there is none. A
  journey that ended more than 2 days ago is read once and kept in the SQLite
  table `journey_temps`. When a read fails, that journey is `null` and
  is read again on the next run. After 3 failed reads a run reads no more.
- **kWh/100 km by speed** (`/consumption/speed`), from the `bms/2101` frames:
  `speed_kph` and the battery power `hv_a` × `hv_v` (above 0
  is out of the battery).
  - The frames above 3 km/h are cut into pieces of 10 to 25 s. The frames come
    about one each 1.5 s, but with regular holes of 12–15 s. A gap of over
    **15 s**, or a frame at 3 km/h or less, ends a piece without counting it.
    A short stop inside a hole is not seen. No piece goes over midnight.
  - **Steady:** a piece counts when its highest and lowest speed are at most
    5 km/h apart and it ends at most 2 km/h from where it began (one step of
    the value is 1.6 km/h). So speeding up and braking stay out. A slower
    change still counts: when a driver speeds up gently and brakes harder,
    the table reads a little high. Hills cancel over many km.
  - Km and kWh are summed over each piece. It goes into the 10 km/h band of
    its mean speed.
  - A band needs 5 km, else `kwh_per_100km` is `null`.
  - The kWh are all that the battery gives: motor, heating, the 12 V side.
    So a band driven mostly in winter reads higher.
  - **Checked on the real data** of 2026-07 to 2026-12
    ([#103](https://github.com/groupsky/ev-journal/issues/103)). The first
    limit for a gap, 5 s, was wrong: 58 % of the driven km lie in longer gaps,
    39 % in the regular holes. With 5 s, 8–18 % of a month's km counted as
    steady; with 15 s it is 27–35 %. A month has 5 km in 5–9 bands with 5 s,
    and in 7–13 with 15 s.
    Test of the longer gap: 4,800 windows of 12.5–15 s with all their frames
    and end speeds at most 2 km/h apart, summed once in full and once from the
    two ends only. From the ends, the kWh/100 km of all windows of a 20 km/h
    band together are the same within 2 % from 40 km/h up. They are 3–4 % too
    high at 20–40 km/h and 10 % too high below 20 km/h, where a third of the
    windows is not steady inside. So read the slowest bands as rough.
  - The km and kWh per day and band are kept like the
    [health series](#health-series). A request takes at most 400 days.

## Heating

The cost of a preheat on the plug, and "preheat on the plug or heat while
driving?" ([#47](https://github.com/groupsky/ev-journal/issues/47)).

- **Limits.** The car gives no heater power value, so the cabin heater's kWh
  while driving is only an estimate (below). What is measured: the preheat on the plug (the charger meter and the battery
  counters), and whole mornings with and without a preheat.
- **A preheat** is a run of minutes with a car frame in `state =
  plugged-preheat`, joined when the gap is under 5 min, then widened to the
  charger meter block that overlaps it (at most 10 min earlier and 1 h
  later, never into a charge; one inside a charge keeps its times), and
  preheats that then overlap are joined: the car app can sleep while the
  heater runs. **Fallback** when the
  car app was not awake: a charger meter block above 150 W after a home
  charge (per `ioniq_sessions`) has ended and before the next trip, with no
  SoC rise, and not at the time of a known preheat. The fallback looks at most
  24 h after the charge, and never past the next charge. Preheats from before
  the car app had the `plugged-preheat` state, and that homy saw as a short
  charge, are not found.
- **Numbers per preheat:** wall kWh = meter total at its last minute minus
  the total before its first; battery kWh = Δ `cum_out_kwh` − Δ `cum_in_kwh`;
  outside °C = the car's `hvac outdoor_c` and `ambient c`, 30 min mean, at
  most 1 h before the start; it belongs to the next journey when that starts
  within 1 h, else to none.
- **Cost** = wall kWh × the home price of its tariff zone (day or night, as
  in [forecast.md](forecast.md)) + battery kWh × the pool price at the next
  journey's first trip ([price.md](price.md)). The home price per zone is
  Σ `cost_<zone>_eur` ÷ Σ `meter_kwh_<zone>` of the home charges in
  `ioniq_charges` over the last 30 days.
- **Not counted twice.** A preheat inside a home charge (in homy's data a
  preheat could look like a charge) has its wall kWh in that charge's meter
  kWh and cost already. Its wall € is taken out of the charge's cost before
  the trips are priced, so it raises neither the driving price nor
  `spent_eur`; it shows only as heating. `ev_preheat.in_charge` marks it.
- **Preheat or not** (`/heating/compare`): commute journeys in 5 °C bands of
  the outside temperature at the start, with and without a preheat. Means
  only from 3 journeys up. A journey whose preheat has no kWh or no € is left
  out of that mean. `dry-run` prints the same table without money.
- **Cabin heater while driving: an estimate**
  ([#48](https://github.com/groupsky/ev-journal/issues/48)). Every output says
  so in its name (`heat_kwh_est`, `heat_eur_est`).
  - **On-time** (`heat_min`): in the trips of a journey, the time when the
    vent air (`vent_driver_c`) is at least `EVJ_HEAT_VENT_DELTA_C` (8 °C)
    warmer than the cabin. A read holds until the next one; time between two
    reads counts only when they are at most 90 s apart.
  - **Heater kW**, learned: the battery power at standstill (speed 0,
    ignition on, not on the plug), as means of 10 s. Per 5 °C band of the
    outside temperature: the median with the heater on, minus the median with
    it off on warm days (15 °C or more outside), one number for all bands. In
    the cold the heater is hardly ever off, and vent air that is not warm yet
    often means that it has just started. Standstill with vent air 5 °C or
    more below the cabin is left out, because the A/C runs. Each side needs
    10 minutes. A mean counts only when it lies between two reads at most 90 s
    apart. A band without them takes the nearest band that has them (the
    colder one of two), and the journey is `rough`.
  - `heat_kwh_est` = on-time × heater kW of the band at each read;
    `heat_eur_est` = × the pool price of the trip. The kW are learned again
    on each run, so an old estimate can move a little.
  - `heat_quality` is `none` when under 70 % of the driving time lies between
    good reads, or when no band has a kW yet.
  - **Limits.** The heater kW comes from standstill; while driving it can
    differ. All that runs more with the heater on (the fan) is in it. The
    battery heater is not in it as such, but when it runs at a standstill it
    raises the battery power, so it can move a median. A heater that has just
    started counts only once the vent air is warm. The car app sends a
    reading only when a value changed, so a long steady time can be a gap.
  - The reads and the standstill power of a day that is over are kept like the
    [health series](#health-series).
- **Battery heater.** The car gives `heater_1` and `heater_2` in `bms/2105`
  and no power. `dry-run` counts the 10 min buckets where a heater reading is
  more than 2 °C above the warmest module (`temp_max` of `bms/2101`), and how
  many fall in preheats and home charges. The answer from the real data, as
  counts, goes in [heating.md](heating.md).

## Storage and outputs

- The store (places, routes, planned trips, upkeep items, tyre sets and swaps, labels, the day rows and journey temperatures read from InfluxDB, prices, answers, commands, sent notice ids, the advice of each evening, the imported OVMS charges and trips) is **one SQLite file** in a volume. Everything else is derived and recomputed.
- Outputs:
  - InfluxDB measurements written with the write user, like `ioniq_charges`: one row per trip, per journey and per month, and track points for maps. Grafana dashboards in homy read them.
  - A retained MQTT summary (the last 10 journeys, the month, cost per kWh and per 100 km for all time and the last 30 days, the upkeep items that are due, and the tyre set on now with its hint) for a Home Assistant view in homy.
  - Notices on MQTT (not retained), for example the evening plug check; homy sends them on to a person ([outputs.md](outputs.md#notices)).
  - The home place on MQTT (retained), so homy can tell when the car leaves home ([outputs.md](outputs.md#home-place)).
  - `homy/ioniq/road_quota` retains the last key switch, low quota warning or used-up notice (#81). The loop and proxy share per-account balances in SQLite. They use the provider reset time because a period can start mid-month.
  - The road check before the next likely trip on MQTT (retained): Xweather road weather along the usual way, an Open-Meteo estimate where it has no road data ([api.md](api.md#road-check)).

## Later

- **Home charge SoC estimate**: SoC during a home charge from the house meter, the SoC at plug-in and the temperatures, learned from past charges; and tracking of the battery model (kWh per %, meter-to-battery ratio) to find deviations.
- **Forecast for tomorrow and charging advice**: day type (workday, weekend, holiday), planned trips and past outings (built: [forecast.md](forecast.md); a temperature term did not help). The goal is **battery life first**: charge only to the % needed plus a reserve, end close to departure, keep a lower % for long parks, and choose the power level for timing (end inside the night tariff zone).
- **Contactor control**: the car can limit charging only by hours, not by %. A contactor on the home charger supply lets software stop the charge at the needed %. When the automation is down, the car charges.
- **Home reader**: an indoor phone that reads the car during home charges, for live SoC. It lives in the logger app, not here.

## Not being built

Business km logs, driver detection, any public view of the data, and live station availability (only if a free source gives it).

## Steps

- [#2](https://github.com/groupsky/ev-journal/issues/2) Bootstrap: package, CI, image, privacy guard
- [#3](https://github.com/groupsky/ev-journal/issues/3) Journeys and outings from `ioniq_sessions`
- [#4](https://github.com/groupsky/ev-journal/issues/4) Places, routes, journey labels and command log API
- [#5](https://github.com/groupsky/ev-journal/issues/5) Price of trips and journeys
- [#8](https://github.com/groupsky/ev-journal/issues/8) Home charge SoC estimate and battery model drift ([home-charge.md](home-charge.md))
- [#9](https://github.com/groupsky/ev-journal/issues/9) Forecast for tomorrow and charging advice ([forecast.md](forecast.md))
