"""Planned trips in the forecast (#19). Made-up places and trips."""

from datetime import date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from test_forecast import KPP, UTC, at, driven, ms

from ev_journal import __main__ as cli
from ev_journal import forecast, places, plans
from ev_journal.forecast import plan

HOME = {"name": "Test Home", "lat": 0.0, "lon": 0.0, "kind": "home"}
FAR = {"name": "Test Far", "lat": 0.0, "lon": 0.5}
UP = {"name": "Test Up", "lat": 0.5, "lon": 0.5}
STEP_KM = 6371 * 3.141592653589793 / 180 / 2  # half a degree
NIGHT = at(date(2026, 2, 2), 20)  # the evening before Tuesday 3rd
TUESDAY = date(2026, 2, 3)


def today() -> date:
    return datetime.now(UTC).date()


def make(client, path, body) -> str:
    return client.post(path, json=body).json()["id"]


def advice_at(now=NIGHT, planned=None, soc=40.0):
    return plan(driven(), UTC, ms(now), soc, KPP, set(), planned=planned)


def test_a_plan_adds_its_energy_to_both_days():
    base, a = advice_at(), advice_at(planned={TUESDAY: [50.0]})
    assert (base["plans"], base["plan_kwh"]) == (0, 0.0)
    assert (a["plans"], a["plan_kwh"]) == (1, 10.0)  # 50 km × 0.2 kWh per km
    assert a["normal_kwh"] == pytest.approx(base["normal_kwh"] + 10)
    assert a["bad_kwh"] == pytest.approx(base["bad_kwh"] + 10)
    assert base["level"] is None and a["level"] is not None
    assert "Включени са 10 kWh за планирано пътуване." in a["message"]
    assert "планиран" not in base["message"]


def test_two_plans_for_a_day_add_up():
    a = advice_at(planned={TUESDAY: [50.0, 25.0]})
    assert (a["plans"], a["plan_kwh"]) == (2, 15.0)
    assert "Включени са 15 kWh за 2 планирани пътувания." in a["message"]


@pytest.mark.parametrize("soc", [40.0, 100.0])
def test_a_plan_over_a_full_battery_says_so(soc):
    """0.3 kWh per %: a full battery has 30 kWh."""
    text = "ще трябва зареждане по пътя"
    assert text in advice_at(planned={TUESDAY: [150.0]}, soc=soc)["message"]
    assert text not in advice_at(planned={TUESDAY: [100.0]}, soc=soc)["message"]


@pytest.mark.parametrize("days", [-1, 1, 7])
def test_only_the_next_morning_counts(days):
    """A plan that is over never counts again; a later one waits."""
    assert advice_at(planned={TUESDAY + timedelta(days=days): [50.0]}) == advice_at()


def test_a_plan_counts_until_noon_of_its_day():
    planned = {TUESDAY: [50.0]}
    assert advice_at(at(TUESDAY, 1), planned)["plans"] == 1
    a = advice_at(at(TUESDAY, 13), planned)
    assert a["day"] == "2026-02-04" and a["plans"] == 0


def test_the_back_test_has_no_plans():
    r, base = driven(), driven()
    plan(r, UTC, ms(NIGHT), 40.0, KPP, set(), planned={TUESDAY: [50.0]})
    plan(base, UTC, ms(NIGHT), 40.0, KPP, set())
    assert r.forecasts == base.forecasts


def test_the_advice_on_request_keeps_the_plan():
    r = driven()
    plan(r, UTC, ms(NIGHT), 40.0, KPP, set(), planned={TUESDAY: [50.0]})
    a = forecast.on_request(r.advice_ctx, 30.0, None, NIGHT)
    assert a["plans"] == 1 and "планирано пътуване" in a["message"]


