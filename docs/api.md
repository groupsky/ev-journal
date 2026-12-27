# API

The full contract is [openapi.json](openapi.json). Regenerate it after a
change with `python -m ev_journal.api > docs/openapi.json`; a test fails when
it is out of date, and every response in the tests is checked against it.

The API runs inside `ev-journal loop` when `EVJ_API_TOKEN_FILE` is set. It
listens on `EVJ_API_HOST:EVJ_API_PORT` (default `0.0.0.0:8080`). Publish it
only on the private network.

## Auth

Every request needs `Authorization: Bearer <token>`. The token is the content
of `EVJ_API_TOKEN_FILE`, outside the repo (or the car token below). A
missing or wrong token gets `401`, on every path and before the body is read.
The API serves no `/docs`, `/redoc` or `/openapi.json`.

The access log has the method, the path and the status of each call. No log
line holds a query string.

**The car token** is the content of `EVJ_CAR_TOKEN_FILE` (optional). It may
call only the proxy (`POST /proxy/road`, `POST /proxy/routes`) and these
GETs: `/places`, `/advice`, `/journeys`, `/journeys/days`,
`/journeys/{id}/track`, `/charges`, `/upkeep`, `/tyres`, `/tyres/daily`,
`/health/daily`, `/health/fan`, `/health/capacity`, `/consumption/speed`.
Any other call with it gets `403`. The full token may call everything.

## Places and routes

| method | path | does |
|---|---|---|
| `GET` | `/places` | all places; with `?changed_since=T` the changed ones and delete markers |
| `POST` | `/places` | create; the server picks the id |
| `GET` | `/places/{id}` | one place |
| `PUT` | `/places/{id}` | change |
| `DELETE` | `/places/{id}` | delete (leaves a delete marker for sync) |
| `GET` | `/places/suggestions` | frequent stops with no place |

Routes (`/routes`, `/routes/{id}`) work the same. A route is a name and an
ordered list of existing place ids. A place that a route uses cannot be
deleted (`409`); change or delete the route first.

**Errors** are always `{"detail": "<text>"}`: `401` no or wrong token, `403`
the car token may not call this, `404`
not found, `409` conflict, `422` a bad request.

**Sync.** Every write moves a row to the end of a sequence. A list returns
`cursor`. `GET …?changed_since=<cursor>` returns the rows written after it,
with deleted ones as `deleted` markers, and the next `cursor`. Start with a
plain `GET` (all rows) or `changed_since=0`. The cursor is a counter, not a
time, so a clock change or two writes in the same ms lose nothing.

**Versions.** Every write returns the new `version`. Send the version you saw
in the body (`PUT`) or as `?version=` (`DELETE`). There is one user, so the
last write wins. When the version you sent was old, the answer has
`"stale": true`, so the client can tell the owner.

**Seed.** `EVJ_PLACES_FILE` is imported once, into an empty store. After that
the API owns the places.

## Suggestions

Journey ends (stops of more than 30 min) that lie in no place are grouped
within 100 m. A group with 3 or more visits is a suggestion: position, visits
and the median local hour of arrival. To name one, `POST /places` at its
position; it then stops being suggested. Old OVMS journeys do not count. Suggestions come from the last
recompute, so they are empty until the first run is done.

## Journey labels

`PUT /journeys/{id}/label` with `{"label": "commute" | "other" | null,
"not_me": bool}`. The id is a time in ms, usually the journey's start; the
label attaches to the journey that contains that time, so it survives every
recompute. A time in no journey of the last recompute gets `404` (also before
the first recompute is done). `null` means "use the computed label". `ev_journeys` then has
`label_by_hand` and `not_me`.

## Journey list

