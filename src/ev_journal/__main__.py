"""ev-journal [loop|run|dry-run|import-ovms DIR]

loop (the default): run every EVJ_INTERVAL_SEC seconds (the first run writes
  all rows to InfluxDB, the later ones only what changed), run the plug check
  at EVJ_PLUG_CHECK_AT, the road check EVJ_ROAD_LEAD_MIN before the next
  likely trip when the Xweather key is set, and serve the API on EVJ_API_PORT when
  EVJ_API_TOKEN_FILE is set.
run: read, recompute everything, write to InfluxDB and MQTT once. Ends with
  an error code when one of these outputs failed.
dry-run: read and recompute, print counts per month, what the plug check
  would decide now and the reminders it would send, write nothing.
import-ovms DIR: read the OVMS daily export zips in DIR and write their
  charges to the table ovms_charges (#62) and their trips and track points
  to ovms_trips and ovms_track (#63). It reads InfluxDB for the house
  charger meter and never writes to it. Run it again: the same zips give
  the same rows.
"""

import bisect
import logging
import shutil
import statistics
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from ev_journal import (
    cabinheat,
    charges,
    cleanup,
    consumption,
    daycache,
    evenings,
    forecast,
    health,
    heating,
    homecharge,
    outputs,
    ovms,
    places,
    plans,
    plugcheck,
    price,
    proxy,
    reminders,
    roadcheck,
    roadids,
    roadquota,
    source,
    track,
    tyredays,
    tyres,
    upkeep,
    ways,
)
from ev_journal.influx import Influx
from ev_journal.journeys import Result, build, month_key
from ev_journal.settings import Settings


def compute(s: Settings) -> Result:
    store = places.open_store(s.data_dir)
    if s.places_file:
        places.load_seed(store, s.places_file)
    pl = places.all_places(store)
    labels = places.all_labels(store)
    away_costs = charges.known_costs(store)
    ovms_rows = ovms.stored(store)
    old_trips, old_fixes = ovms.stored_trips(store)
    store.close()
    db = Influx(s.influx_url, s.influx_db, s.influx_read_user, s.influx_read_password)
    trips, sessions = source.trips(db), source.charges(db)
    if not trips:
        return build([], [], [], pl, ZoneInfo(s.tz), labels=labels)
    source.charge_details(db, sessions)
    start = min(t.start for t in trips) - 86_400_000
    end = int(time.time() * 1000) + 60_000
    home = source.home_costs(db)
    # Only the trips before the live log, so none counts twice.
    first = min(x.start for x in [*trips, *sessions])
    old_trips = [t for t in old_trips if t.end < first]
    kpp = price.kwh_per_pct(sessions, set(home))
    r = build(
        ovms.journal_trips(old_trips, kpp) + trips,
        sessions,
        [f for f in old_fixes if f[0] < first] + source.fixes(db, start, end),
        pl,
        ZoneInfo(s.tz),
        odometer=source.odometer(db, start, end),
        labels=labels,
        ovms_odometer=ovms.odometer(old_trips),
    )
    # A home charge never takes a receipt from when it counted as away (#89).
    costs = {t: c for t, c in {**away_costs, **home}.items() if c is not None}
    ps, prices, outdoor = preheats(s, db, r, set(home), start, end)
    heating.charge_costs(costs, ps, prices)
    price.apply(r, costs, set(home), ZoneInfo(s.tz))
    first_trip = {j.id: j.trips[0] for j in r.journeys}
    for p in ps:
        t = first_trip.get(p.journey)
        p.cost_eur = heating.cost(p, prices, t.price_eur_per_kwh if t else None)
    heating.totals(r, ps, ZoneInfo(s.tz))
    try:
        cabin_heat(s, db, r)
    except Exception as e:  # extra fields: the rest of the run goes on
        print(f"ev-journal: no heating estimate: {e!r}", file=sys.stderr)
    r.heating_rows = heating.journey_rows(r, outdoor)
    try:
        outside(s, db, r)
    except Exception as e:  # one extra field: the rest of the run goes on
        print(f"ev-journal: no outside temperature of the journeys: {e!r}", file=sys.stderr)
    home_charge_model(s, db, r, set(home), end, ovms_rows)
    advice(s, db, r, pl)
    return r


def cabin_heat(s: Settings, db: Influx, r: Result) -> None:
    """The cabin heater's kWh and € of each journey, estimated (#48)."""
    tz = ZoneInfo(s.tz)
    first = min((j.start for j in r.journeys if j.source == "live"), default=None)
    if first is None:
        return
    days = daycache.DayCache(
        places.store_path(s.data_dir),
        tz,
        "cabin_heat",
        cabinheat.VERSION,
        lambda a, b: cabinheat.summarize(*source.cabin_heat_frames(db, a, b), tz),
    )
    rows = days.days(datetime.fromtimestamp(first / 1000, tz).date(), days.today())
    cabinheat.apply(r, rows, s.heat_vent_delta_c, tz)


def outside(s: Settings, db: Influx, r: Result) -> None:
    """The outside temperature of each journey (#97)."""
    store = places.open_store(s.data_dir)
    try:
        consumption.fill_temps(
            store,
            [j for j in r.journeys if j.source == "live"],  # the old ones have it already
            lambda a, b: source.outside_readings(db, a, b),
            int(time.time() * 1000),
        )
    finally:
        store.close()


PREHEAT_SEARCH_MS = 24 * 3_600_000  # the meter fallback looks this far after a home charge


