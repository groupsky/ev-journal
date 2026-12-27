import random
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from conftest import TOKEN, CheckedClient

from ev_journal import api, forecast, outputs, places
from ev_journal.forecast import advise, backtest, day_type, message, night_zone, plan
from ev_journal.homecharge import HomeCharge
from ev_journal.journeys import Journey, Result, Trip

UTC = ZoneInfo("UTC")
KPP = 0.30  # kWh per %
WINTER = night_zone(date(2026, 1, 12), UTC)  # 22:00–06:00
SUMMER = night_zone(date(2026, 7, 13), UTC)  # 23:00–07:00


def at(d, h, m=0):
    return datetime.combine(d, time(h, m), UTC)


@pytest.mark.parametrize("day", [date(2026, 12, 21), date(2027, 1, 4)])
def test_a_heavy_week_after_the_new_year(day):
    """Every second week needs about 16 kWh a day, the others about 4."""
    trips, d = [], date(2026, 7, 6)
    while d < day:
        if d.weekday() < 5:
            monday = d - timedelta(days=d.weekday())
            heavy = (day - monday).days // 7 % 2 == 0
            t = int(datetime(d.year, d.month, d.day, 8, tzinfo=UTC).timestamp() * 1000)
            kwh = (16.0 if heavy else 4.0) + d.day % 3 * 0.3
            trips.append(Trip(start=t, end=t + 3_600_000, kwh=kwh, km=50.0))
        d += timedelta(days=1)
    e = day - timedelta(days=1)
    now = int(datetime(e.year, e.month, e.day, 21, tzinfo=UTC).timestamp() * 1000)
    a = plan(Result(trips, [], [], []), UTC, now, 40.0, 0.305, set(), "07:30")
    assert a["normal_kwh"] > 10, a["message"]


def test_night_zones():
    assert WINTER == (at(date(2026, 1, 12), 22), at(date(2026, 1, 13), 6))
    assert SUMMER == (at(date(2026, 7, 13), 23), at(date(2026, 7, 14), 7))
    # The zone of the evening's date: 31 March is winter, 1 April summer.
    assert night_zone(date(2026, 3, 31), UTC)[0].hour == 22
    assert night_zone(date(2026, 4, 1), UTC)[0].hour == 23
    assert night_zone(date(2026, 10, 31), UTC)[0].hour == 23
    assert night_zone(date(2026, 11, 1), UTC)[0].hour == 22


def test_low_level_reaches_the_target():
    # 6 kWh bad day = 20 % + 10 % reserve = 30 %; from 20 %: 10 % = 3 kWh, 3.26 h at low.
    a = advise(20, 6.0, KPP, WINTER, None, 10)
    assert (a.target, a.level, a.capped) == (30, "low", False)
    assert a.end == WINTER[1]  # as late as the zone allows
    assert a.start == a.end - timedelta(hours=3, minutes=30)  # rounded up to 15 min


def test_only_mid_or_high_reaches():
    # 15 kWh = 50 % + 10 % = 60 %; from 20 %: 40 % = 12 kWh.
    # Summer zone 8 h: low 13.0 h, mid 7.5 h (fits).
    a = advise(20, 15.0, KPP, SUMMER, None, 10)
    assert (a.target, a.level) == (60, "mid")
    assert a.start == SUMMER[1] - timedelta(hours=7, minutes=30)
    # Departure inside the zone leaves 6 h: only high (5.13 h) fits.
    a = advise(20, 15.0, KPP, SUMMER, at(date(2026, 7, 14), 5), 10)
    assert (a.level, a.end) == ("high", at(date(2026, 7, 14), 5))
    assert a.start == a.end - timedelta(hours=5, minutes=15)


def test_target_above_what_the_zone_reaches():
    a = advise(10, 27.0, KPP, WINTER, None, 10)  # wants 100 %
    assert a.capped and a.level == "high"
    assert (a.start, a.end) == WINTER
    assert a.target == 10 + int(8 * 2.34 / KPP)  # 72 %


def test_no_charge_needed():
    a = advise(55, 6.0, KPP, WINTER, None, 10)
    assert a.level is None and a.target == 30
    f = forecast.Forecast(date(2026, 1, 13), "workday", 4.0, 6.0)
    assert message(f, 55, a, False) == (
        "Утре: около 4 kWh (лош ден 6). Сега 57 % на екрана. Не е нужно зареждане тази вечер."
    )


def test_message_with_a_charge():
    f = forecast.Forecast(date(2026, 1, 13), "workday", 4.0, 6.0)
    a = advise(20, 6.0, KPP, WINTER, None, 10)
    assert message(f, 20, a, False) == (
        "Утре: около 4 kWh (лош ден 6). Сега 20 % на екрана."
        " Нужни 30 % на екрана при тръгване."
        " Задай: ниско, 02:30–06:00."
    )


def test_day_types():
    hol = {date(2026, 1, 14)}
    assert day_type(date(2026, 1, 13), hol) == "workday"
    assert day_type(date(2026, 1, 14), hol) == "holiday"
    assert day_type(date(2026, 1, 17), hol) == "weekend"


