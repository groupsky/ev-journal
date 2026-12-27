"""Outside temperature per journey and kWh/100 km by speed, made-up frames (#97)."""

import math
from datetime import UTC as DT_UTC
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from conftest import TOKEN, CheckedClient

from ev_journal import consumption, places, source
from ev_journal.api import create_app
from ev_journal.consumption import fill_temps, pieces, speed_table, summarize
from ev_journal.daycache import DayCache
from ev_journal.journeys import Journey, Trip
from ev_journal.outputs import journey_item

UTC = ZoneInfo("UTC")
MIN = 60_000
DAY = 86_400_000


def ms(d: str, hour: float = 0) -> int:
    return int(
        datetime.fromisoformat(d).replace(tzinfo=DT_UTC).timestamp() * 1000 + hour * 60 * MIN
    )


T0 = ms("2026-02-10", 8)


def journey(t: int = T0) -> Journey:
    """Two trips of 20 min with a stop of 10 min."""
    return Journey(trips=[Trip(t, t + 20 * MIN), Trip(t + 30 * MIN, t + 50 * MIN)], stops=[])


@pytest.fixture
def db(tmp_path):
    db = places.open_store(tmp_path)
    yield db
    db.close()


def test_outside_temperature_of_a_journey(db):
    readings = [
        (T0 + MIN, 5.0),
        (T0 + 10 * MIN, 6.0),
        (T0 + 25 * MIN, 30.0),  # in the stop
        (T0 + 35 * MIN, 9.0),
        (T0 + 36 * MIN, -40.0),  # a wrong frame
        (T0 + 37 * MIN, None),
    ]
    j, empty = journey(), journey(T0 + DAY)
    fill_temps(db, [j, empty], lambda a, _b: readings if a == T0 else [], T0)
    assert j.outside_c == 6.0 and empty.outside_c is None
    assert journey_item(j)["outside_temp_c"] == 6.0
    assert journey_item(empty)["outside_temp_c"] is None


def test_zero_degrees_is_a_value(db):
    j = journey()
    fill_temps(db, [j], lambda _a, _b: [(T0 + MIN, 0.0)], T0)
    assert journey_item(j)["outside_temp_c"] == 0.0


def test_the_temperature_of_an_old_journey_is_read_once(db):
    asked = []

    def read(a, _b):
        asked.append(a)
        return [(a, 5.0)] if a != T0 else []

    now = T0 + 5 * DAY
    old, recent = [T0, T0 + DAY], T0 + 4 * DAY  # T0 has no reading: kept as null
    for want in ([*old, recent], [recent]):
        js = [journey(t) for t in (*old, recent)]
        fill_temps(db, js, read, now)
        assert asked == want
        assert [j.outside_c for j in js] == [None, 5.0, 5.0]
        asked.clear()


def test_outside_readings_ask_both_groups():
    class Db:
        def query(self, q):
            assert f"time >= {T0}ms AND time < {T0 + MIN + 1}ms" in q
            return [{"time": T0, "c": 7}] if "outdoor_c" in q else [{"time": T0 + 1, "c": None}]

    assert source.outside_readings(Db(), T0, T0 + MIN) == [(T0, 7.0), (T0 + 1, None)]


def test_a_long_journey_over_the_row_limit():
    class Db:
        def query(self, q):
            a, b = (int(x.split("ms")[0]) for x in q.split("time >= ")[1].split(" AND time < "))
            if b - a > 60 * MIN:
                raise RuntimeError("InfluxDB returned a partial result (row limit)")
            return [{"time": a, "c": 5.0}]

    got = source.outside_readings(Db(), T0, T0 + 600 * MIN)
    assert len(got) >= 20 and all(T0 <= t <= T0 + 600 * MIN for t, _c in got)


def test_a_failed_read_keeps_the_stored_values(db):
    now = T0 + 5 * DAY
    fill_temps(db, [journey(T0 + DAY)], lambda a, _b: [(a, 8.0)], now)

    def fail(_a, _b):
        raise TimeoutError

    js = [journey(T0), journey(T0 + DAY)]
    with pytest.raises(TimeoutError):
        fill_temps(db, js, fail, now)
    assert [j.outside_c for j in js] == [None, 8.0]
    fill_temps(db, js, lambda a, _b: [(a, 3.0)], now)  # not kept as "none": read again
    assert js[0].outside_c == 3.0