def preheats(s: Settings, db: Influx, r: Result, home: set[int], start: int, end: int):
    """The preheats on the plug with their kWh, zone, journey and home
    charge, the home prices by zone and the outside temperature (#47)."""
    tz = ZoneInfo(s.tz)
    ps = heating.from_states(source.preheat_minutes(db, start, end))
    charge_spans = [(c.start, c.end) for c in r.charges]
    for i, p in enumerate(ps):
        # At most 10 min earlier and 1 h later than the car app saw it.
        mins = source.meter_minutes(db, p.start - 600_000, p.end + 3_600_000)
        ps[i : i + 1] = heating.stretch([p], mins, charge_spans)
    ps = heating.stretch(ps, [], [])  # join the ones that now overlap
    home_charges = [
        c for c in r.charges if c.start in home or (c.place is not None and c.place.kind == "home")
    ]
    trip_starts = [t.start for t in r.trips]
    charge_starts = [c.start for c in r.charges]
    for c in home_charges:
        # Up to the next trip or charge, so a later charge is never a preheat.
        nxt = [t for t in trip_starts + charge_starts if t > c.end]
        w0, w1 = c.end, min([*nxt, c.end + PREHEAT_SEARCH_MS])
        if w1 - w0 < 60_000:
            continue
        mins = source.meter_minutes(db, w0 - 60_000, w1)
        ps += heating.from_meter(
            mins, [c.end], trip_starts, source.soc_minutes(db, w0 - 5 * 60_000, w1), ps
        )
    outdoor = source.outdoor(db, start, end)
    ots = [t for t, _c in outdoor]
    for p in ps:
        mins = source.meter_minutes(db, p.start - 2 * 60_000, p.end + 60_000)
        p.wall_kwh = heating.wall_kwh(mins, p)
        p.battery_kwh = heating.battery_kwh(source.counters(db, p.start - 10 * 60_000, p.end), p)
        i = bisect.bisect_right(ots, p.start)
        p.outdoor_c = outdoor[i - 1][1] if i and p.start - ots[i - 1] <= 3_600_000 else None
        p.zone = heating.zone(p.start, tz)
    heating.link(ps, [j.start for j in r.journeys])
    heating.inside_charge(ps, [(c.start, c.end) for c in home_charges])
    prices = heating.home_prices(
        source.home_charge_rows(db, end - heating.PRICE_DAYS * 86_400_000), end
    )
    return sorted(ps, key=lambda p: p.start), prices, outdoor


def night_temp(pl: list) -> Callable | None:
    """zone → the forecast mean outside °C of the night at home (Open-Meteo,
    #36), None when it fails; None with no home place."""
    home = next((p for p in pl if p.kind == "home"), None)
    if home is None:
        return None

    def get(zone) -> float | None:
        try:
            fetch = lambda url: roadcheck.urllib_fetch(url, timeout=5)  # noqa: E731
            return roadcheck.night_temp(fetch, home.lat, home.lon, zone)
        except Exception as e:  # noqa: BLE001 - the advice goes on without it
            print(f"ev-journal: no night temperature: {e!r}", file=sys.stderr)
            return None

    return get


def advice(s: Settings, db: Influx, r: Result, pl: list = ()) -> None:
    """Tomorrow's forecast and charging advice (#9)."""
    tz, now = ZoneInfo(s.tz), int(time.time() * 1000)
    y = time.gmtime().tm_year
    try:
        hols = forecast.holiday_set(s.holidays_country, s.days_off, range(y - 2, y + 2))
    except (ValueError, NotImplementedError) as e:  # a bad EVJ_HOLIDAYS or EVJ_DAYS_OFF
        print(f"ev-journal: no advice: {e!r}", file=sys.stderr)
        return
    soc = r.home_charge["soc_now"] if r.home_charge else source.last_soc(db, now)
    kpp = r.soc_model.kwh_per_pct if r.soc_model else homecharge.DEFAULT_KWH_PER_PCT
    hc = r.home_charge
    running = None
    if hc and hc["kw_now"] is not None:  # the meter shows a charge now (#61)
        running = (hc["kw_now"], datetime.fromtimestamp(hc["block_start"] / 1000, tz))
    store = places.open_store(s.data_dir)
    try:
        planned = plans.km_by_day(store, datetime.fromtimestamp(now / 1000, tz).date())
    finally:
        store.close()
    r.advice = forecast.plan(
        r,
        tz,
        now,
        soc,
        kpp,
        hols,
        s.departure,
        s.reserve_pct,
        s.preheat,
        s.departures,
        s.day_ranges,
        s.timer_step_min,
        r.levels or forecast.LEVELS,
        forecast.display_map(source.soc_pairs(db, now - 90 * 86_400_000)),
        running,
        night_temp(pl),
        r.level_ref_c if r.level_ref_c is not None else forecast.REF_C,
        planned,
    )


def charge_models(s: Settings, r: Result, hc: list, ovms_rows=()) -> None:
    """The models from the live home charges. The OVMS charges (#62) join
    only the level rates and their months: their battery kWh comes from the
    live kWh per %, so they would teach the other models nothing new."""
    r.backtest = homecharge.backtest(hc)
    r.soc_model = homecharge.fit(hc)
    # Only the nights before the first live home charge, so none counts twice.
    first = min((c.start for c in hc), default=None)
    ov = [c for c in ovms_rows if first is None or c.end < first]
    ov = ovms.home_charges(ov, r.soc_model.kwh_per_pct, ZoneInfo(s.tz))
    r.level_sources = {"live": hc, "ovms": ov}
    r.levels = forecast.levels(hc + ov)
    r.level_ref_c = forecast.ref_temp(hc + ov)
    for c in hc + ov:
        r.level_months.setdefault(c.month, []).append(c)
    r.level_months = {k: forecast.level_rates(v) for k, v in sorted(r.level_months.items())}
    months = homecharge.drift(hc, s.drift_pct, s.drift_kwh)
    for m in r.months:
        if mm := months.get(m.key):
            m.kwh_per_pct, m.meter_ratio = mm.kwh_per_pct, mm.meter_ratio
            m.overhead_kwh, m.drift_flag = mm.overhead_kwh, mm.drift_flag


