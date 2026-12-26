"""Health series rules with made-up frames (#49)."""

import json
import sqlite3
from contextlib import closing
from datetime import date, datetime
from zoneinfo import ZoneInfo

from conftest import TOKEN, CheckedClient

from ev_journal import places
from ev_journal.api import create_app
from ev_journal.health import Frames, Health, summarize, weakest_cell

UTC = ZoneInfo("UTC")
H = 3_600_000


def ms(d: str, hour: float = 0) -> int:
    return int(datetime.fromisoformat(d).replace(tzinfo=UTC).timestamp() * 1000 + hour * H)


def bms(t: int, **kw) -> dict:
    return {"time": t, **kw}


def test_daily_rules():
    d = "2026-03-02"
    fr = Frames(
        soh=[(ms(d, 1), 97.1), (ms(d, 2), 97.4), (ms(d, 3), 0.0), (ms(d, 4), 255.0)],
        module_spread=[(ms(d, 1), 2.0), (ms(d, 2), 4.0), (ms(d, 3), 900.0)],
        bms=[
            bms(ms(d, 1), isolation_kohm=1000.0, cell_max_v=3.90, cell_min_v=3.88, hv_a=1.0),
            bms(ms(d, 2), isolation_kohm=800.0, cell_max_v=3.91, cell_min_v=3.88, hv_a=-2.0),
            bms(ms(d, 3), isolation_kohm=0.0, cell_max_v=3.92, cell_min_v=3.88, hv_a=3.0),
            # Under load: counts for the max, not for the median.
            bms(ms(d, 4), cell_max_v=3.95, cell_min_v=3.88, hv_a=-40.0),
            # Garbage: out of bounds, or max below min.
            bms(ms(d, 5), isolation_kohm=-5.0, cell_max_v=9.0, cell_min_v=3.0, hv_a=0.0),
            bms(ms(d, 6), cell_max_v=3.0, cell_min_v=3.5, hv_a=0.0),
        ],
    )
    row = summarize(fr, UTC)[d]
    assert row["soh_max"] == 97.4
    assert row["isolation_min_kohm"] == 800.0
    assert row["cell_spread_mv"] == 30.0  # median of 20, 30, 40
    assert row["cell_spread_mv_max"] == 70.0
    assert row["module_temp_spread_c_max"] == 4.0


def test_null_fields_on_a_day_with_only_garbage():
    d = "2026-03-02"
    fr = Frames(soh=[(ms(d, 1), 0.0)], bms=[bms(ms(d, 2), aux_12v=40.0, hv_a=0.0)])
    row = summarize(fr, UTC)[d]
    assert all(row[f] is None for f in row if f != "fan") and row["fan"] == {}
    assert summarize(Frames(), UTC) == {}


def test_days_split_in_local_time():
    tz = ZoneInfo("Etc/GMT-3")  # UTC+3
    fr = Frames(soh=[(ms("2026-03-01", 22), 97.0)])
    assert list(summarize(fr, tz)) == ["2026-03-02"]


def fan_frames(d: str, step: int, feedbacks: list[float]) -> list[dict]:
    return [bms(ms(d, 1) + i, fan_status=step, fan_feedback=f) for i, f in enumerate(feedbacks)]


def make(tmp_path, frames_by_day: dict[str, Frames], today: str):
    """A Health over made-up days; reads are logged as (first day, last day)."""
    reads = []

    def read(start: int, end: int) -> Frames:
        reads.append((start, end))
        out = Frames()
        for _d, fr in frames_by_day.items():
            out.soh += [x for x in fr.soh if start <= x[0] < end]
            out.bms += [x for x in fr.bms if start <= x["time"] < end]
            out.soc_display += [x for x in fr.soc_display if start <= x[0] < end]
            for n, rows in fr.cells.items():
                out.cells.setdefault(n, []).extend(x for x in rows if start <= x[0] < end)
        return out

    places.open_store(tmp_path).close()
    now = ms(today, 12) / 1000
    return Health(places.store_path(tmp_path), UTC, read, lambda: now), reads


