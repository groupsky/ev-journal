import json
import os
import re
import sqlite3
import time
from zoneinfo import ZoneInfo

import pytest
from week import PLACES, week

from ev_journal import __main__ as cli
from ev_journal import charges, places, source
from ev_journal.charges import Station, match
from ev_journal.journeys import Charge, Track, build
from ev_journal.settings import Settings

UTC = ZoneInfo("UTC")
HOUR = 3_600_000
DAY = 24 * HOUR
MIN = 60_000

# Made-up stations in the test area. [lon, lat] as in GeoJSON.
FEED = {
    "type": "FeatureCollection",
    "features": [
        {
            "type": "Feature",
            "id": 1,
            "geometry": {"type": "Point", "coordinates": [0.5, 0.5]},
            "properties": {
                "name": "Test DC",
                "connectors": {"CCS": 1},
                "max_power_kw": 50,
                "price_range": {"min": 0.40, "max": 0.50},
            },
        },
        {
            "type": "Feature",
            "id": 2,
            "geometry": {"type": "Point", "coordinates": [-0.2, 0.7]},
            "properties": {
                "name": "Test Lake A",
                "connectors": {"Type 2": 2},
                "max_power_kw": 22,
                "price_range": {"min": 0.30, "max": 0.30},
            },
        },
        {
            "type": "Feature",
            "id": 3,
            "geometry": {"type": "Point", "coordinates": [-0.2, 0.7004]},
            "properties": {
                "name": "Test Lake B",
                "connectors": {"Type 2": 1},
                "max_power_kw": 11,
                "price_range": {"min": 0.35, "max": 0.35},
            },
        },
    ],
}
RAW = json.dumps(FEED).encode()


def test_match_one_two_none():
    a = Station("a", "A", 0.5, 0.5, None, None)
    b = Station("b", "B", 0.5004, 0.5, None, None)  # about 45 m north of a
    assert match((0.5, 0.5001), [a]) == ("a", "ok")
    assert match((0.5001, 0.5), [a, b]) == ("a", "unsure")
    assert match((0.5003, 0.5), [a, b]) == ("b", "unsure")
    assert match((0.51, 0.5), [a, b]) == (None, "no station")
    assert match(None, [a]) == (None, "no position")


def test_position_prefers_the_fix_before_the_start():
    t = Track([(0, 0.1, 0.1), (100 * 60_000, 0.2, 0.2)])
    # 15 min before the start wins over 10 min after the end (#28).
    assert charges.position(t, 15 * 60_000, 90 * 60_000) == (0.1, 0.1)
    assert charges.position(t, 5 * 60_000, 80 * 60_000) == (0.1, 0.1)
    # No fix before the start within 30 min: the first after the end.
    assert charges.position(t, 40 * 60_000, 90 * 60_000) == (0.2, 0.2)
    assert charges.position(Track([(0, 0.1, 0.1)]), 31 * 60_000, 40 * 60_000) is None


class Feed:
    def __init__(self, raw=RAW):
        self.raw, self.calls = raw, 0

    def __call__(self, url):
        self.calls += 1
        if isinstance(self.raw, Exception):
            raise self.raw
        return self.raw


def _age(path, ms):
    t = path.stat().st_mtime - ms / 1000
    os.utime(path, (t, t))


def test_feed_is_fetched_daily_and_the_last_good_copy_kept(tmp_path):
    db = places.open_store(tmp_path)
    cache = tmp_path / "fines.geojson"
    now = int(cache.parent.stat().st_mtime * 1000)
    assert charges.update_stations(db, cache, now, Feed(OSError("down"))).startswith("failed")
    assert charges.all_stations(db) == []
    feed = Feed()
    now += 2 * HOUR  # after the wait that follows a failed try
    assert charges.update_stations(db, cache, now, feed) == "fetched"
    assert charges.update_stations(db, cache, now, feed) == "cached"
    assert feed.calls == 1
    assert {s.id for s in charges.all_stations(db)} == {"fines:1", "fines:2", "fines:3"}
    # A day later the API fails, or sends junk: the last good copy stays.
    for bad in (OSError("down"), b'{"type": "nope"}'):
        _age(cache, DAY + 1)
        cache.with_suffix(".tried").unlink()  # the 1 h wait is over
        status = charges.update_stations(
            db, cache, int(cache.stat().st_mtime * 1000) + DAY + 2, Feed(bad)
        )
        assert status.startswith("failed")
        assert cache.read_bytes() == RAW
        assert len(charges.all_stations(db)) == 3


