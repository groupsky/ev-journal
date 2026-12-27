"""One paid Xweather point per forecast id (#80). Made-up points near 0 N 0 E."""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from ev_journal import roadcheck as rc
from ev_journal.roadids import NO_DATA, RoadIds, cell

UTC = ZoneInfo("UTC")
NOW = 1_800_000_000_000  # ms
MIN, DAY = 60_000, 86_400_000


class Xweather:
    """Answers with the id that id_at(lat) gives. YELLOW from 30 minutes
    after NOW on, GREEN before. The steps are 15 minutes for 2 hours from
    now, then an hour. hours: the length of the timeline."""

    now = NOW

    def __init__(self, id_at, quota=9000, hours=24):
        self.id_at, self.quota, self.hours, self.calls = id_at, quota, hours, []

    def __call__(self, url, body=None):
        if url.startswith(rc.OPEN_METEO):
            n = url.split("latitude=")[1].split("&")[0].count("%2C") + 1
            t0 = self.now // 1000 // 3600 * 3600
            hours = range(-24, 48)  # mild and dry
            hourly = {"time": [t0 + h * 3600 for h in hours]}
            values = {"temperature_2m": 8.0, "dew_point_2m": 2.0, "precipitation": 0.0}
            values["visibility"] = 9000.0
            hourly |= {k: [v] * len(hours) for k, v in values.items()}
            return {}, [{"hourly": hourly}] * n
        path = "detail" if "/conditions/" in url else "summary"
        self.calls.append((path, [float(b["p"].split(",")[0]) for b in body]))
        self.quota -= len(body) * (5 if path == "detail" else 1)
        feats = []
        for b in body:
            fid = self.id_at(float(b["p"].split(",")[0]))
            now = self.now // 1000
            start = now + int(b["from"][1:].removesuffix("minutes")) * 60
            steps = list(range(now // 900 * 900, now + 7201, 900))
            steps += range((now + 7200) // 3600 * 3600 + 3600, now + 86_400, 3600)
            periods = [
                {
                    "timestamp": t,
                    "summaryIndex": int(t >= NOW // 1000 + 1800),
                    "roadSurface": {"condition": "ICE" if t >= NOW // 1000 + 3600 else "WET"},
                }
                for t in steps
                if start <= t <= start + self.hours * 3600
            ]
            props = {"request": {"id": b["id"], "success": fid is not None}}
            if fid is None:
                props["request"]["error"] = {"code": "warn_no_data"}
            props["response"] = [{"id": fid, "periods": periods}] if fid else None
            feats.append({"id": b["id"], "properties": props})
        headers = {"X-RateLimit-Remaining-Period": str(self.quota)}
        return headers, {"success": True, "response": feats}

    def paid(self, path="summary"):
        """The latitudes asked since the last look, per call."""
        out = [lats for p, lats in self.calls if p == path]
        self.calls = [c for c in self.calls if c[0] != path]
        return out


def ask(x, ids, pts, now=NOW, **kw):
    Xweather.now = now
    client = rc.Client(x, "made-up-id", "made-up-secret")
    return rc.at_points(pts, now, client, UTC, ids=ids, **kw)


def points(n=10, step_min=1, t0=NOW):
    """n points 1 km apart, step_min minutes from one to the next."""
    return [(round(0.1 + i * 0.01, 6), 0.2, t0 + i * step_min * MIN) for i in range(n)]


def test_ten_points_of_a_known_id_make_one_paid_point():
    ids, x, pts = RoadIds(), Xweather(lambda lat: "a"), points(step_min=5, t0=NOW + 15 * MIN)
    ask(x, ids, pts)
    assert [len(c) for c in x.paid()] == [10]  # not known yet
    later = NOW + 15 * MIN  # the timelines are old, the links are not
    x.paid("detail")
    out = ask(x, ids, pts, now=later)
    assert x.paid() == [[0.1]]
    # Arrivals after 15, 20, 25 ... minutes; YELLOW from 30 on, in steps of 15.
    assert [p["level"] for p in out["points"]] == ["GREEN"] * 2 + ["YELLOW"] * 8
    assert [p["at"] for p in out["points"]] == [rc._iso(t, UTC) for _a, _b, t in pts]
    assert {p["source"] for p in out["points"]} == {"road"}


def test_a_timeline_is_used_for_15_minutes():
    ids, x, pts = RoadIds(), Xweather(lambda lat: "a"), points()
    ask(x, ids, pts)
    x.paid()
    out = ask(x, ids, pts, now=NOW + 15 * MIN - 1)
    assert x.paid() == [] and {p["level"] for p in out["points"]} == {"GREEN"}
    ask(x, ids, pts, now=NOW + 15 * MIN)
    assert x.paid() == [[0.1]]


def test_cached_answers_need_no_quota():
    ids, x, pts = RoadIds(), Xweather(lambda lat: "a"), points()
    ask(x, ids, pts)
    x.paid()
    out = ask(x, ids, pts, now=NOW + MIN, reserve=1000, quota_left=5)
    assert x.paid() == [] and out["skipped"] is None and out["quota_left"] == 5


def test_unknown_places_are_always_asked():
    ids, x = RoadIds(), Xweather(lambda lat: "a")
    ask(x, ids, points(3))
    x.paid()
    ask(x, ids, points(5))
    assert x.paid() == [[0.13, 0.14]]  # also when their id has a fresh timeline


def test_places_with_two_ids_are_always_asked():
    ids = RoadIds()
    x = Xweather(lambda lat: "b" if lat == 0.1003 else "a")
    one, two = (0.1, 0.2, NOW), (0.1003, 0.2, NOW)  # one cell, two roads
    ask(x, ids, [one, two, (0.11, 0.2, NOW)])
    x.paid()
    for k in range(1, 4):
        ask(x, ids, [one, two, (0.11, 0.2, NOW)], now=NOW + k * MIN)
        assert x.paid() == [[0.1, 0.1003]]
    ask(x, ids, [one], now=NOW + 30 * DAY)  # time does not make it one id
    ask(x, ids, [one], now=NOW + 30 * DAY + MIN)
    assert x.paid() == [[0.1], [0.1]]


def test_a_place_with_two_ids_stays_one():
    ids, spots = RoadIds(), [(0.1, 0.2), (0.1001, 0.2), (0.1002, 0.2)]
    for (lat, lon), fid in zip([*spots, spots[2]], "abba", strict=True):
        ids.learn([(lat, lon, fid)], NOW)
    ids.learn([(0.1, 0.2, NO_DATA)], NOW)
    ids.learn([(0.1002, 0.2, None)], NOW)
    assert [ids.link(*p, NOW) for p in spots] == [None] * 3


def test_a_changed_id_replaces_the_old_link():
    names = {"id": "a"}
    ids, x, pts = RoadIds(), Xweather(lambda lat: names["id"]), points(3)
    ask(x, ids, pts)
    x.paid()
    names["id"] = "new"
    out = ask(x, ids, pts, now=NOW + 20 * MIN)
    # The point asked for "a" is now "new": the others are asked too.
    assert x.paid() == [[0.1], [0.11, 0.12]]
    assert [p["source"] for p in out["points"]] == ["road"] * 3
    assert [ids.link(*p[:2], NOW + 20 * MIN) for p in pts] == ["new"] * 3
    ask(x, ids, pts, now=NOW + 40 * MIN)
    assert x.paid() == [[0.1]]


def test_links_are_checked_again_after_7_days():
    ids, x, pts = RoadIds(), Xweather(lambda lat: "a"), points(3)
    ask(x, ids, pts)
    x.paid()
    ask(x, ids, pts[1:], now=NOW + 7 * DAY - 1)
    assert x.paid() == [[0.11]]  # this link is checked now
    ask(x, ids, pts, now=NOW + 7 * DAY)
    assert x.paid() == [[0.1, 0.12]]


def test_a_place_that_lost_its_road_data_asks_no_more_for_the_others():
    gone = set()
    ids, x, pts = RoadIds(), Xweather(lambda lat: None if lat in gone else "a"), points(3)
    ask(x, ids, pts)
    x.paid()
    gone.add(0.1)
    out = ask(x, ids, pts, now=NOW + 20 * MIN)
    assert x.paid() == [[0.1], [0.11, 0.12]]
    assert [p["source"] for p in out["points"]] == ["estimate", "road", "road"]
    ask(x, ids, pts, now=NOW + 40 * MIN)
    assert x.paid() == [[0.11]]


def test_a_place_without_data_is_asked_again_after_7_days(tmp_path):
    x, pts, path = Xweather(lambda lat: None), points(1), tmp_path / "s.sqlite"
    ask(x, RoadIds(path), pts)
    assert x.paid() == [[0.1]]
    for now in (NOW + MIN, NOW + 7 * DAY - 1):  # each time after a restart
        out = ask(x, RoadIds(path), points(1, t0=now), now=now)
        assert x.paid() == [] and out["skipped"] is None
    for k in range(3):
        ask(x, RoadIds(path), pts, now=NOW + 7 * DAY + k * MIN)
    assert x.paid() == [[0.1]]


def test_other_places_on_a_road_without_data_are_still_asked():
    ids, x = RoadIds(), Xweather(lambda lat: None if lat < 0.12 else "a")
    ask(x, ids, points(2))  # also after two empty places
    x.paid()
    out = ask(x, ids, points(4), now=NOW + MIN)
    assert x.paid() == [[0.12, 0.13]]
    assert [p["source"] for p in out["points"]] == ["estimate"] * 2 + ["road"] * 2


def test_places_without_data_get_the_estimate_also_without_quota():
    ids, x = RoadIds(), Xweather(lambda lat: None)
    ask(x, ids, points(2))
    x.paid()

    def cold(url, body=None):
        headers, data = x(url, body)
        if url.startswith(rc.OPEN_METEO):
            hourly = {"time": [NOW // 1000], "temperature_2m": [-1.0], "precipitation": [1.0]}
            data = [{"hourly": hourly}] * len(data)
        return headers, data

    out = ask(cold, ids, points(2), now=NOW + MIN, quota_left=0)
    assert x.paid() == [] and out["skipped"] is None
    assert {(p["level"], *p["what"], p["source"]) for p in out["points"]} == {
        ("RED", "ice", "estimate")
    }
    out = ask(cold, ids, points(3), now=NOW + MIN, quota_left=0)  # one new place
    assert x.paid() == [] and out["skipped"] == "summary: quota"
    assert {p["source"] for p in out["points"]} == {"estimate"}


def test_a_failed_call_keeps_the_estimate_of_places_without_data():
    ids, x = RoadIds(), Xweather(lambda lat: None)
    ask(x, ids, points(1))

    def down(url, body=None):
        if url.startswith(rc.OPEN_METEO):
            return x(url, body)
        raise OSError("timeout")

    out = ask(down, ids, points(2), now=NOW + MIN)
    assert out["skipped"] == "summary: failed"
    assert [p["source"] for p in out["points"]] == ["estimate"] * 2


def test_a_known_place_with_an_error_asks_no_more_for_the_others():
    ids, x, pts = RoadIds(), Xweather(lambda lat: "a"), points(4)
    ask(x, ids, pts)
    x.paid()

    def bad(url, body=None):
        headers, data = x(url, body)
        for b, f in zip(body or [], data["response"] if body else [], strict=True):
            if b["p"].startswith("0.100000,"):
                error = {"success": False, "error": {"code": "internal_error"}}
                f["properties"] = {"request": error, "response": None}
        return headers, data

    ask(bad, ids, pts, now=NOW + 20 * MIN)
    assert x.paid() == [[0.1], [0.11, 0.12, 0.13]]
    ask(bad, ids, pts, now=NOW + 40 * MIN)
    assert x.paid() == [[0.1, 0.11]]


def test_an_unknown_point_keeps_its_place_asked():
    """A forecast without an id must not be hidden by an empty point near it."""
    ids = RoadIds()
    ids.learn([(0.1, 0.2, None), (0.1001, 0.2, NO_DATA)], NOW)
    assert ids.link(0.1, 0.2, NOW) is None
    ids.learn([(0.1, 0.2, NO_DATA)], NOW)
    assert ids.link(0.1, 0.2, NOW) == NO_DATA


def test_a_place_saved_before_83_is_asked():
    ids = RoadIds()  # "" was saved for no data, but also for any error
    ids._db.execute("INSERT INTO road_ids VALUES (?, ?, 0.1, 0.2, '', ?)", (*cell(0.1, 0.2), NOW))
    assert ids.link(0.1, 0.2, NOW + MIN) is None


@pytest.mark.parametrize("case", ["error", "no id", "no periods"])
def test_only_no_data_is_remembered(case):
    ids, x = RoadIds(), Xweather(lambda lat: "a")

    def odd(url, body=None):
        headers, data = x(url, body)
        if not url.startswith(rc.OPEN_METEO):
            props = data["response"][0]["properties"]
            if case == "error":
                props["request"] |= {"success": False, "error": {"code": "internal_error"}}
                props["response"] = None
            elif case == "no id":
                del props["response"][0]["id"]
            else:
                props["response"][0]["periods"] = []
        return headers, data

    for k in range(2):
        ask(odd, ids, points(1), now=NOW + k * MIN)
        assert x.paid() == [[0.1]]


def test_links_survive_a_restart(tmp_path):
    x, pts = Xweather(lambda lat: "a"), points()
    ask(x, RoadIds(tmp_path / "s.sqlite"), pts)
    x.paid()
    ask(x, RoadIds(tmp_path / "s.sqlite"), pts, now=NOW + MIN)
    assert x.paid() == [[0.1]]


def test_detail_is_asked_once_per_id():
    ids = RoadIds()
    x = Xweather(lambda lat: "a" if lat < 0.15 else "b")
    pts = points(step_min=5, t0=NOW + 35 * MIN)  # all YELLOW; ICE from 60 minutes on
    out = ask(x, ids, pts)
    assert x.paid("detail") == [[0.1, 0.15]]
    assert [p["what"] for p in out["points"]] == [["wet"]] * 4 + [["ice"]] * 6
    ask(x, ids, pts, now=NOW + MIN)
    assert x.paid("detail") == []


def test_a_point_outside_the_timeline_is_asked_itself():
    ids, x = RoadIds(), Xweather(lambda lat: "a", hours=1)
    pts = [(0.1, 0.2, NOW), (0.11, 0.2, NOW + 90 * MIN), (0.12, 0.2, NOW + 300 * MIN)]
    ask(x, ids, pts)
    x.paid()
    ask(x, ids, pts, now=NOW + 20 * MIN)
    assert x.paid() == [[0.1], [0.12]]


def test_insufficient_quota_also_stops_the_second_call():
    names = {"id": "a"}
    ids, x, pts = RoadIds(), Xweather(lambda lat: names["id"]), points(3)
    ask(x, ids, pts)
    x.paid()
    names["id"], x.quota = "new", 2
    out = ask(x, ids, pts, now=NOW + 15 * MIN, reserve=1000, quota_left=2)
    assert x.paid() == [[0.1]] and out["quota_left"] == 1
    assert out["skipped"] == "summary: quota"
    assert [p["source"] for p in out["points"]] == ["road", "estimate", "estimate"]


def test_insufficient_quota_keeps_the_answers_already_known():
    ids, x = RoadIds(), Xweather(lambda lat: "a")
    ask(x, ids, points(2, t0=NOW + 35 * MIN))
    x.paid()
    pts = points(3, t0=NOW + 35 * MIN)
    out = ask(x, ids, pts, now=NOW + MIN, reserve=1000, quota_left=0)
    assert x.paid() == [] and out["skipped"] == "summary: quota"
    assert [p["level"] for p in out["points"]] == ["YELLOW", "YELLOW", "GREEN"]
    assert [p["source"] for p in out["points"]] == ["road", "road", "estimate"]


def test_a_failed_later_call_keeps_the_answers(capsys):
    names = {"id": "a"}
    ids, x, pts = RoadIds(), Xweather(lambda lat: names["id"]), points(3, t0=NOW + 35 * MIN)
    ask(x, ids, pts)
    names["id"], x.calls = "new", []

    def flaky(url, body=None):
        if x.calls and not url.startswith(rc.OPEN_METEO):
            raise OSError("timeout")
        return x(url, body)

    out = ask(flaky, ids, pts, now=NOW + 20 * MIN)
    assert out["skipped"] == "summary: failed; detail: failed"
    assert [p["source"] for p in out["points"]] == ["road", "estimate", "estimate"]
    assert out["points"][0]["level"] == "YELLOW" and out["quota_left"] is not None


def test_a_timeline_is_not_used_before_its_start():
    ids, x = RoadIds(), Xweather(lambda lat: "a")
    ask(x, ids, points(2, t0=NOW + 45 * MIN))
    x.paid()
    out = ask(x, ids, points(2, t0=NOW + 16 * MIN))
    assert x.paid() == [[0.1]] and {p["level"] for p in out["points"]} == {"GREEN"}


def test_hours_ahead_one_point_still_answers_for_the_id():
    ids, x = RoadIds(), Xweather(lambda lat: "a")
    ask(x, ids, points())
    x.paid()
    ask(x, ids, points(t0=NOW + 185 * MIN), now=NOW + 20 * MIN)
    assert x.paid() == [[0.1]]


def test_the_newest_forecast_wins():
    ids, now = RoadIds(), NOW / 1000
    old = [{"timestamp": now + k * 900, "v": "old"} for k in range(4)]
    new = [{"timestamp": now + k * 900, "v": "new"} for k in range(2, 4)]
    ids.keep("", "a", now, old, NOW)
    ids.keep("", "a", now + 1800, new, NOW + MIN)
    got = ids.timeline("", "a", now, NOW + 2 * MIN)
    assert [p["v"] for p in got] == ["old", "old", "new", "new"]
    assert ids.timeline("", "a", now, NOW + 15 * MIN) == []  # the old steps are too old


def test_a_skipped_point_is_not_a_changed_id():
    ids, x = RoadIds(), Xweather(lambda lat: "a")
    ask(x, ids, points(2, t0=NOW + 60 * MIN))
    x.paid()

    def skips(url, body=None):
        headers, data = x(url, body)
        if not url.startswith(rc.OPEN_METEO):
            data["response"][0]["properties"]["request"]["skipped"] = True
        return headers, data

    pts = [(0.1, 0.2, NOW + 20 * MIN), (0.11, 0.2, NOW + 61 * MIN)]
    out = ask(skips, ids, pts, now=NOW + MIN)
    assert x.paid() == [[0.1]]
    assert [p["source"] for p in out["points"]] == ["estimate", "road"]


def test_a_changed_id_is_not_shared_from_another_point():
    names = {0.1: "a", 0.11: "a", 0.12: "a"}
    ids, x = RoadIds(), Xweather(lambda lat: names[lat])
    ask(x, ids, points(2))
    x.paid()
    names[0.1] = names[0.11] = "b"
    ask(x, ids, points(3), now=NOW + 20 * MIN)  # 0.12 is new and gives "a"
    assert x.paid() == [[0.1, 0.12], [0.11]]


def test_a_changed_id_drops_the_shared_answers():
    names = {"id": "a"}
    ids, x = RoadIds(), Xweather(lambda lat: names["id"])
    ask(x, ids, points(2))
    ask(x, ids, points(2, t0=NOW + 60 * MIN), now=NOW + 15 * MIN)  # from 60 minutes on
    x.paid()
    names["id"] = "b"
    pts = [(0.1, 0.2, NOW + 20 * MIN), (0.11, 0.2, NOW + 61 * MIN)]
    ask(x, ids, pts, now=NOW + 16 * MIN)
    assert x.paid() == [[0.1], [0.11]]


def test_a_failed_first_call_keeps_the_shared_answers():
    ids, x = RoadIds(), Xweather(lambda lat: "a")
    ask(x, ids, points(2))

    def down(url, body=None):
        if url.startswith(rc.OPEN_METEO):
            return x(url, body)
        raise OSError("timeout")

    out = ask(down, ids, points(3), now=NOW + MIN)
    assert out["skipped"] == "summary: failed"
    assert [p["source"] for p in out["points"]] == ["road", "road", "estimate"]


def test_a_missing_quota_header_counts_the_cost():
    ids, x = RoadIds(), Xweather(lambda lat: "a")
    out = ask(lambda url, body=None: ({}, x(url, body)[1]), ids, points(), quota_left=5000)
    assert out["quota_left"] == 4990


def test_a_later_point_does_not_cut_the_timeline():
    ids, x, pts = RoadIds(), Xweather(lambda lat: "a"), points(2)
    ask(x, ids, pts)
    ask(x, ids, [(0.15, 0.2, NOW + 300 * MIN)], now=NOW + MIN)
    x.paid()
    ask(x, ids, pts, now=NOW + 2 * MIN)
    assert x.paid() == []


def test_no_coordinates_in_an_xweather_error():
    err = {"code": "invalid_location", "description": "bad point 0.1,0.2"}
    with pytest.raises(RuntimeError) as e:
        ask(lambda url, body=None: ({}, {"error": err}), RoadIds(), points(1))
    assert "invalid_location" in str(e.value) and "0.1" not in str(e.value)


def test_no_coordinates_in_an_estimate_error(capsys):
    def flaky(url, body=None):
        if url.startswith(rc.OPEN_METEO):
            raise OSError(f"failed: {url}")
        return Xweather(lambda lat: None)(url, body)

    assert ask(flaky, RoadIds(), points(2))["skipped"] == "estimate"
    err = capsys.readouterr().err
    assert "latitude=***" in err and not any(t in err for t in ("0.1", "0.2"))


def test_no_coordinates_in_the_logs(tmp_path, capsys):
    ids = RoadIds(tmp_path / "s.sqlite")
    ask(Xweather(lambda lat: "a"), ids, points())
    ids._db.execute("DROP TABLE road_ids")
    ids.learn([(0.1, 0.2, "a")], NOW)  # a failed save does not stop the answer
    assert ids.link(0.1, 0.2, NOW) is None
    err = capsys.readouterr().err
    assert "road ids not saved" in err and "road ids not read" in err
    assert "xweather-summary ok n=10" in err
    assert not any(t in err for t in ("0.1", "0.2"))


def test_the_proxy_and_the_road_check_share_the_links(tmp_path, monkeypatch):
    from ev_journal import __main__ as cli
    from ev_journal.settings import Settings

    s = Settings.from_env({"EVJ_DATA_DIR": str(tmp_path)})
    monkeypatch.setattr(cli.time, "time", lambda: NOW / 1000)
    state = {"road_quota": None, "road_ids": RoadIds()}
    x = Xweather(lambda lat: "a")
    start = datetime.fromtimestamp(NOW / 1000, UTC).isoformat()
    trip = {"from": "a", "to": "b", "start": start, "end": start}
    trip["way"] = {"line": {"coordinates": [[0.2, 0.1], [0.2, 0.11]]}}
    cli.road_check(s, state | {"road_trip": trip}, NOW, x)
    assert [len(c) for c in x.paid()] == [2]
    cli.proxy_road(s, state, [(0.1, 0.2, NOW)], x)
    assert x.paid() == []


def test_points_that_share_a_road_keep_a_missing_level_and_a_warning():
    """One paid point; the others read its timeline by the same rules (#112)."""
    ids, x = RoadIds(), Xweather(lambda lat: "a")
    ask(x, ids, points(3))
    x.paid()

    def steps(levels):
        def fetch(url, body=None):
            headers, data = x(url, body)
            if not url.startswith(rc.OPEN_METEO):
                data["response"][0]["properties"]["response"][0]["periods"] = [
                    {"timestamp": NOW // 1000 + m * 60, "summaryIndex": v}
                    for m, v in levels.items()
                ]
            return headers, data

        return fetch

    later = NOW + 20 * MIN  # the timelines of the first call are too old
    out = ask(steps({20: None, 80: 0}), ids, points(3, t0=later), now=later)
    assert [p["source"] for p in out["points"]] == ["estimate"] * 3
    assert x.paid() == [[0.1]]
    later = NOW + 40 * MIN
    out = ask(steps({30: 2, 45: 0}), ids, points(3, t0=later - 5 * MIN), now=later)
    assert [p["level"] for p in out["points"]] == ["RED"] * 3  # passed 5 to 3 minutes ago