def test_fan_table_per_month_and_step(tmp_path):
    days = {
        "2026-01-10": Frames(bms=fan_frames("2026-01-10", 3, [40, 42, 44])),
        "2026-01-20": Frames(
            bms=fan_frames("2026-01-20", 3, [38]) + fan_frames("2026-01-20", 5, [80])
        ),
        "2026-02-05": Frames(
            bms=fan_frames("2026-02-05", 3, [30, 31]) + fan_frames("2026-02-05", 0, [0])
        ),
    }
    h, _ = make(tmp_path, days, "2026-02-20")
    assert h.fan(2) == [
        {"month": "2026-01", "step": 3, "count": 4, "fan_feedback_median": 41.0},
        {"month": "2026-01", "step": 5, "count": 1, "fan_feedback_median": 80.0},
        {"month": "2026-02", "step": 3, "count": 2, "fan_feedback_median": 30.5},
    ]
    assert [r["month"] for r in h.fan(1)] == ["2026-02"]


def test_cached_past_days_are_not_read_again(tmp_path):
    days = {
        d: Frames(soh=[(ms(d, 10), 97.0)])
        for d in ("2026-01-30", "2026-02-02", "2026-02-19", "2026-02-20")
    }
    h, reads = make(tmp_path, days, "2026-02-20")
    first = h.daily(date(2026, 1, 25), date(2026, 2, 20))
    assert [r["day"] for r in first] == ["2026-01-30", "2026-02-02", "2026-02-19", "2026-02-20"]
    # One read per month for the past, one for yesterday and today.
    assert reads == [
        (ms("2026-01-25"), ms("2026-02-01")),
        (ms("2026-02-01"), ms("2026-02-19")),
        (ms("2026-02-19"), ms("2026-02-21")),
    ]
    reads.clear()
    assert h.daily(date(2026, 1, 25), date(2026, 2, 20)) == first
    assert reads == [(ms("2026-02-19"), ms("2026-02-21"))]  # only yesterday and today
    reads.clear()
    assert h.daily(date(2026, 1, 1), date(2026, 1, 31))[0]["day"] == "2026-01-30"
    assert reads == [(ms("2026-01-01"), ms("2026-01-25"))]  # only the days not yet read


def test_soc_gap_of_a_day():
    d = "2026-03-02"
    s = 1000
    t = ms(d, 1)
    fr = Frames(
        bms=[
            bms(t, soc=80.0),
            bms(t + 60 * s, soc=81.0),
            bms(t + 200 * s, soc=0.0),  # a wrong frame, no pair
            bms(t + 300 * s, soc=30.0),
            bms(t + 400 * s, soc=50.0),
        ],
        soc_display=[
            (t + 2 * s, 83.5),  # 3.5
            (t + 58 * s, 85.0),  # 4.0
            (t + 90 * s, 99.0),  # 30 s from the nearest soc: no pair
            (t + 201 * s, 84.0),
            (t + 301 * s, 30.5),  # 0.5
            (t + 401 * s, 52.0),  # 2.0
            (t + 402 * s, None),
        ],
    )
    row = summarize(fr, UTC)[d]
    assert row["soc_gap_pct"] == 2.75  # median of 0.5, 2, 3.5, 4
    assert row["soc_gap_pct_high"] == 3.75
    assert row["soc_gap_pct_low"] == 0.5


def test_no_soc_gap_without_a_pair():
    d = "2026-03-02"
    fr = Frames(bms=[bms(ms(d, 1), soc=80.0)], soc_display=[(ms(d, 2), 83.5)])
    row = summarize(fr, UTC)[d]
    assert [row[k] for k in row if k.startswith("soc_gap")] == [None] * 3


def cell_frames(t: int, low: list[int], amps: float = 1.0, base: float = 3.9) -> Frames:
    """One full set: the cells in `low` (1-96) are one 20 mV step lower."""
    v = [base - 0.02 * (i + 1 in low) for i in range(96)]
    fr = Frames(bms=[bms(t, hv_a=amps)])
    for k, first in enumerate((1, 33, 65)):
        fr.cells[first] = [(t + k * 150, json.dumps(v[first - 1 : first + 31]))]
    return fr