def test_one_bad_journey_does_not_hold_back_the_others(db):
    js = [journey(T0 + i * DAY) for i in range(6)]
    asked = []

    def read(a, _b, bad=(T0,)):
        asked.append(a)
        if a in bad:
            raise TimeoutError
        return [(a, 4.0)]

    with pytest.raises(TimeoutError):
        fill_temps(db, js, read, T0)
    assert [j.outside_c for j in js] == [None] + [4.0] * 5
    asked.clear()
    with pytest.raises(TimeoutError):  # InfluxDB is down: only a few tries
        fill_temps(db, js, lambda a, b: read(a, b, [j.start for j in js]), T0)
    assert len(asked) == 3


def frames(t: int, minutes: float, kph, kw, step_ms: int = 1500) -> list[dict]:
    """Frames at 350 V. kph and kw: a number, or a function of the seconds."""
    out = []
    for i in range(int(minutes * MIN / step_ms) + 1):
        s = i * step_ms / 1000
        v, p = (f(s) if callable(f) else f for f in (kph, kw))
        out.append({"time": t + i * step_ms, "speed_kph": v, "hv_a": p * 1000 / 350, "hv_v": 350.0})
    return out


def test_speed_bands():
    # 30 min at 95 km/h and 19 kW, 30 min at 52 km/h and 6.24 kW: 20 and 12 kWh/100 km.
    fr = frames(T0, 30, 95.0, 19.0) + frames(T0 + 40 * MIN, 30, 52.0, 6.24)
    rows = speed_table(summarize(fr, UTC))
    assert [(r["speed_from_kph"], r["speed_to_kph"]) for r in rows] == [(50, 60), (90, 100)]
    assert [r["kwh_per_100km"] for r in rows] == [12.0, 20.0]
    assert rows[0]["km"] == pytest.approx(26, abs=0.3)
    assert rows[1]["km"] == pytest.approx(47.5, abs=0.5)


def test_a_band_with_too_few_km_is_null():
    (row,) = speed_table(summarize(frames(T0, 3, 90.0, 18.0), UTC))
    assert row["kwh_per_100km"] is None and row["km"] == pytest.approx(4.5, abs=0.3)
    # The days are summed before the limit.
    fr = frames(T0, 3, 90.0, 18.0) + frames(T0 + DAY, 3, 90.0, 18.0)
    days = summarize(fr, UTC)
    assert len(days) == 2
    (row,) = speed_table(days)
    assert row["kwh_per_100km"] == 20.0
    assert speed_table({}) == []


def test_exactly_5_km_is_enough():
    (row,) = speed_table(summarize(frames(T0, 200 / 60, 90.0, 18.0, step_ms=1000), UTC))
    assert (row["km"], row["kwh_per_100km"]) == (5.0, 20.0)


def test_a_drive_over_midnight_gives_the_same_days_alone_or_together():
    night = ms("2026-03-03")
    fr = frames(night - 195_000, 3.5, 92.0, 18.4)
    both = summarize(fr, UTC)
    assert list(both) == ["2026-03-02", "2026-03-03"]
    alone = summarize([r for r in fr if r["time"] < night], UTC)
    assert alone["2026-03-02"] == both["2026-03-02"]


def test_a_speed_on_the_edge_starts_the_next_band():
    rows = frames(T0, 30, 100.0, 20.0)
    for i, r in enumerate(rows):  # uneven times: the mean speed is not exactly 100
        r["time"] += i * 37 % 101
    assert [r["speed_from_kph"] for r in speed_table(summarize(rows, UTC))] == [100]


