import sys
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from ev_journal import places, plugcheck
from ev_journal.settings import Settings

TZ = ZoneInfo("Europe/Sofia")
ADVICE = {
    "day": "2026-01-11",
    "made_at": "2026-01-10T22:30:05+02:00",
    "level": "low",
    "capped": False,
    "message": "Утре: около 7 kWh.",
}
ARRIVED = 1_000_000


def check(advice=ADVICE, at_home=True, frames=(), meter_w=()):
    return plugcheck.decide(advice, at_home, plugcheck.plug_state(list(frames), list(meter_w)))


def test_cable_out_frame_sends_a_notice():
    text, _ = check(frames=[(ARRIVED + 60_000, True), (ARRIVED + 120_000, False)])
    assert text == f"{plugcheck.TEXT_OUT} {ADVICE['message']}"


def test_cable_in_frame_after_arrival_sends_nothing():
    text, why = check(frames=[(ARRIVED + 60_000, False), (ARRIVED + 120_000, True)])
    assert text is None and "plugged" in why


def test_charger_power_since_arrival_sends_nothing():
    text, _ = check(frames=[(ARRIVED + 60_000, False)], meter_w=[None, 40.0, 3_500.0])
    assert text is None


def test_idle_meter_alone_is_not_plugged():
    assert plugcheck.plug_state([], [40.0, 0.0]) == "unknown"


def test_no_frame_after_arrival_sends_the_unknown_text():
    text, _ = check()
    assert text == f"{plugcheck.TEXT_UNKNOWN} {ADVICE['message']}"


def test_car_not_at_home_or_place_unknown_sends_nothing():
    assert check(at_home=False)[0] is None


def test_no_charge_needed_sends_nothing():
    assert check(advice={**ADVICE, "level": None}) == (None, "no charge needed")


@pytest.mark.parametrize(
    ("state", "head"), [("out", plugcheck.TEXT_OUT), ("unknown", plugcheck.TEXT_UNKNOWN)]
)
def test_no_advice_is_not_no_charge_needed(state, head):
    """advice is None when no SoC is known (no car frame for 7 days) (#116)."""
    text, why = plugcheck.decide(None, True, state)
    assert text == f"{head} {plugcheck.TEXT_NO_ADVICE}"
    assert why.startswith("no advice") and state in why


@pytest.mark.parametrize(("at_home", "state"), [(True, "plugged"), (False, "unknown")])
def test_no_advice_sends_nothing_when_plugged_in_or_away(at_home, state):
    text, why = plugcheck.decide(None, at_home, state)
    assert text is None and why.startswith("no advice")


def test_one_notice_per_evening_also_after_a_restart(tmp_path):
    sent = []
    n = plugcheck.notice("2026-01-10", "2026-01-10T22:30:00+02:00", "x")
    assert n["id"] == "plug_check:2026-01-10"
    db = places.open_store(tmp_path)
    assert plugcheck.send(db, n, sent.append, 1)
    assert not plugcheck.send(db, n, sent.append, 2)  # a second run
    db.close()
    db = places.open_store(tmp_path)  # a restart
    assert not plugcheck.send(db, n, sent.append, 3)
    assert plugcheck.send(db, plugcheck.notice("2026-01-11", "…", "x"), sent.append, 4)
    assert [m["id"] for m in sent] == ["plug_check:2026-01-10", "plug_check:2026-01-11"]


def test_a_failed_publish_is_not_stored(tmp_path):
    def fail(_n):
        raise RuntimeError("broker down")

    db = places.open_store(tmp_path)
    n = plugcheck.notice("2026-01-10", "…", "x")
    with pytest.raises(RuntimeError):
        plugcheck.send(db, n, fail, 1)
    assert plugcheck.send(db, n, lambda _n: None, 2)


def test_a_failed_notice_without_an_advice_is_tried_the_next_evening(tmp_path):
    def fail(_n):
        raise RuntimeError("broker down")

    db, sent = places.open_store(tmp_path), []
    key = plugcheck.no_advice_key(ARRIVED)
    first, second, third = (plugcheck.notice(f"2026-01-{d}", "…", "x") for d in (10, 11, 12))
    with pytest.raises(RuntimeError):
        plugcheck.send(db, first, fail, 1, key)
    assert not plugcheck.was_sent(db, first["id"], key)
    assert plugcheck.send(db, second, sent.append, 2, key)
    assert not plugcheck.send(db, third, sent.append, 3, key)
    assert sent == [second]


