"""Trips from the OVMS exports (#63): synthetic zips only, made-up numbers and places."""

import sqlite3
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest
from test_ovms import D_HEAD, make_zip, ms

from ev_journal import __main__ as m
from ev_journal import forecast, ovms, places, price
from ev_journal.api import JourneyFilter
from ev_journal.journeys import MIN, Charge, Trip, build
from ev_journal.outputs import influx_lines, journey_item
from ev_journal.overview import overview

DAY = 86_400_000
HOME = places.Place("h", "Sea Home", "home", 0.10, 0.10, 100)
WORK = places.Place("w", "Sea Work", "work", 0.20, 0.20, 100)


def at(t: str) -> int:
    """UTC ms of a winter time in the file (Berlin, UTC+1)."""
    return int(datetime.fromisoformat(f"{t}+01:00").timestamp() * 1000)


def drow(t, km, speed=50, amb=8, bat=15):
    return f"{t},0,{km * 10:.0f},{speed},{bat},{amb}\n"


def lrow(t, lat, lon, lock=1):
    return f"{t},0,{lat},{lon},{lock},50\n"


def drive(day, hour, km0, km, lat0=0.1, lat1=0.2):
    """A drive with one row a minute and 1 km a minute, parked before and
    after it. Gives (d rows, s rows, l rows); 1 display % per 5 km."""
    d, s, loc = "", "", ""
    for i in range(-1, km + 2):
        t = f"{day} {hour - (i < 0):02d}:{i % 60:02d}:00"
        k = min(max(i, 0), km)
        pos = lat0 + (lat1 - lat0) * k / km
        d += drow(t, km0 + k, speed=60 if 0 <= i < km else 0)
        s += f"{t},0,{80 - k / 5},done,0,150\n"
        loc += lrow(t, round(pos, 5), round(pos, 5))
    return d, s, loc


def trips_of(tmp_path, d, s="", loc=""):
    make_zip(tmp_path / "a.zip", s, d, loc)
    return ovms.trips(ovms.read_dir(tmp_path))


def test_a_pause_of_10_min_splits(tmp_path):
    def rows(second):  # two drives of 3 km, the second from this minute on
        out = "".join(drow(f"2025-01-10 08:0{i}:00", 100 + i, 60) for i in range(4))
        out += "".join(drow(f"2025-01-10 08:{i:02d}:00", 103, 0) for i in range(4, second))
        return out + "".join(drow(f"2025-01-10 08:{second + i}:00", 104 + i, 60) for i in range(3))

    (one,), _ = trips_of(tmp_path, rows(12))  # the last rise at 08:03, the next at 08:12
    assert one.km == 6 and (one.start, one.end) == (at("2025-01-10 08:00"), at("2025-01-10 08:14"))
    two, _ = trips_of(tmp_path, rows(13))
    assert [t.km for t in two] == [3, 3] and not any(t.unlogged for t in two)
    assert two[0].end == at("2025-01-10 08:04")  # the first standing row
    assert two[1].start == at("2025-01-10 08:12")


def test_a_trip_reaches_to_the_parked_rows(tmp_path):
    # The odometer has 1 km steps: moving rows before the first and after the last step.
    d = drow("2025-01-10 07:50:00", 100, 0) + drow("2025-01-10 07:59:00", 100, 0)
    d += "".join(drow(f"2025-01-10 08:0{i}:00", 100 + (i >= 3), 40) for i in range(6))
    d += "".join(drow(f"2025-01-10 08:{i:02d}:00", 101, 0) for i in (6, 7, 16))
    (t,), _ = trips_of(tmp_path, d)
    assert (t.start, t.end, t.km) == (at("2025-01-10 07:59"), at("2025-01-10 08:06"), 1)


def test_a_short_stop_does_not_cut_the_start(tmp_path):
    speeds = [0, 0, 30, 0, 30, 60, 60, 0]  # a red light before the first km step
    d = "".join(
        drow(f"2025-01-10 08:0{i}:00", 100 + max(i - 4, 0) - (i == 7), v)
        for i, v in enumerate(speeds)
    )
    (t,), _ = trips_of(tmp_path, d)
    assert (t.start, t.end) == (at("2025-01-10 08:01"), at("2025-01-10 08:07"))


