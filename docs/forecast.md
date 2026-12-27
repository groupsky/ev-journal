# Forecast for tomorrow and charging advice

From [#9](https://github.com/groupsky/ev-journal/issues/9). Every run makes
the forecast for the next morning and says how to charge for it. The goal is
**battery life first**, then cost.

## The next morning

Tomorrow in the evening, today after midnight: the local date 12 h from now.
The pool takes the days up to the one before that morning. So in the
evening today's trips count, and the evening forecast is the same as the
back-test's forecast for that day. A run during the day counts today's trips
so far; only the evening one matters.

## Day types

- `weekend`: Saturday and Sunday.
- `holiday`: an official holiday of `EVJ_HOLIDAYS` (a country code of the
  [holidays](https://pypi.org/project/holidays/) package) or a date in
  `EVJ_DAYS_OFF`, on Monday to Friday.
- `workday`: the rest.
- Extra types: `EVJ_DAY_TYPES` names date ranges, for example
  `alt:2026-01-05..2026-01-09`. A workday inside a range gets that name.
  Weekends and holidays keep theirs, so a range that covers a weekend
  changes only its workdays (weekend shifts are not covered yet). An extra
  type sets the departure and has its own pool (below).

There are two kinds of day. Workdays (extra types too) are one kind.
Weekends and holidays are the other ("off" days): there are too few
holidays to learn from alone.

## Forecast

- The **need** of a day is the battery kWh of all trips that start on it
  (local time). Journeys marked "not me" are left out. A day without trips
  counts as 0.
- From the days of the same kind in the 28 days before:
  **normal day** = p50, **bad day** = p90 + 2 kWh (linear interpolation; at
  least 3 days). This is the base rule ("no key").
- **Calendar keys** ([#23](https://github.com/groupsky/ev-journal/issues/23))
  can narrow the pool to past days with the same value. Each key looks back
  further, so it still finds enough days:

  | key | value | looks back |
  |---|---|---|
  | `weekday` | Monday … Sunday | 84 days |
  | `iso_week_parity` | odd or even week; weeks count from a fixed Monday and go on over the new year | 56 days |
  | `month_parity` | odd or even month | 122 days |
  | `month_part` | days 1–10, 11–20, 21–31 | 91 days |
  | `month` | the month of the year | 365 days |
  | `day_type` | workday, weekend, holiday or an extra type | 365 days |

  A pair of keys looks back as far as its longer key. The keys are in
  `calendar_keys.py`, apart from the pool code, so a later forecast can
  reuse them.
- **The back-test picks the keys**, for each kind on its own, at every
  run. It tries no key and each key alone. A choice *beats* no key when its
  bad-day coverage is not lower and its normal-day error is lower; all are
  scored on the days that no key scores. The pick is the single key with
  the lowest error among those that beat no key. When none does, it tries
  the pair of the two single keys with the lowest error, and picks it if it
  beats no key. Else no key. So a key is used only when it beats the base
  rule on the real data.
- **Fallback.** A pool with fewer than 3 days falls back to the next
  simpler choice: a pair to its first key, then to no key.
- **Extra types.** A day of an extra type (`EVJ_DAY_TYPES`) first pools from
  past days of the same name in the last 365 days. Fill in past periods too,
  so it has days to learn from. With fewer than 3 such days it falls back
  to the picked choice of workdays. This is not part of the pick: a named
  range is the owner's statement that those days differ. In the back-test,
  every choice (no key too) pools named days this way.
- Standby drain is left out. It is about 0.2 kWh a day, well under the
  margin, and the trips do not include it.

### Planned trips

[#19](https://github.com/groupsky/ev-journal/issues/19). A trip that no past
day can tell. The owner's client sets it through the API
([api.md](api.md#planned-trips)): a day and a place, or a saved route.

- Its **km** = the straight lines from home along the places of the route and
  back home × 1.3 (the detour factor, as for `km_home`). So it is a drive there
  and back on one day. For a one-way trip this is too much, which is the safe
  side.
- Its **energy** = km × the kWh per km of the last 28 days (0.18 without any).
  It is added to the normal day and to the bad day, on top of the usual
  driving of that day. So plan only a trip that is not usual: the way to work
  is in the forecast already.
- **Only the plans of the next morning's day count.** A plan for a later day
  waits, and a plan that is over never counts again. Two plans for a day add up.
- The advice says it: `plans`, `plan_kwh` and a sentence in the message. The
  target is at most 100 %. When the bad day needs more than a full battery, the
  message says that a charge on the way is needed.
- The back-test and `ev_forecast` are without plans. The trip itself counts
  later as a past day, like any other.

### Rhythms: effects

[#25](https://github.com/groupsky/ev-journal/issues/25). The pools above
split the days, so each pool is small. To find any regular rise or drop with
no manual input, the forecast also learns **effects** on top of the pool's
forecast ("today's rule").

- **Key families** (`calendar_keys.FAMILIES`), generated, each a small
  function: `weekday`; `day_of_month` (1–31); `day_from_month_end` (1 is the
  last day); `nth_weekday` (for example the first Tuesday);
  `week_mod2/3/4` and `month_mod2/3/4` (every 2nd, 3rd, 4th week or month,
  with each phase); `month`; `day_type`. Weeks count from a fixed Monday and
  months over the years, so a rhythm goes on over the new year.
- **Effect.** For each kind of day (workday or off) and each value of a
  family: the median of the residuals (real − today's rule) of the past
  days with that value, shrunk toward 0 by n / (n + 10). A value with fewer
  than 8 days, or whose median is less than 2 standard errors from 0, has no
  effect. The normal day and the bad day both get the effects added (never
  below 0).
- **Walk forward.** The days are taken in date order. A day gets the effects
  learned from the days before it, then it is learned. So every scored day
  gets its effects only from days before it. In the evening, today is
  learned too, with the trips so far, as in today's pool. Two things are
  not out of sample: the keys of today's rule are picked on the last 91
  days, and the families are picked on the same 365 days they are scored
  on. The guards keep a family picked by chance unlikely.
- **Pick.** Forward selection at every run, scored on the last 365 days:
  add the family that lowers the normal-day error most, while it beats the
  model before it (bad-day coverage not lower, normal-day error lower by at
  least 1.5 %); stop when none does, or at 3 families. A later family
  learns what is left after the ones before it. With none picked, today's
  rule is used unchanged. So the effects are used only while they win on
  the real data, and turn off again by themselves.
- These are fixed numbers in `forecast.py`, not settings. On made-up noise
  they pick nothing; a planted +4 kWh on every 5th is found.
- Named ranges (`EVJ_DAY_TYPES`) stay for changes with no rhythm.

`ev-journal dry-run` prints each step of the pick (keys, days, bad-day
coverage, normal-day error) and the effects of the used keys with their
count, for example `month_mod2 = 1 (workday): +1.8 kWh (n = 160)`. The
`advice` output lists the effects for that day.

On real data to 2026-11-03 there are about 4 months of trips. No family
wins yet, so today's rule is used: a monthly rhythm needs at least 8 past
days of the same value.

### Back-test

Each of the last 91 days is forecast only from the days before it, with
the picked keys and the effects. `ev-journal dry-run` prints it, and then
each tried choice per kind (days, bad-day coverage, normal-day error) and
which one was picked. `ev_forecast` keeps it per day. The keys are picked
on the same 91 days they are scored on; the effects families on the last
365 days. The table below is from before the keys. On real data to
2026-10-31 (91 days):

| N days | quantile | margin | bad day covers | mean over-forecast |
|---|---|---|---|---|
| 7 | p90 | +2 kWh | 92.3 % | 7.5 kWh |
| 14 | p90 | +1 kWh | 89.0 % | 6.8 kWh |
| 28 | p90 | 0 | 87.9 % | 4.6 kWh |
| 28 | p90 | +1 kWh | 89.0 % | 5.4 kWh |
| **28** | **p90** | **+2 kWh** | **92.3 %** | **6.3 kWh** |
| 28 | p95 | 0 | 92.3 % | 10.3 kWh |

The goal was 90 %. Workdays: 93.7 %; off days: 88.5–89.3 %. 4 of the 7
missed days were long trips over 20 kWh; [planned trips](#planned-trips) are
the input that would catch those.

### Temperature: tried, left out

[#19](https://github.com/groupsky/ev-journal/issues/19). The cold does cost
energy: with a morning (06–09 h) between −5 and 5 °C the car uses about 40–50 % more
kWh/100 km than above 10 °C. But a temperature term does not make the forecast better.

Tried on real data to 2026-12-26, the last 91 days, walk-forward, 31 of them
with a morning below 5 °C and 16 below 0 °C. The term learns kWh per km =
a + b × (degrees below a limit) from the days before, and scales each day of
the pool from its morning temperature to that of the forecast day. It got the
**measured** morning temperature, so a weather forecast, which is less exact, should do no better.

| term | bad day covers | normal-day error | mean over-forecast |
|---|---|---|---|
| **none** | **94.5 %** | **4.13 kWh** | **8.7 kWh** |
| below 10 °C | 94.5 % | 4.40 kWh | 9.9 kWh |
| below 15 °C | 95.6 % | 4.26 kWh | 9.1 kWh |
| below 20 °C | 94.5 % | 4.21 kWh | 8.9 kWh |
| kWh per °C against the pool | 95.6 % | 4.44 kWh | 9.6 kWh |

With the margin of each term set so that all cover the same 94.5 %, the mean
over-forecast is 8.7 kWh for none and 8.7–9.9 kWh for the terms. On the 31 cold
days alone the order of the normal-day error is the same (5.07 kWh for none, 5.27–5.75 with a
term). Why: in this test no calendar key was picked, so the pool was the last
28 days. It follows the season by itself,
and what is left is mostly how far the car goes, which the temperature does
not tell.

## Advice

- **Target SoC at departure** = bad day ÷ kWh per % + `EVJ_RESERVE_PCT`
  (10), rounded up to 5 %, at most 100 %. kWh per % comes from the home
  charges ([home-charge.md](home-charge.md)).
- **SoC now**: the live home charge estimate, or else the car's last SoC.
- At or above the target: no charge tonight.
- **Night tariff zone**: 22:00–06:00 from 1 November to 31 March,
  23:00–07:00 from 1 April to 31 October, by the date of the evening.
- **The charge ends** at the end of the zone, or at the departure when that
  falls inside the zone. The charge starts no earlier than now. Times are
  summed in real time, so the nights the clocks change are right.
- **Departure**: `EVJ_DEPARTURE_<TYPE>` for the day type of the morning
  (`HH:MM`, or `none` for the zone end), else `EVJ_DEPARTURE`, else none.
  Bad values (a bad time, an unknown type, a range named like a built-in
  type, a timer step of 0) stop the start-up, so they are found at once.
- **Level**: the lowest of the car's three AC levels that reaches the target
  in time. The battery kW of each level is learned from the home charges
  ([#36](https://github.com/groupsky/ev-journal/issues/36)): a charge with at
  least 3 h at power belongs to the level whose house-meter kW (1.22 / 1.93 /
  2.64) is nearest to its meter kWh per hour at power; its battery kW is
  battery kWh per hour at power; a level takes the median of its charges.
  Shorter charges teach nothing
  ([#60](https://github.com/groupsky/ev-journal/issues/60)): on a top-up of
  1–2 h the battery kWh is rounded to 0.1 kWh and the SoC to 0.5 %, and the
  power is lower in the first minutes, so it reads 5–15 % too low. A level
  with fewer than 2 long charges is scaled from the learned level nearest to
  it in meter kW: battery kW = its meter kW × (battery kW / meter kW of that
  level). For high that is mid. With no learned level at all, the defaults
  stay: 0.92 / 1.60 / 2.34 kW battery side (low / mid / high, 661 sessions). The default for mid was
  too low: one 8 h night at mid put 1.79 kW into the battery. `dry-run`
  prints the learned kW, and the kW per level of each month, so a season
  or temperature effect shows. The older home charges from the OVMS daily
  exports (2024-07 → 2026-03, [#62](https://github.com/groupsky/ev-journal/issues/62))
  join the level rates and the months, with the same rules; `dry-run`
  prints the rates and counts of each source (`live`, `ovms`), with the
  full nights of 5 h or more. Their SoC scale is a guess (screen %, turned
  into BMS %): see [home-charge.md](home-charge.md), "OVMS exports".
- **Night temperature** ([#36](https://github.com/groupsky/ev-journal/issues/36)):
  low and mid charge about 6 % slower below 5 °C than above 15 °C (344 OVMS
  home charges). So the battery kW of each level is scaled to the forecast
  night: kW × (1 + 0.003 × (t − ref)), with t clamped to −15…35 °C. t is the
  mean Open-Meteo `temperature_2m` forecast of the hours in the night zone,
  at the home place (from the places seed, rounded to 0.01°, about 1 km);
  the same free Open-Meteo API as the road estimate, one call per run, no
  key. ref is the median outside °C at the start of the charges that teach
  the levels: only the OVMS charges carry one (`ambient_c`); with none it
  is 12 °C. With no home place, or when the call fails, the kW stay as they
  are. The advice JSON gives `night_temp_c` (null when not known). High
  gets the same scale: the data was too noisy to tell for high. Limits: the
  live charges carry no temperature, so ref comes from the older OVMS
  charges only, and it is the car's reading at the start, while t is the
  forecast mean of the night. The
  time is rounded up to
  the step of the car's charge timer (`EVJ_TIMER_STEP_MIN`, 15 min). The
  start is the end less that time.
- When even the high level cannot reach the target inside the zone, the
  advice is high for the whole zone, and the target is what that reaches
  (`capped`).
- When the zone is over, or too short to add 1 %, there is no window: no
  level, no start and end, `capped`, and the message says no time is left in
  the night zone ([#41](https://github.com/groupsky/ev-journal/issues/41)).
  `start` is never after `end`.
- At these powers (0.04–0.1 C) the level hardly changes wear; time at a high
  % and heat do. So the charge goes only to the target and ends as late as
  the zone allows. Off days have their own, usually lower, need.
- **Preheat**: with `EVJ_PREHEAT=1` (a weekday preheat is set in the car), a
  holiday adds "turn the preheat off". The car has no modem, so this is a
  message.

### A charge that runs now

The car may already charge when the advice is made: plugged in with no
delay timer ([#61](https://github.com/groupsky/ev-journal/issues/61)). The
house meter shows it (the live home charge, [home-charge.md](home-charge.md)).

- **Level**: the one whose meter kW is nearest to the meter power now.
- **Since**: the first minute of the running meter block. A short last
  block that may be preheat (40 min or less, after an earlier block) is not
  a running charge.
- **Reach** if it is not stopped: SoC now + hours from now × the level's
  battery kW ÷ kWh per %, at most 100 %. Once at the end of the night zone,
  once at departure (the zone end when there is no departure).
- It is an estimate, so the message says "около" (about). The rate falls
  near the end and is lower on cold nights: on 2026-11-16 the model gave
  91.5 % BMS at 06:50, the real charge ended at 88.5 %.
- The message tells this instead of "Задай: …", in car-screen %:
  "Зарежда сега на средно от 21:25. Без промяна: около 91 % на екрана в
  06:00, 96 % на екрана в 06:50 (нужни 89 %)."
- When the reach at departure is below the target, it adds the lowest faster
  level that reaches it (else high): "Не стига: смени на високо."
- When the charge started before the zone, or runs past its end before
  departure and before 100 %, it adds "Част от зареждането е в дневна тарифа."
- A time already past (the zone end, or departure) has no reach and is left
  out of the message.
- The planned fields (`level`, `start`, `end`) stay as without a running
  charge, so they can differ from the message. A client shows the message,
  or the running fields when `charging_now` is true.
- JSON fields (BMS %): `charging_now` (true/false), `now_level` (low, mid,
  high), `now_since` (ISO time), `reach_zone_end`, `reach_departure`; null
  when no charge runs or the time is past. Advice on request is for a car on
  the way home, so there `charging_now` is false.

## Advice on request

A client in the car asks `GET /advice?soc=…&km_home=…` while it drives home,
each time it heads home (he may go out again the same evening). ev-journal
sees a trip only after it ends, so the client gives what it knows live.

- **Arrival SoC** = `soc` − `km_home` × 1.3 × kWh per km ÷ kWh per %, not
  below 0. Without `km_home`, the arrival SoC is `soc`.
- **1.3 is the detour factor**: road km per km in a straight line, so the
  client may send the straight-line distance to the `home` place.
- **kWh per km**: the battery kWh ÷ km of the trips that started in the last
  28 days (not "not me"); 0.18 when they have no km.
- The forecast is the one of the last recompute (every `EVJ_INTERVAL_SEC`),
  so today's trips so far count, as in the evening. Only the advice is made
  again: from the arrival SoC, and the charge starts no earlier than now.
  This keeps a request cheap.
- The message starts with the arrival SoC: "При пристигане около 41 % на екрана.
  Утре: …".
- Limits: it gives `404` while there is no cached advice (also when the car's
  SoC was unknown at the last recompute, even if the client sends `soc`). It
  also gives `404` when the cached advice is for a morning that is over (#113):
  from 12:00 until the next recompute, and as long as the recomputes fail.
  Without `soc` it also gives `404` when the last good recompute is over 1 hour
  (or 3 intervals) ago (#128): the car may have been driven since. `made_at`
  tells when that was.

## Delivery

`advice` in the MQTT summary and `GET /advice`
([outputs.md](outputs.md#mqtt), [api.md](api.md#advice)). The `message` is
the evening text in Bulgarian, for example:

> Утре: около 7 kWh (лош ден 15). Сега 41 % на екрана. Нужни 62 % на екрана при тръгване.
> Задай: ниско, 00:30–06:00.

or "… Не е нужно зареждане тази вечер."

The % in the message are as the car screen shows them ("на екрана"); the
JSON fields (`soc_now`, `target`, …) stay BMS % (`bms/2101 soc`). The screen
shows a display % (`bms/2105 soc_display`), which is not the BMS %: on
2026-11-08/09, BMS 38.5 % and 84.5 % were 39.5 % and 88.5 % on the screen
([#36](https://github.com/groupsky/ev-journal/issues/36)). The map is
display % = a + b × BMS %, a least-squares line through the hourly pairs of
the last 90 days (the last `soc` and the last `soc_display` of each hour).
With fewer than 20 pairs, or pairs that span less than 20 BMS %, it is the line through the two points above
(a = −1.51, b = 1.065). Sending it (Telegram or a Home
Assistant notification) is done outside this repo.

## The advice of each evening

The advice changes with each run, and `ev_forecast` is made again each run
with what is known now. So the store keeps the advice of each evening as it
was made (table `evening_advice`, one row per morning it is for), to read it
next to the real use of that day ([#9](https://github.com/groupsky/ev-journal/issues/9)).

- **Which one**: the advice the [plug check](#plug-check) decides on. The runs
  from 12:00 on write the row and replace it, then the plug check writes it
  for the last time. When the check fails, the last run before it stays.
- **After the check time nothing changes the row**: a charge that starts then
  raises the SoC, and the advice would turn into "no charge needed". A second
  check after a restart does not change it either, and a check more than 10
  minutes late writes the row only when there is none.
- With `EVJ_PLUG_CHECK_AT=none`, it is the last run before midnight.
- An evening with no good run has no row. It is not made up later.
- Advice on request (from the car) is not kept.
- `said` tells what the advice was: `charge`, `no_charge_needed`, `no_time` (a
  charge is needed, but no time is left in the night zone) or `no_advice` (the
  battery level is not known, or another cause of
  [no advice](#plug-check)). With `no_advice` the other values are empty.

**To read it**: when the day is over, its row in `ev_forecast` has the kept
advice in the `advice_*` fields, next to `real_kwh`
([outputs.md](outputs.md#ev_forecast--one-row-per-day-at-its-first-ms-local-time)):

```sql
SELECT real_kwh, advice_said, advice_normal_kwh, advice_bad_kwh, advice_target, advice_level
FROM ev_forecast WHERE time > now() - 8d
```

## Plug check

Each evening at `EVJ_PLUG_CHECK_AT` (`HH:MM` local time, default `22:30`;
`none` turns it off) ev-journal reads fresh data from InfluxDB and publishes
a notice on `homy/ioniq/notice` ([outputs.md](outputs.md#notices)) when all
of these hold:

1. **A charge is needed**: the advice for tomorrow has a `level`. Or there is
   **no advice** (see below).
2. **The car is at home**: the last trip ended at the `home` place, and no
   car frame after it shows driving speed (above 3 km/h, as in homy). homy writes a trip row only when the trip
   ends, so a trip still running is seen only by its frames.
3. **The car is not known to be plugged in.**

The car app reads the car only while the car powers it, so the plug state
comes from what was seen since the end of the last trip:

- **plugged**: the house charger meter (`xymd1`, device `charger`) showed
  charging power (above 150 W, as for home charges), or the last car frame
  says the cable is in: `bcm_b00e charge_connector = 1`, or `bms/2101`
  `ac_port = 1` or `dc_port = 1`;
- **out**: the last car frame says the cable is out, and the meter showed no
  charging power;
- **unknown**: no car frame since the trip end.

No charging power at the check time does **not** mean "not plugged": the
car's charge timer often starts later. So the meter alone only says
"plugged".

The text is "Колата не е включена за зареждане." (out) or "Не виждам дали
колата е включена." (unknown), then the advice `message`. Unknown sends too:
a missed charge costs more than one extra message.

**Without an advice** it is not known if a charge is needed, so this is never
taken as "no charge needed" (#116). The usual cause is a SoC that is not known:
the car has sent nothing for 7 days. Others are fewer than 3 days to learn from,
or a wrong `EVJ_HOLIDAYS` or `EVJ_DAYS_OFF`. The points 2 and 3 count as always, and the text ends
with "Не знам дали е нужно зареждане: нивото на батерията не е известно." To not
send it each evening of a long holiday, it goes out once: on the first such
evening after the last trip. The store keeps the start of that trip for this.
The log gives the reason `no advice`.

The loop wakes up for the check time; it does not wait for its next run. The
check runs once per evening: when it fails, or the car comes home later, no
second check follows. Each notice has the id `plug_check:<local date>`; the
SQLite store keeps every sent id, so a second run or a restart never sends
it again. When ev-journal starts less than 2 hours after the check time, it
does the check of that evening at once, because it may have been missed
(#117). So a restart can also send the notice when the first check sent none
and the cable came out after it. After 2 hours or more the check of that
evening is left out. `dry-run` prints what the check would decide now, and why.

### Does the meter show the cable?

No. On the real history (read 2026-11-13) the charger meter reads 0 W at
idle, whether the car is plugged in and waiting for its timer or not
connected at all. It shows no standby draw of the charger or the car. The
meter gives whole watts, one sample every 8 s; while charging it reads about
1,220 W.

| meter at idle (≤ 150 W) | windows | samples | median | p10 | p90 | max |
|---|---|---|---|---|---|---|
| car home before a home charge (mostly plugged, waiting) | 115 | 116,710 | 0 W | 0 W | 0 W | 149 W |
| no car: the car is on a trip | 685 | 82,017 | 0 W | 0 W | 0 W | 0 W |
| car at home, last frame says cable out | 349 | 11,517 | 0 W | 0 W | 0 W | 26 W |

In the first row, 116,680 samples are exactly 0 W; the other 30 are the
ramp at the start of charging. So the meter adds no plug signal while the
car app sleeps, and the rule above stays. The car's `plugged-waiting` state
is not in the data: the car sleeps while it waits, and only 5 of 117 home charges had a
cable-in frame before the charge. That is why
"unknown" is a common case and sends the notice.