@pytest.fixture
def store(tmp_path):
    db = places.open_store(tmp_path)
    cache = tmp_path / "fines.geojson"
    charges.update_stations(db, cache, 0, Feed())
    w = week()
    r = build(w.trips, w.charges, w.fixes, PLACES, UTC)
    end = max(c.end for c in r.charges)
    charges.sync(db, r, PLACES, end + 2 * DAY)
    return db, r


def _row(db, cid):
    db.row_factory = None
    return db.execute(
        "SELECT at_home, station_id, match, price_source, price_eur_per_kwh, network_kwh"
        " FROM charges WHERE id = ?",
        (cid,),
    ).fetchone()


def test_sync_matches_and_estimates(store):
    db, r = store
    home, dc, lake, home2 = sorted(r.charges, key=lambda c: c.start)
    assert _row(db, home.start)[:4] == (1, None, "home", None)
    at_home, sid, how, src, per_kwh, net = _row(db, dc.start)
    assert (at_home, sid, how, src) == (0, "fines:1", "ok", "estimate")
    # DC uses the high end of the range; the network kWh uses the default loss.
    assert net == pytest.approx(30.0 * charges.DEFAULT_LOSS)
    assert per_kwh == pytest.approx(0.50 * charges.DEFAULT_LOSS)
    assert _row(db, lake.start)[1:3] == ("fines:2", "unsure")


def test_receipt_replaces_estimate_and_teaches_the_loss(store):
    db, r = store
    dc = sorted(r.charges, key=lambda c: c.start)[1]
    db.execute("INSERT INTO receipts VALUES (?, 16.5, 33.0, NULL, 0)", (dc.start,))
    charges.price(db, dc.start)
    src, per_kwh, net = _row(db, dc.start)[3:]
    assert src == "receipt" and net == 33.0
    assert per_kwh == pytest.approx(16.5 / 30.0)
    assert charges.loss_ratio(db) == pytest.approx(33.0 / 30.0)


def test_questions_open_after_24_h(tmp_path):
    db = places.open_store(tmp_path)
    charges.update_stations(db, tmp_path / "f.geojson", 0, Feed())
    w = week()
    r = build(w.trips, w.charges, w.fixes, PLACES, UTC)
    last_away = sorted(r.charges, key=lambda c: c.start)[2]  # the lake charge
    charges.sync(db, r, PLACES, last_away.end + DAY - 1)
    opened = {q[0] for q in db.execute("SELECT charge_id FROM questions")}
    assert last_away.start not in opened
    charges.sync(db, r, PLACES, last_away.end + DAY)
    opened = {q[0] for q in db.execute("SELECT charge_id FROM questions")}
    assert last_away.start in opened
    assert not any(c.start in opened for c in r.charges if c.place and c.place.kind == "home")


def test_ac_uses_the_low_end_and_resync_keeps_answers(store):
    db, r = store
    dc, lake = sorted(r.charges, key=lambda c: c.start)[1:3]
    db.execute("UPDATE charges SET type = 'AC' WHERE id = ?", (dc.start,))
    charges.price(db, dc.start)
    assert _row(db, dc.start)[4] == pytest.approx(0.40 * charges.DEFAULT_LOSS)
    db.execute(
        "UPDATE questions SET answered_at = 1, amount_eur = 3.0, network_kwh = 11.0"
        " WHERE charge_id = ?",
        (lake.start,),
    )
    db.execute("INSERT INTO receipts VALUES (?, 16.5, 33.0, NULL, 0)", (dc.start,))
    end = max(c.end for c in r.charges)
    charges.sync(db, r, PLACES, end + 2 * DAY)  # the next run
    assert _row(db, dc.start)[3] == "receipt"
    assert _row(db, lake.start)[3] == "answer"
    # One value per charge in the loss ratio; the median of two is their mean.
    assert charges.loss_ratio(db) == pytest.approx((33.0 / 30.0 + 11.0 / 10.0) / 2)