def home_charge_model(
    s: Settings, db: Influx, r: Result, home: set[int], now: int, ovms_rows=()
) -> None:
    """Back-test, drift per month and the live estimate of a home charge (#8).
    ovms_rows: the stored OVMS charges (#62), for the level rates only."""
    tz = ZoneInfo(s.tz)
    hc = []
    for c in r.charges:
        at_home = c.start in home or (c.place is not None and c.place.kind == "home")
        if not at_home or not c.kwh or c.soc_start is None or c.soc_end is None:
            continue
        bs = homecharge.blocks(source.meter_minutes(db, c.start - 5 * 60_000, c.end))
        bs = [b for b in bs if b.end >= c.start]
        meter, _pre = homecharge.split(bs)
        if meter > 0:
            hc.append(
                homecharge.HomeCharge(
                    c.start,
                    meter,
                    c.kwh,
                    c.soc_start,
                    c.soc_end,
                    month_key(c.start, tz)[0],
                    homecharge.charging_hours(bs),
                )
            )
    r.live_charges = hc
    charge_models(s, r, hc, ovms_rows)
    last = r.trips[-1] if r.trips else None
    if last is None or last.end_place is None or last.end_place.kind != "home":
        return
    bs = [
        b
        for b in homecharge.blocks(source.meter_minutes(db, last.end - 5 * 60_000, now))
        if b.end >= last.end
    ]
    soc = source.last_soc(db, bs[0].start) if bs else None
    real_now = int(time.time() * 1000)
    r.home_charge = homecharge.live(bs, soc, r.soc_model, real_now, s.soc_target)


def away(s: Settings, r: Result, data_dir=None, fetch=None) -> str:
    """Update the station feed (daily) and the away charges in the store."""
    data_dir = data_dir or s.data_dir
    db = places.open_store(data_dir)
    try:
        now = int(time.time() * 1000)
        cache = data_dir / "fines-locations.geojson"
        args = (fetch,) if fetch else ()
        status = charges.update_stations(db, cache, now, *args)
        charges.sync(db, r, places.all_places(db), now)
        return status
    finally:
        db.close()


def _no_fetch(url: str) -> bytes:
    raise RuntimeError("dry-run: cache only")


def error_kind(e: Exception) -> str:
    """The kind of an error, for the log. Its text can hold an address or,
    for a broken URL, a password."""
    if isinstance(cause := getattr(e, "reason", None), Exception):
        e = cause  # URLError
    code = getattr(e, "code", None) or getattr(e, "errno", None)
    return type(e).__name__ + (f" {code}" if isinstance(code, int) else "")


def keep_advice(s: Settings, r: Result, check: bool = False) -> None:
    """Keep the advice of this evening, and put the kept ones next to the real
    use of their days (#9). check: this is the plug check. Never raises."""
    try:
        store = places.open_store(s.data_dir)
        try:
            now = int(time.time() * 1000)
            evenings.keep(store, r.advice, now, s.plug_check_at, ZoneInfo(s.tz), check)
            r.evenings = evenings.by_day(store)
        finally:
            store.close()
    except Exception as e:  # a side output: the run goes on
        print(f"ev-journal: the evening advice is not kept: {e!r}", file=sys.stderr)


def write_changed(db: Influx, lines: list[str], known: dict[int, int]) -> int:
    """Write the lines that differ from known, the points that InfluxDB has
    (#139). Returns how many."""
    todo, now = outputs.changed(lines, known), outputs.point_hashes(lines)
    # Forget these first: a failed write can be half done, and the cleanup
    # deletes the points that are gone.
    for p in [p for p, h in known.items() if now.get(p) != h]:
        del known[p]
    db.write(todo)
    known.update(now)
    return len(todo)


def run(
    s: Settings,
    got: Callable[[Result], None] = lambda r: None,
    known: dict[int, int] | None = None,
) -> list[str]:
    """Recompute, then write all outputs. got takes the result before the
    outputs. known: the points that earlier runs wrote to InfluxDB; this run
    updates it. Without it all rows are written. A failed output is logged
    and does not stop the others (#114). Returns the names of the main outputs
    that failed."""
    r = compute(s)
    got(r)
    keep_advice(s, r)
    failed = []

    def output(name: str, write: Callable[[], object]) -> object:
        try:
            return write()
        except Exception as e:
            print(f"ev-journal: {name} failed: {error_kind(e)}", file=sys.stderr)
            failed.append(name)
            return None

    db = Influx(s.influx_url, s.influx_db, s.influx_write_user, s.influx_write_password)
    lines = outputs.influx_lines(r)
    sent = output(
        "InfluxDB write", lambda: write_changed(db, lines, {} if known is None else known)
    )
    written = not failed
    if s.mqtt_url:
        from ev_journal import mqtt

        now = int(time.time() * 1000)
        try:
            up = upkeep_part(s, now)
        except Exception as e:  # a side output: the summary still goes out
            print(f"ev-journal: no upkeep in the summary: {e!r}", file=sys.stderr)
            up = []
        try:
            ty = tyres_part(s, now)
        except Exception as e:  # a side output: the summary still goes out
            print(f"ev-journal: no tyres in the summary: {e!r}", file=sys.stderr)
            ty = None
        output(
            "MQTT summary",
            lambda: mqtt.publish(s.mqtt_url, outputs.summary(r, now, ZoneInfo(s.tz), up, ty)),
        )
        try:
            publish_home(s)
        except Exception as e:  # a side output: the run goes on
            print(f"ev-journal: home place publish failed: {error_kind(e)}", file=sys.stderr)
        try:
            # They could go out again each run when the broker does not confirm
            # or the disk is full, so they wait for a good run (#114).
            if not failed:
                send_reminders(s, now)
        except Exception as e:  # a side output: the run goes on
            print(f"ev-journal: reminders failed: {error_kind(e)}", file=sys.stderr)
    deleted = None
    if written:  # no old row goes before its new one is there
        reader = Influx(s.influx_url, s.influx_db, s.influx_read_user, s.influx_read_password)
        deleted = output("InfluxDB cleanup", lambda: cleanup.cleanup(reader, db, r))
    try:
        feed = away(s, r)
    except Exception as e:  # a side output
        feed = f"failed: {e!r}"
    print(
        f"ev-journal: {len(r.trips)} trips, {len(r.journeys)} journeys,"
        f" {len(lines)} rows{f' ({sent} written)' if written else ' not written'},"
        f" {'no' if deleted is None else deleted} stale deleted, station feed {feed}"
    )
    return failed