def test_forecast_and_backtest():
    # Workdays 5 kWh, weekend days 20 kWh, 6 weeks from Monday 2026-01-05.
    d0 = date(2026, 1, 5)
    need = {d0 + timedelta(days=i): 0.0 for i in range(42)}
    for d in need:
        need[d] = 20.0 if d.weekday() >= 5 else 5.0
    f = forecast.forecast(need, date(2026, 2, 16), set())
    assert (f.day_type, f.normal_kwh, f.bad_kwh) == ("workday", 5.0, 7.0)
    f = forecast.forecast(need, date(2026, 2, 14), set())
    assert (f.day_type, f.normal_kwh, f.bad_kwh) == ("weekend", 20.0, 22.0)
    fs = backtest(need, set())
    assert len(fs) == 42 - 6  # each pool needs 3 days of its kind first
    sc = forecast.score(fs)
    assert sc["all"]["covered_pct"] > 90


def result(days: int, kwh: float, not_me_day: int | None = None) -> Result:
    d0 = date(2026, 1, 5)  # a Monday
    trips, journeys = [], []
    for i in range(days):
        t0 = int(at(d0 + timedelta(days=i), 8).timestamp() * 1000)
        t = Trip(start=t0, end=t0 + 3_600_000, kwh=kwh)
        trips.append(t)
        journeys.append(Journey(trips=[t], stops=[], not_me=i == not_me_day))
    return Result(trips=trips, journeys=journeys, outings=[], months=[])


def test_not_me_days_are_left_out():
    r = result(10, 5.0, not_me_day=2)
    need = forecast.daily_need(r, UTC, date(2026, 1, 14))
    assert need[date(2026, 1, 7)] == 0.0
    assert need[date(2026, 1, 8)] == 5.0


def test_plan_on_a_holiday_with_preheat():
    r = result(28, 5.0)
    now = int(at(date(2026, 2, 2), 20).timestamp() * 1000)  # evening before Tuesday 3rd
    hols = forecast.holiday_set(None, ("2026-02-03",), range(2026, 2027))
    a = plan(r, UTC, now, 50.0, KPP, hols, departure="05:15", preheat=True)
    assert a["day"] == "2026-02-03" and a["day_type"] == "holiday"
    assert a["preheat_off"] is True
    assert a["message"].endswith("Утре е почивен ден: изключи затоплянето.")
    assert r.forecasts and r.forecasts[-1].real_kwh is not None
    # A workday: no preheat message, and the departure ends the charge.
    a = plan(r, UTC, now, 5.0, KPP, set(), departure="05:00", preheat=True)
    assert a["day_type"] == "workday" and not a["preheat_off"]
    assert a["end"] == at(date(2026, 2, 3), 5).isoformat()


def test_plan_after_midnight_is_for_today():
    r = result(28, 5.0)
    now = int(at(date(2026, 2, 3), 1).timestamp() * 1000)
    assert plan(r, UTC, now, 50.0, KPP, set())["day"] == "2026-02-03"


def test_plan_without_soc_or_history():
    now = int(at(date(2026, 2, 2), 20).timestamp() * 1000)
    assert plan(result(28, 5.0), UTC, now, None, KPP, set()) is None
    assert plan(result(0, 5.0), UTC, now, 50.0, KPP, set()) is None


def test_official_holidays():
    pytest.importorskip("holidays")
    hols = forecast.holiday_set("GB", (), range(2026, 2027))
    assert date(2026, 12, 25) in hols


def clock(monkeypatch, *now):
    """The API's clock shows this time (UTC); a host in UTC."""
    t = datetime(*now, tzinfo=UTC)

    def at_zone(tz=None):
        return t.astimezone(tz) if tz else t.replace(tzinfo=None)

    monkeypatch.setattr(api, "datetime", SimpleNamespace(now=at_zone))


def test_api(client, advice, monkeypatch):
    clock(monkeypatch, 2026, 2, 2, 20)
    assert client.get("/advice").status_code == 404
    r = result(28, 5.0)
    now = int(at(date(2026, 2, 2), 20).timestamp() * 1000)
    advice["value"] = plan(r, UTC, now, 20.0, KPP, set())
    got = client.get("/advice")  # checked against docs/openapi.json
    assert got.status_code == 200
    assert got.json()["level"] == "low"
    assert got.json()["score"]["all"]["days"] == len(r.forecasts)


DST = ZoneInfo("Europe/Lisbon")  # any zone with EU summer time


def real_h(a):
    """Real hours between start and end (same-zone subtraction uses clock time)."""
    return (a.end.astimezone(UTC) - a.start.astimezone(UTC)).total_seconds() / 3600


def test_the_nights_the_clocks_change():
    # 2026-03-28/29: the zone is 7 real hours.
    z = night_zone(date(2026, 3, 28), DST)
    a = advise(20, 9.0, KPP, z, None, 10)  # wants 40 %
    assert a.level == "low"  # 6.52 h → 6.75 h fits in 7 h
    assert real_h(a) == 6.75
    assert a.start.hour == 22 and a.start.minute == 15
    a = advise(10, 27.0, KPP, z, None, 10)
    assert a.capped and a.target == 10 + int(7 * 2.34 / KPP)  # 64 %, not 72 %
    # 2026-10-24/25: 9 real hours.
    z = night_zone(date(2026, 10, 24), DST)
    a = advise(20, 9.0, KPP, z, None, 15)  # wants 45 %: 25 % = 7.5 kWh, 8.15 h at low
    assert a.level == "low" and a.start.utcoffset() != a.end.utcoffset()
    assert real_h(a) == 8.25


def test_departure_after_the_zone_ends():
    a = advise(20, 6.0, KPP, WINTER, at(date(2026, 1, 13), 8), 10)
    assert a.end == WINTER[1]


