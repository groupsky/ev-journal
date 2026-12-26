# Trips from the old OVMS exports

From [#63](https://github.com/groupsky/ev-journal/issues/63). ev-journal's own
log starts in 2026-07. An older module in the car (OVMS) sent data until
2026-03-06, and its server mailed one zip per day. `ev-journal import-ovms DIR`
reads the home charges ([home-charge.md](home-charge.md), "OVMS exports") and
the trips from them. The zips hold GPS tracks: they are kept privately and never
enter this repo.

The import reads all `*.zip` in the folder and in the folders in it. Each run
replaces all rows, so the same zips give the same rows. The next recompute then
has the old trips.

## What is stored

- `ovms_trips`: start, end, km, `unlogged`, the odometer at the start and the
  end, SoC at the start and the end (BMS %), outside and battery temperature
  (medians while driving), and `charged`.
- `ovms_track`: the GPS fixes with a lock inside the trips, about one a minute.

## Rules

The reading rules are rules 1–3 of [home-charge.md](home-charge.md): Berlin
time, each time once, no row with `odometer` = 0.

1. A **trip** is a run of rows of `d.csv` where the odometer rises. 10 min or
   more from one rise to the next end it.
2. The odometer moves in steps of 1 km, so the drive begins before the first
   step and goes on after the last one. The rows with `speed` above 0 around
   the steps belong to the trip, and so does the standing row before and after
   them. A stop under 10 min between them does not cut the trip. With this, 88 % of the trip ends lie within 100 m of where the car
   parked; with the last step as the end it was 53 %.
3. An odometer that is higher after 10 min or more without a row is an
   **`unlogged`** record. It starts at the row before the gap and ends at the
   row after it. Its km count in the day and the month. It has no kWh, no SoC
   and no temperature, and its time is not driving time. When it is over 30 min
   longer than its km take at 50 km/h, the car also stood in it, for example a
   night. It is then a journey of its own, so it never joins two days.
4. km come from the odometer, not from the GPS: one fix a minute cuts the
   corners (the track is about 7 % shorter).
5. **kWh = SoC change (BMS %) × kWh per %.** The exports have no kWh counter.
   The kWh per % are those of the live home charges ([price.md](price.md)). OVMS
   has one SoC only; it is turned into BMS % by rule 7 of home-charge.md. A
   trip that charged in a stop under 10 min (a charging row in it, or over 3 %
   more at the end) has no kWh.
6. A value that OVMS marks as old (`stale…` = 0) is not used for a temperature
   or a fix.

## What they feed

- **Journeys, outings and months**, with `source` = `ovms`
  ([outputs.md](outputs.md), [api.md](api.md#journey-list)). Only trips that end
  before the first live trip or charge are used, so nothing counts twice. No
  outing goes from the old log into the live one.
- **Month check**: `odo_km` and `gap_pct` of the old months come from the
  odometer at the ends of the trips.
- **Not** the forecast, the usual way, the next trip, the road check, the place
  suggestions, the prices, the overview and the preheat comparison. These learn
  only from the live log. Tomorrow's forecast is the same with and without the
  import.

`null` stands for all that the exports do not tell. A journey has no
`charges`, `charge_min`, `waiting_min` (a part of a stop could be charging),
`kwh_charged` and `cost_eur`. It has no `kwh_used` when
one of its trips has none. A month has no kWh charged, no money and no preheat;
its `kwh_used` is the sum of the trips that have kWh, and its `kwh_per_100km`
leaves out the km without kWh.

## Limits

- No kWh counter: the kWh of a short trip are rough, as one step of the SoC is
  about 0.15 kWh. Over a month this evens out.
- 1 km steps: a drive under 1 km can be missing, and its km then count in the
  next trip.
- The charges on the way are not in the journeys. So a stop of over 30 min with
  a fast charge ends an old journey; a live one would go on.
- A trip over the end of a month counts in the month of its start, as a live one
  does. The month check then shows that small difference.
- Gaps: about 3 % of the km are `unlogged`. When the car woke up with a drive,
  the first minutes can be in such a gap.

Check with the real files (2026-12-26): 3,066 trips and 189 unlogged records in
20 months. In 20 of 20 months the km of the trips and the unlogged records
match the odometer rows within 0.5 %. 99 % of the trips have a track.

## For later

`odo_start` and `odo_end` in `ovms_trips` are an odometer history from 2024-07
on. Tyres ([#45](https://github.com/groupsky/ev-journal/issues/45)) can use it
for the km of a tyre set, and upkeep
([#44](https://github.com/groupsky/ev-journal/issues/44)) for service intervals.
They do not use it yet.