def merged(frs: list[Frames]) -> Frames:
    out = Frames()
    for fr in frs:
        out.bms += fr.bms
        for n, rows in fr.cells.items():
            out.cells.setdefault(n, []).extend(rows)
    return out


def day_cells(lows: list[list[int]], **kw) -> tuple:
    d = "2026-03-02"
    frs = [cell_frames(ms(d, 1) + i * 30_000, low, **kw) for i, low in enumerate(lows)]
    row = summarize(merged(frs), UTC)[d]
    return row["weakest_cell"], row["weakest_cell_share"]


def test_weakest_cell_of_a_day():
    # Cell 70 is the lowest in 8 of 10 sets, alone or in a tie.
    assert day_cells([[70]] * 4 + [[70, 5]] * 4 + [[5]] * 2) == (70, 0.8)


def test_weakest_cell_tie_gives_null():
    assert day_cells([[12, 70]] * 10) == (None, None)  # always both
    assert day_cells([[i + 1] for i in range(10)]) == (None, None)  # each time another one
    assert day_cells([[]] * 10) == (None, None)  # all 96 equal


def test_equal_cells_do_not_lower_the_share():
    assert day_cells([[70]] * 6 + [[]] * 6) == (70, 1.0)


def test_weakest_cell_needs_full_sets_at_low_current():
    lows = [[70]] * 10
    assert day_cells(lows) == (70, 1.0)
    assert day_cells(lows[:4]) == (None, None)  # too few sets
    assert day_cells(lows, amps=-40.0) == (None, None)  # under load
    assert day_cells(lows, base=5.5) == (None, None)  # not plausible
    d = "2026-03-02"

    def broken(change) -> int | None:
        frs = [cell_frames(ms(d, 1) + i * 30_000, [70]) for i in range(10)]
        for fr in frs:
            change(fr)
        return summarize(merged(frs), UTC)[d]["weakest_cell"]

    assert broken(lambda fr: None) == 70
    assert broken(lambda fr: fr.cells.pop(33)) is None  # one group is missing
    assert broken(lambda fr: fr.bms.clear() or fr.bms.append(bms(ms(d, 1), soc=50.0))) is None
    short = json.dumps([3.9] * 31)
    assert broken(lambda fr: fr.cells.update({65: [(fr.cells[65][0][0], short)]})) is None
    assert broken(lambda fr: fr.cells.update({65: [(fr.cells[65][0][0], "not json")]})) is None


def test_weakest_cell_group_from_another_time_is_not_joined():
    d = "2026-03-02"
    frs = [cell_frames(ms(d, 1) + i * 30_000, [70]) for i in range(10)]
    for fr in frs:
        t, v = fr.cells[65][0]
        fr.cells[65] = [(t + 5 * H, v)]
    assert summarize(merged(frs), UTC)[d]["weakest_cell"] is None


def test_weakest_cell_with_no_sets():
    assert weakest_cell([]) == (None, None)


def client_of(h: Health) -> CheckedClient:
    app = create_app(h.db_path, TOKEN, UTC, health_daily=h.daily, health_fan=h.fan)
    c = CheckedClient(app)
    c.headers["Authorization"] = f"Bearer {TOKEN}"
    return c


def test_12v_fields_are_null_with_the_charger_on_and_off(tmp_path):
    """No reading of the source is a true resting value (#66, #102)."""
    days = {
        "2026-03-01": Frames(bms=[bms(ms("2026-03-01", 20), aux_12v=14.2)]),
        "2026-03-02": Frames(
            bms=[bms(ms("2026-03-02", 7), aux_12v=12.6), bms(ms("2026-03-02", 20), aux_12v=13.6)]
        ),
        "2026-03-03": Frames(bms=[bms(ms("2026-03-03", 7), aux_12v=12.4)]),
    }
    h, _ = make(tmp_path, days, "2026-03-03")
    q = {"from": "2026-03-01", "to": "2026-03-03"}
    for _ in range(2):  # the second time 03-01 comes from the cache
        rows = client_of(h).get("/health/daily", params=q).json()
        assert [r["day"] for r in rows] == list(days)
        assert all(r["aux_12v_rest"] is None and r["aux_12v_night_drop"] is None for r in rows)


