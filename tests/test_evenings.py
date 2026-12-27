"""The advice of each evening is kept as it was made (#9). Made-up data."""

from datetime import date, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from ev_journal import __main__ as cli
from ev_journal import evenings, outputs, places
from ev_journal.forecast import Forecast
from ev_journal.journeys import Result

TZ = ZoneInfo("Europe/Sofia")
DAY = date(2026, 1, 11)


def made(d, h, m=0, **kw):
    at = datetime(2026, 1, d, h, m, tzinfo=TZ)
    return {
        "made_at": at.isoformat(timespec="seconds"),
        "day_type": "weekend",
        "normal_kwh": 6.6,
        "bad_kwh": 14.2,
        "target": 60,
        "level": "low",
        "start": "2026-01-11T00:30:00+02:00",
        "end": "2026-01-11T06:00:00+02:00",
        "capped": False,
        **kw,
    }


@pytest.fixture
def db(tmp_path):
    db = places.open_store(tmp_path)
    yield db
    db.close()


def keep(db, advice, at="22:30", check=False, now=0):
    evenings.keep(db, advice, now, at, TZ, check)
    return evenings.by_day(db)


def test_the_last_run_before_the_check_then_the_check_then_nothing(db):
    assert keep(db, made(10, 11)) == {}  # in the morning: its evening is over
    assert keep(db, made(10, 12, target=50))[DAY]["target"] == 50
    assert keep(db, made(10, 22, 29, target=55))[DAY]["target"] == 55
    assert keep(db, made(10, 22, 31, target=65))[DAY]["target"] == 55  # a run after the time
    row = keep(db, made(10, 22, 31), check=True)[DAY]
    assert row == {
        "made_ts": int(datetime(2026, 1, 10, 22, 31, tzinfo=TZ).timestamp() * 1000),
        "said": "charge",
        "day_type": "weekend",
        "normal_kwh": 6.6,
        "bad_kwh": 14.2,
        "target": 60,
        "level": "low",
        "start": "2026-01-11T00:30:00+02:00",
        "end": "2026-01-11T06:00:00+02:00",
    }
    full = {"level": None, "start": None, "end": None}
    for later in (made(10, 23, **full), made(11, 0, 15, **full), made(11, 8, **full)):
        assert keep(db, later)[DAY] == row
        assert keep(db, later, check=True)[DAY] == row  # a second check after a restart


def test_a_late_check_after_midnight_is_for_the_same_morning(db):
    assert keep(db, made(11, 0, 15), check=True).keys() == {DAY}


def test_a_late_check_does_not_replace_a_row(db):
    keep(db, made(10, 22, 15))
    late = made(10, 23, 45, level=None)  # the car charges since 23:00
    assert keep(db, late, check=True)[DAY]["said"] == "charge"


def test_a_check_time_after_midnight(db):
    keep(db, made(11, 0, 20, target=70), at="00:30")
    assert keep(db, made(11, 0, 45), at="00:30")[DAY]["target"] == 70
    assert keep(db, made(11, 0, 30), at="00:30", check=True)[DAY]["target"] == 60


def test_without_a_plug_check_the_evening_ends_at_midnight(db):
    keep(db, made(10, 23, 59, target=70), at=None)
    assert keep(db, made(11, 0, 1), at=None)[DAY]["target"] == 70


def test_what_it_said(db):
    none = {"level": None, "start": None, "end": None}
    assert keep(db, made(10, 18, **none))[DAY]["said"] == "no_charge_needed"
    assert keep(db, made(10, 19, capped=True, **none))[DAY]["said"] == "no_time"
    now = int(datetime(2026, 1, 10, 20, tzinfo=TZ).timestamp() * 1000)
    row = keep(db, None, now=now)[DAY]  # the battery level is not known
    assert row == dict.fromkeys(evenings.COLUMNS) | {"made_ts": now, "said": "no_advice"}


def test_an_old_store_gets_the_table_and_keeps_its_data(tmp_path):
    db = places.open_store(tmp_path)
    db.execute("DROP TABLE evening_advice")
    db.execute("INSERT INTO notices VALUES ('plug_check:2026-01-09', 1)")
    db.execute("INSERT INTO labels VALUES (1, 'made up', 0, 1)")
    db.commit()
    before = list(db.iterdump())
    db.close()
    db = places.open_store(tmp_path)
    assert evenings.by_day(db) == {}
    assert [x for x in db.iterdump() if "evening_advice" not in x] == before
    db.close()


def test_the_kept_advice_is_next_to_the_real_use(tmp_path):
    s = SimpleNamespace(data_dir=tmp_path, plug_check_at="22:30", tz=TZ.key)
    cli.keep_advice(s, Result([], [], [], [], advice=made(10, 22)))
    # The next day the forecast of that day is another one; the kept advice is not.
    r = Result([], [], [], [], advice=made(11, 22, target=80))
    r.forecasts = [
        Forecast(date(2026, 1, 10), "workday", 1.0, 2.0, 3.0, 1),
        Forecast(DAY, "weekend", 9.0, 19.0, 8.5, 2),
    ]
    cli.keep_advice(s, r)
    old, row = outputs.influx_lines(r)
    assert "advice_" not in old
    assert "normal_kwh=9.0,bad_kwh=19.0,real_kwh=8.5" in row
    assert 'advice_said="charge"' in row and "advice_target=60.0" in row
    assert "advice_normal_kwh=6.6,advice_bad_kwh=14.2" in row


def test_run_and_plug_check_keep_it(tmp_path, monkeypatch):
    """The run writes the row, the check replaces it, also without MQTT."""
    s = cli.Settings.from_env({"EVJ_DATA_DIR": str(tmp_path), "EVJ_TZ": TZ.key})
    r = Result([], [], [], [], advice=made(10, 22, target=50))
    monkeypatch.setattr(cli, "compute", lambda s: r)
    monkeypatch.setattr(cli, "Influx", lambda *a: SimpleNamespace(write=lambda lines: None))
    monkeypatch.setattr(cli.cleanup, "cleanup", lambda *a: 0)
    monkeypatch.setattr(cli, "away", lambda *a: "-")
    monkeypatch.setattr(cli, "plug_decision", lambda *a: (None, "why"))
    assert cli.run(s) == []
    assert r.evenings[DAY]["target"] == 50
    r.advice = made(10, 22, 30)
    cli.plug_check(s, int(datetime(2026, 1, 10, 22, 30, tzinfo=TZ).timestamp() * 1000))
    assert r.evenings[DAY]["target"] == 60


def test_a_broken_store_does_not_stop_the_run(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(places, "open_store", lambda d: 1 / 0)
    cli.keep_advice(SimpleNamespace(data_dir=tmp_path), Result([], [], [], []))
    assert "not kept" in capsys.readouterr().err
