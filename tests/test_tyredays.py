"""Tyre readings by day with made-up frames (#101)."""

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
from conftest import TOKEN, CheckedClient

from ev_journal import places, source, tyredays
from ev_journal.api import create_app
from ev_journal.daycache import DayCache
from ev_journal.tyredays import WHEELS, Frames, summarize, with_sets

UTC = ZoneInfo("UTC")
MIN = 60_000
PSI = 14.5038


def ms(d: str, hour: float = 0) -> int:
    return int(datetime.fromisoformat(d).replace(tzinfo=UTC).timestamp() * 1000 + hour * 3_600_000)


def row(t: int, bar=2.5, c=20.0, **wheels) -> dict:
    """One reading; wheels overrides a wheel with (bar, °C)."""
    out = {"time": t}
    for w in WHEELS:
        b, k = wheels.get(w, (bar, c))
        out |= {f"{w}.psi": b * PSI, f"{w}.c": k}
    return out


def drive(t: int, readings: list[dict]) -> Frames:
    """A drive with one reading a minute. The first one is the old value."""
    rows = [{**r, "time": t + i * MIN} for i, r in enumerate(readings)]
    return Frames(tpms=rows, moving=[t + i * MIN for i in range(len(rows))])


def test_a_normal_day():
    d = "2026-03-02"
    old = row(0, 2.7, 40.0)  # latched the evening before
    warm = [row(0, 2.4 + i * 0.02, 10.0 + i, rr=(2.4, 16.0 + i)) for i in range(6)]
    fr = drive(ms(d, 7), [old, *warm])
    fr.cold = {w: [(ms(d, 7) + MIN, 2.4), (ms(d, 18), 2.6)] for w in WHEELS}
    got = summarize(fr, UTC)[d]
    # The old 40 °C and 2.7 bar do not count.
    assert got["fl"] == {"cold_bar": 2.4, "temp_c_max": 15.0, "bar_max": 2.5, "warmer_c": 0.0}
    assert got["rr"] == {"cold_bar": 2.4, "temp_c_max": 21.0, "bar_max": 2.4, "warmer_c": 6.0}


def test_a_day_without_a_cold_reading():
    d = "2026-03-02"
    fr = drive(ms(d, 7), [row(0, 2.7, 40.0), row(0, 2.5, 20.0)])
    got = summarize(fr, UTC)[d]["fl"]
    assert got == {"cold_bar": None, "temp_c_max": 20.0, "bar_max": 2.5, "warmer_c": None}


def test_only_new_values_while_driving_count():
    d = "2026-03-02"
    nothing = dict.fromkeys(tyredays.VALUES)
    # The value never changes: it can be from the drive before.
    assert summarize(drive(ms(d, 7), [row(0)] * 6), UTC)[d]["fl"] == nothing
    # A change while the car stands does not count.
    fr = drive(ms(d, 7), [row(0), row(0, 2.6, 30.0)])
    fr.moving = []
    assert summarize(fr, UTC)[d]["fl"] == nothing
    # Each drive begins with old values again; a short stop is not a new drive.
    a, b = [row(0), row(0, 2.6, 30.0)], [row(0, 2.8, 50.0), row(0, 2.8, 50.0)]
    for hour, want in ((8, 30.0), (7.25, 50.0)):
        one, two = drive(ms(d, 7), a), drive(ms(d, hour), b)
        fr = Frames(tpms=one.tpms + two.tpms, moving=one.moving + two.moving)
        assert summarize(fr, UTC)[d]["fl"]["temp_c_max"] == want


def test_one_wheel_with_old_values_is_not_compared():
    d = "2026-03-02"
    readings = [row(0, 2.5, 20.0 + i, rr=(2.7, 45.0)) for i in range(8)]
    got = summarize(drive(ms(d, 7), readings), UTC)[d]
    assert got["rr"] == dict.fromkeys(tyredays.VALUES)
    assert got["fl"]["temp_c_max"] == 27.0
    assert all(got[w]["warmer_c"] is None for w in WHEELS)


def test_wrong_frames_are_dropped():
    d = "2026-03-02"
    fr = drive(ms(d, 7), [row(0), row(0, 0.0, -50.0), row(0, 2.5, 21.0), {"time": 0}])
    fr.cold = {"fl": [(ms(d, 7), 0.0), (ms(d, 8), None)]}
    got = summarize(fr, UTC)[d]["fl"]
    assert got["cold_bar"] is None and got["temp_c_max"] == 21.0


def test_a_wrong_frame_does_not_make_old_values_new():
    d = "2026-03-02"
    old, wrong = row(0, 2.7, 40.0), row(0, 0.0, -50.0)
    for readings in ([old, old, wrong, old, old], [wrong, *[old] * 6]):
        got = summarize(drive(ms(d, 7), readings), UTC)[d]
        assert all(got[w] == dict.fromkeys(tyredays.VALUES) for w in WHEELS)
    new = [row(0, 2.4, 10.0 + i) for i in range(3)]
    got = summarize(drive(ms(d, 7), [old, wrong, old, *new]), UTC)[d]["fl"]
    assert got["temp_c_max"] == 12.0 and got["bar_max"] == 2.4


