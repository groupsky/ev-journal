"""One failed output does not stop the rest of a run (#114). Made-up data."""

import sys
from copy import deepcopy
from dataclasses import replace
from urllib.error import HTTPError, URLError

import pytest
from test_cleanup import FakeInflux, two_results

from ev_journal import __main__ as cli
from ev_journal import charges, cleanup, mqtt, outputs
from ev_journal.settings import Settings

SECRET = "made-up-password"
URL = f"mqtt://someone:{SECRET}@broker.example"


class Stop(BaseException):
    pass


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A run with made-up results and fake outputs. seen: what got an output."""
    r = two_results()[1]
    r.rhythm = {"hols": set(), "ranges": (), "picks": {}}
    db, seen = FakeInflux(), {"synced": 0, "published": 0, "cleaned": 0, "reminded": 0}
    s = Settings.from_env({"EVJ_DATA_DIR": str(tmp_path), "EVJ_MQTT_URL": URL})
    s = replace(s, api_token="t")

    def count(name, result=None):
        def f(*_a, **_k):
            seen[name] += 1
            return result

        return f

    monkeypatch.setattr(mqtt, "publish", count("published"))
    monkeypatch.setattr(cleanup, "cleanup", count("cleaned", 0))
    monkeypatch.setattr(cli, "compute", lambda s: r)
    monkeypatch.setattr(cli, "Influx", lambda *a: db)
    monkeypatch.setattr(cli, "upkeep_part", lambda *a: [])
    monkeypatch.setattr(cli, "tyres_part", lambda *a: None)
    monkeypatch.setattr(cli, "send_reminders", count("reminded"))
    monkeypatch.setattr(charges, "update_stations", lambda *a: "cached")
    monkeypatch.setattr(charges, "sync", count("synced"))
    monkeypatch.setattr(cli, "serve_api", lambda s, state: seen.update(state=state))
    monkeypatch.setattr(cli.Settings, "from_env", classmethod(lambda c: s))
    seen |= {"db": db, "result": r, "settings": s}
    return seen


def fail(*_a, **_k):
    raise OSError(111, f"no way to {URL}")


def break_output(world, monkeypatch, down):
    if down == "influx write":
        world["db"].write = fail
    elif down == "mqtt":
        monkeypatch.setattr(mqtt, "publish", fail)
    elif down == "cleanup":
        monkeypatch.setattr(cleanup, "cleanup", fail)


DOWN = ["nothing", "mqtt", "influx write", "cleanup"]


@pytest.mark.parametrize("down", DOWN)
def test_a_failed_output_does_not_stop_the_rest(world, monkeypatch, down):
    break_output(world, monkeypatch, down)

    def sleep(_s):
        raise Stop

    monkeypatch.setattr(cli.time, "time", lambda: 1_800_000_000.0)
    monkeypatch.setattr(cli.time, "sleep", sleep)
    monkeypatch.setattr(sys, "argv", ["ev-journal", "loop"])
    with pytest.raises(Stop):
        cli.main()
    # The API, GET /next-trip and the road check read this state.
    assert len(world["state"]["way_rows"]) == len(world["result"].journeys)
    assert world["state"]["rhythm"] is world["result"].rhythm
    assert world["synced"] == 1
    assert world["cleaned"] == (down in ("nothing", "mqtt"))
    # They could go out again each run while an output fails.
    assert world["reminded"] == (down in ("nothing", "cleanup"))


def loop_writes(world, monkeypatch, results, down=()):
    """Start the loop, one run per result. Returns the lines each run sent.
    A run whose number is in down gets an error after InfluxDB took the lines."""
    clock, sent = [1_800_000_000.0], []
    todo = iter(results)
    db = world["db"]

    def compute(_s):
        if (r := next(todo, None)) is None:
            raise Stop
        sent.append([])
        return r

    def write(lines):
        sent[-1] += lines
        type(db).write(db, lines)
        if len(sent) in down:
            raise OSError(110, "made-up timeout")

    def sleep(sec):
        clock[0] += sec

    with monkeypatch.context() as m:
        m.setattr(db, "write", write)
        m.setattr(cli, "compute", compute)
        m.setattr(cli.time, "time", lambda: clock[0])
        m.setattr(cli.time, "sleep", sleep)
        m.setattr(sys, "argv", ["ev-journal", "loop"])
        with pytest.raises(Stop):
            cli.main()
    return sent


def variant(r):
    """The same result with another trip, journey and month."""
    r = deepcopy(r)
    r.trips[0].km += 1
    r.journeys[1].label = "made up"
    r.months[0].km += 1
    return r


def test_only_changed_rows_are_written_again(world, monkeypatch):
    r = world["result"]
    r2 = variant(r)
    old, new = outputs.influx_lines(r), outputs.influx_lines(r2)
    diff = [ln for ln in new if ln not in old]
    names = {ln.split(" ")[0] for ln in diff}
    assert {"ev_trips", "ev_journeys", "ev_month"} <= names and "ev_track" not in names
    assert loop_writes(world, monkeypatch, [r, r, r2, r2]) == [old, [], diff, []]


def test_the_first_run_after_a_start_writes_everything(world, monkeypatch):
    r = world["result"]
    full = outputs.influx_lines(r)
    assert loop_writes(world, monkeypatch, [r, r]) == [full, []]
    assert loop_writes(world, monkeypatch, [r, r]) == [full, []]


def test_a_failed_write_is_sent_again(world, monkeypatch):
    r = world["result"]
    r2 = variant(r)
    old, new = outputs.influx_lines(r), outputs.influx_lines(r2)
    diff = [ln for ln in new if ln not in old]
    assert loop_writes(world, monkeypatch, [r, r, r], down=[1]) == [old, old, []]
    assert loop_writes(world, monkeypatch, [r, r2, r2, r2], down=[2]) == [old, diff, diff, []]
    # The failed write can have changed rows: going back to the old ones sends them.
    back = [ln for ln in old if ln not in new]
    assert loop_writes(world, monkeypatch, [r, r2, r, r], down=[2]) == [old, diff, back, []]


def test_a_row_that_comes_back_is_written_again(world, monkeypatch):
    """The cleanup has deleted it in between."""
    split, merged, _ = two_results()
    for r in (split, merged):
        r.rhythm = world["result"].rhythm
    a, b = outputs.influx_lines(split), outputs.influx_lines(merged)
    sent = loop_writes(world, monkeypatch, [split, merged, split])
    assert sent == [a, [x for x in b if x not in a], [x for x in a if x not in b]]


def test_two_rows_of_one_point_stay_together():
    """InfluxDB keeps the last one, so a change of the first sends both."""
    a, b, c = "m,t=a\\ b x=1.0 5", "m,t=a\\ b x=2.0 5", "m,t=a\\ c x=1.0 5"
    known = outputs.point_hashes([a, b, c])
    a2 = a.replace("1.0", "3.0")
    assert outputs.changed([a, b, c], known) == []
    assert outputs.changed([a2, b, c], known) == [a2, b]


def test_no_cleanup_after_a_failed_write(world, monkeypatch, capsys):
    cli.run(world["settings"])
    assert world["cleaned"] == 1
    break_output(world, monkeypatch, "influx write")
    assert cli.run(world["settings"]) == ["InfluxDB write"]
    assert world["cleaned"] == 1 and world["published"] == 2
    assert "rows not written, no stale deleted" in capsys.readouterr().out


@pytest.mark.parametrize("down", DOWN)
def test_run_once_ends_with_an_error_when_an_output_failed(world, monkeypatch, capsys, down):
    break_output(world, monkeypatch, down)
    monkeypatch.setattr(sys, "argv", ["ev-journal", "run"])
    if down == "nothing":
        assert cli.main() is None
        return
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code not in (0, None)
    log = capsys.readouterr().err
    name = {"mqtt": "MQTT summary", "influx write": "InfluxDB write"}.get(down, "InfluxDB cleanup")
    assert name in str(e.value.code)
    assert log.count(f"ev-journal: {name} failed: ConnectionRefusedError 111") == 1
    assert SECRET not in log + str(e.value.code) and "broker" not in log + str(e.value.code)


def test_a_bad_broker_url_is_not_in_the_error():
    with pytest.raises(ValueError) as e:
        mqtt.publish("mqtt://someone:made/up@broker.example", {})
    assert "made" not in str(e.value) and "broker" not in str(e.value)


def test_error_kind_has_no_text():
    text = f"broken {URL}"
    assert cli.error_kind(ValueError(text)) == "ValueError"
    assert cli.error_kind(URLError(ConnectionRefusedError(111, text))) == (
        "ConnectionRefusedError 111"
    )
    assert cli.error_kind(HTTPError(URL, 503, text, {}, None)) == "HTTPError 503"


@pytest.mark.parametrize(("interval", "max_age"), [(900, 3600), (7200, 21_600)])
def test_the_api_gets_the_age_limit_of_the_advice(monkeypatch, tmp_path, interval, max_age):
    from ev_journal import api

    class Stop(Exception):
        pass

    def create(*_a, **kw):
        assert kw["advice_max_age_s"] == max_age
        raise Stop

    monkeypatch.setattr(api, "create_app", create)
    s = Settings.from_env({"EVJ_DATA_DIR": str(tmp_path), "EVJ_INTERVAL_SEC": str(interval)})
    with pytest.raises(Stop):
        cli.serve_api(s, {})