`GET /journeys?before=<ms>&limit=<n>` gives journeys of the last recompute,
newest first. Each item has the same fields as the items of `journeys` in the
retained MQTT summary (`id`, `start`, `end`, `from`, `to`, `from_place_id`,
`to_place_id`, `label`, `not_me`, `km`, `kwh_used`, `drive_min`, `waiting_min`, `charge_min`, `charges`,
`kwh_charged`, `cost_eur`, `outside_temp_c`, `heat_min`, `heat_kwh_est`, `heat_eur_est`, `heat_quality`,
`source`, `unlogged_km`). `outside_temp_c` is the median
outside temperature while driving, `null` when none was logged. The MQTT summary holds only the last 10; this is
for scrolling further back.

`heat_kwh_est` and `heat_eur_est` are an **estimate** of the cabin heater while
driving ([design.md](design.md#heating)). `heat_quality` is `ok`, `rough` (the
heater power is from another temperature band) or `none` (no estimate: both
are `null`). `heat_eur_est` is also `null` when a trip with the heater on has no
price.

`source` is `live`, or `ovms` for a journey from the old exports
([ovms-trips.md](ovms-trips.md)). An `ovms` journey has `null` for `charges`,
`charge_min`, `waiting_min`, `kwh_charged` and `cost_eur`, and can have `null` for `kwh_used`
and `drive_min`. `unlogged_km` is the part of `km` that was driven in a gap of
that log; it is 0 for a live journey.

- `before` (optional): only journeys whose id (start, ms) is smaller. Without
  it, the list starts at the newest journey.
- `limit`: 1 to 100, default 20.
- For the next page, pass the `id` of the last item as `before`. The pages
  then join with no gap and no duplicate. An empty list means no older
  journeys. Before the first recompute is done, the list is empty.

Filters (all optional). They apply together, and together with `before`:

- `from`, `to` (ms): only journeys whose start (`id`) is in the range. `to`
  is inclusive and `before` is exclusive; when both are given, both apply.
  `to` alone jumps to a date: the list starts at the last journey on or
  before it.
- `with_charge=true|false`: only journeys with a charge, or only without. An
  `ovms` journey matches neither.
- `min_km`: only journeys with `km` of at least this value.
- `place=<place id>`: only journeys that start or end at that place. It
  matches the place id (`from_place_id`, `to_place_id`), not the name, so two
  places with the same name stay apart. A journey whose end is not a known
  place has `null` there.

## Journey days

`GET /journeys/days?from=<ms>&to=<ms>` gives one row per local day that has
journeys, newest first: `day` (`YYYY-MM-DD`), `count`, `km`, `kwh_used`,
`kwh_charged` and `cost_eur`. It takes the same filters as `GET /journeys`
(all optional; no paging). A journey counts on the local day of its start, in
the configured time zone (`EVJ_TZ`), so a day can be 23 or 25 h long on a DST
change. The totals equal the sum of the `GET /journeys` items for the same
filters. `cost_eur`, `kwh_used` and `kwh_charged` are the sums of the journeys
that have a value, and `null` when none of them has one. A client builds year, month and day headers,
totals and a jump bar from it.

## Journey track

`GET /journeys/{id}/track` gives the route of a journey for a map. The id is
the journey's start in ms (as in `ev_journeys`). The answer is a list of
points `{"t", "lat", "lon", "kwh_per_100km"}`, in time order:

- The points are the journey's real GPS fixes (accuracy 50 m or better),
  thinned like `ev_track`: a fix is kept when it is 50 m or more from the last
  kept one, and the last fix is kept too.
- `kwh_per_100km` is for the part since the point before. It comes from the
  battery counters (`cum_out_kwh` − `cum_in_kwh`), read from InfluxDB on each
  request. The counters have 0.1 kWh steps, so the energy is a straight line
  between the readings where the value changes. A 50 m part then shows the
  real rate and not 0 or a whole step. It is `null` for the first point, and
  for a part with no reading at its start or end or with two readings more
  than 60 s apart inside it.
- A journey not in the last recompute gets `404`. A journey with no real
  fixes gets `[]`.

## Usual way and next trip

`GET /usual-way?from=PLACE&to=PLACE` gives the path most often driven from
one place to another, learned from the journey tracks of the last recompute.

- A journey counts when it starts at `from` and ends at `to` (place ids of
  `GET /places`) and has real GPS fixes, up to the newest 100. `journeys` is
  how many there are. Journeys marked "not me" count too: the car took that
  way.
- Two tracks take the same way when 90 % or more of the points of each (one
  per 50 m) lie within about 150 m of the other. The way with the most
  journeys wins; on a tie, the way of the newest journey.
- `support` is how many journeys took it, `share` is `support / journeys`,
  `first` and `last` are the local dates of its first and last journey.
- `line` is a GeoJSON LineString (`[lon, lat]` pairs): the real track of the
  journey that agrees with the most others, simplified to about 20 m.
- `found` is `false` and `line` is `null` when the way has fewer than
  `min_journeys` journeys (default 3) or a share under `min_share` (default
  0.5). Then the client should not guess. An unknown or deleted place gets
  `404`.

`GET /next-trip` gives the next likely departure from where the car is now
(the end place of the last journey, also of one marked "not me" or one that
started at a place without a name). When the last journey ended at a place
without a name, or without a GPS fix near its end, the car's place is not
known: `found` is `false`, and there is no road check until the next journey
ends at a known place.

- For each day from today, up to 7 days, the pool is the past days the
  forecast learns from for that day: the same kind (workday or off day) and
  the same calendar keys that the forecast picked (docs/forecast.md), with
  the same fall back to simpler keys under 3 days.
- A trip from the car's place to a place B is likely when it starts on at
  least `min_sure` (default 0.5) of the pool days. `sure` is that share.
- `start` and `end` are the window: the 25th and 75th percentile of the
  trip's first start time on those days, in local time. The first window
  that has not ended wins.
- `way` is the trip's usual way as above, or `null` when it is not found.
- Journeys marked "not me", and those with a start or an end without a name,
  do not count for the pool. With no likely trip, or before the first
  forecast, `found` is `false` and the other fields are `null`.

## Road check

When the Xweather key is set, the loop checks the road weather along the
usual way of the next likely trip (`GET /next-trip`), `EVJ_ROAD_LEAD_MIN`
before its window starts. Once per trip; a failed check is not tried again.
No check when no trip is likely or the trip has no usual way.

- Points along the way, 1 km apart. The car passes each one at the window
  start plus its km at `EVJ_ROAD_KMH`.
- Xweather road weather summary (1 access per point) first, for the time
  the car passes. Only for the points that are not GREEN, the surface
  conditions (5 accesses per point), which give `what`. `mindist` is always
  sent, so Xweather does not skip close points.
- **One paid point per forecast id** (#80), for the summary and for the
  detail. All points with the same Xweather `id` have the same forecast, so
  the first one is asked and its timeline answers the others, each for its
  own time. A timeline is used for 15 minutes, and only for a time it
  covers; other points are asked themselves.
  - Which id a place (a cell of about 100 m) has is kept in the SQLite file
    (`road_ids`), also over a restart.
  - Always asked: a place not seen before, a place not checked for 7 days (a
    wrong link could hide ice), and a place where two points gave two ids.
  - Each point keeps the last id it gave: a new id replaces the old one. If
    the id of the asked point has changed, the points it stood for are asked
    in a second call.
- **A place without road data is not asked for 7 days** (#83), also after a
  restart. It gets the estimate, which needs no quota and counts
  as an answer when an Xweather call fails or cannot be paid. After 7 days it is
  asked again, because data sometimes appears. Only this place (the 100 m
  cell) is remembered: other places on the same road are still asked. Only
  the answer `warn_no_data` is remembered. After another error or a forecast
  without an `id`, the place is asked each time until the point has a clear
  answer.
- Where Xweather has no road data, a free Open-Meteo estimate with the
  `EVJ_ROAD_*` rules of the README: ice from the air temperature,
  precipitation and dew point; fog from the visibility. The precipitation of
  the whole clock hour in which the car passes counts too, also when it falls
  just after the car (#110). The air temperature, the dew point and the
  visibility are values at the full hour. When the car passes between two full
  hours, the worse of the two counts, each on its own (#122): the colder air,
  the smaller gap between air and dew point, the lower visibility. A pass
  exactly on the hour uses only that hour. The car app uses the
  same first rules: keep them in step when one side changes.
- The proxy and scheduled check share each key's quota across restarts.
  Set one file path in each of `EVJ_XWEATHER_ID_FILE` and
  `EVJ_XWEATHER_SECRET_FILE` or use matching comma-separated lists.
  The first pair that can pay for the call is tried first. On `maxhits`
  the same request tries the next pair until one answers, and the used-up
  pair waits for its reset. On the minute limit (`maxhits_min`) the request
  also tries the next pair, but the pair is not marked as used up.
  A rejected pair (401 or 403) is logged by number and skipped for an hour.
  When every pair is rejected or at the minute limit, the call has failed.
- `quota_left` is the balance for one key. The server reads
  `X-RateLimit-Remaining-Period` and forgets the balance at
  `X-RateLimit-Reset-Period` (or `X-RateLimit-Reset`). It accepts Unix
  seconds, milliseconds, an ISO timestamp or an HTTP date (GMT). Without a usable reset time
  it retries after an hour so a low reading cannot block checks forever.
- Summaries can spend the reserve. Detail is skipped (`"detail: quota"`)
  if it would leave less than `EVJ_ROAD_RESERVE` on all pairs together. If no key can pay for
  the summary, `skipped` is `"quota"`. Partial answers are kept and
  missing points get estimates (`"summary: quota"`).
- Each key change logs one line and publishes a retained status on
  `homy/ioniq/road_quota`, for example `{"key":2,"status":"switched"}`.
  Keys are numbered from 1. Once per key per period, the same topic and
  log report `running_low` if the average use since the first reading (at
  least a day ago) would exhaust all keys before the reset, or `used_up`
  if no key can pay for a summary and there was no warning yet.
- When an Xweather call fails, the answers already there are kept, and
  `skipped` has `"summary: failed"` (those points get the estimate) or
  `"detail: failed"` (no `what`). When the summary call fails and no point
  has an answer yet, the whole check fails (`502` from the proxy).
- The road data period nearest to the pass counts. When it has no level, only
  a YELLOW or RED period within 1 hour counts instead. A GREEN period more
  than 1 hour from the pass does not count (for a pass in the past: from the
  time between the pass and now). A point with no period left gets the
  estimate.
- **A point can be not known** (#112). This is so when it has no road data and
  - the Open-Meteo call fails,
  - the answer has no hour that covers the pass (also a pass before its first
    or after its last hour), or
  - a value is missing that could hide ice or fog: the air temperature, the
    visibility, or, at `EVJ_ROAD_ICE_YELLOW_C` or colder, the dew point or the
    precipitation. Between two full hours this is so when it is missing at
    one of them.

  A warning from the values that are there always stays.
- A point that is not known has no level and is in no count and not in `items`,
  and `skipped` has `"estimate"` (reasons are joined by `; `). The `level` of
  the way is then the worst known level when that is YELLOW or RED, else
  `null`: **GREEN means that every point is known**.
- The key is never in the logs or the output.

`GET /road-check` gives the last result, `404` before the first:

```json
{"trip": {"from": "p-home", "to": "p-work", "start": "2026-01-12T08:00:00+00:00", "end": "2026-01-12T08:15:00+00:00"},
 "checked_at": "2026-01-12T07:15+00:00", "for": "2026-01-12T08:00+00:00",
 "level": "YELLOW", "points": 6, "road_points": 4, "estimate_points": 2,
 "items": [{"km": 3.0, "level": "YELLOW", "what": ["wet"], "at": "2026-01-12T08:04+00:00", "source": "road"}],
 "skipped": null, "quota_left": 8990}
```

- `level` is the worst along the way. `null`: not known (skipped, or no
  warning but not every point is known). `items` are the
  points that are not GREEN, by km from the start; no place or road names.
- `source` is `road` (Xweather road data) or `estimate` (Open-Meteo).

The same JSON is published on MQTT, topic `homy/ioniq/road_check`,
retained. The notice to a person is sent by the relay in homy.

## Proxy for the car

The car asks ev-journal instead of Xweather and Google, so the keys stay on
the server (`EVJ_XWEATHER_*_FILE`, `EVJ_GOOGLE_ROUTES_KEY_FILE`). The keys
are never in the logs, errors or answers. Each outside call writes one log
line: the API, the number of points, the cost, the quota left and the time
taken; never coordinates:

```
ev-journal: call xweather-summary ok n=12 cost=12 quota_left=8990 ms=240
```

**Rate limit.** Proxy calls are counted per token: at most
`EVJ_PROXY_PER_MIN` (20) a minute and `EVJ_PROXY_PER_DAY` (1000) a UTC day.
Over the limit: `429` with `Retry-After` (seconds). The count is kept in
memory; a restart resets it.

**Errors.** `503`: the key for this API is not set. `502`: the outside
call failed (the log has the reason).

`POST /proxy/road` runs the road check above at the points the car sends:
summary first, detail only for the points that are not GREEN, one paid
point per forecast id, places without road data not asked for 7 days, `mindist`, the same quota and reserve rule (the quota is shared with the road check),
and the Open-Meteo estimate where there is no road data. At most 500
points; `at` needs a time zone:

```json
{"points": [{"lat": 0.1, "lon": 0.2, "at": "2026-01-12T08:00:00Z"},
            {"lat": 0.11, "lon": 0.2, "at": "2026-01-12T08:01:00Z"}]}
```

The answer has one entry per point, in the same order:

```json
{"points": [{"level": "GREEN", "what": [], "at": "2026-01-12T08:00+00:00", "source": "road"},
            {"level": "YELLOW", "what": ["ice"], "at": "2026-01-12T08:01+00:00", "source": "estimate"}],
 "quota_left": 8990, "skipped": null}
```

- `level`: `GREEN`, `YELLOW`, `RED`, or `null` when not known.
- `source`: `road` (Xweather road data), `estimate` (Open-Meteo) or `none`.
  `none` always comes with `level: null`: there is no road data, and the
  estimate failed, does not cover the time or has a value missing (see
  [Road check](#road-check)).
- `skipped` as in `GET /road-check`. With `"quota"` no summary was available and
  every point has `level: null`, `source: "none"`.

`POST /proxy/routes` asks Google Routes `computeRoutes` for a driving route
with traffic. The field mask is
`routes.duration,routes.distanceMeters,routes.polyline.encodedPolyline`.

```json
{"origin": {"lat": 0.1, "lon": 0.2}, "destination": {"lat": 0.3, "lon": 0.4},
 "departure": "2026-01-12T08:00:00Z"}
```

`departure` is optional. Null or in the past means now. The answer is
`{"duration_s": 987, "distance_m": 12345, "polyline": "<encoded>"}`.
`polyline` is `null` when Google omits it. All three fields are `null` when
Google finds no route. Logs omit coordinates and the polyline. The server's
Google key must allow the Routes API from a server. The car's Google key is
for Android clients.

## Health series

For the trend charts on the car app's Health tab
([#49](https://github.com/groupsky/ev-journal/issues/49)). Rules and reasons:
[design.md](design.md#health-series).

`GET /health/daily?from=YYYY-MM-DD&to=YYYY-MM-DD` gives one row per local day
with car data, oldest first: `{"day", "soh_max", "isolation_min_kohm",
"cell_spread_mv", "cell_spread_mv_max", "module_temp_spread_c_max",
"soc_gap_pct", "soc_gap_pct_high", "soc_gap_pct_low", "weakest_cell",
"weakest_cell_share", "aux_12v_rest", "aux_12v_night_drop"}`.
The two `aux_12v_` fields are always `null`: the car logs no resting 12 V
value. Other values are `null` on days without a valid reading. `from` after `to`, or
more than 10 years, gets `422`.

- `soc_gap_pct`: the % on the car's display − the BMS %. It grows with the
  charge level, so compare days by `soc_gap_pct_high` (70 % or more) and
  `soc_gap_pct_low` (40 % or less).
- `weakest_cell` (1–96) had the lowest voltage most often that day, in
  `weakest_cell_share` (0–1) of the full cell sets. Both are `null` when no
  cell stands out.

`GET /health/fan?months=12` gives, per month and per `fan_status` step (1–9),
`{"month": "YYYY-MM", "step", "count", "fan_feedback_median"}`, over the last
`months` months with this one, oldest first. A slower fan at the same step
over the months is the sign to look for.

`GET /health/capacity?months=24` gives an **estimate** of the battery capacity
per month: `{"month": "YYYY-MM", "capacity_kwh", "count"}`, over the last
`months` months with this one, oldest first, from the first month with a
charge that counts. `count` is the number of home charges with a gain of 20 %
or more and a reading of the house charger meter; under 3 of them `capacity_kwh` is `null`. Before the first
recompute the list is empty.

The first request of a long range reads the history from InfluxDB once and
can take a while.

## Consumption by speed

`GET /consumption/speed?from=YYYY-MM-DD&to=YYYY-MM-DD` gives one row per 10 km/h
speed band that was driven in these days, slowest first:
`{"speed_from_kph", "speed_to_kph", "km", "kwh_per_100km"}`. Only driving at
a steady speed counts, so the km are fewer than the journeys'. A band under
5 km has `kwh_per_100km: null`. `from` after `to`, or more than 400 days,
gets `422`. Rules: [design.md](design.md#consumption).

## Heating

`GET /heating/compare?days=90` compares the commute journeys of the last
`days` days (1–3660) with and without a preheat on the plug before them
([#47](https://github.com/groupsky/ev-journal/issues/47),
[design.md](design.md#heating)). One row per 5 °C band of the outside
temperature at the journey start and per group, coldest band first:
`{"band_c": [low, high], "preheat", "count", "preheat_kwh", "battery_kwh",
"eur", "kwh_per_100km", "heat_kwh_est"}`. The means are of the preheat wall kWh, the journey
battery kWh, the € of preheat + journey, and the estimated cabin heater kWh
while driving (over the journeys that have it). A group of fewer than 3
journeys has only `count`; the means are `null`. A journey with no outside
temperature reading in the hour before it is left out.

## Command log

`POST /commands` with `client_id`, `time`, `text`, `action` and an optional
`place_id` or `route_id`. The client queues offline and sends later. The first
post of a `client_id` returns `201`; a repeat returns `200` with the stored
command and changes nothing.

## Charge list

`GET /charges?before=<s>&limit=<n>` gives the charges of the last recompute,
home and away, newest first. **Times here are epoch seconds**, not ms.

- `before` (optional): only charges whose `start` is smaller. For the next
  page, pass the `start` of the last item. `limit`: 1 to 100, default 20.
- `start`, `end`: the car's stop with the charge, from `ioniq_sessions`. The
  car can stay plugged in after the charge is done.
- `type`: `AC`, `DC` or `unknown`. `at_home`: true or false.
- `place`: the name of the place, else of the station, else `null`.
- `battery_kwh`, `soc_start`, `soc_end` (BMS %).
- `cost_eur` and `price_source`: `receipt`, `answer`, `estimate` (away, see
  [charges.md](charges.md)) or `home_meter` (the cost in `ioniq_charges`,
  without the preheats inside the charge). Both are `null` when unknown.
- `peak_kw`: `power_max_kw` of `ioniq_charges`. At home it is the house
  meter's peak, away the car's own.
- `battery_temp_max_c`: the highest `temp_max` of `bms/2101` between `start`
  and `end`. It can include the heat of the drive before the charge.

The last two are `null` when there is no reading: the car often sleeps while
it charges.

## Away charges

`POST /charges/{id}/receipt`, `GET /questions`,
`POST /questions/{id}/answer` and `GET /charges/price-estimate`: see
[charges.md](charges.md).

## Upkeep

The car's papers (run out on a date) and service items (due by months, by
km, or both, whichever comes first). See [design.md](design.md#upkeep).

| method | path | does |
|---|---|---|
| `GET` | `/upkeep` | `km_now`, `km_now_time` and all items with their status, the most urgent first |
| `POST` | `/upkeep` | create; the server picks the id |
| `GET` | `/upkeep/{id}` | one item with its status |
| `PUT` | `/upkeep/{id}` | change |
| `DELETE` | `/upkeep/{id}` | delete (a delete marker, like places) |
| `POST` | `/upkeep/{id}/done` | log that it was done; returns the item |
| `GET` | `/upkeep/{id}/log` | what was done, newest first |

An item: `name`, `kind` (`paper` or `service`), `due_date` (a paper),
`every_months` and `every_km` (a service item, either or both), `last_date`,
`last_km`, `remind_days` (default `[30, 7]`), `remind_km` (default `1000`),
`note`. Dates are `YYYY-MM-DD`. Errors and versions work as for places.

Each item also gets:

- `next_date`: `due_date` for a paper; `last_date` + `every_months` for a
  service item (the 31st becomes the last day of a short month).
- `next_km`: `last_km` + `every_km`.
- `days_left` (from today, local time) and `km_left` (from `km_now`, the last
  odometer reading in InfluxDB). `km_left` is `null` when there is no
  odometer reading yet; the date still works.
- `status`: `overdue` when past the date or the km; `soon` within
  `remind_days[0]` days or `remind_km` km; else `ok`. Whichever comes first
  decides.

`POST /upkeep/{id}/done` takes `{"date"?, "km"?, "due_date"?, "note"?}`.
`date` defaults to today and `km` to `km_now`. It writes a log row and sets
`last_date` and `last_km` (with no km at all, `last_km` stays as it was).
When the odometer cannot be read, `km_now` is `null`, as with no reading. A paper needs the new `due_date` (`422`
without it); it replaces the old one.

## Tyres

The car's tyre sets: which one is on, the km and age of each, and a hint
when it is time to swap. See [design.md](design.md#tyres).

| method | path | does |
|---|---|---|
| `GET` | `/tyres` | `km_now`, the `fitted` set, `hint`, `age_warning` and all `sets` |
| `GET` | `/tyres/daily` | temperature and pressure of each tyre, by day |
| `GET` | `/tyres/sets` | all sets, by name |
| `POST` | `/tyres/sets` | create; the server picks the id |
| `PUT` | `/tyres/sets/{id}` | change |
| `DELETE` | `/tyres/sets/{id}` | delete; `409` when the set has swaps (retire it instead) |
| `POST` | `/tyres/swaps` | put a set on: `{"set_id", "date"?, "km"?}` |
| `GET` | `/tyres/swaps` | the swap log, newest first |

A set: `name`, `season` (`winter`, `summer` or `all`), `size`, `dot` (the
DOT date code `WWYY`, for example `0721` = week 7 of 2021; `422` when it is
not 4 digits or the week is not 1 to 53), `retired`, `note`. Errors and
versions work as for places.

Each set also gets:

- `km`: the odometer change over each time it was on. The set on now runs
  to `km_now`.
- `age_years`: from the Monday of the DOT week to today; `null` without a
  DOT code.
- `age_warning`: older than `EVJ_TYRE_MAX_AGE_YEARS` (default 6).
- `fitted_since`: the swap day, for the set on now; else `null`.

`fitted` is the set of the last swap (by date, then km), or `null`.
`age_warning` at the top lists the names of the sets, not retired, that are
too old.

`hint` is `winter`, `summer` or `null`. With a `summer` set on, it is
`winter` when the mean outside temperature of the last `EVJ_TYRE_SWAP_DAYS`
days (default 7) is below `EVJ_TYRE_SWAP_C` (default 7 °C); with a `winter`
set on, `summer` when it is above. Only days with a car reading count. No
hint with an `all` set on, when no set of the other season is left (not
retired), or with fewer days of readings.

`POST /tyres/swaps`: `date` defaults to today and `km` to `km_now`; `422`
when there is no km at all or no such set. The set that was on before comes
off at the same moment.

`GET /tyres/daily?from=YYYY-MM-DD&to=YYYY-MM-DD` gives one row per local day
with tyre readings, oldest first: `{"day", "set_id", "swap", "fl", "fr", "rl",
"rr"}`. Each wheel has `cold_bar` (the first new pressure after a park of 6 h
or more), `temp_c_max` and `bar_max` (the highest while driving) and
`warmer_c` (how much warmer it is than the median of the other three while
driving). A value is `null` when the car gave no valid one, never 0. `set_id` is the set that is on.
On the day of a swap, `swap` is true and all values are `null`. Compare
only days with the same `set_id`. `from` after `to`, or more than 400 days,
gets `422`. Rules: [design.md](design.md#tyre-readings-by-day).

## Planned trips

A trip that the forecast cannot know, for example a long drive tomorrow
([forecast.md](forecast.md#planned-trips)). Only the full token may use it.

| method | path | does |
|---|---|---|
| `GET` | `/plans` | the plans from today on, by day |
| `POST` | `/plans` | plan `{"day": "YYYY-MM-DD", "route_id": "…"}` or `{"day": …, "place_id": "…"}` |
| `DELETE` | `/plans/{id}` | remove it (`204`) |

- `day` is the local day of the trip, today or later. A day that is over, an
  unknown id, or both ids or none give `422`.
- The answer has the `id` and `km`, the estimated road km from home and back.
  `km` is `null` when the route, one of its places or the home place is gone;
  the plan does not count then.
- The same day and the same route or place again is the same plan (`200`), so
  a client can send it twice. Other plans for the day add up.
- The advice has the plan while it is for that day: from 12:00 the day before
  to 12:00 of the day. So a plan set for today after 12:00 is in no advice. A
  change shows after the next recompute, usually within `EVJ_INTERVAL_SEC`.
  `plans` in the advice tells how many are in it.

## Advice

`GET /advice`: tomorrow's forecast and charging advice from the last
recompute, the same object as `advice` in the MQTT summary
([forecast.md](forecast.md)). `404` before the first recompute, or when
there is no forecast (too little history, or no SoC known). Also `404`, with
and without parameters, when the advice is not for the next morning: `day`
must be tomorrow after 12:00 local time, and today before it. So after 12:00
the answer is `404` until the next good recompute.

`made_at` (local ISO time) is when the recompute made the forecast, with the
last SoC known then. A recompute runs every `EVJ_INTERVAL_SEC`; when they fail, the
advice gets old (#128). Without `soc` in the request, an advice older than
1 hour (or 3 intervals, when that is longer) is a `404`. With `soc` only the
forecast is old, so there is an answer; `made_at` tells how old it is.

`plans` and `plan_kwh` tell how many [planned trips](#planned-trips) are in the
forecast and the kWh they add.

A `404` means "not known", never "no charge needed".
When the car charges now, `charging_now`, `now_level`, `now_since`,
`reach_zone_end` and `reach_departure` tell the running charge
([forecast.md](forecast.md#a-charge-that-runs-now)).

`GET /advice?soc=<SoC % now>&km_home=<km to home>`: the same advice made
again on request, for a client in the car on the way home
([forecast.md](forecast.md#advice-on-request)). Both are optional; with
either one, the response adds `soc_arrival` (the SoC expected at home) and
`computed_at` (now), and the `message` starts with the arrival SoC. Without
`soc`, the SoC of the last recompute is used. `soc` is 0–100, `km_home` is
0 or more; other values give `422`. Without parameters `computed_at` and
`soc_arrival` are `null`.

The client finds home in `GET /places`: the place with `"kind": "home"`.
It measures `km_home` from there (a straight line is fine; see the detour
factor).