_home_lock = threading.Lock()  # the last read of the store is published last


def publish_home(s: Settings) -> None:
    """The home place, retained, for homy's car checks (#50)."""
    from ev_journal import mqtt

    with _home_lock:
        store = places.open_store(s.data_dir)
        try:
            msg = outputs.home_message(places.all_places(store), int(time.time() * 1000))
        finally:
            store.close()
        if msg is not None:
            mqtt.publish(s.mqtt_url, msg, mqtt.HOME_TOPIC)


def odometer_now(s: Settings) -> tuple[int, float] | None:
    db = Influx(s.influx_url, s.influx_db, s.influx_read_user, s.influx_read_password)
    return source.last_odometer(db)


def upkeep_part(s: Settings, now: int) -> list[dict]:
    """The upkeep items for the MQTT summary (#44)."""
    odo = odometer_now(s)
    store = places.open_store(s.data_dir)
    try:
        today = datetime.fromtimestamp(now / 1000, ZoneInfo(s.tz)).date()
        return upkeep.mqtt_part(upkeep.items(store, today, odo[1] if odo else None))
    finally:
        store.close()


def tyre_rules(s: Settings) -> tyres.Rules:
    return tyres.Rules(s.tyre_max_age_years, s.tyre_swap_c, s.tyre_swap_days)


def outside_temps(s: Settings) -> list[float]:
    """One mean outside temperature per day with a reading, over the last 30
    days, or 3 times EVJ_TYRE_SWAP_DAYS when that is longer (#45)."""
    db = Influx(s.influx_url, s.influx_db, s.influx_read_user, s.influx_read_password)
    days = max(30, 3 * s.tyre_swap_days)
    return source.outside_temps(db, int(time.time() * 1000) - days * source.DAY, s.tz)


def tyres_part(s: Settings, now: int) -> dict:
    """The tyres for the MQTT summary (#45)."""
    odo = odometer_now(s)
    try:
        temps = outside_temps(s)
    except Exception as e:  # no hint, the rest still goes out
        print(f"ev-journal: no outside temperature: {e!r}", file=sys.stderr)
        temps = []
    store = places.open_store(s.data_dir)
    try:
        today = datetime.fromtimestamp(now / 1000, ZoneInfo(s.tz)).date()
        sets, swaps = tyres.load(store)
        o = tyres.overview(sets, swaps, today, odo[1] if odo else None, temps, tyre_rules(s))
        return tyres.mqtt_part(o)
    finally:
        store.close()


def reminder_inputs(s: Settings, store, now: int) -> tuple[list[dict], dict | None, datetime]:
    """The upkeep items, the tyre overview and now in local time. The tyre
    overview is None with fewer than EVJ_TYRE_SWAP_DAYS days of outside
    temperature, so a gap in the readings does not look like a gone hint."""
    odo = odometer_now(s)
    km = odo[1] if odo else None
    local = datetime.fromtimestamp(now / 1000, ZoneInfo(s.tz))
    items = upkeep.items(store, local.date(), km)
    try:
        temps = outside_temps(s)
    except Exception as e:
        print(f"ev-journal: no tyre reminders: {e!r}", file=sys.stderr)
        return items, None, local
    if len(temps) < s.tyre_swap_days:
        return items, None, local
    sets, swaps = tyres.load(store)
    return items, tyres.overview(sets, swaps, local.date(), km, temps, tyre_rules(s)), local


def send_reminders(s: Settings, now: int) -> None:
    """Upkeep and tyre reminders, once per threshold (#46)."""
    from ev_journal import mqtt

    store = places.open_store(s.data_dir)
    try:
        items, ty, local = reminder_inputs(s, store, now)
        sent = reminders.run(
            store,
            items,
            ty,
            now,
            local,
            lambda m: mqtt.publish(s.mqtt_url, m, mqtt.NOTICE_TOPIC, retain=False),
        )
    finally:
        store.close()
    if sent:
        print(f"ev-journal: {len(sent)} reminders sent")


def publish_home_soon(s: Settings) -> None:
    """After a place change in the API: publish in the background, so a slow
    broker does not hold the API answer."""

    def go():
        try:
            publish_home(s)
        except Exception as e:
            print(f"ev-journal: home place publish failed: {e!r}", file=sys.stderr)

    threading.Thread(target=go, daemon=True).start()


def plug_decision(s: Settings, r: Result, now: int) -> tuple[str | None, str]:
    """The plug check on fresh data: (notice text or None, the reason)."""
    db = Influx(s.influx_url, s.influx_db, s.influx_read_user, s.influx_read_password)
    last = r.trips[-1] if r.trips else None
    at_home = (
        last is not None
        and last.end_place is not None
        and last.end_place.kind == "home"
        and not source.moved_after(db, last.end)
    )
    state = "unknown"
    if at_home:
        meter = [w for _t, w, _e in source.meter_minutes(db, last.end, now)]
        state = plugcheck.plug_state(source.plug_frames(db, last.end), meter)
    return plugcheck.decide(r.advice, at_home, state)


def plug_once(r: Result) -> str | None:
    """Without an advice: the key that allows one notice after the last trip (#116)."""
    return None if r.advice or not r.trips else plugcheck.no_advice_key(r.trips[-1].start)