def test_dry_run_knows_the_notice_without_an_advice_went_out(monkeypatch, tmp_path, capsys):
    from types import SimpleNamespace

    from ev_journal import __main__ as cli
    from ev_journal.journeys import Month, Result, Trip

    r = Result(trips=[Trip(start=ARRIVED, end=ARRIVED + 1)], journeys=[], outings=[], months=[])
    monkeypatch.setattr(cli, "compute", lambda s: r)
    monkeypatch.setattr(cli, "print_heating", lambda s, r: None)
    monkeypatch.setattr(cli, "plug_decision", lambda s, r, now: ("text", "no advice"))
    monkeypatch.setattr(cli, "away", lambda *a: "-")
    r.months = [Month(start=0, key="1970-01")]
    s = SimpleNamespace(data_dir=tmp_path, plug_check_at="22:30")
    cli.dry_run(s)
    assert "no advice; notice: yes" in capsys.readouterr().out
    db = places.open_store(tmp_path)
    plugcheck.send(db, plugcheck.notice("x", "…", "x"), lambda _n: None, 1, cli.plug_once(r))
    db.close()
    cli.dry_run(s)
    assert "no advice; notice: no" in capsys.readouterr().out


def ms(*a):
    return int(datetime(*a, tzinfo=TZ).timestamp() * 1000)


def test_next_check_time():
    assert plugcheck.next_at(ms(2026, 1, 10, 18, 0), "22:30", TZ) == ms(2026, 1, 10, 22, 30)
    assert plugcheck.next_at(ms(2026, 1, 10, 22, 30), "22:30", TZ) == ms(2026, 1, 11, 22, 30)
    # Across the change to summer time.
    assert plugcheck.next_at(ms(2026, 3, 29, 1, 0), "22:30", TZ) == ms(2026, 3, 29, 22, 30)


def test_plug_check_setting():
    assert Settings.from_env({}).plug_check_at == "22:30"
    assert Settings.from_env({"EVJ_PLUG_CHECK_AT": "21:15"}).plug_check_at == "21:15"
    assert Settings.from_env({"EVJ_PLUG_CHECK_AT": "none"}).plug_check_at is None
    for bad in ("25:00", "late", ""):
        with pytest.raises(ValueError):
            Settings.from_env({"EVJ_PLUG_CHECK_AT": bad})


class FakeInflux:
    """Answers the plug check's queries from made-up rows."""

    def __init__(self, *_a, frames=(), watts=(), moved=False):
        self.frames, self.watts, self.moved = frames, watts, moved

    def query(self, q):
        if "speed_kph >" in q:
            return [{"time": ARRIVED + 1, "speed_kph": 30.0}] if self.moved else []
        if "bcm_b00e" in q:
            return [{"time": t, "charge_connector": v} for t, v in self.frames]
        if "xymd1" in q:
            return [
                {"time": ARRIVED + i * 60_000, "w": w, "e": 1.0} for i, w in enumerate(self.watts)
            ]
        return []


def run_check(monkeypatch, tmp_path, kind="home", evenings=None, **fake):
    """The notices of the plug checks. evenings: (day, advice, last trip end) of
    each check; None: the same evening twice."""
    from types import SimpleNamespace

    from ev_journal import __main__ as cli
    from ev_journal import mqtt
    from ev_journal.journeys import Result, Trip

    home = places.Place("1", "Test Home", kind, 0.1, 0.1, 100)
    trip = Trip(start=ARRIVED - 600_000, end=ARRIVED, end_place=home)
    r = Result(trips=[trip], journeys=[], outings=[], months=[])
    sent = []
    monkeypatch.setattr(cli, "compute", lambda s: r)
    monkeypatch.setattr(cli, "Influx", lambda *a: FakeInflux(**fake))
    monkeypatch.setattr(
        mqtt, "publish", lambda url, m, topic, retain: sent.append((topic, retain, m))
    )
    s = SimpleNamespace(
        influx_url="",
        influx_db="",
        influx_read_user=None,
        influx_read_password=None,
        mqtt_url="mqtt://broker",
        tz="Europe/Sofia",
        data_dir=tmp_path,
        plug_check_at="22:30",
    )
    for day, r.advice, trip.end in evenings or [(10, ADVICE, ARRIVED)] * 2:
        trip.start = trip.end - 600_000
        cli.plug_check(s, ms(2026, 1, day, 22, 30))
    return sent


def test_without_an_advice_one_notice_after_each_last_trip(monkeypatch, tmp_path, capsys):
    later = ARRIVED + 86_400_000
    evenings = [
        (10, ADVICE, ARRIVED),
        (17, None, ARRIVED),  # the first evening without an advice
        (17, None, ARRIVED),  # a restart
        (18, None, ARRIVED),
        (19, ADVICE, ARRIVED),  # an advice is sent each evening, as before
        (20, None, ARRIVED),
        (21, None, later),  # after a new trip
        (22, None, later),
    ]
    sent = run_check(monkeypatch, tmp_path, evenings=evenings)
    assert [m["id"][-2:] for _t, _r, m in sent] == ["10", "17", "19", "21"]
    assert [plugcheck.TEXT_NO_ADVICE in m["text"] for _t, _r, m in sent] == [False, True] * 2
    assert "plug check: no advice" in capsys.readouterr().out