def test_a_night_in_a_gap_does_not_join_two_days(tmp_path):
    d1, s1, l1 = drive("2025-01-09", 17, 100, 20, 0.2, 0.1)  # home at 17:20, then no rows
    d2, s2, l2 = drive("2025-01-10", 8, 121, 20)  # 1 km more in the morning
    ts, fixes = trips_of(tmp_path, d1 + d2, s1 + s2, l1 + l2)
    assert [(t.km, t.unlogged) for t in ts] == [(20, False), (1, True), (20, False)]
    r = build(ovms.journal_trips(ts, 0.3), [], fixes, [HOME, WORK], UTC)
    assert [(j.km, j.label) for j in r.journeys] == [(20, "commute"), (1, "other"), (20, "commute")]
    assert [o.km for o in r.outings][0] == 20
    # A long gap that its km explain is no stop.
    far = ovms.OldTrip(0, 3 * 60 * MIN, 176, True, 0, 176)
    assert not ovms.journal_trips([far], 0.3)[0].hides_a_stop


def test_unlogged_rise_over_a_gap(tmp_path):
    d = "".join(drow(f"2025-01-10 08:0{i}:00", 100 + i, 60) for i in range(4))
    d += drow("2025-01-10 11:00:00", 250, 0) + drow("2025-01-10 11:01:00", 250, 0)
    s = "2025-01-10 08:00:00,0,80,done,0,0\n2025-01-10 11:00:00,0,40,done,0,0\n"
    (t, u), _ = trips_of(tmp_path, d, s)
    assert (t.km, t.unlogged, u.km, u.unlogged) == (3, False, 147, True)
    assert u.start == at("2025-01-10 08:03")  # the row before the gap
    assert (u.soc_start, u.soc_end, u.outside_c) == (None, None, None)
    r = build(ovms.journal_trips([t, u], 0.3), [], [], [], UTC)
    (month,) = r.months
    assert month.km == 150 and month.no_kwh_km == 147
    # The km count, the time and the energy do not.
    (j,) = r.journeys
    assert (j.km, j.unlogged_km, j.drive_min, j.kwh_used) == (150, 147, 3, None)
    assert month.kwh_per_100km == pytest.approx(month.kwh_used / 3 * 100)
    alone = journey_item(build(ovms.journal_trips([u], 0.3), [], [], [], UTC).journeys[0])
    assert (alone["km"], alone["drive_min"], alone["kwh_used"]) == (147, None, None)
    only = build(ovms.journal_trips([u], 0.3), [], [], [], UTC)
    month = next(x for x in influx_lines(only) if x.startswith("ev_month"))
    assert "km=147" in month and "kwh_used" not in month  # not 0
    # Between the two: a stop, and maybe a charge in it.
    assert journey_item(j)["waiting_min"] is None and alone["waiting_min"] is None


def test_odometer_zero_is_ignored(tmp_path):
    d = "".join(drow(f"2025-01-10 08:0{i}:00", 100 + i, 60) for i in range(3))
    d += drow("2025-01-10 08:03:00", 0) + drow("2025-01-10 08:04:00", 103, 60)
    (t,), _ = trips_of(tmp_path, d)
    assert t.km == 3 and not t.unlogged


def test_soc_temperatures_and_track(tmp_path):
    d, s, loc = drive("2025-01-10", 8, 100, 20)
    d += drow("2025-01-10 09:00:00", 120, 0, amb=30, bat=40)  # parked: not in the medians
    loc += lrow("2025-01-10 08:05:30", 0.9, 0.9, lock=0) + lrow("2025-01-10 09:00:00", 0.2, 0.2)
    (t,), fixes = trips_of(tmp_path, d, s, loc)
    assert t.soc_start == pytest.approx(ovms.bms(80)) and t.soc_end == pytest.approx(ovms.bms(76))
    assert (t.outside_c, t.battery_c) == (8, 15)
    assert len(fixes) == 23 and all(t.start <= f[0] <= t.end for f in fixes)
    assert (0.9, 0.9) not in {f[1:] for f in fixes}


