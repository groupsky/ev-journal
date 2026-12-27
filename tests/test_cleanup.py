"""A journey that is no longer produced leaves no row after the next run."""

import os
import re
from zoneinfo import ZoneInfo

import pytest
from week import MIN, PLACES, week

from ev_journal import cleanup, outputs
from ev_journal.influx import Influx
from ev_journal.journeys import Trip, build

UTC = ZoneInfo("UTC")


class FakeInflux:
    """Just enough of InfluxDB 1.x for the cleanup: rows keyed by series and time.

    It ignores precision and fields. test_against_real_influxdb covers those.
    """

    def __init__(self):
        self.rows: dict[str, dict[tuple[str, int], str]] = {}

    def write(self, lines):
        for ln in lines:
            head, _fields, t = ln.rsplit(" ", 2)
            m, _, tags = head.partition(",")
            self.rows.setdefault(m, {})[(tags, int(t))] = ln

    def query(self, q):
        if m := re.match(r'SELECT "\w+" FROM "(\w+)"', q):
            return [{"time": t} for (_tags, t) in self.rows.get(m[1], {})]
        if q == 'SELECT last("lat") FROM "ev_track" GROUP BY "journey"':
            last = {}
            for tags, t in self.rows.get("ev_track", {}):
                last[tags] = max(t, last.get(tags, t))
            return [{"journey": k.split("=")[1], "time": t, "last": 0.0} for k, t in last.items()]
        raise AssertionError(q)

    def execute(self, stmts):
        for s in stmts:
            if m := re.match(r'DELETE FROM "(\w+)" WHERE time = (\d+)ms', s):
                rows = self.rows[m[1]]
                for k in [k for k in rows if k[1] == int(m[2])]:
                    del rows[k]
            elif m := re.match(r"DROP SERIES FROM \"ev_track\" WHERE \"journey\" = '(\d+)'", s):
                rows = self.rows["ev_track"]
                for k in [k for k in rows if k[0] == f"journey={m[1]}"]:
                    del rows[k]
            elif m := re.fullmatch(
                r"DELETE FROM \"ev_track\" WHERE \"journey\" = '(\d+)' AND time > (\d+)ms", s
            ):
                rows = self.rows["ev_track"]
                for k in [k for k in rows if k[0] == f"journey={m[1]}" and k[1] > int(m[2])]:
                    del rows[k]
            else:
                raise AssertionError(s)


def two_results():
    """Two runs over the same week. In the first run, Tue's first trip ends
    35 min early (as if closed early), so the stop is 45 min and splits. In
    the second run the stop is the real 10 min: the two Tue journeys merge."""
    w1 = week()
    w1.trips[2].end -= 35 * 60_000
    late = w1.trips[3]
    first = build(w1.trips, w1.charges, w1.fixes, PLACES, UTC)
    w2 = week()
    second = build(w2.trips, w2.charges, w2.fixes, PLACES, UTC)
    assert len(first.journeys) == len(second.journeys) + 1
    stale = {j.id for j in first.journeys} - {j.id for j in second.journeys}
    assert stale == {late.start}
    return first, second, late.start


def _run(db, r):
    db.write(outputs.influx_lines(r))
    return cleanup.cleanup(db, db, r)


def test_merged_journey_leaves_no_row():
    first, second, stale_id = two_results()
    db = FakeInflux()
    _run(db, first)
    assert any(t == stale_id for (_tags, t) in db.rows["ev_journeys"])
    assert any(tags == f"journey={stale_id}" for (tags, _t) in db.rows["ev_track"])
    assert _run(db, second) > 0
    assert {t for (_tags, t) in db.rows["ev_journeys"]} == {j.id for j in second.journeys}
    assert {tags for (tags, _t) in db.rows["ev_track"]} == {
        f"journey={j.id}" for j in second.journeys
    }
    assert {t for (_tags, t) in db.rows["ev_trips"]} == {t.start for t in second.trips}


def test_shorter_journey_keeps_no_point_after_its_end():
    split, merged, new_id = two_results()
    db = FakeInflux()
    _run(db, merged)
    before = set(db.rows["ev_track"])
    db.write(outputs.influx_lines(split))
    written = set(db.rows["ev_track"])
    j = next(j for j in split.journeys if j.end < new_id <= merged_end(merged, j.id))
    assert cleanup.stale_statements(db, split) == [
        f'DELETE FROM "ev_track" WHERE "journey" = \'{j.id}\' AND time > {j.end}ms'
    ]
    assert cleanup.cleanup(db, db, split) == 1
    gone = written - set(db.rows["ev_track"])
    assert gone == {(tags, t) for (tags, t) in before if tags == f"journey={j.id}" and t > j.end}
    assert gone
    assert cleanup.cleanup(db, db, split) == 0