def test_api_set_list_and_remove(client):
    make(client, "/places", HOME)
    far, up = make(client, "/places", FAR), make(client, "/places", UP)
    route = make(client, "/routes", {"name": "Test Route", "place_ids": [far, up]})
    d1, d2 = (today() + timedelta(days=n) for n in (1, 2))
    late = client.post("/plans", json={"day": d2.isoformat(), "place_id": far})
    assert late.status_code == 201
    assert late.json()["km"] == pytest.approx(2 * STEP_KM * 1.3, abs=0.1)
    w = client.post("/plans", json={"day": d1.isoformat(), "route_id": route}).json()
    # Home, half a degree east, half a degree north, and straight back.
    assert w["km"] == pytest.approx((2 + 2**0.5) * STEP_KM * 1.3, abs=0.1)
    assert client.get("/plans").json() == [w, late.json()]
    assert client.delete(f"/plans/{w['id']}").status_code == 204
    assert client.get("/plans").json() == [late.json()]
    assert client.delete(f"/plans/{w['id']}").status_code == 404


def test_api_a_repeat_is_the_same_plan(client):
    make(client, "/places", HOME)
    body = {"day": today().isoformat(), "place_id": make(client, "/places", FAR)}
    first, again = client.post("/plans", json=body), client.post("/plans", json=body)
    assert (first.status_code, again.status_code) == (201, 200)
    assert client.get("/plans").json() == [first.json()] == [again.json()]


def test_api_refuses_a_bad_plan(client):
    far = make(client, "/places", FAR)
    day = today().isoformat()
    over = (today() - timedelta(days=1)).isoformat()
    for body in (
        {"day": over, "place_id": far},
        {"day": day},
        {"day": day, "place_id": far, "route_id": "x"},
        {"day": day, "place_id": "nope"},
        {"day": day, "route_id": far},
        {"place_id": far},
    ):
        assert client.post("/plans", json=body).status_code == 422, body
    assert client.get("/plans").json() == []


def test_a_plan_without_its_place_or_home_does_not_count(client, data_dir):
    far = make(client, "/places", FAR)
    p = client.post("/plans", json={"day": today().isoformat(), "place_id": far}).json()
    assert p["km"] is None  # no home place yet
    make(client, "/places", HOME)
    assert client.get("/plans").json()[0]["km"] > 0
    client.delete(f"/places/{far}")
    assert client.get("/plans").json()[0]["km"] is None
    db = places.open_store(data_dir)
    assert plans.km_by_day(db, today()) == {}
    db.close()


@pytest.mark.parametrize("zone", ["UTC", "Pacific/Kiritimati", "Pacific/Pago_Pago"])
def test_a_plan_set_in_the_api_reaches_the_advice(client, data_dir, monkeypatch, zone):
    """From the store through __main__.advice, with the local day of the zone."""
    make(client, "/places", HOME)
    far = make(client, "/places", FAR)
    tz = ZoneInfo(zone)
    day = forecast.advice_day(datetime.now(tz))
    db = places.open_store(data_dir)
    for i, d in enumerate((day - timedelta(days=1), day, day + timedelta(days=1))):
        db.execute("INSERT INTO plans VALUES (?, ?, NULL, ?, 0)", (str(i), d.isoformat(), far))
    db.commit()
    db.close()
    r = driven(28)
    shift = ms(at(day, 0)) - ms(at(date(2026, 2, 2), 0))
    for t in r.trips:
        t.start, t.end = t.start + shift, t.end + shift
    monkeypatch.setattr(cli.source, "last_soc", lambda *a: 40.0)
    monkeypatch.setattr(cli.source, "soc_pairs", lambda *a: [])
    s = SimpleNamespace(
        tz=zone,
        data_dir=data_dir,
        holidays_country=None,
        days_off=(),
        departure=None,
        reserve_pct=10.0,
        preheat=False,
        departures={},
        day_ranges=(),
        timer_step_min=15,
    )
    cli.advice(s, None, r)
    assert r.advice["day"] == day.isoformat()
    assert r.advice["plans"] == 1
    assert r.advice["plan_kwh"] == pytest.approx(2 * STEP_KM * 1.3 * 0.2, abs=0.1)


def test_an_old_store_gets_the_table(data_dir):
    db = places.open_store(data_dir)
    db.execute("DROP TABLE plans")
    db.commit()
    db.close()
    db = places.open_store(data_dir)
    assert plans.km_by_day(db, today()) == {}
    db.close()