def test_a_charge_inside_a_trip_leaves_no_kwh(tmp_path):
    d, s, _l = drive("2025-01-10", 8, 100, 20)
    s = s.replace("2025-01-10 08:07:00,0,78.6,done,0", "2025-01-10 08:07:00,0,78.6,charging,40")
    (t,), _ = trips_of(tmp_path, d, s)
    assert t.charged and t.soc_end is not None
    assert ovms.journal_trips([t], 0.3)[0].kwh is None
    # Charged in a gap of the log: only the rise shows it.
    s = "2025-01-10 08:00:00,0,40,done,0,0\n2025-01-10 08:20:00,0,60,done,0,0\n"
    (t,), _ = trips_of(tmp_path, d, s)
    assert t.charged


def test_stale_values_are_left_out(tmp_path):
    head = D_HEAD.strip() + ",staleambient,staletemps\n"
    rows = [f"2025-01-10 08:0{i}:00,0,{1000 + 10 * i},60,15,{8 if i else 50}," for i in range(4)]
    text = head + "".join(f"{r}{int(i > 0)},0\n" for i, r in enumerate(rows))
    import zipfile

    with zipfile.ZipFile(tmp_path / "a.zip", "w") as z:
        z.writestr("d.csv", text)
    (t,), _ = ovms.trips(ovms.read_dir(tmp_path))
    assert (t.outside_c, t.battery_c) == (8, None)


def test_month_km_equals_the_odometer(tmp_path):
    d, km = "", 1000
    for day in range(6, 29):  # one drive a day, some km over a gap on every fifth
        rows, _s, _l = drive(f"2025-01-{day:02d}", 8, km, 7 + day)
        d, km = d + rows, km + 7 + day
        if day % 5 == 0:
            km += 11
    (tmp_path / "z").mkdir()  # zips in folders are found too
    make_zip(tmp_path / "z" / "a.zip", d=d)
    ts, _ = ovms.trips(ovms.read_dir(tmp_path))
    assert sum(t.unlogged for t in ts) == 4 and sum(not t.unlogged for t in ts) == 23
    r = build(ovms.journal_trips(ts, 0.3), [], [], [], UTC, ovms_odometer=ovms.odometer(ts))
    (month,) = r.months
    assert month.km == km - 1000
    assert month.odo_km == km - 1000 and month.gap_pct == 0


def old_history(tmp_path):
    """Two old commutes on one day: stored, and read back."""
    d1, s1, l1 = drive("2025-01-10", 8, 100, 20)
    d2, s2, l2 = drive("2025-01-10", 17, 120, 20, 0.2, 0.1)
    make_zip(tmp_path / "a.zip", s1 + s2, d1 + d2, l1 + l2)
    db = sqlite3.connect(":memory:")
    ovms.init(db)
    for _ in range(2):  # a second import gives the same rows
        ovms.save_trips(db, *ovms.trips(ovms.read_dir(tmp_path)))
    return ovms.stored_trips(db)


def live_history(days=60):
    """Live trips on each day before 2026-03-02, and one charge before the first."""
    t0 = ms(2026, 3, 2, 0) - days * DAY
    trips = [
        Trip(t0 + i * DAY + 8 * 60 * MIN, t0 + i * DAY + 9 * 60 * MIN, 5 + i % 3, 30.0)
        for i in range(days)
    ]
    return trips, [Charge(t0, t0 + 3 * 60 * MIN, 8.0, "AC", 50, 76)]