def test_overlapping_trips_lose_no_point():
    w = week()
    a = w.trips[0]
    w.trips.append(Trip(start=a.start + 5 * MIN, end=a.end - 10 * MIN, kwh=1.0))
    r = build(w.trips, w.charges, w.fixes, PLACES, UTC)
    j = r.journeys[0]
    assert j.end < a.end  # the trip that starts last ends first
    db = FakeInflux()
    assert _run(db, r) == 0


def merged_end(r, jid):
    return next((j.end for j in r.journeys if j.id == jid), 0)


def test_unknown_end_place_clears_the_old_one():
    split, merged, new_id = two_results()
    j = next(j for j in split.journeys if j.end < new_id <= merged_end(merged, j.id))
    assert j.end_place is None  # it now ends between two places

    def row(r):
        return next(
            ln
            for ln in outputs.influx_lines(r)
            if ln.startswith("ev_journeys ") and ln.endswith(f" {j.id}")
        )

    assert 'end_place="p-lake"' in row(merged)
    assert 'end_place=""' in row(split)


def test_rerun_deletes_nothing():
    _first, second, _ = two_results()
    db = FakeInflux()
    _run(db, second)
    assert _run(db, second) == 0


def test_empty_run_deletes_nothing():
    _first, second, _ = two_results()
    db = FakeInflux()
    _run(db, second)
    assert cleanup.cleanup(db, db, build([], [], [], PLACES, UTC)) == 0
    assert len(db.rows["ev_journeys"]) == len(second.journeys)


@pytest.mark.skipif(not os.environ.get("EVJ_TEST_INFLUX_URL"), reason="no test InfluxDB")
def test_against_real_influxdb():
    """Runs against a throwaway InfluxDB 1.x with a WRITE-only and a READ-only user.

    EVJ_TEST_INFLUX_URL, EVJ_TEST_INFLUX_DB, EVJ_TEST_WRITE (user:password),
    EVJ_TEST_READ (user:password).
    """
    url, db = os.environ["EVJ_TEST_INFLUX_URL"], os.environ["EVJ_TEST_INFLUX_DB"]
    writer = Influx(url, db, *os.environ["EVJ_TEST_WRITE"].split(":", 1))
    reader = Influx(url, db, *os.environ["EVJ_TEST_READ"].split(":", 1))
    first, second, stale_id = two_results()
    writer.write(outputs.influx_lines(first))
    cleanup.cleanup(reader, writer, first)
    # Plant a stale month and a stale outing, as if from an older run.
    old = second.months[0].start - 31 * 86_400_000
    writer.write([f"ev_month km=1.0 {old}", f"ev_outings end_ts=1.0 {old}"])
    writer.write(outputs.influx_lines(second))
    assert cleanup.cleanup(reader, writer, second) > 0
    for m, keep in cleanup.produced(second).items():
        field = cleanup.KEY_FIELD[m]
        times = {int(r["time"]) for r in reader.query(f'SELECT "{field}" FROM "{m}"')}
        assert times == keep, m
    tracks = {
        r["value"] for r in reader.query('SHOW TAG VALUES FROM "ev_track" WITH KEY = "journey"')
    }
    assert str(stale_id) not in tracks
    assert cleanup.cleanup(reader, writer, second) == 0

    # Back to the split: the first Tue journey gets shorter.
    def points():
        rows = reader.query('SELECT "lat" FROM "ev_track" GROUP BY "journey"')
        return {(int(r["journey"]), int(r["time"])) for r in rows}

    writer.write(outputs.influx_lines(first))
    written = points()
    ends = {j.id: j.end for j in first.journeys}
    old = {(jid, t) for jid, t in written if t > ends[jid]}
    assert len({jid for jid, _t in old}) == 1
    assert cleanup.cleanup(reader, writer, first) == 1
    assert points() == written - old
    short = old.pop()[0]
    rows = reader.query(f'SELECT "end_place" FROM "ev_journeys" WHERE time = {short}ms')
    assert [r["end_place"] for r in rows] == [""]
    assert cleanup.cleanup(reader, writer, first) == 0