def test_after_midnight_the_start_is_not_in_the_past():
    now = at(date(2026, 1, 13), 3)
    a = advise(20, 6.0, KPP, WINTER, None, 10, now)  # 3.5 h at low does not fit in 3 h
    assert a.level == "mid" and a.start >= now


def test_timer_step():
    # 3.26 h at low: 3 h 20 min in 10 min steps, 3 h 30 min in 15 min steps.
    a = advise(20, 6.0, KPP, WINTER, None, 10, step_min=10)
    assert a.start == a.end - timedelta(hours=3, minutes=20)


def test_departure_per_day_type():
    r = result(28, 5.0)
    evening = at(date(2026, 2, 2), 20)  # before Tuesday 2026-02-03
    now = int(evening.timestamp() * 1000)
    ranges = (("alt", date(2026, 2, 1), date(2026, 2, 10)),)
    deps = {"alt": "05:30", "weekend": None}
    a = plan(r, UTC, now, 5.0, KPP, set(), "05:00", departures=deps, ranges=ranges)
    assert a["day_type"] == "alt"
    assert a["end"] == a["departure"] == at(date(2026, 2, 3), 5, 30).isoformat()
    # Outside the range: the default departure.
    a = plan(r, UTC, now, 5.0, KPP, set(), "05:00", departures=deps)
    assert a["day_type"] == "workday" and a["end"] == at(date(2026, 2, 3), 5).isoformat()
    # A weekend inside the range stays a weekend; "none" ends at the zone end.
    sat = int(at(date(2026, 2, 6), 20).timestamp() * 1000)
    a = plan(r, UTC, sat, 5.0, KPP, set(), "05:00", departures=deps, ranges=ranges)
    assert a["day_type"] == "weekend" and a["departure"] is None
    assert a["end"] == at(date(2026, 2, 7), 6).isoformat()


def weekday_need(weeks: int) -> dict[date, float]:
    """Mondays 15 kWh, other workdays 5, weekends 0, from Monday 2026-01-05."""
    d0 = date(2026, 1, 5)
    need = {}
    for i in range(weeks * 7):
        d = d0 + timedelta(days=i)
        need[d] = 0.0 if d.weekday() >= 5 else 15.0 if d.weekday() == 0 else 5.0
    return need


def test_pool_by_weekday_and_fallback():
    need = weekday_need(10)
    mon = date(2026, 3, 16)
    f = forecast.forecast(need, mon, set(), choices={"workday": ("weekday",)})
    assert (f.choice, f.normal_kwh) == (("weekday",), 15.0)
    # Only 2 past Mondays: too few, so the pool falls back to all workdays.
    f = forecast.forecast(need, date(2026, 1, 19), set(), choices={"workday": ("weekday",)})
    assert (f.choice, f.normal_kwh) == ((), 5.0)
    # A pair falls back to its first key.
    f = forecast.forecast(need, mon, set(), choices={"workday": ("weekday", "month")})
    assert (f.choice, f.normal_kwh) == (("weekday",), 15.0)


def test_named_range_pools_from_the_same_name():
    need = weekday_need(10)
    ranges = (
        ("alt", date(2026, 2, 3), date(2026, 2, 6)),
        ("alt", date(2026, 3, 1), date(2026, 3, 31)),
    )
    for d in need:  # the "alt" workdays need 30 kWh; the others 5 or 15
        if any(a <= d <= b for _n, a, b in ranges) and d.weekday() < 5:
            need[d] = 30.0
    # The plain 28-day pool would give 5: most of its days are not "alt".
    assert forecast.forecast(need, date(2026, 3, 3), set()).normal_kwh == 5.0
    f = forecast.forecast(need, date(2026, 3, 3), set(), ranges)
    assert (f.day_type, f.choice, f.normal_kwh) == ("alt", ("day_type",), 30.0)
    # The first days of a range: too few past "alt" days, so all workdays.
    ranges = (("alt", date(2026, 2, 3), date(2026, 2, 4)),)
    f = forecast.forecast(need, date(2026, 2, 4), set(), ranges)
    assert (f.day_type, f.choice, f.normal_kwh) == ("alt", (), 5.0)
    # A weekend inside a range stays a weekend.
    f = forecast.forecast(
        need, date(2026, 3, 7), set(), (("alt", date(2026, 3, 1), date(2026, 3, 31)),)
    )
    assert f.day_type == "weekend"


def test_pick_keeps_a_key_only_when_it_beats_no_key():
    picks, rows = forecast.pick(weekday_need(30), set())
    assert picks["workday"] == ("weekday",)
    assert picks["off"] == ()  # all off days are 0: no key can do better
    tried = {(r["kind"], r["choice"]) for r in rows}
    assert ("workday", ()) in tried and ("workday", ("month",)) in tried
    assert sum(r["picked"] for r in rows) == 2
    # Every workday the same: nothing beats no key.
    flat = {d: 0.0 if d.weekday() >= 5 else 5.0 for d in weekday_need(30)}
    picks, rows = forecast.pick(flat, set())
    assert picks["workday"] == ()


def test_pick_tries_the_pair_of_the_two_best_keys(monkeypatch):
    # When no single key beats no key, the pair of the two best is tried.
    monkeypatch.setattr(forecast, "beats", lambda s, base: len(s["choice"]) == 2)
    picks, rows = forecast.pick(weekday_need(30), set())
    singles = sorted(
        (r for r in rows if r["kind"] == "workday" and len(r["choice"]) == 1),
        key=lambda r: r["normal_error_kwh"],
    )
    assert picks["workday"] == singles[0]["choice"] + singles[1]["choice"]