def test_journeys_outings_and_months(tmp_path):
    ts, fixes = old_history(tmp_path)
    live, charges = live_history()
    r = build(
        ovms.journal_trips(ts, 0.3) + live,
        charges,
        fixes,
        [HOME, WORK],
        UTC,
        odometer=[(live[0].start, 9000), (live[-1].end, 9900)],
        ovms_odometer=ovms.odometer(ts),
    )
    price.apply(r, {charges[0].start: 1.0}, set(), UTC)
    a, b = r.journeys[:2]
    assert [(j.source, j.label, j.km) for j in (a, b)] == [("ovms", "commute", 20)] * 2
    assert (a.start_place, a.end_place, b.end_place) == (HOME, WORK, HOME)
    assert a.kwh_used == pytest.approx((ovms.bms(80) - ovms.bms(76)) * 0.3)
    assert [(o.km, o.start) for o in r.outings] == [(40, a.start)]
    item = journey_item(a)
    assert (item["source"], item["outside_temp_c"], item["drive_min"]) == ("ovms", 8, 22)
    # What the exports do not have is null, not 0.
    for k in ("charges", "charge_min", "kwh_charged", "cost_eur"):
        assert item[k] is None
    assert not JourneyFilter(with_charge=False).keep(item) and JourneyFilter().keep(item)
    old, first = r.months[0], r.months[1]
    assert (old.source, old.km, old.odo_km) == ("ovms", 40, 40)
    assert (first.source, first.odo_km) == ("live", 0)  # not the months in between
    assert r.charges[0].place is None  # not the place of the last old trip
    lines = influx_lines(r)
    month = next(x for x in lines if x.startswith("ev_month") and '"2025-01"' in x)
    assert "kwh_home" not in month and "spent_eur" not in month and "km=40" in month
    assert not any(x.startswith("ev_track") for x in lines)
    # Its own trips and journeys only.
    assert overview(r, live[-1].end + 1)["all"]["trips_no_price"] <= len(live)


def test_the_forecast_is_the_same_with_the_import(tmp_path):
    ts, fixes = old_history(tmp_path)
    now = int((datetime(2026, 3, 2, tzinfo=UTC) - timedelta(hours=4)).timestamp() * 1000)

    def advice(old):
        live, charges = live_history()
        r = build(ovms.journal_trips(old, 0.3) + live, charges, fixes, [HOME, WORK], UTC)
        a = forecast.plan(r, UTC, now, 50.0, 0.3, set())
        need = forecast.daily_need(r, UTC, date(2026, 3, 1))
        return a, need, r.advice_ctx["kwh_per_km"], r.rhythm, r.forecasts, m.way_rows(r)

    with_old, without = advice(ts), advice([])
    assert without[0] is not None
    assert with_old == without


def test_compute_uses_the_stored_trips(tmp_path, monkeypatch):
    ts, fixes = old_history(tmp_path)
    late = ovms.OldTrip(ms(2026, 2, 1, 1), ms(2026, 2, 1, 2), 5, False, 200, 205)
    store = places.open_store(tmp_path)
    ovms.save_trips(store, [*ts, late], fixes)
    store.close()
    live, charges = live_history()
    asked = []
    fake = {
        "trips": lambda db: live,
        "charges": lambda db: charges,
        "charge_details": lambda db, c: None,
        "fixes": lambda db, a, b: asked.append(a) or [],
        "odometer": lambda db, a, b: [],
        "home_costs": lambda db: {},
    }
    for k, f in fake.items():
        monkeypatch.setattr(m.source, k, f)
    monkeypatch.setattr(m, "preheats", lambda *a: ([], {}, []))
    monkeypatch.setattr(m, "home_charge_model", lambda *a: None)
    monkeypatch.setattr(m, "advice", lambda *a: None)
    temps = []
    monkeypatch.setattr(m.source, "outside_readings", lambda db, a, b: temps.append(a) or [])
    s = SimpleNamespace(
        data_dir=tmp_path,
        places_file=None,
        tz="UTC",
        influx_url="",
        influx_db="",
        influx_read_user="",
        influx_read_password="",
    )
    r = m.compute(s)
    # The late one is in the time of the live log: left out.
    assert [t.start for t in r.trips if t.source == "ovms"] == [t.start for t in ts]
    assert asked == [live[0].start - DAY]  # InfluxDB is not asked about the old time
    assert min(temps) >= live[0].start
    assert r.journeys[0].outside_c == 8
    assert m.journey_fixes(r)[r.journeys[0].id][2]  # the track is there for the API
    assert m.journey_ends(r) == []
