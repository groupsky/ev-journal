"""Battery capacity estimate per month, made-up charges (#100)."""

from datetime import date
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from conftest import TOKEN, CheckedClient

from ev_journal import __main__ as m
from ev_journal import homecharge, places, source
from ev_journal.api import create_app
from ev_journal.homecharge import HomeCharge, capacity
from ev_journal.journeys import Charge, build

UTC = ZoneInfo("UTC")
TODAY = date(2026, 3, 15)


def charge(month: str, kwh_per_pct: float, dsoc: float = 40.0) -> HomeCharge:
    return HomeCharge(0, 1.0, dsoc * kwh_per_pct, 30.0, 30.0 + dsoc, month)


def test_capacity_per_month():
    hc = [charge("2025-12", k) for k in (0.29, 0.30, 0.34)]
    hc += [charge("2026-02", 0.30)] * 2  # too few
    hc += [charge("2026-02", 0.10, dsoc=19.5)] * 5  # the step in % is too small
    hc += [charge("2026-03", 0.28)] * 4
    assert capacity(hc, TODAY, 24) == [
        {"month": "2025-12", "capacity_kwh": 30.0, "count": 3},
        {"month": "2026-01", "capacity_kwh": None, "count": 0},
        {"month": "2026-02", "capacity_kwh": None, "count": 2},
        {"month": "2026-03", "capacity_kwh": 28.0, "count": 4},
    ]
    assert [r["month"] for r in capacity(hc, TODAY, 2)] == ["2026-02", "2026-03"]
    assert capacity([], TODAY, 24) == []
    assert capacity([charge("2026-02", 0.3, dsoc=5.0)], TODAY, 24) == []


def test_same_number_as_the_drift_table():
    hc = [charge("2026-03", k) for k in (0.28, 0.31, 0.32)]
    (row,) = capacity(hc, TODAY, 1)
    assert row["capacity_kwh"] / 100 == homecharge.drift(hc, 3, 0.5)["2026-03"].kwh_per_pct


def test_the_recompute_keeps_the_live_home_charges(monkeypatch):
    t0 = 1_768_000_000_000
    cs = [
        Charge(t0, t0 + 3_600_000, 6.0, soc_start=30.0, soc_end=50.0),
        Charge(t0 + 86_400_000, t0 + 90_000_000, 6.0, soc_start=30.0, soc_end=50.0),  # away
    ]
    minutes = [(t0 + i * 60_000, 1200.0, 100 + i * 0.02) for i in range(60)]
    monkeypatch.setattr(source, "meter_minutes", lambda _db, _a, _b: minutes)
    s = SimpleNamespace(tz="UTC", drift_pct=3.0, drift_kwh=0.5)
    r = build([], cs, [], [], UTC)
    m.home_charge_model(s, None, r, {t0}, t0)
    assert [(c.start, c.battery_kwh, c.dsoc) for c in r.live_charges] == [(t0, 6.0, 20.0)]


def test_api_with_the_car_token(tmp_path):
    places.open_store(tmp_path).close()
    hc = [HomeCharge(0, 1.0, 12.0, 30.0, 70.0, date.today().strftime("%Y-%m"))] * 3
    app = create_app(
        places.store_path(tmp_path), "full", UTC, car_token=TOKEN, home_charges=lambda: hc
    )
    c = CheckedClient(app)
    c.headers["Authorization"] = f"Bearer {TOKEN}"
    (row,) = c.get("/health/capacity").json()
    assert row["capacity_kwh"] == 30.0 and row["count"] == 3
    assert c.get("/health/capacity", params={"months": 0}).status_code == 422