def test_gone_and_now_home_charges_lose_price_and_question(store):
    db, r = store
    dc, lake = sorted(r.charges, key=lambda c: c.start)[1:3]
    assert {q[0] for q in db.execute("SELECT charge_id FROM questions")} == {dc.start, lake.start}
    # The lake becomes a home place, and the DC charge is gone from homy.
    lake_home = places.Place("p-lake", "Test Lake", "home", 0.7, -0.2, 150)
    rest = [p for p in PLACES if p.id != "p-lake"] + [lake_home]
    r.charges = [c for c in r.charges if c is not dc]
    charges.sync(db, r, rest, max(c.end for c in r.charges) + 2 * DAY)
    assert db.execute("SELECT 1 FROM charges WHERE id = ?", (dc.start,)).fetchone() is None
    assert _row(db, lake.start)[0] == 1 and _row(db, lake.start)[3] is None
    assert db.execute("SELECT count(*) FROM questions").fetchone()[0] == 0


def test_no_questions_for_old_charges(tmp_path):
    db = places.open_store(tmp_path)
    charges.update_stations(db, tmp_path / "f.geojson", 0, Feed())
    w = week()
    r = build(w.trips, w.charges, w.fixes, PLACES, UTC)
    charges.sync(db, r, PLACES, max(c.end for c in r.charges) + 15 * DAY)
    assert db.execute("SELECT count(*) FROM questions").fetchone()[0] == 0


def test_a_failed_fetch_waits_before_the_next_try(tmp_path):
    db = places.open_store(tmp_path)
    cache = tmp_path / "f.geojson"
    down = Feed(OSError("down"))
    now = int(tmp_path.stat().st_mtime * 1000) + 10_000
    charges.update_stations(db, cache, now, down)
    charges.update_stations(db, cache, now + 60_000, down)
    assert down.calls == 1
    assert charges.update_stations(db, cache, now + 2 * HOUR, Feed()) == "fetched"


def test_parse_answer():
    assert charges.parse_answer("5.00 12.5") == (5.0, 12.5)
    assert charges.parse_answer("5,00  12,5 ") == (5.0, 12.5)
    for bad in ("5.00", "a b", "0 3", "1 2 3"):
        with pytest.raises(ValueError):
            charges.parse_answer(bad)


def test_question_answered_once_through_the_api(client, data_dir):
    db = places.open_store(data_dir)
    charges.update_stations(db, data_dir / "f.geojson", 0, Feed())
    w = week()
    r = build(w.trips, w.charges, w.fixes, PLACES, UTC)
    charges.sync(db, r, PLACES, max(c.end for c in r.charges) + 2 * DAY)
    qs = client.get("/questions").json()
    assert len(qs) == 2  # the DC charge and the lake charge
    q = qs[0]
    assert q["station_name"] == "Test DC" and q["battery_kwh"] == 30.0 and q["date"] == "2026-01-07"
    assert _row(db, q["id"])[3] == "estimate"
    assert client.post(f"/questions/{q['id']}/answer", json={"text": "one"}).status_code == 422
    got = client.post(f"/questions/{q['id']}/answer", json={"text": "15.00 33.0"}).json()
    assert got["price_source"] == "answer"
    assert got["price_eur_per_kwh"] == pytest.approx(0.5)
    assert _row(db, q["id"])[3] == "answer"
    assert [x["id"] for x in client.get("/questions").json()] == [qs[1]["id"]]
    # A receipt then wins over the answer.
    got = client.post(
        f"/charges/{q['id']}/receipt", json={"amount_eur": 14.0, "network_kwh": 32.0}
    ).json()
    assert got["price_source"] == "receipt"
    assert (
        client.post("/charges/1/receipt", json={"amount_eur": 1, "network_kwh": 1}).status_code
        == 404
    )
    assert client.post("/questions/1/answer", json={"text": "1 1"}).status_code == 404


