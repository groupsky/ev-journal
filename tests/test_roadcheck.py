from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from ev_journal import roadcheck as rc

UTC = ZoneInfo("UTC")
KEY_ID, SECRET = "made-up-id", "made-up-secret-123"
NOW = 1_800_000_000_000  # ms
START = NOW + 45 * 60_000
# A made-up way 5 km north from (0.1, 0.2), as GeoJSON [lon, lat].
LINE = [[0.2, 0.1], [0.2, 0.1 + 5000 / 111_195]]


def road(fid: str, level: int | None, cond: str | None = None) -> dict:
    """A recorded Xweather route feature: level None is "no road data". The
    same level every hour, from a day before NOW to 32 days after it."""
    props: dict = {"request": {"id": fid, "skipped": False, "success": True, "error": None}}
    if level is not None:
        period = {"summary": rc.LEVELS[level], "summaryIndex": level}
        if cond:
            period["roadSurface"] = {"condition": cond, "tempC": -1.0}
        periods = [{"timestamp": NOW // 1000 + h * 3600} | period for h in range(-24, 32 * 24)]
        props["response"] = [{"dataSource": "vaisala-road-wx", "periods": periods}]
    else:
        props["request"] |= {"success": False, "error": {"code": "warn_no_data"}}
    return {"type": "Feature", "id": fid, "properties": props}


def meteo(air: float, dew: float, rain: float, vis: float, now: int = NOW) -> dict:
    """A recorded Open-Meteo answer: the same values every hour."""
    t0 = (now // 1000) - 24 * 3600
    times = [t0 + h * 3600 for h in range(72)]
    hourly = {
        "time": times,
        "temperature_2m": [air] * 72,
        "dew_point_2m": [dew] * 72,
        "precipitation": [rain] * 72,
        "visibility": [vis] * 72,
    }
    return {"latitude": 0.1, "longitude": 0.2, "hourly": hourly}


class Fake:
    """Answers in order; records the calls."""

    def __init__(self, answers):
        self.answers, self.calls = list(answers), []

    def __call__(self, url, body=None):
        self.calls.append((url, body))
        return self.answers.pop(0)


def client(fake):
    return rc.Client(fake, KEY_ID, SECRET)


def test_points_every_km_with_the_end():
    pts = rc.points_along(LINE)
    assert [round(p[0], 3) for p in pts] == [0, 1, 2, 3, 4, 5]
    assert pts[0][1:] == (0.1, 0.2)
    assert rc.points_along([]) == []


def test_due_only_for_a_likely_trip_with_a_way():
    trip = {"found": True, "from": "a", "to": "b", "start": "2026-01-05T08:00:00+00:00"}
    trip["way"] = {"line": {"coordinates": LINE}}
    at = rc.due_at(trip, 45)
    assert at == datetime(2026, 1, 5, 7, 15, tzinfo=UTC).timestamp() * 1000
    assert rc.due_at(trip | {"way": None}, 45) is None
    assert rc.due_at({"found": False, "start": None, "way": None}, 45) is None


def test_summary_first_detail_only_where_not_green():
    fake = Fake(
        [
            (
                {"X-RateLimit-Remaining-Period": "9000"},
                {"success": True, "response": [road(str(i), 1 if i == 3 else 0) for i in range(6)]},
            ),
            (
                {"X-RateLimit-Remaining-Period": "8990"},
                {"success": True, "response": [road("0", 2, "ICE")]},
            ),
        ]
    )
    out = rc.check(LINE, START, NOW, client(fake), UTC)
    assert len(fake.calls) == 2
    (u1, b1), (u2, b2) = fake.calls
    assert "/roadweather/route?" in u1 and "mindist=" in u1 and len(b1) == 6
    assert "/roadweather/conditions/route?" in u2 and "mindist=" in u2 and len(b2) == 1
    assert b2[0]["p"] == b1[3]["p"] and b1[0]["from"] == "+45minutes"
    assert out["level"] == "YELLOW"  # the level of the summary
    assert out["items"] == [
        {
            "km": 3.0,
            "level": "YELLOW",
            "what": ["ice"],
            "at": out["items"][0]["at"],
            "source": "road",
        }
    ]
    assert out["road_points"] == 6 and out["estimate_points"] == 0
    assert out["quota_left"] == 8990 and out["skipped"] is None


def test_all_green_asks_no_detail():
    fake = Fake([({}, {"success": True, "response": [road(str(i), 0) for i in range(6)]})])
    out = rc.check(LINE, START, NOW, client(fake), UTC)
    assert len(fake.calls) == 1 and out["level"] == "GREEN" and out["items"] == []


def test_estimate_where_no_road_data():
    fake = Fake(
        [
            (
                {},
                {
                    "success": True,
                    "response": [road(str(i), None if i < 2 else 0) for i in range(6)],
                },
            ),
            ({}, [meteo(-1.0, -3.0, 0.4, 20000), meteo(5.0, 4.0, 0.0, 150)]),
        ]
    )
    out = rc.check(LINE, START, NOW, client(fake), UTC)
    url, body = fake.calls[1]
    assert url.startswith(rc.OPEN_METEO) and body is None and SECRET not in url
    assert out["level"] == "RED" and out["estimate_points"] == 2 and out["road_points"] == 4
    assert [(i["km"], i["level"], i["what"], i["source"]) for i in out["items"]] == [
        (0.0, "RED", ["ice"], "estimate"),
        (1.0, "RED", ["fog"], "estimate"),
    ]


@pytest.mark.parametrize(
    ("air", "dew", "rain", "vis", "level", "what"),
    [
        (2.0, -5.0, 0.1, 9000, "YELLOW", ["ice"]),  # cold and wet
        (2.0, 1.0, 0.0, 9000, "YELLOW", ["ice"]),  # near the dew point
        (2.1, 1.5, 0.1, 9000, "GREEN", []),
        (0.0, -5.0, 0.1, 9000, "RED", ["ice"]),
        (0.0, -5.0, 0.0, 9000, "GREEN", []),  # dry and far from dew point
        (8.0, 2.0, 0.0, 999, "YELLOW", ["fog"]),
        (8.0, 2.0, 0.0, 199, "RED", ["fog"]),
    ],
)
def test_estimate_rules(air, dew, rain, vis, level, what):
    hourly = meteo(air, dew, rain, vis)["hourly"]
    assert rc.estimate(hourly, NOW / 1000, rc.Rules()) == (level, what)


def test_rain_counts_only_in_the_last_hours():
    hourly = meteo(0.0, -5.0, 0.0, 9000)["hourly"]
    i = hourly["time"].index(NOW // 1000 - (NOW // 1000 - hourly["time"][0]) % 3600)
    hourly["precipitation"][i - 6] = 1.0  # 7 hours before
    assert rc.estimate(hourly, NOW / 1000, rc.Rules())[0] == "GREEN"
    hourly["precipitation"][i - 5] = 1.0  # 6 hours before
    assert rc.estimate(hourly, NOW / 1000, rc.Rules())[0] == "RED"


def test_rain_in_the_hour_the_car_passes_counts():
    """The car passes 50 min after a full hour; 2 mm fall in that hour.
    Open-Meteo gives them at the end of the hour."""
    m = meteo(air=-1, dew=-5, rain=0, vis=9000)
    hour = m["hourly"]["time"][30]
    m["hourly"]["precipitation"][31] = 2.0
    no_road = {"success": False, "response": [road("0", None)]}
    at = (hour + 50 * 60) * 1000
    out = rc.at_points([(0.1, 0.2, at)], NOW, client(Fake([({}, no_road), ({}, m)])), UTC)
    assert out["points"][0]["level"] == "RED"


def test_a_pass_on_the_hour_does_not_read_the_next_hour():
    hourly = meteo(-1, -5, 0, 9000)["hourly"]
    hour = hourly["time"][30]
    hourly["precipitation"][31] = 2.0
    assert rc.estimate(hourly, hour, rc.Rules())[0] == "GREEN"
    assert rc.estimate(hourly, hour + 1, rc.Rules())[0] == "RED"
    assert rc.estimate(hourly, hour - 1, rc.Rules())[0] == "GREEN"  # not two hours ahead


def test_colder_air_at_the_next_hour_counts():
    """3 °C at the full hour, -1 °C at the next one, 2 mm between them (#122)."""
    hourly = meteo(3, -5, 0, 9000)["hourly"]
    hour = hourly["time"][30]
    hourly["temperature_2m"][31] = -1
    hourly["precipitation"][31] = 2.0
    assert rc.estimate(hourly, hour + 50 * 60, rc.Rules()) == ("RED", ["ice"])


def test_the_worse_of_the_two_hours_around_the_pass_counts():
    def level(name, before, after, air=1):
        hourly = meteo(air, -9, 0, 9000)["hourly"]
        hourly[name][30:32] = [before, after]
        return rc.estimate(hourly, hourly["time"][30] + 1800, rc.Rules())

    for dews in ((0.5, -9), (-9, 0.5)):
        assert level("dew_point_2m", *dews) == ("YELLOW", ["ice"])
    for fogs in ((150, 9000), (9000, 150)):
        assert level("visibility", *fogs) == ("RED", ["fog"])
    assert level("dew_point_2m", -9, -9) == ("GREEN", [])
    # The gap is of one hour: not the air of one and the dew point of the other.
    hourly = meteo(1, -2, 0, 9000)["hourly"]
    hourly["temperature_2m"][31], hourly["dew_point_2m"][31] = 5, 2
    assert rc.estimate(hourly, hourly["time"][30] + 1800, rc.Rules()) == ("GREEN", [])


def test_a_pass_on_the_hour_uses_only_that_hour():
    hourly = meteo(3, -9, 0, 9000)["hourly"]
    hour = hourly["time"][30]
    for k in (29, 31):
        hourly["temperature_2m"][k] = hourly["dew_point_2m"][k] = -1
        hourly["visibility"][k] = 150
    hourly["precipitation"][31] = 2.0
    assert rc.estimate(hourly, hour, rc.Rules()) == ("GREEN", [])
    assert rc.estimate(hourly, hour + 1, rc.Rules()) == ("RED", ["ice", "fog"])


def test_a_missing_value_at_the_next_hour_is_not_green():
    for name in ("temperature_2m", "dew_point_2m", "visibility"):
        hourly = meteo(1, -9, 0, 9000)["hourly"]
        hourly[name][31] = None
        assert rc.estimate(hourly, hourly["time"][30] + 60, rc.Rules()) == (None, [])
        assert rc.estimate(hourly, hourly["time"][30], rc.Rules()) == ("GREEN", [])
    # After the last hour the next one is not known.
    hourly = meteo(8, -9, 0, 9000)["hourly"]
    assert rc.estimate(hourly, hourly["time"][-1] + 60, rc.Rules()) == (None, [])


def test_only_detail_respects_the_reserve():
    fake = Fake([])
    out = rc.check(LINE, START, NOW, client(fake), UTC, reserve=1000, quota_left=5)
    assert fake.calls == [] and out["skipped"] == "quota" and out["level"] is None
    # The header of the summary answer says the quota is low: no detail call.
    fake = Fake(
        [
            (
                {"x-ratelimit-remaining-period": "994"},
                {"success": True, "response": [road(str(i), 2 if i == 3 else 0) for i in range(6)]},
            )
        ]
    )
    out = rc.check(LINE, START, NOW, client(fake), UTC, reserve=1000, quota_left=999)
    assert len(fake.calls) == 1 and out["quota_left"] == 994
    assert out["skipped"] == "detail: quota" and out["level"] == "RED"


def test_the_key_never_appears_in_errors_or_output():
    def boom(url, body=None):
        raise OSError(f"failed: {url}")

    with pytest.raises(RuntimeError) as e:
        rc.check(LINE, START, NOW, client(boom), UTC)
    assert SECRET not in str(e.value) and KEY_ID not in str(e.value)
    fake = Fake([({}, {"success": True, "response": [road(str(i), 0) for i in range(6)]})])
    out = rc.check(LINE, START, NOW, client(fake), UTC)
    assert SECRET not in repr(out) and KEY_ID not in repr(out)


DAY = 86_400_000
T0 = 1_768_190_400_000  # 2026-01-12T04:00:00Z, a made-up Monday


def loop_state() -> dict:
    """Made-up journeys from a to b at 08:00 UTC and back at 18:00, 14 days."""
    fixes = [(k * 1000, 0.1 + k * 50 / 111_195, 0.2) for k in range(101)]  # 5 km
    rows = []
    for d in range(1, 15):
        for frm, to, h in (("a", "b", 4), ("b", "a", 14)):
            go = {"start": T0 - d * DAY + h * 3_600_000, "fixes": fixes, "not_me": False}
            rows.append(go | {"from": frm, "to": to})
    rhythm = {"hols": set(), "ranges": (), "picks": {"workday": (), "off": ()}}
    state = {"way_rows": rows, "rhythm": rhythm}
    return state | {"road_trip": None, "road_done": None, "road_quota": None, "road_check": None}


def keyed(tmp_path, **env):
    from ev_journal.settings import Settings

    (tmp_path / "id").write_text(KEY_ID)
    (tmp_path / "secret").write_text(SECRET)
    files = {"EVJ_XWEATHER_ID_FILE": str(tmp_path / "id")}
    files["EVJ_XWEATHER_SECRET_FILE"] = str(tmp_path / "secret")
    return Settings.from_env(files | {"EVJ_MQTT_URL": "mqtt://broker"} | env)


def test_the_check_runs_the_lead_time_before_a_likely_trip(tmp_path, monkeypatch, capsys):
    from ev_journal import __main__ as cli
    from ev_journal import mqtt

    sent = []
    monkeypatch.setattr(
        mqtt, "publish", lambda url, m, topic="", retain=True: sent.append((topic, m))
    )
    s, state = keyed(tmp_path), loop_state()
    due = T0 + 4 * 3_600_000 - 45 * 60_000  # 07:15
    assert cli.road_due(s, state, T0) == due  # wait until then
    fake = Fake([({"X-RateLimit-Remaining-Period": "5000"}, {"success": True, "response": []})])
    fake.answers.append(({}, [meteo(8.0, 2.0, 0.0, 9000, T0)] * 6))
    out = cli.road_check(s, state, due, fake)
    assert out["trip"]["from"] == "a" and out["for"] == "2026-01-12T08:00+00:00"
    assert out["level"] == "GREEN" and state["road_quota"].readings[0].left == 5000
    assert sent == [(mqtt.ROAD_TOPIC, out)] and state["road_check"] is out
    assert cli.road_due(s, state, due + 60_000) is None  # once per trip
    assert (
        SECRET not in repr(sent) and SECRET not in repr(s) and SECRET not in capsys.readouterr().err
    )


def test_no_check_without_a_likely_trip_or_a_key(tmp_path):
    from ev_journal import __main__ as cli
    from ev_journal.settings import Settings

    state = loop_state()
    assert cli.road_due(Settings.from_env({}), state, T0) is None  # no key
    s = keyed(tmp_path)
    assert cli.road_due(s, state | {"rhythm": None}, T0) is None
    assert cli.road_due(s, state | {"way_rows": state["way_rows"][:2]}, T0) is None


def test_road_check_api(data_dir):
    from conftest import TOKEN, CheckedClient

    from ev_journal import places
    from ev_journal.api import create_app

    last = {"value": None}
    app = create_app(places.store_path(data_dir), TOKEN, UTC, road_check=lambda: last["value"])
    c = CheckedClient(app)
    c.headers["Authorization"] = f"Bearer {TOKEN}"
    assert c.get("/road-check").status_code == 404
    fake = Fake(
        [({}, {"success": True, "response": [road(str(i), 2 if i == 1 else 0) for i in range(6)]})]
    )
    fake.answers.append(({}, {"success": True, "response": [road("0", 2, "ICE")]}))
    trip = {"from": "a", "to": "b", "start": "x", "end": "y"}
    last["value"] = {"trip": trip} | rc.check(LINE, START, NOW, client(fake), UTC)
    got = c.get("/road-check").json()
    assert SECRET not in repr(got) and KEY_ID not in repr(got)
    assert got["level"] == "RED" and got["for"] == last["value"]["for"]
    assert got["items"][0] | {"at": None} == {
        "km": 1.0,
        "level": "RED",
        "what": ["ice"],
        "at": None,
        "source": "road",
    }


def test_a_failed_estimate_keeps_the_road_data(capsys):
    def flaky(url, body=None):
        if url.startswith(rc.OPEN_METEO):
            raise OSError("429")
        feats = [road(str(i), None if i == 0 else 2 if i == 1 else 0) for i in range(6)]
        return {}, {"success": True, "response": feats}

    out = rc.check(LINE, START, NOW, client(flaky), UTC, quota_left=None, reserve=0)
    assert out["level"] == "RED" and out["skipped"] == "estimate"
    assert out["road_points"] == 5 and out["estimate_points"] == 0
    assert "estimate failed" in capsys.readouterr().err


def test_points_match_by_request_id_or_order():
    feats = [road(str(i), 2 if i == 2 else 0) for i in range(6)]
    for f in feats:
        del f["id"]
    by_req = rc._by_id({"success": True, "response": feats})
    assert list(by_req) == [str(i) for i in range(6)]
    for f in feats:
        del f["properties"]["request"]["id"]
    assert list(rc._by_id({"success": False, "response": feats})) == [str(i) for i in range(6)]


def test_nothing_known_is_not_green():
    def flaky(url, body=None):
        if url.startswith(rc.OPEN_METEO):
            raise OSError("429")
        return {}, {"success": False, "response": [road(str(i), None) for i in range(6)]}

    out = rc.check(LINE, START, NOW, client(flaky), UTC)
    assert out["level"] is None and out["skipped"] == "estimate" and out["items"] == []


def test_points_from_the_car_get_one_answer_each(capsys):
    """The proxy (#70): summary first, detail where not GREEN, the estimate
    where there is no road data; answers in the order sent."""
    pts = [(0.1, 0.2, START), (0.11, 0.2, START + 60_000), (0.12, 0.2, START + 120_000)]
    fake = Fake(
        [
            (
                {"X-RateLimit-Remaining-Period": "9000"},
                {"success": True, "response": [road("0", 0), road("1", 2), road("2", None)]},
            ),
            ({"X-RateLimit-Remaining-Period": "8995"}, {"response": [road("0", 2, "ICE")]}),
            ({}, meteo(-3, -4, 1.0, 5000)),
        ]
    )
    out = rc.at_points(pts, NOW, client(fake), UTC)
    (u1, b1), (u2, b2), (u3, _b3) = fake.calls
    assert "mindist=" in u1 and len(b1) == 3 and len(b2) == 1 and b2[0]["p"] == b1[1]["p"]
    assert "open-meteo" in u3
    assert [p["level"] for p in out["points"]] == ["GREEN", "RED", "RED"]
    assert [p["what"] for p in out["points"]] == [[], ["ice"], ["ice"]]
    assert [p["source"] for p in out["points"]] == ["road", "road", "estimate"]
    assert out["points"][0]["at"] == rc._iso(START, UTC)
    assert out["quota_left"] == 8995 and out["skipped"] is None
    # One log line per outside call: API, size, cost, quota, time; no coordinates.
    log = [ln for ln in capsys.readouterr().err.splitlines() if " call " in ln]
    assert len(log) == 3
    assert "xweather-summary ok n=3 cost=3 quota_left=9000 ms=" in log[0]
    assert "xweather-conditions ok n=1 cost=5 quota_left=8995 ms=" in log[1]
    assert "open-meteo ok n=1 cost=0" in log[2]
    assert not any(x in "\n".join(log) for x in ("0.1", "0.2", KEY_ID, SECRET))


def test_points_without_quota_make_no_call():
    pts = [(0.1, 0.2, START)]
    fake = Fake([])
    out = rc.at_points(pts, NOW, client(fake), UTC, reserve=1000, quota_left=0)
    assert fake.calls == [] and out["skipped"] == "quota"
    assert out["points"] == [
        {"level": None, "what": [], "at": rc._iso(START, UTC), "source": "none"}
    ]


def test_night_temp_is_the_mean_of_the_night_hours():
    from datetime import UTC

    z0 = datetime(2026, 2, 2, 22, tzinfo=UTC)
    z1 = datetime(2026, 2, 3, 6, tzinfo=UTC)
    h0 = int(z0.timestamp())
    times = [h0 + 3600 * i for i in range(-2, 10)]
    temps = [9.0, 9.0] + [float(i) for i in range(8)] + [9.0, None]
    urls = []

    def fetch(url):
        urls.append(url)
        return {}, {"hourly": {"time": times, "temperature_2m": temps}}

    assert rc.night_temp(fetch, 0.1234, 0.5678, (z0, z1)) == 3.5
    assert "latitude=0.12&longitude=0.57" in urls[0]
    empty = lambda url: ({}, {"hourly": {}})  # noqa: E731
    assert rc.night_temp(empty, 0.1, 0.1, (z0, z1)) is None


def two_keys(tmp_path):
    (tmp_path / "second").write_text("another-id")
    (tmp_path / "other").write_text("other-secret")
    return keyed(
        tmp_path,
        EVJ_XWEATHER_ID_FILE=f"{tmp_path}/id,{tmp_path}/second",
        EVJ_XWEATHER_SECRET_FILE=f"{tmp_path}/secret,{tmp_path}/other",
    )


def low(answer):
    """The answer as Client.get gives it: header names in lower case."""
    return {k.lower(): v for k, v in answer[0].items()}, answer[1]


def reply(left, days=1):
    headers = {"X-RateLimit-Reset-Period": str((NOW + days * DAY) // 1000)}
    if left is None:
        return headers, {"error": {"code": "maxhits"}}
    headers["X-RateLimit-Remaining-Period"] = str(left)
    return headers, {"response": [road("0", 0)]}


def test_key_fallback_and_reset_across_restart(tmp_path, monkeypatch, capsys):
    from ev_journal import __main__ as cli
    from ev_journal import mqtt

    s = two_keys(tmp_path)
    sent = []
    monkeypatch.setattr(mqtt, "publish", lambda url, msg, topic: sent.append((topic, msg)))
    fake = Fake([reply(None), reply(2), reply(0), reply(5000)])

    def restart():
        return rc.Client(fake, KEY_ID, SECRET, quota=cli.road_keys(s, tmp_path / "store.sqlite"))

    def ask(c, now):
        return rc.at_points([(0.1, 0.2, now)], now, c, UTC)

    assert ask(restart(), NOW)["points"][0]["level"] == "GREEN"
    assert KEY_ID in fake.calls[0][0] and "another-id" in fake.calls[1][0]
    assert sent == [(mqtt.ROAD_QUOTA_TOPIC, {"key": 2, "status": "switched"})]
    assert ask(restart(), NOW + 1)["quota_left"] == 0
    assert "another-id" in fake.calls[2][0]
    c = restart()
    assert ask(c, NOW + DAY - 1)["skipped"] == "quota"
    assert len(fake.calls) == 3
    assert ask(c, NOW + DAY)["quota_left"] == 5000
    assert KEY_ID in fake.calls[3][0]
    assert [msg for _, msg in sent] == [
        {"key": 2, "status": "switched"},
        {"key": 2, "status": "used_up"},
        {"key": 1, "status": "switched"},
    ]
    log = capsys.readouterr().err
    for value in (KEY_ID, SECRET, "another-id", "other-secret"):
        assert value not in log + repr(sent) + repr(s)


@pytest.mark.parametrize("status", [401, 403])
def test_bad_key_is_skipped(tmp_path, status, capsys):
    from urllib.error import HTTPError

    from ev_journal import __main__ as cli

    def fetch(url, body):
        if KEY_ID in url:
            raise HTTPError(url, status, SECRET, {}, None)
        return reply(500)

    s = two_keys(tmp_path)
    c = rc.Client(fetch, KEY_ID, SECRET, quota=cli.road_keys(s))
    c.quota.notify = None
    assert rc.at_points([(0.1, 0.2, NOW)], NOW, c, UTC)["quota_left"] == 500
    log = capsys.readouterr().err
    assert f"key 1 rejected ({status})" in log
    assert KEY_ID not in log and SECRET not in log


@pytest.mark.parametrize(("step", "warnings"), [(DAY, 1), (3_600_000, 0)])
def test_warn_once_at_observed_rate(tmp_path, monkeypatch, capsys, step, warnings):
    from ev_journal import __main__ as cli
    from ev_journal import mqtt

    s = keyed(tmp_path)
    sent = []
    monkeypatch.setattr(mqtt, "publish", lambda url, msg, topic: sent.append((topic, msg)))
    fake = Fake([reply(500, 30), reply(400, 30), reply(300, 30)])
    for i in range(3):
        c = rc.Client(fake, KEY_ID, SECRET, quota=cli.road_keys(s, tmp_path / "quota.sqlite"))
        rc.at_points([(0.1, 0.2, NOW)], NOW + i * step, c, UTC)
    assert sent == [(mqtt.ROAD_QUOTA_TOPIC, {"key": 1, "status": "running_low"})] * warnings
    assert capsys.readouterr().err.count("key 1 running_low") == warnings


def test_all_keys_rejected_is_an_error_and_not_a_quota(tmp_path):
    from urllib.error import HTTPError

    asked = []

    def fetch(url, body):
        asked.append(url)
        raise HTTPError(url, 401, SECRET, {}, None)

    c = client(fetch)
    for now, calls in ((NOW, 1), (NOW + 1, 1), (NOW + 3_600_000, 2)):  # again after an hour
        with pytest.raises(RuntimeError, match="accepts no key"):
            rc.at_points([(0.1, 0.2, now)], now, c, UTC)
        assert len(asked) == calls


@pytest.mark.parametrize(
    ("headers", "body", "used_up"),
    [
        ({}, b'{"error": {"code": "maxhits_min"}}', False),
        ({"X-RateLimit-Remaining-Period": "900"}, b"", False),
        ({"X-RateLimit-Remaining-Period": "0"}, b"", True),
        ({}, b'{"error": {"code": "maxhits"}}', True),
    ],
)
def test_the_minute_limit_does_not_use_up_a_key(tmp_path, headers, body, used_up):
    import io
    from urllib.error import HTTPError

    from ev_journal import __main__ as cli

    def fetch(url, _body):
        if KEY_ID in url:
            raise HTTPError(url, 429, "", headers, io.BytesIO(body))
        return reply(500)

    c = rc.Client(fetch, KEY_ID, SECRET, quota=cli.road_keys(two_keys(tmp_path)))
    assert rc.at_points([(0.1, 0.2, NOW)], NOW, c, UTC)["quota_left"] == 500
    assert (c.quota.readings[0].left == 0) is used_up


def test_the_reserve_counts_all_keys(tmp_path):
    from ev_journal import __main__ as cli

    q = cli.road_keys(two_keys(tmp_path))
    q.readings[0].left, q.readings[1].left = 50, 2000
    asked = []
    call = lambda pair: asked.append(pair) or low(reply(45))  # noqa: E731
    assert q.ask(call, NOW, 5, 1000)[1] and len(asked) == 1
    q.readings[1].left = 900
    assert q.ask(call, NOW, 5, 1000) == (45, None) and len(asked) == 1


@pytest.mark.parametrize(
    "value",
    [
        "1767225600",
        "1767225600000",
        "2026-01-01T00:00:00Z",
        "2026-01-01 00:00:00",
        "Thu, 01 Jan 2026 00:00:00 GMT",
    ],
)
def test_reset_time_formats(value, monkeypatch):
    import time

    from ev_journal.roadquota import reset_time

    monkeypatch.setenv("TZ", "Etc/GMT-3")
    time.tzset()
    try:
        assert reset_time({"x-ratelimit-reset-period": value}) == 1767225600000
    finally:
        monkeypatch.undo()
        time.tzset()
    assert reset_time({"x-ratelimit-reset-period": "soon"}) is None


def test_a_fast_use_warns_once_and_a_full_next_key_stops_the_warning(tmp_path, monkeypatch):
    from ev_journal import __main__ as cli
    from ev_journal import mqtt

    sent = []
    monkeypatch.setattr(mqtt, "publish", lambda url, msg, topic: sent.append(msg))
    fake = Fake([reply(5000), reply(None)])
    for h in (0, 12, 13):  # a restart before each call
        q = cli.road_keys(keyed(tmp_path), tmp_path / "quota.sqlite")
        c, now = rc.Client(fake, KEY_ID, SECRET, quota=q), NOW + h * 3_600_000
        rc.at_points([(0.1, 0.2, now)], now, c, UTC)
    assert sent == [{"key": 1, "status": "used_up"}]
    sent.clear()
    q = cli.road_keys(two_keys(tmp_path))
    q.readings[1].left = 90000
    for day, left in ((0, 500), (1, 400)):
        q.ask(lambda pair, left=left: low(reply(left, 30)), NOW + day * DAY, 1, 0)
    assert sent == []
    q.readings[1].left = 100
    q.ask(lambda pair: low(reply(300, 30)), NOW + 2 * DAY, 1, 0)
    assert sent == [{"key": 1, "status": "running_low"}]


def test_a_locked_store_keeps_the_paid_answer(tmp_path, capsys):
    import sqlite3

    from ev_journal import __main__ as cli

    q = cli.road_keys(keyed(tmp_path), tmp_path / "quota.sqlite")
    q.db.execute("PRAGMA busy_timeout=0")
    other = sqlite3.connect(tmp_path / "quota.sqlite")
    other.execute("BEGIN IMMEDIATE")
    assert q.ask(lambda pair: low(reply(500)), NOW, 1, 0)[0] == 500
    assert "road quota not saved" in capsys.readouterr().err
    other.close()


def test_used_up_names_the_empty_key_and_not_the_rejected_one(tmp_path, monkeypatch):
    from ev_journal import __main__ as cli
    from ev_journal import mqtt

    sent = []
    monkeypatch.setattr(mqtt, "publish", lambda url, msg, topic: sent.append(msg))
    q = cli.road_keys(two_keys(tmp_path))
    q.active, q.readings[0].left, q.readings[0].reset = 1, 0, NOW + DAY
    assert q.ask(lambda pair: ({}, {"error": {"code": 401}}), NOW, 1, 0) == (0, None)
    assert sent == [{"key": 1, "status": "used_up"}]
    assert not q.readings[1].warned


NO_ROAD = {"success": False, "response": [road("0", None)]}


@pytest.mark.parametrize("case", ["all null", "no hours", "before the first", "after the last"])
def test_no_estimate_is_not_green(case):
    m, at = meteo(8, 2, 0, 9000), START
    if case == "all null":
        m["hourly"] |= {k: [None] * 72 for k in m["hourly"] if k != "time"}
    elif case == "no hours":
        m["hourly"] = {}
    elif case == "before the first":
        at = NOW - 2 * DAY
    else:
        at = NOW + 2 * DAY  # the last hour is 1 h before
    fake = Fake([({}, NO_ROAD), ({}, m)])
    out = rc.at_points([(0.1, 0.2, at)], NOW, client(fake), UTC)
    assert out["points"][0] | {"at": None} == {
        "level": None,
        "what": [],
        "at": None,
        "source": "none",
    }
    assert out["skipped"] == "estimate"


@pytest.mark.parametrize(
    ("missing", "air", "level"),
    [
        ("temperature_2m", 8, None),
        ("precipitation", 1, None),  # rain would make it ice
        ("dew_point_2m", 1, None),
        ("precipitation", 3, "GREEN"),  # too warm for ice: known
        ("dew_point_2m", 3, "GREEN"),
        ("visibility", 8, None),  # it could hide fog
    ],
)
def test_a_missing_value_that_could_hide_a_warning_is_not_green(missing, air, level):
    hourly = meteo(air, -9, 0, 9000)["hourly"]
    hourly[missing][24] = None  # the hour of NOW
    assert rc.estimate(hourly, NOW / 1000, rc.Rules()) == (level, [])


def test_missing_rain_in_the_hour_of_the_pass_is_not_green():
    hourly = meteo(-3, -9, 0, 9000)["hourly"]
    hourly["precipitation"][25] = None
    assert rc.estimate(hourly, NOW / 1000 + 60, rc.Rules()) == (None, [])
    assert rc.estimate(hourly, NOW / 1000, rc.Rules()) == ("GREEN", [])


def test_a_warning_stays_when_another_value_is_missing():
    hourly = meteo(-1, -9, 2.0, 150)["hourly"]
    hourly["precipitation"][25] = None  # the hour of the pass; it rained before
    assert rc.estimate(hourly, NOW / 1000 + 60, rc.Rules()) == ("RED", ["ice", "fog"])
    hourly["temperature_2m"][24] = None
    assert rc.estimate(hourly, NOW / 1000, rc.Rules()) == ("RED", ["fog"])


@pytest.mark.parametrize("index", ["missing", None, "x", 3, -1])
def test_a_road_period_without_a_level_gets_the_estimate(index):
    f = road("0", 0)
    for p in f["properties"]["response"][0]["periods"]:
        p["summaryIndex"] = index
        if index == "missing":
            del p["summaryIndex"]
    icy = meteo(air=-1, dew=-1, rain=1, vis=9000)
    fake = Fake([({}, {"success": True, "response": [f]}), ({}, icy)])
    out = rc.at_points([(0.1, 0.2, START)], NOW, client(fake), UTC)
    assert out["points"][0]["level"] == "RED" and out["points"][0]["source"] == "estimate"


@pytest.mark.parametrize(
    ("steps", "min_after", "level", "source"),
    [
        ({0: 0}, 60, "GREEN", "road"),
        ({0: 0}, 61, "YELLOW", "estimate"),  # a GREEN step far before the pass
        ({0: 2}, 61, "RED", "road"),  # a warning stays
        ({0: None, 15: 2}, 5, "RED", "road"),  # no level, then RED
        ({0: None, 60: 0}, 0, "YELLOW", "estimate"),  # GREEN does not fill the gap
        ({-45: 0, 0: None, 50: 2}, 0, "RED", "road"),
        ({0: 0}, -300, "GREEN", "road"),  # a pass in the past: the road data of now
        ({-10: 2, 5: 0}, -5, "RED", "road"),  # 5 minutes ago
    ],
)
def test_road_data_must_reach_the_pass(steps, min_after, level, source):
    f = road("0", 0)
    f["properties"]["response"][0]["periods"] = [
        {"timestamp": NOW // 1000 + m * 60, "summaryIndex": lv} for m, lv in steps.items()
    ]
    answers = [({}, {"success": True, "response": [f]})]
    if level == "RED":
        answers.append(({}, {"success": True, "response": [road("0", 2, "ICE")]}))
    answers.append(({}, meteo(air=1, dew=1, rain=0, vis=9000)))  # YELLOW
    pts = [(0.1, 0.2, NOW + min_after * 60_000)]
    out = rc.at_points(pts, NOW, client(Fake(answers)), UTC)["points"][0]
    assert (out["level"], out["source"]) == (level, source)


@pytest.mark.parametrize(("worst", "level"), [(0, None), (1, "YELLOW")])
def test_a_way_with_an_unknown_point_is_not_green(worst, level):
    """GET /road-check and MQTT: one point of six has no forecast."""
    feats = [road("0", None), *(road(str(i), worst if i == 3 else 0) for i in range(1, 6))]
    m = meteo(8, 2, 0, 9000)
    m["hourly"] = {}
    answers = [({}, {"success": True, "response": feats})]
    if worst:
        answers.append(({}, {"success": True, "response": [road("0", worst, "WET")]}))
    out = rc.check(LINE, START, NOW, client(Fake([*answers, ({}, m)])), UTC)
    assert out["level"] == level and out["skipped"] == "estimate"
    assert (out["road_points"], out["estimate_points"], out["points"]) == (5, 0, 6)