def test_only_steady_driving_counts():
    # 30 s from 50 to 110 km/h and back, with a lot of power: nothing is steady.
    wave = frames(T0, 20, lambda s: 80 + 30 * math.sin(s / 30 * math.pi), 40.0)
    turns = sum(km for _t, km, _kwh, _v in pieces(wave))
    assert turns < 0.2 * 80 / 3
    # One strong braking in a steady drive takes out only its own pieces.
    flat = frames(T0, 30, 90.0, 18.0)
    brake = frames(T0, 30, lambda s: 90.0 if not 600 <= s < 606 else 60.0, 18.0)
    lost = len(pieces(flat)) - len(pieces(brake))
    assert 1 <= lost <= 3
    # Slow speeding up (20 km/h in a minute) and hard braking, again and again.
    saw = frames(T0, 30, lambda s: 80 + min(s % 68, 60) / 3 - max(s % 68 - 60, 0) * 2.5, 25.0)
    assert len(pieces(saw)) < 0.1 * len(pieces(flat))
    # Speed in 1 mph steps is steady.
    steps = frames(T0, 30, lambda s: 90.12 if int(s) % 2 else 91.73, 18.0)
    assert len(pieces(steps)) == len(pieces(flat))


def test_braking_energy_counts_as_negative():
    (row,) = speed_table(summarize(frames(T0, 30, 60.0, -3.0), UTC))
    assert row["kwh_per_100km"] == -5.0


def test_gaps_and_wrong_frames():
    # One frame a minute: too far apart to be one piece.
    assert pieces(frames(T0, 60, 90.0, 18.0, step_ms=MIN)) == []
    bad = frames(T0, 30, 90.0, 18.0)
    for i, (k, v) in enumerate({"hv_a": None, "hv_v": 5838.0, "speed_kph": 900.0}.items()):
        bad[100 + 50 * i][k] = v
    (row,) = speed_table(summarize(bad, UTC))
    assert row["kwh_per_100km"] == 20.0


def test_the_regular_holes_in_the_log_count():
    """While the logger reads the other groups there is no bms/2101 frame for
    12-15 s, again and again (#103)."""
    fr = [r for r in frames(T0, 30, 90.0, 18.0) if (r["time"] - T0) % 21_000 <= 6_000]
    assert max(b["time"] - a["time"] for a, b in zip(fr, fr[1:], strict=False)) == 15_000
    (row,) = speed_table(summarize(fr, UTC))
    assert row["km"] == pytest.approx(45, abs=0.5) and row["kwh_per_100km"] == 20.0
    # A longer hole does not count.
    late = [{**r, "time": r["time"] + (r["time"] - T0) // 21_000 * 1_000} for r in fr]
    assert sum(km for _t, km, _kwh, _v in pieces(late)) < 5


def test_a_short_stop_ends_a_piece():
    """9 s at 6 km/h, then 12 s standing, again and again: no steady driving."""
    fr = frames(T0, 30, lambda s: 6.0 if s % 21 <= 9 else 0.0, 1.0)
    assert pieces(fr) == []
    for r in fr:  # a stop is a stop, also without a good voltage
        r["hv_v"] = 350.0 if r["speed_kph"] else None
    assert pieces(fr) == []


class FakeDb:
    def __init__(self):
        self.asked = 0

    def query(self, q: str) -> list[dict]:
        self.asked += 1
        assert "'bms/2101'" in q and "speed_kph >" not in q  # the stops too
        a, b = (int(x.split("ms")[0]) for x in q.split("time >= ")[1].split(" AND time < "))
        return [r for r in frames(T0, 30, 90.0, 18.0) if a <= r["time"] < b]


def test_api_with_the_car_token(tmp_path):
    places.open_store(tmp_path).close()
    fake = FakeDb()
    series = DayCache(
        places.store_path(tmp_path),
        UTC,
        "speed",
        consumption.VERSION,
        lambda a, b: summarize(source.drive_frames(fake, a, b), UTC),
        lambda: ms("2026-02-20") / 1000,
    )
    app = create_app(
        places.store_path(tmp_path), "full", UTC, car_token=TOKEN, speed_days=series.days
    )
    c = CheckedClient(app)
    c.headers["Authorization"] = f"Bearer {TOKEN}"
    q = {"from": "2026-02-01", "to": "2026-02-15"}
    rows = c.get("/consumption/speed", params=q).json()
    assert [(r["speed_from_kph"], r["kwh_per_100km"]) for r in rows] == [(90, 20.0)]
    fake.asked = 0
    assert c.get("/consumption/speed", params=q).json() == rows
    assert fake.asked == 0  # past days are read once
    assert c.get("/consumption/speed", params={**q, "to": "2027-03-08"}).status_code == 422