def test_dry_run_prints_every_tried_choice(monkeypatch, capsys, tmp_path):
    from types import SimpleNamespace

    from ev_journal import __main__ as cli

    r = Result(trips=[], journeys=[], outings=[], months=[])
    _picks, r.forecast_tries = forecast.pick(weekday_need(30), set())
    r.level_months = {"2026-11": forecast.level_rates([_night(15.4, 14.3, 8.0)])}
    monkeypatch.setattr(cli, "compute", lambda s: r)
    monkeypatch.setattr(cli, "away", lambda *a: "-")
    cli.dry_run(SimpleNamespace(data_dir=tmp_path, plug_check_at=None))
    out = capsys.readouterr().out
    assert "workday no key" in out and "weekday" in out and "month_part" in out
    assert out.count("<- picked") == 2
    assert "battery kW per level: low 0.92, mid 1.60, high 2.34" in out
    assert "2026-11  mid 1.79 (n = 1)" in out


def noisy_need(plant, seed: int = 1, days: int = 730) -> dict[date, float]:
    """Workdays 8 kWh, off days 2, plus noise, plus plant(day) kWh."""
    rnd = random.Random(seed)
    d0 = date(2025, 1, 6)
    need = {}
    for i in range(days):
        d = d0 + timedelta(days=i)
        x = (2.0 if d.weekday() >= 5 else 8.0) + rnd.gauss(0, 1.5) + plant(d)
        need[d] = max(x, 0.0)
    return need


def base_of(need):
    return backtest(need, set(), days=len(need))