def plug_check(s: Settings, at: int) -> None:
    """Read fresh data, decide, and publish the notice once per evening (#43).
    at: the planned check time; it gives the notice id and time."""
    r = compute(s)
    keep_advice(s, r, check=True)
    now = int(time.time() * 1000)
    text, why = plug_decision(s, r, now)
    print(f"ev-journal: plug check: {why}")
    if text is None or not s.mqtt_url:
        return
    from ev_journal import mqtt

    local = datetime.fromtimestamp(at / 1000, ZoneInfo(s.tz))
    n = plugcheck.notice(local.date().isoformat(), local.isoformat(timespec="seconds"), text)
    store = places.open_store(s.data_dir)
    try:
        sent = plugcheck.send(
            store,
            n,
            lambda m: mqtt.publish(s.mqtt_url, m, mqtt.NOTICE_TOPIC, retain=False),
            now,
            plug_once(r),
        )
        if not sent:
            print("ev-journal: plug check: the notice went out before, not sent again")
    finally:
        store.close()


def journey_ends(r: Result) -> list[tuple[int, float, float]]:
    """For the place suggestions. The old OVMS journeys stay out: only where
    the car goes now."""
    return [
        (j.end, *j.trips[-1].end_pos)
        for j in r.journeys
        if j.trips[-1].end_pos and j.source == "live"
    ]


def journey_fixes(r: Result) -> dict[int, tuple[int, int, list]]:
    """Per journey id: its start, end and real GPS fixes."""
    return {j.id: (j.start, j.end, [f for t in j.trips for f in t.fixes]) for j in r.journeys}


def way_rows(r: Result) -> list[dict]:
    """The journeys for the usual way and the next trip (#54). Like the
    forecast, they do not learn from the old OVMS journeys (#63)."""
    return [
        {
            "start": j.start,
            "from": j.start_place.id if j.start_place else None,
            "to": j.end_place.id if j.end_place else None,
            "fixes": [f for t in j.trips for f in t.fixes],
            "not_me": j.not_me,
        }
        for j in r.journeys
        if j.source == "live"
    ]


def journey_track(s: Settings, fixes: dict, journey_id: int) -> list[dict] | None:
    """The map points of one journey, with the energy counters read now."""
    if journey_id not in fixes:
        return None
    start, end, fx = fixes[journey_id]
    if not fx:
        return []
    db = Influx(s.influx_url, s.influx_db, s.influx_read_user, s.influx_read_password)
    return track.journey_track(fx, source.counters(db, start, end))


def road_due(s: Settings, state: dict, now: int) -> int | None:
    """When the road check for the next likely trip is due, ms; None: no
    key, no likely trip with a usual way, or already checked (#55)."""
    if not (s.xweather_id and s.xweather_secret):
        return None
    trip = ways.next_trip(state["way_rows"], state["rhythm"], ZoneInfo(s.tz), now)
    if not trip["found"] or roadcheck.trip_key(trip) == state["road_done"]:
        return None
    state["road_trip"] = trip
    return roadcheck.due_at(trip, s.road_lead_min)


def road_keys(s, path=None):
    from ev_journal import mqtt

    def notify(msg):
        if s.mqtt_url:
            mqtt.publish(s.mqtt_url, msg, mqtt.ROAD_QUOTA_TOPIC)

    return roadquota.Quota([(s.xweather_id, s.xweather_secret), *s.xweather_extra], path, notify)


def road_client(s, state, fetch):
    if state.get("road_quota") is None:
        state["road_quota"] = road_keys(s)
    return roadcheck.Client(
        fetch, s.xweather_id, s.xweather_secret, s.routes_key, quota=state["road_quota"]
    )


def road_check(s: Settings, state: dict, now: int, fetch=roadcheck.urllib_fetch) -> dict:
    """Check the road weather for state["road_trip"], keep it for the API
    and publish it on MQTT. Marks the trip as checked, also on a failure."""
    from ev_journal import mqtt

    trip = state["road_trip"]
    state["road_done"] = roadcheck.trip_key(trip)
    out = roadcheck.check(
        trip["way"]["line"]["coordinates"],
        int(datetime.fromisoformat(trip["start"]).timestamp() * 1000),
        now,
        road_client(s, state, fetch),
        ZoneInfo(s.tz),
        s.road_kmh,
        s.road_reserve,
        None,
        s.road_rules,
        state.get("road_ids"),
    )
    out = {"trip": {k: trip[k] for k in ("from", "to", "start", "end")}} | out
    state["road_check"] = out
    if s.mqtt_url:
        mqtt.publish(s.mqtt_url, out, mqtt.ROAD_TOPIC)
    return out


def proxy_road(s: Settings, state: dict, points: list, fetch=roadcheck.urllib_fetch) -> dict:
    """POST /proxy/road: the road check at the car's points, sharing the
    quota with the road check (#70)."""
    now = int(time.time() * 1000)
    out = roadcheck.at_points(
        points,
        now,
        road_client(s, state, fetch),
        ZoneInfo(s.tz),
        s.road_reserve,
        None,
        s.road_rules,
        state.get("road_ids"),
    )
    return out


def proxy_routes(s: Settings, origin, destination, departure_ms, fetch=roadcheck.urllib_fetch):
    """POST /proxy/routes with the server's Google Routes key (#70)."""
    client = roadcheck.Client(fetch, s.xweather_id, s.xweather_secret, s.routes_key)
    return proxy.routes(client, s.routes_key, origin, destination, departure_ms)


def no_query(record: logging.LogRecord) -> bool:
    """A filter for uvicorn's access log: the path without the query string.
    A line in a form that is not known is dropped."""
    if not (isinstance(record.args, tuple) and len(record.args) == 5):
        return False
    client, method, path, version, status = record.args
    record.args = (client, method, str(path).partition("?")[0], version, status)
    return True