def test_no_second_notice_in_one_evening_when_the_advice_is_gone(monkeypatch, tmp_path):
    evenings = [(10, ADVICE, ARRIVED), (10, None, ARRIVED), (11, None, ARRIVED)]
    sent = run_check(monkeypatch, tmp_path, evenings=evenings)
    assert [m["id"][-2:] for _t, _r, m in sent] == ["10", "11"]


def test_check_publishes_one_notice_not_retained(monkeypatch, tmp_path):
    sent = run_check(monkeypatch, tmp_path, frames=[(ARRIVED + 60_000, 0)])
    assert len(sent) == 1
    topic, retain, m = sent[0]
    assert topic == "homy/ioniq/notice" and retain is False
    assert m == {**m, "id": "plug_check:2026-01-10", "kind": "plug_check"}
    assert m["time"] == "2026-01-10T22:30:00+02:00"
    assert m["text"].startswith(plugcheck.TEXT_OUT)


@pytest.mark.parametrize(
    "kind, fake",
    [
        ("home", {"frames": [(ARRIVED + 60_000, 1)]}),
        ("home", {"watts": [0.0, 3_600.0]}),
        ("home", {"frames": [(ARRIVED + 60_000, 0)], "moved": True}),  # a trip runs
        ("work", {}),
    ],
)
def test_check_sends_nothing(monkeypatch, tmp_path, kind, fake):
    assert run_check(monkeypatch, tmp_path, kind, **fake) == []


HOUR = 3_600_000


def loop_checks(monkeypatch, tmp_path, start, hours, plug_check=None):
    """The loop from start (ms) on, with a made-up clock, for some hours.
    Returns the check times it was called with."""
    from ev_journal import __main__ as cli
    from ev_journal.journeys import Result

    s = Settings.from_env({"EVJ_DATA_DIR": str(tmp_path), "EVJ_MQTT_URL": "mqtt://broker"})
    clock, checks = [start / 1000], []

    class Stop(BaseException):
        pass

    def sleep(x):
        clock[0] += x
        if clock[0] * 1000 > start + hours * HOUR:
            raise Stop

    def check(s, at):
        checks.append(at)
        if plug_check:
            plug_check(s, at)

    with monkeypatch.context() as m:
        m.setattr(cli.time, "time", lambda: clock[0])
        m.setattr(cli.time, "sleep", sleep)
        m.setattr(cli, "run", lambda s, got, known: got(Result([], [], [], [])))
        m.setattr(cli, "plug_check", check)
        m.setattr(cli.Settings, "from_env", classmethod(lambda c: replace(s, tz=TZ.key)))
        m.setattr(sys, "argv", ["ev-journal", "loop"])
        with pytest.raises(Stop):
            cli.main()
    return checks


@pytest.mark.parametrize(
    ("start", "tonight"),
    [
        ((2026, 1, 10, 22, 29, 50), True),
        ((2026, 1, 10, 22, 30, 0), True),
        ((2026, 1, 10, 22, 30, 20), True),
        ((2026, 1, 11, 0, 29, 0), True),  # after midnight: still this evening's check
        ((2026, 1, 11, 0, 31, 0), False),
        ((2026, 1, 11, 1, 30, 0), False),  # 3 hours after
    ],
)
def test_a_restart_near_the_check_time_keeps_the_check(monkeypatch, tmp_path, start, tonight):
    first, second = ms(2026, 1, 10, 22, 30), ms(2026, 1, 11, 22, 30)
    checks = loop_checks(monkeypatch, tmp_path, ms(*start), 25)
    assert checks == ([first] if tonight else []) + [second]


def test_a_restart_after_a_sent_notice_sends_no_second_one(monkeypatch, tmp_path):
    from ev_journal import __main__ as cli
    from ev_journal import mqtt
    from ev_journal.journeys import Result

    sent = []
    r = Result(trips=[], journeys=[], outings=[], months=[])
    monkeypatch.setattr(cli, "compute", lambda s: r)
    monkeypatch.setattr(cli, "plug_decision", lambda s, r, now: ("text", "why"))
    monkeypatch.setattr(mqtt, "publish", lambda url, m, topic, retain: sent.append(m["id"]))
    real, at = cli.plug_check, ms(2026, 1, 10, 22, 30)
    for minutes in (0, 5, 10, 100):  # three restarts, the last one after midnight
        start = at + minutes * 60_000
        assert loop_checks(monkeypatch, tmp_path, start, 1, real) == [at]
    assert sent == ["plug_check:2026-01-10"]