def test_saved_days_get_the_new_fields(tmp_path):
    d = "2026-02-10"
    frs = [cell_frames(ms(d, 1) + i * 30_000, [70]) for i in range(10)]
    fr = merged(frs)
    fr.soh, fr.soc_display = [(ms(d, 1), 97.0)], [(ms(d, 1), 83.5)]
    fr.bms.append(bms(ms(d, 1), soc=80.0))
    h, reads = make(tmp_path, {d: fr}, "2026-02-20")
    # A store from before the new fields: the old table, and a row of an old version.
    old = json.dumps({"soh_max": 97.0, "fan": {}})
    with closing(sqlite3.connect(h.db_path)) as db, db:
        db.execute("CREATE TABLE health_days (day TEXT PRIMARY KEY, data TEXT)")
        db.execute("INSERT INTO health_days VALUES (?, ?)", (d, old))
        db.execute("INSERT INTO day_rows VALUES ('health', ?, 1, ?)", (d, old))
    places.open_store(tmp_path).close()
    day = date.fromisoformat(d)
    (row,) = h.daily(day, day)
    assert row["soc_gap_pct"] == row["soc_gap_pct_high"] == 3.5
    assert row["weakest_cell"] == 70 and row["weakest_cell_share"] == 1.0
    assert len(reads) == 1
    assert h.daily(day, day) == [row] and len(reads) == 1  # kept now
    with closing(sqlite3.connect(h.db_path)) as db:
        names = {n for (n,) in db.execute("SELECT name FROM sqlite_master")}
        assert "health_days" not in names


def test_api_health_routes(tmp_path):
    days = {
        "2026-02-10": Frames(
            soh=[(ms("2026-02-10", 1), 96.5)], bms=fan_frames("2026-02-10", 2, [20])
        )
    }
    h, _ = make(tmp_path, days, "2026-02-20")
    c = client_of(h)
    got = c.get("/health/daily", params={"from": "2026-02-01", "to": "2026-02-28"}).json()
    assert got == [
        {
            "day": "2026-02-10",
            "soh_max": 96.5,
            "isolation_min_kohm": None,
            "cell_spread_mv": None,
            "cell_spread_mv_max": None,
            "module_temp_spread_c_max": None,
            "soc_gap_pct": None,
            "soc_gap_pct_high": None,
            "soc_gap_pct_low": None,
            "weakest_cell": None,
            "weakest_cell_share": None,
            "aux_12v_rest": None,
            "aux_12v_night_drop": None,
        }
    ]
    assert c.get("/health/fan").json() == [
        {"month": "2026-02", "step": 2, "count": 1, "fan_feedback_median": 20.0}
    ]
    bad = c.get("/health/daily", params={"from": "2026-02-28", "to": "2026-02-01"})
    assert bad.status_code == 422


def test_frames_are_read_day_by_day_and_split_on_the_row_limit():
    from ev_journal.source import health_frames

    class FakeDb:
        def __init__(self):
            self.windows = []

        def query(self, q):
            t0, t1 = (int(x.split("ms")[0]) for x in q.split("time >= ")[1].split(" AND time < "))
            if t1 - t0 > 12 * H:  # this made-up server has a row limit
                raise RuntimeError("InfluxDB returned a partial result (row limit)")
            self.windows.append((t0, t1))
            if "cells/33" in q:
                return [{"time": t0, "cells": "[3.9]"}]
            return [{"time": t0, "soh": 97.0, "soc_display": 50.0}] if "soh" in q else []

    db = FakeDb()
    fr = health_frames(db, ms("2026-03-01"), ms("2026-03-02", 6))
    assert [t for t, _v in fr.soh] == [ms("2026-03-01"), ms("2026-03-01", 12), ms("2026-03-02")]
    assert fr.soc_display[0] == (ms("2026-03-01"), 50.0)
    assert fr.cells[33][0] == (ms("2026-03-01"), "[3.9]") and fr.cells[1] == []
    assert all(t1 - t0 <= 12 * H for t0, t1 in db.windows)