def test_price_estimate_at_a_position(client, data_dir):
    db = places.open_store(data_dir)
    charges.update_stations(db, data_dir / "f.geojson", 0, Feed())
    w = week()
    r = build(w.trips, w.charges, w.fixes, PLACES, UTC)
    charges.sync(db, r, PLACES, max(c.end for c in r.charges) + 2 * DAY)

    def ask(lat, lon, kind):
        return client.get(
            "/charges/price-estimate", params={"lat": lat, "lon": lon, "kind": kind}
        ).json()

    # Only the feed price: DC is the high end × the loss ratio.
    got = ask(0.5001, 0.5, "dc")
    assert got["station"] == {"id": "fines:1", "name": "Test DC", "max_power_kw": 50}
    assert (got["match"], got["source"]) == ("ok", "feed")
    assert got["eur_per_battery_kwh"] == pytest.approx(0.50 * charges.DEFAULT_LOSS)
    assert got["loss_ratio"] == charges.DEFAULT_LOSS
    # Two stations within 75 m: the nearest, unsure. AC is the low end.
    got = ask(0.7, -0.2, "ac")
    assert (got["station"]["id"], got["match"], got["source"]) == ("fines:2", "unsure", "feed")
    assert got["eur_per_battery_kwh"] == pytest.approx(0.30 * charges.DEFAULT_LOSS)
    # No station within 75 m.
    got = ask(0.1, 0.1, "dc")
    assert got == {
        "station": None,
        "match": "no station",
        "eur_per_battery_kwh": None,
        "source": None,
        "loss_ratio": charges.DEFAULT_LOSS,
    }
    # A receipt at the station: its price wins, and it teaches the loss ratio.
    dc = sorted(r.charges, key=lambda c: c.start)[1]
    client.post(f"/charges/{dc.start}/receipt", json={"amount_eur": 16.5, "network_kwh": 36.0})
    got = ask(0.5, 0.5, "dc")
    assert got["source"] == "last_receipt"
    assert got["eur_per_battery_kwh"] == pytest.approx(16.5 / 30.0)
    assert got["loss_ratio"] == pytest.approx(36.0 / 30.0)
    # The DC receipt does not price an AC charge there.
    got = ask(0.5, 0.5, "ac")
    assert (got["station"]["id"], got["source"]) == ("fines:1", "feed")
    assert got["eur_per_battery_kwh"] == pytest.approx(0.40 * 36.0 / 30.0)
    assert client.get("/charges/price-estimate", params={"lat": 0, "lon": 0}).status_code == 422


def test_meter_recorded_charge_is_home_even_with_a_far_fix(tmp_path):
    db = places.open_store(tmp_path)
    charges.update_stations(db, tmp_path / "f.geojson", 0, Feed())
    w = week()
    r = build(w.trips, w.charges, w.fixes, PLACES, UTC)
    dc = sorted(r.charges, key=lambda c: c.start)[1]  # at a station, far from home
    db.row_factory = None
    charges.sync(db, r, PLACES, dc.end + 2 * DAY)
    assert _row(db, dc.start)[0] == 0
    dc.home_cost = True  # the house charger meter recorded it
    charges.sync(db, r, PLACES, dc.end + 2 * DAY)
    assert _row(db, dc.start)[:3] == (1, None, "home")
    assert not db.execute(
        "SELECT 1 FROM questions WHERE charge_id = ? AND answered_at IS NULL", (dc.start,)
    ).fetchall()


class FakeInflux:
    """ioniq_charges rows and the car's battery temperatures, made up."""

    def __init__(self, rows, temps):
        self.rows, self.temps = rows, temps

    def query(self, q):
        if m := re.match(r"SELECT (.+) FROM ioniq_charges", q):
            # Like InfluxDB: a point with no value in a selected field is left out.
            fields = {"end_ts", "power_max_kw"} if m[1] == "*" else set(m[1].split(", "))
            fields -= {"type"}  # a tag
            return [r for r in self.rows if any(r.get(f) is not None for f in fields)]
        t0, t1 = (int(x) for x in re.search(r">= (\d+)ms AND time <= (\d+)ms", q).groups())
        vals = [v for t, v in self.temps if t0 <= t <= t1]
        return [{"time": t0, "m": max(vals)}] if vals else []