def serve_api(s: Settings, state: dict) -> None:
    import uvicorn

    from ev_journal.api import create_app

    places.open_store(s.data_dir).close()  # create or upgrade the tables
    reader = Influx(s.influx_url, s.influx_db, s.influx_read_user, s.influx_read_password)
    health_series = health.Health(
        places.store_path(s.data_dir),
        ZoneInfo(s.tz),
        lambda a, b: source.health_frames(reader, a, b),
    )
    tyre_series = daycache.DayCache(
        places.store_path(s.data_dir),
        ZoneInfo(s.tz),
        "tyres",
        tyredays.VERSION,
        lambda a, b: tyredays.summarize(source.tyre_frames(reader, a, b), ZoneInfo(s.tz)),
    )
    speed_series = daycache.DayCache(
        places.store_path(s.data_dir),
        ZoneInfo(s.tz),
        "speed",
        consumption.VERSION,
        lambda a, b: consumption.summarize(source.drive_frames(reader, a, b), ZoneInfo(s.tz)),
    )
    app = create_app(
        places.store_path(s.data_dir),
        s.api_token,
        ZoneInfo(s.tz),
        lambda: state["stops"],
        lambda: state["journeys"],
        lambda: state["advice"],
        lambda: state["advice_ctx"],
        lambda jid: journey_track(s, state["fixes"], jid),
        lambda: state["journey_items"],
        (lambda: publish_home_soon(s)) if s.mqtt_url else lambda: None,
        lambda: odometer_now(s),
        lambda: outside_temps(s),
        tyre_rules(s),
        health_series.daily,
        health_series.fan,
        lambda: state["heating_rows"],
        lambda: state["way_rows"],
        lambda: state["rhythm"],
        lambda: state["road_check"],
        car_token=s.car_token,
        road_proxy=(
            (lambda pts: proxy_road(s, state, pts)) if s.xweather_id and s.xweather_secret else None
        ),
        routes_proxy=(lambda o, d, t: proxy_routes(s, o, d, t)) if s.routes_key else None,
        limit=proxy.RateLimit(s.proxy_per_min, s.proxy_per_day),
        tyre_days=tyre_series.days,
        speed_days=speed_series.days,
        home_charges=lambda: state["home_charges"],
        advice_max_age_s=max(3600, 3 * s.interval_sec),  # one or two failed runs are fine
    )
    config = uvicorn.Config(app, host=s.api_host, port=s.api_port, ws="none")
    logging.getLogger("uvicorn.access").addFilter(no_query)  # after Config sets up the logs
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            return
        if not thread.is_alive():
            break
        time.sleep(0.1)
    sys.exit(f"ev-journal: the API did not start on {s.api_host}:{s.api_port}")


def by_key(t: int, r: Result) -> str:
    return next(m.key for m in reversed(r.months) if m.start <= t)


def print_heating(s: Settings, r: Result) -> None:
    """Preheats, the compare table and the battery heater check (#47).
    Money stays out: kWh and counts only."""
    ps = r.preheats

    def n(cond) -> int:
        return sum(1 for p in ps if cond(p))

    def mean(vals: list) -> str:
        return f"{statistics.fmean(vals):.2f} (n = {len(vals)})" if vals else "- (n = 0)"

    print(
        f"preheats: {len(ps)}, from state {n(lambda p: p.source == 'state')},"
        f" from meter {n(lambda p: p.source == 'meter')},"
        f" inside a home charge {n(lambda p: p.in_charge is not None)},"
        f" with a journey {n(lambda p: p.journey is not None)},"
        f" with a cost {n(lambda p: p.cost_eur is not None)}"
    )
    print(
        f"  mean wall kWh {mean([p.wall_kwh for p in ps if p.wall_kwh is not None])},"
        f" mean battery kWh {mean([p.battery_kwh for p in ps if p.battery_kwh is not None])}"
    )
    since = int(time.time() * 1000) - 90 * source.DAY
    live = [j for j in r.journeys if j.source == "live"]
    quality = {q: sum(j.heat_quality == q for j in live) for q in ("ok", "rough", "none")}
    kws = ", ".join(f"{b:+d}..{b + heating.BAND_C:+d} °C {kw:.2f}" for b, kw in r.heater_kw.items())
    print(f"cabin heater estimate: journeys {quality}; heater kW by band: {kws or '-'}")
    print("preheat vs no preheat, commute journeys, last 90 days:")
    print("  band °C   preheat  n  preheat kWh  battery kWh  kWh/100km  heater kWh est")
    for g in heating.compare([j for j in r.heating_rows if j["start"] >= since]):
        vals = [g.get(k) for k in ("preheat_kwh", "battery_kwh", "kwh_per_100km", "heat_kwh_est")]
        txt = "  ".join("-" if v is None else f"{v:10.2f}" for v in vals)
        lo, hi = g["band_c"]
        print(f"  {lo:+3d}..{hi:+3d}  {g['preheat']!s:5s} {g['count']:4d}  {txt}")
    live = [t for t in r.trips if t.source == "live"]
    if not live:
        return
    db = Influx(s.influx_url, s.influx_db, s.influx_read_user, s.influx_read_password)
    hs, ms = source.heater(db, live[0].start - source.DAY, int(time.time() * 1000))
    on = heating.heater_on(hs, ms)
    home = [
        (c.start, c.end)
        for c in r.charges
        if c.home_cost or (c.place is not None and c.place.kind == "home")
    ]
    step = source.HEATER_BUCKET_MS
    pre_on = heating.on_minutes(on, [(p.start, p.end) for p in ps], step)
    ch_on = heating.on_minutes(on, home, step)
    print(
        f"battery heater: {len(on)} of {len(hs)} buckets ({source.HEATER_BUCKET}) above the"
        f" warmest module by {heating.HEATER_MARGIN_C} °C"
    )
    print(
        f"  in {sum(m > 0 for m in pre_on)}/{len(ps)} preheats ({sum(pre_on):.0f} min),"
        f" in {sum(m > 0 for m in ch_on)}/{len(home)} home charges ({sum(ch_on):.0f} min)"
    )


def copy_store(src: Path, dst: Path) -> None:
    for name in ("ev-journal.sqlite", "fines-locations.geojson"):
        if (src / name).exists():
            shutil.copy2(src / name, dst / name)