@pytest.mark.parametrize(
    "plant, family",
    [
        (lambda d: 3.0 if d.month % 2 else 0.0, {"month_mod2", "month"}),
        (lambda d: 4.0 if d.day == 5 else 0.0, {"day_of_month"}),
        (lambda d: 4.0 if (d.day - 1) // 7 == 0 and d.weekday() == 1 else 0.0, {"nth_weekday"}),
    ],
)
def test_a_planted_rhythm_is_found(plant, family):
    keys, rows = forecast.select(base_of(noisy_need(plant)))
    assert keys and keys[0] in family
    assert rows[-1]["normal_error_kwh"] < rows[0]["normal_error_kwh"]


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_pure_noise_picks_no_key(seed):
    keys, rows = forecast.select(base_of(noisy_need(lambda d: 0.0, seed)))
    assert keys == () and len(rows) == 1


def test_effects_shrink_and_need_a_count():
    m = forecast.Effects(("weekday",))
    assert m.effect([3.0] * (forecast.MIN_COUNT - 1)) == 0.0
    n = forecast.MIN_COUNT
    assert m.effect([3.0] * n) == pytest.approx(3.0 * n / (n + forecast.SHRINK))


def test_a_day_uses_only_the_days_before_it():
    base = base_of(noisy_need(lambda d: 4.0 if d.day == 5 else 0.0))
    fs, _m = forecast.walk(base, ("day_of_month",))
    day = fs[400].day
    # From that day on, every 5th needs 6 kWh more: the forecasts up to
    # that day stay the same, the later ones learn it.
    later = [
        replace(f, real_kwh=f.real_kwh + 6.0) if f.day >= day and f.day.day == 5 else f
        for f in base
    ]
    fs2, _m = forecast.walk(later, ("day_of_month",))
    assert [f for f in fs if f.day <= day] == [f for f in fs2 if f.day <= day]
    assert fs[-1].day.day == 5 and fs[-1].effect_kwh < fs2[-1].effect_kwh


def result_of(need: dict[date, float]) -> Result:
    trips = [
        Trip(start=int(at(d, 8).timestamp() * 1000), end=int(at(d, 9).timestamp() * 1000), kwh=x)
        for d, x in need.items()
    ]
    return Result(trips=trips, journeys=[], outings=[], months=[])


def test_plan_uses_the_effects_only_when_they_win(monkeypatch, capsys, tmp_path):
    from types import SimpleNamespace

    from ev_journal import __main__ as cli

    fifth = noisy_need(lambda d: 4.0 if d.day == 5 else 0.0, days=760)  # to 2027-02-04
    now = int(at(date(2027, 2, 4), 20).timestamp() * 1000)  # evening before the 5th
    r = result_of(fifth)
    a = plan(r, UTC, now, 50.0, KPP, set())
    assert r.forecast_effects["keys"] == ("day_of_month",)
    [e] = a["effects"]
    assert (e["key"], e["value"]) == ("day_of_month", 5) and e["effect_kwh"] > 1.0
    assert any(f.effect_kwh for f in r.forecasts)
    r.trips = []  # dry-run's month table needs months; not part of this test
    monkeypatch.setattr(cli, "compute", lambda s: r)
    monkeypatch.setattr(cli, "away", lambda *a: "-")
    cli.dry_run(SimpleNamespace(data_dir=tmp_path, plug_check_at=None))
    out = capsys.readouterr().out
    assert "today's rule" in out and "day_of_month  " in out and "<- used" in out
    assert "day_of_month = 5 (workday): +" in out
    # Pure noise: today's rule stays, the same forecast as without the model.
    r = result_of(noisy_need(lambda d: 0.0, days=760))
    a = plan(r, UTC, now, 50.0, KPP, set())
    assert r.forecast_effects["keys"] == () and a["effects"] == []
    assert not any(f.effect_kwh for f in r.forecasts)


def test_the_evening_forecast_learns_today(monkeypatch):
    # In the evening, today is learned too: the forecast for tomorrow is the
    # one the next day's back-test gives for that day. Every third week
    # needs 3 kWh more; no key of #23 catches it.
    third = noisy_need(lambda d: 3.0 if (d.toordinal() - 1) // 7 % 3 == 0 else 0.0, days=760)
    need = {d: x for d, x in third.items() if d < date(2027, 1, 22)}  # to Thursday 21st
    seen = []
    real = forecast.shifted
    monkeypatch.setattr(forecast, "shifted", lambda f, e: seen.append(e) or real(f, e))
    plan(result_of(need), UTC, int(at(date(2027, 1, 20), 20).timestamp() * 1000), 50.0, KPP, set())
    evening = seen[-1]  # the forecast for Thursday 21st, made on Wednesday evening
    r = result_of(need)
    plan(r, UTC, int(at(date(2027, 1, 22), 20).timestamp() * 1000), 50.0, KPP, set())
    assert r.forecast_effects["keys"][0] == "week_mod3"
    [f] = [f for f in r.forecasts if f.day == date(2027, 1, 21)]
    assert f.effect_kwh != 0.0 and evening == f.effect_kwh


def driven(days: int = 28) -> Result:
    """result() with 25 km per trip: 5 kWh / 25 km = 0.2 kWh per km."""
    r = result(days, 5.0)
    for t in r.trips:
        t.km = 25.0
    return r


def ms(d: datetime) -> int:
    return int(d.timestamp() * 1000)


def test_advice_on_request_for_the_arrival_soc():
    r = driven()
    evening = at(date(2026, 2, 2), 20)
    plan(r, UTC, ms(evening), 60.0, KPP, set())
    assert r.advice_ctx["kwh_per_km"] == pytest.approx(0.2)
    # 10 km home × 1.3 × 0.2 kWh/km = 2.6 kWh = 8.7 %: 30 % now, 21.3 % at home.
    a = forecast.on_request(r.advice_ctx, 30.0, 10.0, evening)
    assert a["soc_arrival"] == 21.3 and a["soc_now"] == 30.0
    assert a["computed_at"] == evening.isoformat()
    # The bad day is 7 kWh = 23.3 % + 10 % reserve: 35 %. 13.7 % = 4.1 kWh, 4.5 h at low.
    assert (a["target"], a["level"]) == (35, "low")
    assert a["start"] == at(date(2026, 2, 3), 1, 30).isoformat()
    assert a["message"].startswith("При пристигане около 21 % на екрана. Утре:")
    assert "Сега" not in a["message"]
    # Without km_home the arrival SoC is the SoC now.
    assert forecast.on_request(r.advice_ctx, 30.0, None, evening)["soc_arrival"] == 30.0


def test_the_charge_starts_no_earlier_than_the_request():
    r = driven()
    plan(r, UTC, ms(at(date(2026, 2, 2), 20)), 60.0, KPP, set())
    late = at(date(2026, 2, 3), 1)  # back home after midnight: 5 h left in the zone
    a = forecast.on_request(r.advice_ctx, 10.0, 0.0, late)
    assert a["level"] == "mid" and a["start"] >= late.isoformat()


def test_a_second_return_home_gives_a_new_answer():
    r = driven()
    plan(r, UTC, ms(at(date(2026, 2, 2), 18)), 60.0, KPP, set())
    first = forecast.on_request(r.advice_ctx, 40.0, 5.0, at(date(2026, 2, 2), 18))
    # He goes out again: a 12 kWh, 40 km trip today. The next recompute counts it.
    t0 = ms(at(date(2026, 2, 2), 19))
    r.trips.append(Trip(start=t0, end=t0 + 3_600_000, kwh=12.0, km=40.0))
    later = at(date(2026, 2, 2), 21, 30)
    plan(r, UTC, ms(later), 25.0, KPP, set())
    second = forecast.on_request(r.advice_ctx, 25.0, 5.0, later)
    kpk = (28 * 5.0 + 12.0) / (28 * 25.0 + 40.0)
    assert second["soc_arrival"] == round(25.0 - 5.0 * 1.3 * kpk / KPP, 1)
    assert first["level"] is None  # 35.7 % at home is enough
    assert (second["level"], second["start"]) == ("low", at(date(2026, 2, 3), 1, 15).isoformat())
    assert second["computed_at"] == later.isoformat() != first["computed_at"]


def test_api_on_request(client, advice, monkeypatch):
    clock(monkeypatch, 2026, 2, 2, 20)
    assert client.get("/advice?soc=30&km_home=10").status_code == 404
    r = driven()
    advice["value"] = plan(r, UTC, ms(at(date(2026, 2, 2), 20)), 60.0, KPP, set())
    advice["ctx"] = r.advice_ctx
    plain = client.get("/advice").json()  # without parameters: as before
    assert plain["message"] == advice["value"]["message"] and plain["soc_now"] == 60.0
    assert plain["soc_arrival"] is None and plain["computed_at"] is None
    got = client.get("/advice?soc=30&km_home=10")  # checked against docs/openapi.json
    assert got.status_code == 200
    assert got.json()["soc_arrival"] == 21.3 and got.json()["computed_at"]
    assert client.get("/advice?soc=101").status_code == 422
    assert client.get("/advice?km_home=-1").status_code == 422
    assert client.get("/advice?km_home=0").json()["soc_arrival"] == 60.0


@pytest.mark.parametrize("query", ["", "?soc=35", "?km_home=0"])
@pytest.mark.parametrize(
    ("run", "now", "status"),
    [
        ((2027, 1, 31, 11, 50), (2027, 1, 31, 11, 59), 200),
        ((2027, 1, 31, 11, 50), (2027, 1, 31, 12, 0), 404),  # until the next run
        ((2027, 1, 31, 11, 50), (2027, 1, 31, 20, 0), 404),  # the runs fail
        ((2027, 1, 31, 23, 50), (2027, 2, 1, 0, 10), 200),  # just after midnight
        ((2027, 1, 31, 23, 50), (2027, 2, 2, 0, 10), 404),
    ],
)
def test_advice_for_a_past_morning_is_not_served(
    client, advice, monkeypatch, run, now, status, query
):
    trips = []
    for i in range(60, 0, -1):
        d = date(2027, 1, 31) - timedelta(days=i)
        kwh = 14.0 if d.weekday() < 5 else 2.0
        t = ms(at(d, 8))
        trips.append(Trip(start=t, end=t + 3_600_000, kwh=kwh, km=50.0))
    r = Result(trips, [], [], [])
    made = ms(datetime(*run, tzinfo=UTC))
    advice["value"] = plan(r, UTC, made, 40.0, 0.305, set(), "07:30")
    advice["ctx"] = r.advice_ctx
    clock(monkeypatch, *now)
    got = client.get("/advice" + query)
    assert got.status_code == status, got.text


def test_an_advice_from_hours_ago_is_not_served_as_new(client, advice, monkeypatch):
    """The last good run is at 12:10 with 80 %; then the runs fail (#128)."""
    r = driven()
    made = at(date(2026, 2, 2), 12, 10)
    advice["value"] = plan(r, UTC, ms(made), 80.0, KPP, set())
    advice["ctx"] = r.advice_ctx
    assert advice["value"]["made_at"] == made.isoformat()
    for query in ("", "?km_home=5"):  # both use the SoC of the run
        for hhmm, status in (((13, 10), 200), ((13, 11), 404), ((20, 0), 404)):
            clock(monkeypatch, 2026, 2, 2, *hhmm)
            assert client.get("/advice" + query).status_code == status
    # With the SoC from the car only the forecast is old: served, with its time.
    got = client.get("/advice?soc=30&km_home=5").json()
    assert got["made_at"] == made.isoformat() != got["computed_at"]


def test_the_mqtt_summary_tells_when_the_advice_was_made():
    r = driven()
    made = at(date(2026, 2, 2), 12, 10)
    r.advice = plan(r, UTC, ms(made), 80.0, KPP, set())
    out = outputs.summary(r, ms(made), UTC)
    assert datetime.fromisoformat(out["advice"]["made_at"]) == made


def test_the_advice_day_changes_at_noon_local_time(data_dir, monkeypatch):
    tz = ZoneInfo("Etc/GMT-2")  # 2 h ahead of UTC
    r = driven()
    a = plan(r, tz, ms(at(date(2026, 2, 2), 9)), 60.0, KPP, set())
    app = api.create_app(
        places.store_path(data_dir),
        TOKEN,
        tz,
        lambda: [],
        lambda: [],
        lambda: a,
        lambda: r.advice_ctx,
    )
    c = CheckedClient(app)
    c.headers["Authorization"] = f"Bearer {TOKEN}"
    for minute, status in ((59, 200), (60, 404)):  # 11:59 and 12:00 local
        clock(monkeypatch, 2026, 2, 2, 9 + minute // 60, minute % 60)
        assert c.get("/advice").status_code == status
        assert c.get("/advice?soc=30").status_code == status


def _night(meter_kwh, battery_kwh, hours):
    return HomeCharge(0, meter_kwh, battery_kwh, 30, 30 + battery_kwh / 0.31, "", hours)


def test_levels_are_learned_from_home_charges():
    # Two whole 8 h nights at mid: 14.3 kWh into the battery = 1.79 kW (#36).
    hc = [_night(15.4, 14.3, 8.0), _night(15.5, 14.3, 8.0), _night(9.8, 7.4, 8.0)]
    lv = dict((name, kw) for name, _m, kw in forecast.levels(hc))
    assert lv["mid"] == pytest.approx(1.79, abs=0.01)
    # One charge is not enough: low and high are scaled from mid by meter kW (#60).
    assert lv["low"] == pytest.approx(1.22 * 1.79 / 1.93, abs=0.01)
    assert lv["high"] == pytest.approx(2.64 * 1.79 / 1.93, abs=0.01)
    # Short charges teach nothing.
    assert forecast.levels([_night(1.9, 1.5, 0.5)] * 3) == forecast.LEVELS


# Made-up charges like those of #60: 3 short top-ups at high, 7 long nights at mid.
SHORT_HIGH = [_night(4.28, 3.40, 1.63), _night(3.41, 2.10, 1.32), _night(3.47, 2.60, 1.33)]
LONG_MID = [_night(1.93 * h, 1.721 * h, h) for h in (6.0, 6.5, 7.0, 7.5, 8.0, 9.0, 9.5)]


def test_short_charges_do_not_teach_high():
    lv = dict((name, kw) for name, _m, kw in forecast.levels(SHORT_HIGH + LONG_MID))
    assert lv["mid"] == pytest.approx(1.721, abs=0.001)
    # Not 1.95 from the top-ups: 2.64 × 1.721 / 1.93 (the mid ratio).
    assert lv["high"] == pytest.approx(2.35, abs=0.05)


def test_long_charges_keep_low_and_mid():
    low = [_night(1.22 * h, 0.967 * h, h) for h in (3.0, 5.0, 7.0, 8.0)]
    lv = dict((name, kw) for name, _m, kw in forecast.levels(low + LONG_MID + SHORT_HIGH))
    assert lv["low"] == pytest.approx(0.967, abs=0.001)
    assert lv["mid"] == pytest.approx(1.721, abs=0.001)


def test_the_night_of_2026_11_16():
    # 38.5 % → 85 % BMS, 0.306 kWh per %: 46.5 % = 14.2 kWh, 6.05 h at high 2.35 kW.
    lv = forecast.levels(SHORT_HIGH + LONG_MID)
    zone = night_zone(date(2026, 11, 16), UTC)
    dep = at(date(2026, 11, 17), 6, 50)  # after the zone: the charge ends at 06:00
    a = advise(38.5, 74 * 0.306, 0.306, zone, dep, 10, step_min=10, levels=lv)
    assert (a.target, a.level) == (85, "high")
    assert a.end == at(date(2026, 11, 17), 6)
    assert abs(a.start - at(date(2026, 11, 16), 23, 50)) <= timedelta(minutes=10)


def test_the_night_of_2026_11_08():
    # Mid, 38.5 % → 80 %, 0.31 kWh per %: 41.5 % = 12.9 kWh, 7.2 h at 1.79 kW.
    # The timer must run 7 h 15 min (22:00–05:15 or 22:45–06:00), not 8 h.
    lv = forecast.levels([_night(15.4, 14.3, 8.0)] * 2)
    zone = night_zone(date(2026, 11, 8), UTC)
    a = advise(38.5, 70 * 0.31, 0.31, zone, None, 10, levels=lv)
    assert (a.target, a.level) == (80, "mid")
    assert a.end - a.start == timedelta(hours=7, minutes=15)
    assert a.end == at(date(2026, 11, 9), 6)
    mid_kw = dict((n, kw) for n, _m, kw in lv)["mid"]
    assert 38.5 + 7.25 * mid_kw / 0.31 >= 80


def test_the_message_gives_the_car_screen_percent():
    # BMS 38.5 % was 39.5 % on the screen, and 84.5 % was 88.5 % (#36).
    assert forecast.on_screen(38.5) == pytest.approx(39.5, abs=0.05)
    assert forecast.on_screen(84.5) == pytest.approx(88.5, abs=0.05)
    zone = night_zone(date(2026, 11, 8), UTC)
    a = advise(38.5, 70 * 0.31, 0.31, zone, None, 10)
    f = forecast.Forecast(date(2026, 11, 9), "workday", 10.0, 21.7)
    assert "Сега 40 % на екрана. Нужни 84 % на екрана при тръгване." in message(f, 38.5, a, False)


def test_the_screen_map_is_learned_from_pairs():
    pairs = [(x, 2 + 1.05 * x) for x in range(20, 90, 2)]
    a, b = forecast.display_map(pairs)
    assert (a, b) == (pytest.approx(2), pytest.approx(1.05))
    assert forecast.display_map(pairs[:5]) == forecast.DISPLAY
    assert forecast.display_map([(50 + i % 3, 52 + i % 2) for i in range(30)]) == forecast.DISPLAY


def test_after_the_night_zone_there_is_no_window():
    # #41: asked at 06:47, after the zone ended at 06:00.
    now = at(date(2026, 1, 13), 6, 47)
    a = advise(20, 6.0, KPP, WINTER, at(date(2026, 1, 13), 6, 50), 10, now)
    assert (a.level, a.start, a.end, a.capped) == (None, None, None, True)
    f = forecast.Forecast(date(2026, 1, 13), "workday", 4.0, 6.0)
    assert message(f, 20, a, False) == (
        "Утре: около 4 kWh (лош ден 6). Сега 20 % на екрана."
        " Не остава време за зареждане в нощната зона."
    )


def test_soc_at_or_above_the_target_has_no_window():
    # #41: 78 % with 3 min left (less than 1 %) must not give a window.
    now = at(date(2026, 1, 13), 5, 57)
    a = advise(78, 27.0, KPP, WINTER, None, 10, now)
    assert (a.level, a.start, a.end) == (None, None, None)
    target = advise(0, 6.0, KPP, WINTER, None, 10).target
    for soc in (target, target + 1.5, 99):
        a = advise(soc, 6.0, KPP, WINTER, None, 10)
        assert a.level is None and (a.start, a.end) == (None, None)


def test_start_is_never_after_end():
    rnd = random.Random(41)
    for _ in range(3000):
        zone = WINTER if rnd.random() < 0.5 else SUMMER
        z0 = zone[0]
        now = z0 + timedelta(minutes=rnd.uniform(-120, 11 * 60)) if rnd.random() < 0.8 else None
        dep = z0 + timedelta(minutes=rnd.uniform(-60, 12 * 60)) if rnd.random() < 0.7 else None
        soc = rnd.uniform(0, 100)
        a = advise(soc, rnd.uniform(0, 40), KPP, zone, dep, rnd.uniform(0, 20), now)
        if a.start is not None and a.end is not None:
            assert a.start <= a.end
            assert a.level is not None
            if now is not None:
                assert a.start >= now
        else:
            assert (a.level, a.start, a.end) == (None, None, None)


# A charge that already runs (#61): made-up numbers in the shape of a real night.
RUN_LEVELS = [("low", 1.22, 0.92), ("mid", 1.93, 1.72), ("high", 2.64, 2.34)]
RUN_ZONE = night_zone(date(2026, 11, 16), UTC)  # 22:00–06:00
RUN_SINCE = at(date(2026, 11, 16), 21, 25)
RUN_DEP = at(date(2026, 11, 17), 6, 50)


def run_advice(soc, kw=1.95, bad_kwh=22.0):
    # 22.0 kWh / 0.306 + 10 % reserve = 81.9 → target 85 %.
    return advise(
        soc, bad_kwh, 0.306, RUN_ZONE, RUN_DEP, 10, RUN_SINCE, levels=RUN_LEVELS,
        running=(kw, RUN_SINCE),
    )  # fmt: skip


def test_a_running_charge_says_its_level_and_reach():
    a = run_advice(38.5)
    assert (a.target, a.charging_now, a.now_level, a.now_since) == (85, True, "mid", RUN_SINCE)
    assert a.reach_zone_end == pytest.approx(87.0, abs=0.5)
    assert a.reach_departure == pytest.approx(91.5, abs=0.5)
    assert a.day_tariff and a.change_to is None
    f = forecast.Forecast(date(2026, 11, 17), "workday", 15.0, 22.0)
    msg = message(f, 38.5, a, False)
    assert "Зарежда сега на средно от 21:25." in msg
    assert "около 91 % на екрана в 06:00, 96 % на екрана в 06:50 (нужни 89 %)." in msg
    assert "дневна тарифа" in msg
    assert "Задай" not in msg
    j = forecast.running_json(a)
    assert (j["charging_now"], j["now_level"]) == (True, "mid")
    assert j["now_since"] == RUN_SINCE.isoformat()
    assert j["reach_departure"] == pytest.approx(91.5, abs=0.5)


def test_a_running_charge_that_does_not_reach_says_the_level_to_set():
    a = run_advice(20.0, kw=1.25)  # low: 20 + 9.4 h × 0.92 / 0.306 = 48 %
    assert (a.now_level, a.change_to) == ("low", "high")  # mid reaches 73 %, high 92 %
    f = forecast.Forecast(date(2026, 11, 17), "workday", 15.0, 22.0)
    assert "Не стига: смени на високо." in message(f, 20.0, a, False)


def test_no_running_charge_keeps_the_message():
    a = advise(20, 6.0, KPP, WINTER, None, 10)
    assert not a.charging_now
    assert forecast.running_json(a) == {
        "charging_now": False,
        "now_level": None,
        "now_since": None,
        "reach_zone_end": None,
        "reach_departure": None,
    }
    f = forecast.Forecast(date(2026, 1, 13), "workday", 4.0, 6.0)
    assert message(f, 20, a, False) == (
        "Утре: около 4 kWh (лош ден 6). Сега 20 % на екрана."
        " Нужни 30 % на екрана при тръгване."
        " Задай: ниско, 02:30–06:00."
    )


def test_a_running_charge_after_departure_gives_no_reach():
    late = at(date(2026, 11, 17), 7, 10)
    a = advise(
        90, 22.0, 0.306, RUN_ZONE, RUN_DEP, 10, late, levels=RUN_LEVELS,
        running=(1.95, RUN_SINCE),
    )  # fmt: skip
    assert a.charging_now and a.reach_zone_end is None and a.reach_departure is None
    f = forecast.Forecast(date(2026, 11, 17), "workday", 15.0, 22.0)
    assert message(f, 90, a, False).endswith("Зарежда сега на средно от 21:25.")


def test_a_cold_night_charges_slower():
    # #36: low and mid are about 6 % slower below 5 °C than above 15 °C.
    lv = [("mid", 1.93, 1.72)]
    cold, warm = forecast.at_temp(lv, 0.0, 12.0), forecast.at_temp(lv, 20.0, 12.0)
    assert cold[0][2] == pytest.approx(1.72 * (1 - 0.036))
    assert warm[0][2] / cold[0][2] == pytest.approx(1.06 / 1.0, abs=0.01)
    assert forecast.at_temp(lv, None, 12.0) == lv
    assert forecast.at_temp(lv, -40.0, 12.0) == forecast.at_temp(lv, -15.0, 12.0)


def test_the_plan_uses_the_night_temperature():
    r = result(28, 5.0)
    now = int(at(date(2026, 2, 2), 20).timestamp() * 1000)
    zones = []

    def night(t):
        def get(zone):
            zones.append(zone)
            return t

        return get

    warm = plan(r, UTC, now, 20.0, KPP, set(), departure="06:00", night_temp=night(20.0))
    cold = plan(r, UTC, now, 20.0, KPP, set(), departure="06:00", night_temp=night(-5.0))
    assert zones[0] == night_zone(date(2026, 2, 2), UTC)
    assert (warm["night_temp_c"], cold["night_temp_c"]) == (20.0, -5.0)
    assert warm["target"] == cold["target"] and warm["level"] == cold["level"]
    assert cold["start"] < warm["start"] and cold["end"] == warm["end"]
    none = plan(r, UTC, now, 20.0, KPP, set(), departure="06:00")
    assert none["night_temp_c"] is None


def test_the_reference_temperature_of_the_levels():
    hc = [HomeCharge(0, 9, 8, 30, 50, "", 8, t) for t in (2.0, 10.0, 18.0)]
    assert forecast.ref_temp(hc + [_night(15.4, 14.3, 8.0)]) == 10.0
    short = HomeCharge(0, 2, 2, 30, 36, "", 1, -20.0)  # a top-up teaches no level
    assert forecast.ref_temp(hc + [short]) == 10.0
    assert forecast.ref_temp([_night(15.4, 14.3, 8.0)]) == forecast.REF_C