def test_charge_details_fill_only_what_the_source_has():
    asleep, dc, known = (
        Charge(0, HOUR),
        Charge(DAY, DAY + HOUR),
        Charge(2 * DAY, 3 * DAY, type="AC"),
    )
    db = FakeInflux(
        [
            {"time": 0, "type": "AC", "end_ts": HOUR, "power_max_kw": None},
            {"time": DAY, "type": "DC", "power_max_kw": 48.5},
            {"time": 2 * DAY, "type": "unknown", "power_max_kw": 7},
        ],
        [(DAY - 1, 50.0), (DAY, 28.0), (DAY + HOUR, 36.0), (DAY + HOUR + 1, 51.0)],
    )
    source.charge_details(db, [asleep, dc, known])
    assert (asleep.type, asleep.peak_kw, asleep.battery_temp_max_c) == ("AC", None, None)
    assert (dc.type, dc.peak_kw, dc.battery_temp_max_c) == ("DC", 48.5, 36.0)
    assert (known.type, known.peak_kw, known.battery_temp_max_c) == ("AC", 7.0, None)


class FakeCar:
    """Two trips with a charge after each, all with a GPS fix at the DC station.

    rows: the made-up ioniq_charges rows of the charges, by charge number.
    """

    def __init__(self, rows):
        t0 = int(time.time() * 1000) // HOUR * HOUR - 4 * DAY
        self.starts = [t0 + HOUR, t0 + DAY + HOUR]
        self.rows = [{"time": self.starts[i], **r} for i, r in rows.items()]

    def __call__(self, *_args):  # stands for the Influx class
        return self

    def query(self, q):
        if m := re.match(r"SELECT (.+) FROM ioniq_charges(.*)", q):
            rows = [r for r in self.rows if "'home'" not in m[2] or r["place"] == "home"]
            if m[1] == "*":
                return rows
            # Like InfluxDB: a point with no value in a selected field is left out.
            fields = m[1].split(", ")
            return [r for r in rows if any(r.get(f) is not None for f in fields)]
        if "kind = 'trip'" in q:
            return [
                {"time": c - HOUR, "end_ts": c - MIN, "energy_net_kwh": 5.0, "distance_km": 30.0}
                for c in self.starts
            ]
        if "kind = 'charge'" in q:
            return [
                {"time": c, "end_ts": c + HOUR, "energy_in_kwh": 10.0, "charge_type": "AC"}
                for c in self.starts
            ]
        if q.startswith("SELECT lat, lon"):
            lo, hi = (int(x) for x in re.search(r">= (\d+)ms AND time < (\d+)ms", q).groups())
            fixes = [c - 5 * MIN for c in self.starts]
            return [{"time": t, "lat": 0.5, "lon": 0.5} for t in fixes if lo <= t < hi]
        return []


@pytest.fixture
def settings(tmp_path):
    env = {"EVJ_DATA_DIR": str(tmp_path), "EVJ_INFLUX_URL": "http://test.invalid"}
    return Settings.from_env(env)


def _run(monkeypatch, s, car):
    """One recompute, as the service does it, without the outputs."""
    monkeypatch.setattr(cli, "Influx", car)
    r = cli.compute(s)
    cli.away(s, r, fetch=Feed())
    return r


# A home row from before the current prices: the meter's kWh, but no cost.
NO_COST = {"place": "home", "type": "AC", "meter_kwh": 11.0, "cost_eur": None}