def dry_run(s: Settings) -> None:
    r = compute(s)
    print("month    trips journeys outings  gps_km  odo_km   gap%  gps_trips")
    by_month = {}
    for t in r.trips:
        key = next(m.key for m in reversed(r.months) if m.start <= t.start)
        by_month.setdefault(key, []).append(t)
    for m in r.months:
        gps = sum(t.km_source == "gps" for t in by_month.get(m.key, []))
        odo = f"{m.odo_km:7.0f}" if m.odo_km is not None else "      -"
        gap = f"{m.gap_pct:+6.2f}" if m.gap_pct is not None else "     -"
        print(
            f"{m.key}  {m.trips:5d} {m.journeys:8d} {m.outings:7d} {m.km:7.0f} {odo} {gap}"
            f"  {gps}/{m.trips}"
        )
    # Money stays out of this print: only shares and percentages.
    print("month   priced trips  kWh/100km  home vs other charges  driving cost vs home price")
    for m in r.months:
        mc = [c for c in r.charges if by_key(c.start, r) == m.key]
        tr = [t for t in r.trips if by_key(t.start, r) == m.key]
        home = [c for c in mc if c.home_cost and c.kwh]
        others = len(mc) - len(home)
        check = "-"
        paid = [c for c in home if c.cost_eur is not None]
        if paid and m.priced_kwh:
            avg = sum(c.cost_eur for c in paid) / sum(c.kwh for c in paid)
            gap = (m.driving_cost_eur - m.priced_kwh * avg) / (m.priced_kwh * avg) * 100
            check = f"{gap:+.1f} %"
        k100 = f"{m.kwh_per_100km:9.1f}" if m.kwh_per_100km is not None else "        -"
        priced = sum(t.cost_eur is not None for t in tr)
        print(
            f"{m.key}  {priced:5d}/{len(tr):<5d} {k100}  {len(home):5d} / {others:<5d}"
            f"           {check}"
        )
    e = r.backtest
    if e:
        print(
            f"home charge SoC back-test: {len(e)} charges, median error"
            f" {homecharge.quantile(e, 0.5):.2f} %, p90 {homecharge.quantile(e, 0.9):.2f} %"
        )
    for m in r.months:
        if m.meter_ratio is not None:
            k = f"{m.kwh_per_pct:.3f}" if m.kwh_per_pct is not None else "-"
            print(
                f"{m.key}  kWh per % {k}  meter ratio {m.meter_ratio:.3f}"
                f"  overhead {m.overhead_kwh:.2f} kWh  drift: {m.drift_flag or '-'}"
            )
    print("forecast back-test (last 91 days): days, bad day covers, normal day error")
    for dtype, sc in forecast.score(r.forecasts).items():
        print(
            f"  {dtype:8s} {sc['days']:3d}  {sc['covered_pct']:5.1f} %"
            f"  {sc['normal_error_kwh']:.1f} kWh"
        )
    print(
        "forecast choices tried (same 91 days): kind, keys, days, bad day covers, normal day error"
    )
    for t in r.forecast_tries:
        keys = "+".join(t["choice"]) or "no key"
        mark = "  <- picked" if t["picked"] else ""
        print(
            f"  {t['kind']:7s} {keys:28s} {t['days']:3d}  {t['covered_pct']:5.1f} %"
            f"  {t['normal_error_kwh']:.1f} kWh{mark}"
        )
    fe = r.forecast_effects
    if fe.get("rows"):
        print(
            f"forecast effects (walk forward, last {forecast.EFFECT_DAYS} days):"
            " keys, days, bad day covers, normal day error"
        )
        for t in fe["rows"]:
            keys = "+".join(t["keys"]) or "today's rule"
            mark = "  <- used" if t["keys"] == fe["keys"] else ""
            print(
                f"  {keys:40s} {t['days']:3d}  {t['covered_pct']:5.1f} %"
                f"  {t['normal_error_kwh']:.2f} kWh{mark}"
            )
        for t in fe["table"]:
            if t["key"] in fe["keys"] and t["effect_kwh"]:
                print(
                    f"  {t['key']} = {t['value']} ({t['kind']}):"
                    f" {t['effect_kwh']:+.1f} kWh (n = {t['n']})"
                )
    print(
        "battery kW per level: "
        + ", ".join(f"{name} {kw:.2f}" for name, _m, kw in r.levels or forecast.LEVELS)
    )
    for src, cs in r.level_sources.items():  # where the level rates come from (#62)
        by = forecast.level_rates(cs)
        nights = forecast.level_rates([c for c in cs if c.hours >= 5])
        print(
            f"  {src:5s} {len(cs)} home charges: "
            + ", ".join(
                f"{name} {statistics.median(by[name]):.2f} (n = {len(by[name])},"
                f" full nights >= 5 h: {len(nights.get(name, ()))})"
                for name, _m, _kw in forecast.LEVELS
                if name in by
            )
        )
    for key, by in r.level_months.items():  # to see a season or temperature effect
        print(
            f"  {key}  "
            + ", ".join(
                f"{name} {statistics.median(by[name]):.2f} (n = {len(by[name])})"
                for name, _m, _kw in forecast.LEVELS
                if name in by
            )
        )
    print_heating(s, r)
    if r.advice:
        print(
            f"advice: {r.advice['day_type']}, target {r.advice['target']} %,"
            f" level {r.advice['level']}, capped {r.advice['capped']}"
        )
    if s.plug_check_at:
        text, why = plug_decision(s, r, int(time.time() * 1000))
        store = places.open_store(s.data_dir)
        try:
            again = plugcheck.was_sent(store, plug_once(r))
        finally:
            store.close()
        yes = "yes" if text and not again else "no"
        print(f"plug check at {s.plug_check_at}: {why}; notice: {yes}")
    else:
        print("plug check: off")
    labels = {}
    for j in r.journeys:
        labels[j.label] = labels.get(j.label, 0) + 1
    placed = sum(j.start_place is not None and j.end_place is not None for j in r.journeys)
    print(f"labels: {labels}; journeys with both places known: {placed}/{len(r.journeys)}")
    # Work on a copy of the store, from the feed cache only: nothing is written
    # anywhere, and the Fines API is not called.
    tmp = Path(tempfile.mkdtemp(prefix="evj-dry-"))
    copy_store(s.data_dir, tmp)
    try:
        print(f"station feed: {away(s, r, tmp, _no_fetch)}")
        db = places.open_store(tmp)
        rows = db.execute("SELECT id, match FROM charges WHERE at_home = 0 ORDER BY id").fetchall()
        first = next((cid for cid, how in rows if how in ("ok", "unsure")), None)
        since = [how for cid, how in rows if first is not None and cid >= first]
        counts = {k: since.count(k) for k in sorted(set(since))}
        share = (counts.get("ok", 0) + counts.get("unsure", 0)) / len(since) * 100 if since else 0
        print(
            f"away charges: {len(rows)}; since the first matched one: {len(since)}, {counts},"
            f" matched {share:.0f} %"
        )
        db.close()
        db = places.open_store(tmp)
        try:
            now = int(time.time() * 1000)
            items, ty, local = reminder_inputs(s, db, now)
            due = reminders.pending(db, items, ty, now, local)
            when = "now" if reminders.in_window(local) else "at 08:00"
            print(f"reminders to send {when}: {len(due)}")
            for n in due:
                print(f"  {n['id']}: {n['text']}")
        except Exception as e:  # a side output: the rest is printed already
            print(f"reminders: failed: {e!r}")
        finally:
            db.close()
    finally:
        shutil.rmtree(tmp)


