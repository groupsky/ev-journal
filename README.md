# ev-journal

For people who log their electric car into InfluxDB and want to see how trips,
prices and charging advice can be made from that data.

**This is my own setup. Read it, copy it, ask, but there is no support.** It is
made for one car and one home. It works only with one certain data layout in
InfluxDB 1.x: the one that my home automation,
[homy](https://github.com/groupsky/homy), writes. The main inputs are in
[docs/design.md](docs/design.md#inputs-all-exist-today), and every field it
reads is in [source.py](src/ev_journal/source.py). There is no demo data.

## What it does

`ev-journal` turns the car data that homy stores in InfluxDB into trips,
journeys and outings, with km, kWh and a price. It writes the results back to
InfluxDB (for Grafana) and to MQTT (for Home Assistant). The design is in
[docs/design.md](docs/design.md).

## The code is public, the data is not

The data never enters this repo. That means places, place names, routes, GPS
tracks, receipts, prices paid and tokens. They live on the home server. Tests
use made-up places near 0° N 0° E (open sea). A test in CI fails when the repo
holds a coordinate outside that area.

## Settings

All settings come from the environment. Secrets come from files that the
environment points to.

| variable | meaning | default |
|---|---|---|
| `EVJ_INFLUX_URL` | InfluxDB 1.x URL | `http://influxdb:8086` |
| `EVJ_INFLUX_DB` | database | `homy` |
| `EVJ_INFLUX_READ_USER` | read user | — |
| `EVJ_INFLUX_READ_PASSWORD_FILE` | file with the read password | — |
| `EVJ_INFLUX_WRITE_USER` | write user | — |
| `EVJ_INFLUX_WRITE_PASSWORD_FILE` | file with the write password | — |
| `EVJ_MQTT_URL` | MQTT broker, for example `mqtt://broker:1883` | — |
| `EVJ_DATA_DIR` | folder for the SQLite store | `/data` |
| `EVJ_API_TOKEN_FILE` | file with the API token; no file, no API | — |
| `EVJ_PLACES_FILE` | places seed file ([format](docs/outputs.md#places-seed)) | — |
| `EVJ_TZ` | time zone for months and workdays | `UTC` |
| `EVJ_INTERVAL_SEC` | seconds between runs | `900` |
| `EVJ_API_HOST`, `EVJ_API_PORT` | where the [API](docs/api.md) listens | `0.0.0.0`, `8080` |
| `EVJ_SOC_TARGET` | SoC % a home charge aims for, in the live estimate | `80` |
| `EVJ_DRIFT_PCT` | drift limit for kWh per % and the meter ratio | `3` |
| `EVJ_DRIFT_KWH` | drift limit for the overhead per home charge | `0.5` |
| `EVJ_HOLIDAYS` | country code for official holidays ([forecast](docs/forecast.md)) | — |
| `EVJ_DAYS_OFF` | extra days off, `YYYY-MM-DD,…` | — |
| `EVJ_DEPARTURE` | departure, `HH:MM`, for every day type without its own; the charge ends by then | — |
| `EVJ_DEPARTURE_<TYPE>` | departure for one day type (`WORKDAY`, `WEEKEND`, `HOLIDAY` or an extra type), `HH:MM` or `none` (end at the night zone end) | — |
| `EVJ_DAY_TYPES` | extra day types by date range, `name:YYYY-MM-DD..YYYY-MM-DD,…` (both days included); each name has its own departure and forecast pool; regular rhythms (every odd month, every 5th, …) are found without it ([forecast](docs/forecast.md#rhythms-effects)) | — |
| `EVJ_TIMER_STEP_MIN` | step of the car's charge timer, minutes | `15` |
| `EVJ_RESERVE_PCT` | SoC % added to the bad-day need | `10` |
| `EVJ_PREHEAT` | `1` when a weekday preheat is set in the car | — |
| `EVJ_HEAT_VENT_DELTA_C` | the cabin heater counts as on when the vent air is at least this many °C warmer than the cabin ([design](docs/design.md#heating)) | `8` |
| `EVJ_PLUG_CHECK_AT` | time of the evening plug check, `HH:MM` local, or `none` (off) ([forecast](docs/forecast.md#plug-check)) | `22:30` |
| `EVJ_TYRE_MAX_AGE_YEARS` | a tyre set older than this gets a warning ([api](docs/api.md#tyres)) | `6` |
| `EVJ_TYRE_SWAP_C` | the season line for the tyre swap hint, °C | `7` |
| `EVJ_TYRE_SWAP_DAYS` | days with a reading that the swap hint averages | `7` |
| `EVJ_XWEATHER_ID_FILE`, `EVJ_XWEATHER_SECRET_FILE` | One id file and one secret file enable road checks. For fallback, give two comma-separated lists of file paths in matching order ([api](docs/api.md#road-check)) | — |
| `EVJ_CAR_TOKEN_FILE` | file with the car token: only the proxy and the GETs the car reads ([api](docs/api.md#auth)) | — |
| `EVJ_GOOGLE_ROUTES_KEY_FILE` | file with a Google key for the Routes API; without it `POST /proxy/routes` gives `503` ([api](docs/api.md#proxy-for-the-car)) | — |
| `EVJ_PROXY_PER_MIN`, `EVJ_PROXY_PER_DAY` | proxy calls per token a minute and a UTC day | `20`, `1000` |
| `EVJ_ROAD_LEAD_MIN` | the road check runs this many minutes before the next likely trip's window | `45` |
| `EVJ_ROAD_RESERVE` | Xweather accesses to keep for summaries. Skip detail if it would spend this reserve. | `1000` |
| `EVJ_ROAD_KMH` | mean speed along the way, to know when the car passes each point | `50` |
| `EVJ_ROAD_ICE_YELLOW_C` | estimate: ice YELLOW at or below this air °C, with precipitation or the dew point near | `2` |
| `EVJ_ROAD_ICE_RED_C` | estimate: ice RED at or below this air °C, with precipitation | `0` |
| `EVJ_ROAD_DEW_GAP_C` | estimate: "dew point near" means within this many °C of the air | `1` |
| `EVJ_ROAD_PRECIP_HOURS` | estimate: precipitation counts in this many hours before the car passes, and in the whole clock hour in which it passes | `6` |
| `EVJ_ROAD_FOG_YELLOW_M`, `EVJ_ROAD_FOG_RED_M` | estimate: fog YELLOW under this visibility, RED under that, metres | `1000`, `200` |

## Run

- `ev-journal` (or `ev-journal loop`): recompute every `EVJ_INTERVAL_SEC`. The
  first run after a start writes all rows to InfluxDB, later runs only the new
  and changed ones. Restart it after a restore of the database.
- `ev-journal run`: once, and writes all rows. Ends with an error code when the InfluxDB write, its
  cleanup or the MQTT summary failed.
- `ev-journal dry-run`: read only. Prints counts per month, the GPS km vs
  odometer gap, the station match counts and the back-tests.
  Writes nothing to InfluxDB or MQTT, works on a temporary copy of the
  store, and uses only the cached station feed.
- `ev-journal import-ovms DIR`: read the old OVMS daily export zips in `DIR`
  into the store: home charges for the level rates
  ([docs/home-charge.md](docs/home-charge.md)) and trips for the journeys and
  months ([docs/ovms-trips.md](docs/ovms-trips.md)).

Outputs and rules: [docs/outputs.md](docs/outputs.md). API: [docs/api.md](docs/api.md).
Away charges and their price: [docs/charges.md](docs/charges.md). Price of
trips and months: [docs/price.md](docs/price.md). SoC during a home charge
and battery model drift: [docs/home-charge.md](docs/home-charge.md).
Forecast and charging advice: [docs/forecast.md](docs/forecast.md).
The usual way between two places (`GET /usual-way`) and the next likely trip
(`GET /next-trip`), learned from past journeys:
[docs/api.md](docs/api.md#usual-way-and-next-trip).
The road check before the next likely trip (`GET /road-check` and MQTT):
[docs/api.md](docs/api.md#road-check).

## Develop

```sh
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
.venv/bin/ruff check . && .venv/bin/ruff format --check .
```

## How this project is made

AI agents write most of the code, and other agents review it. A person decides
what is built and released, and answers for it.

## If you send a change

You may use AI tools. You answer for what you send: understand it, run it and
keep it small. Say in the pull request which tool wrote a big part.

How to set it up, test it and send it: [CONTRIBUTING.md](CONTRIBUTING.md).

## Image

CI builds the image on every PR. On `main` it pushes
`ghcr.io/groupsky/ev-journal:latest` and a tag per commit.

## Licence

[Apache-2.0](LICENSE)