def test_a_home_row_without_a_cost_makes_a_home_charge(monkeypatch, settings, tmp_path):
    car = FakeCar({0: NO_COST, 1: {"place": "away", "type": "AC", "battery_kwh": 10.0}})
    _run(monkeypatch, settings, car)
    db = places.open_store(tmp_path)
    old, away = car.starts
    # At home, with no station, no price and no estimate.
    assert _row(db, old) == (1, None, "home", None, None, None)
    # The other charge has no home row: GPS and the station decide, as before.
    assert _row(db, away)[:4] == (0, "fines:1", "ok", "estimate")
    listed = {c["start"] * 1000: c for c in charges.listing(db, None, 20)}
    assert listed[old]["at_home"] is True
    assert (listed[old]["cost_eur"], listed[old]["price_source"]) == (None, None)
    assert [q[0] for q in db.execute("SELECT charge_id FROM questions")] == [away]


def test_an_old_receipt_is_not_the_cost_of_a_home_charge(monkeypatch, settings, tmp_path):
    # Before #89 such a charge counted as away, so it could have a receipt.
    car = FakeCar({})
    _run(monkeypatch, settings, car)
    cid = car.starts[0]
    db = places.open_store(tmp_path)
    with db:
        db.execute("INSERT INTO receipts VALUES (?, 9.0, 12.0, NULL, 0)", (cid,))
        charges.price(db, cid)
    assert _row(db, cid)[3] == "receipt"
    car.rows = [{"time": cid, **NO_COST}]
    r = _run(monkeypatch, settings, car)
    assert r.charges[0].cost_eur is None
    c = charges.listing(db, None, 20)[-1]
    assert (c["at_home"], c["cost_eur"], c["price_source"]) == (True, None, None)


def test_home_costs_keeps_the_rows_without_a_cost():
    car = FakeCar({0: NO_COST, 1: NO_COST | {"cost_eur": 2.5}})
    assert source.home_costs(car) == {car.starts[0]: None, car.starts[1]: 2.5}


def test_dry_run_with_a_home_charge_without_a_cost(monkeypatch, settings, capsys):
    car = FakeCar({0: NO_COST | {"cost_eur": 2.5}, 1: NO_COST})  # the second trip has a price
    monkeypatch.setattr(cli, "Influx", car)
    cli.dry_run(settings)
    assert "home vs other charges" in capsys.readouterr().out