def test_a_drive_over_midnight(tmp_path):
    """The day after midnight is the same, read alone or with the day before."""
    t = ms("2026-02-09", 23.5)
    rows = [row(t + i * MIN, *((2.7, 40.0) if not i else (2.5, 20.0))) for i in range(60)]

    class Db:
        def query(self, q):
            a, b = (int(x.split("ms")[0]) for x in q.split("time >= ")[1].split(" AND time < "))
            got = []
            if "'tpms'" in q or "max(speed_kph)" in q:
                got = [r for r in rows if a <= r["time"] < b]
            return got

    places.open_store(tmp_path).close()

    def days(first: int, name: str) -> dict:
        read = lambda a, b: summarize(source.tyre_frames(Db(), a, b), UTC)  # noqa: E731
        now = lambda: ms("2026-02-20") / 1000  # noqa: E731
        c = DayCache(places.store_path(tmp_path), UTC, name, 1, read, now)
        return c.days(date(2026, 2, first), date(2026, 2, 10))

    both, alone = days(9, "x"), days(10, "y")
    assert list(both) == ["2026-02-09", "2026-02-10"] and list(alone) == ["2026-02-10"]
    assert alone["2026-02-10"] == both["2026-02-10"]
    assert alone["2026-02-10"]["fl"]["temp_c_max"] == 20.0


def test_set_swap():
    d = {w: {**dict.fromkeys(tyredays.VALUES), "cold_bar": 2.5} for w in WHEELS}
    days = {f"2026-03-0{i}": d for i in range(1, 6)}
    swaps = [
        {"date": "2026-03-02", "set_id": "a"},
        {"date": "2026-03-03", "set_id": "a"},  # the same set again: no swap
        {"date": "2026-03-04", "set_id": "b"},
    ]
    rows = with_sets(days, swaps)
    assert [(r["set_id"], r["swap"], r["fl"]["cold_bar"]) for r in rows] == [
        (None, False, 2.5),
        ("a", True, None),
        ("a", False, 2.5),
        ("b", True, None),
        ("b", False, 2.5),
    ]


class FakeDb:
    def __init__(self):
        self.asked = []

    def query(self, q: str) -> list[dict]:
        self.asked.append(q)
        t = ms("2026-02-10", 7)
        a, b = (int(x.split("ms")[0]) for x in q.split("time >= ")[1].split(" AND time < "))
        rows = []
        if "'tpms'" in q:
            rows = [row(t, 2.7, 40.0), row(t + MIN, 2.4, 10.0)]
        elif "tire_fl_bar_coldstart" in q:
            rows = [{"time": t + MIN, "value": 2.4}]
        elif "max(speed_kph)" in q:
            rows = [{"time": t, "v": 50.0}, {"time": t + MIN, "v": 50.0}]
        return [r for r in rows if a <= r["time"] < b]


@pytest.fixture
def api(tmp_path):
    db = places.open_store(tmp_path)
    db.execute(
        "INSERT INTO tyre_swaps (date, km, set_id, created_at) VALUES ('2026-01-05', 1, 'a', 0)"
    )
    db.commit()
    db.close()
    fake = FakeDb()
    series = DayCache(
        places.store_path(tmp_path),
        UTC,
        "tyres",
        tyredays.VERSION,
        lambda a, b: summarize(source.tyre_frames(fake, a, b), UTC),
        lambda: ms("2026-02-20") / 1000,
    )
    c = CheckedClient(
        create_app(places.store_path(tmp_path), "full", UTC, car_token=TOKEN, tyre_days=series.days)
    )
    c.headers["Authorization"] = f"Bearer {TOKEN}"
    return c, fake


def test_api_with_the_car_token(api):
    c, fake = api
    q = {"from": "2026-02-01", "to": "2026-02-15"}
    rows = c.get("/tyres/daily", params=q).json()
    none = {"cold_bar": None, "temp_c_max": 10.0, "bar_max": 2.4, "warmer_c": None}
    assert rows == [
        {
            "day": "2026-02-10",
            "set_id": "a",
            "swap": False,
            "fl": {**none, "cold_bar": 2.4},
            "fr": none,
            "rl": none,
            "rr": none,
        }
    ]
    fake.asked.clear()
    assert c.get("/tyres/daily", params=q).json() == rows
    assert fake.asked == []  # past days are read once


def test_api_range(api):
    c, _ = api
    first = date(2025, 1, 1)
    for last, status in (("2024-12-31", 422), ("2026-02-05", 422), ("2025-01-02", 200)):
        q = {"from": first.isoformat(), "to": last}
        assert c.get("/tyres/daily", params=q).status_code == status