def import_ovms(s: Settings, path: Path) -> None:
    """Read the OVMS export zips in a folder into the store (#62, #63)."""
    if not ovms.zips(path):
        sys.exit(f"import-ovms: no *.zip in {path}")  # do not wipe the table
    store = places.open_store(s.data_dir)
    try:
        db = Influx(s.influx_url, s.influx_db, s.influx_read_user, s.influx_read_password)
        rows = ovms.read_dir(path)
        cs = ovms.load(
            path, places.all_places(store), lambda a, b: source.meter_minutes(db, a, b), rows
        )
        ts, fixes = ovms.trips(rows)
        ovms.save(store, cs)
        ovms.save_trips(store, ts, fixes)
    finally:
        store.close()
    home = [c for c in cs if c.at_home]
    print(
        f"ovms charges: {len(cs)}, at home {len(home)},"
        f" matched to the meter {sum(c.meter_kwh is not None for c in home)}"
    )
    print(f"ovms trips: {sum(not t.unlogged for t in ts)}, unlogged {sum(t.unlogged for t in ts)}")


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "loop"
    s = Settings.from_env()
    if cmd == "dry-run":
        # On a copy: compute() keeps what it reads of finished days in the store.
        with tempfile.TemporaryDirectory(prefix="evj-dry-") as tmp:
            copy_store(s.data_dir, Path(tmp))
            dry_run(replace(s, data_dir=Path(tmp)))
    elif cmd == "run":
        if failed := run(s):
            sys.exit(f"ev-journal: failed outputs: {', '.join(failed)}")
    elif cmd == "import-ovms" and len(sys.argv) > 2:
        import_ovms(s, Path(sys.argv[2]))
    elif cmd == "loop":
        state = {
            "stops": [],
            "journeys": [],
            "advice": None,
            "advice_ctx": None,
            "fixes": {},
            "journey_items": [],
            "heating_rows": [],
            "home_charges": [],
            "way_rows": [],
            "rhythm": None,
            "road_trip": None,
            "road_done": None,
            "road_quota": None,
            "road_check": None,
            "road_ids": None,
        }
        if s.xweather_id and s.xweather_secret:
            s.data_dir.mkdir(parents=True, exist_ok=True)
            state["road_quota"] = road_keys(s, places.store_path(s.data_dir))
            state["road_ids"] = roadids.RoadIds(places.store_path(s.data_dir))
        if s.api_token:
            serve_api(s, state)

        def got(r: Result) -> None:
            state["stops"] = journey_ends(r)
            state["journeys"] = [(j.start, j.end) for j in r.journeys]
            state["advice"] = r.advice
            state["advice_ctx"] = r.advice_ctx
            state["fixes"] = journey_fixes(r)
            state["journey_items"] = [outputs.journey_item(j) for j in r.journeys]
            state["heating_rows"] = r.heating_rows
            state["home_charges"] = r.live_charges
            state["way_rows"] = way_rows(r)
            state["rhythm"] = r.rhythm

        tz, next_run = ZoneInfo(s.tz), 0
        known: dict[int, int] = {}  # empty: the first run writes all rows
        now = int(time.time() * 1000)
        next_check = None
        if s.plug_check_at:  # also a check that the restart has just missed (#117)
            next_check = plugcheck.next_at(now - plugcheck.LATE_MS, s.plug_check_at, tz)
        while True:
            now = int(time.time() * 1000)
            if next_check is not None and now >= next_check:
                try:
                    plug_check(s, next_check)
                except Exception as e:  # one try per evening
                    print(f"ev-journal: plug check failed: {e!r}", file=sys.stderr)
                next_check = plugcheck.next_at(now, s.plug_check_at, tz)
                continue
            road_at = road_due(s, state, now)
            if road_at is not None and now >= road_at:
                try:
                    road_check(s, state, now)
                except Exception as e:  # one try per trip
                    print(f"ev-journal: road check failed: {e!r}", file=sys.stderr)
                continue
            if now < next_run:
                wake = min(t for t in (next_run, next_check, road_at) if t is not None)
                time.sleep((wake - now) / 1000)
                continue
            next_run = now + s.interval_sec * 1000
            try:
                run(s, got, known)
            except Exception as e:  # keep the loop alive; the next run recomputes all
                print(f"ev-journal: run failed: {e!r}", file=sys.stderr)
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