def test_charges_list(client, data_dir):
    assert client.get("/charges").json() == []
    db = places.open_store(data_dir)
    with db:
        db.executemany(
            "INSERT INTO places (id, name, kind, lat, lon, radius_m) VALUES (?, ?, ?, ?, ?, ?)",
            [(p.id, p.name, p.kind, p.lat, p.lon, p.radius_m) for p in PLACES if p.id != "p-lake"],
        )
    charges.update_stations(db, data_dir / "f.geojson", 0, Feed())
    w = week()
    r = build(w.trips, w.charges, w.fixes, PLACES, UTC)
    home, dc, lake, home2 = sorted(r.charges, key=lambda c: c.start)
    dc.type, dc.soc_start, dc.soc_end = "DC", 20.0, 95.0
    dc.peak_kw, dc.battery_temp_max_c = 48.5, 36.0
    home.type, home.home_cost, home.cost_eur = "AC", True, 2.5
    pl = [p for p in PLACES if p.id != "p-lake"]
    lake.place = None
    charges.sync(db, r, pl, home2.end + 2 * DAY)

    got = client.get("/charges").json()
    assert [c["start"] for c in got] == [c.start // 1000 for c in (home2, lake, dc, home)]
    assert got[2] == {
        "start": dc.start // 1000,
        "end": dc.end // 1000,
        "type": "DC",
        "at_home": False,
        "place": "Test Station",
        "battery_kwh": 30.0,
        "soc_start": 20.0,
        "soc_end": 95.0,
        "cost_eur": pytest.approx(0.50 * 30.0 * charges.DEFAULT_LOSS),
        "price_source": "estimate",
        "peak_kw": 48.5,
        "battery_temp_max_c": 36.0,
    }
    # In no place: the station's name. No reading: null.
    assert (got[1]["place"], got[1]["type"]) == ("Test Lake A", "unknown")
    assert got[1]["peak_kw"] is None and got[1]["battery_temp_max_c"] is None
    # At home: the meter's cost, or nothing.
    assert got[3]["at_home"] and got[3]["place"] == "Test Home"
    assert (got[3]["cost_eur"], got[3]["price_source"]) == (2.5, "home_meter")
    assert (got[0]["cost_eur"], got[0]["price_source"]) == (None, None)
    # A receipt shows at once.
    client.post(f"/charges/{dc.start}/receipt", json={"amount_eur": 9.0, "network_kwh": 32.0})
    c = client.get("/charges").json()[2]
    assert (c["cost_eur"], c["price_source"]) == (9.0, "receipt")

    # A receipt for a home charge is kept, but the meter's cost stays.
    got_price = client.post(
        f"/charges/{home.start}/receipt", json={"amount_eur": 9.0, "network_kwh": 32.0}
    ).json()
    assert (got_price["cost_eur"], got_price["price_source"]) == (2.5, "home_meter")
    c = client.get("/charges").json()[3]
    assert (c["cost_eur"], c["price_source"]) == (2.5, "home_meter")

    # Pages join with no gap and no duplicate.
    seen, before = [], None
    while page := client.get(
        "/charges", params={"limit": 3} | ({"before": before} if before else {})
    ).json():
        seen += page
        before = page[-1]["start"]
    assert [c["start"] for c in seen] == [c["start"] for c in got]
    # A time in ms is refused, as is a bad limit.
    assert client.get("/charges", params={"before": dc.start}).status_code == 422
    assert client.get("/charges", params={"limit": 0}).status_code == 422


def test_an_empty_read_keeps_the_home_costs(store):
    db, r = store
    home = min(r.charges, key=lambda c: c.start)
    home.home_cost, home.cost_eur = True, 2.5
    now = max(c.end for c in r.charges) + 2 * DAY
    charges.sync(db, r, PLACES, now)
    before = charges.listing(db, None, 20)
    assert (before[-1]["cost_eur"], before[-1]["price_source"]) == (2.5, "home_meter")
    r.charges = []
    charges.sync(db, r, PLACES, now)
    assert charges.listing(db, None, 20) == before


def test_home_charge_with_a_far_fix_shows_the_home_place(client, data_dir):
    db = places.open_store(data_dir)
    with db:
        db.execute(
            "INSERT INTO places (id, name, kind, lat, lon, radius_m)"
            " VALUES ('p-home', 'Test Home', 'home', 0.1, 0.1, 150)"
        )
    w = week()
    r = build(w.trips, w.charges, w.fixes, PLACES, UTC)
    dc = sorted(r.charges, key=lambda c: c.start)[1]  # GPS says a station
    dc.home_cost = True
    r.charges = [dc]
    # With two homes, the meter is at the one with the lowest id.
    second = places.Place("p-home2", "Test Home 2", "home", -0.5, -0.5, 150)
    charges.sync(db, r, [second, *PLACES], dc.end + 2 * DAY)
    (got,) = client.get("/charges").json()
    assert got["at_home"] and got["place"] == "Test Home"


def test_old_charges_table_gets_the_new_columns(tmp_path):
    db = sqlite3.connect(places.store_path(tmp_path))
    db.execute(
        "CREATE TABLE charges (id INTEGER PRIMARY KEY, end_ts INTEGER NOT NULL,"
        " battery_kwh REAL, type TEXT NOT NULL, at_home INTEGER NOT NULL, station_id TEXT,"
        " match TEXT NOT NULL, network_kwh REAL, price_eur_per_kwh REAL, price_source TEXT,"
        " cost_eur REAL)"
    )
    db.execute(
        "INSERT INTO charges (id, end_ts, type, at_home, match)"
        " VALUES (1000, 2000, 'AC', 1, 'home')"
    )
    db.commit()
    db.close()
    for _ in range(2):  # opening it again changes nothing
        db = places.open_store(tmp_path)
        (c,) = charges.listing(db, None, 20)
        db.close()
    assert c["start"] == 1 and c["peak_kw"] is None and c["place"] is None
