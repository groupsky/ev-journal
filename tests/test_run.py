"""One failed output does not stop the rest of a run (#114). Made-up data."""

import sys
from dataclasses import replace
from urllib.error import HTTPError, URLError

import pytest
from test_cleanup import FakeInflux, two_results

from ev_journal import __main__ as cli
from ev_journal import charges, cleanup, mqtt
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
