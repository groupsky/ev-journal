"""The cabin heater estimate, with made-up frames (#48)."""

from zoneinfo import ZoneInfo

import pytest

from ev_journal import cabinheat, outputs
from ev_journal.heating import compare, journey_rows
from ev_journal.journeys import Journey, Month, Result, Trip
from ev_journal.settings import Settings

UTC = ZoneInfo("UTC")
SEC, MIN, HOUR, DAY = 1000, 60_000, 3_600_000, 86_400_000
T0 = 1_768_003_200_000  # 2026-01-10 00:00 UTC
D = 8.0


def reads(t, minutes, outside, delta, step=30 * SEC):
    return [(x, outside, delta) for x in range(t, t + minutes * MIN + 1, step)]


def still(t, minutes, kw):
    return [(x, kw) for x in range(t, t + minutes * MIN, cabinheat.STILL_MS)]


def test_on_time_counts_only_reads_at_most_90_s_apart():
    air = [
        (T0, 2.0, 20.0),  # on for 90 s
        (T0 + 90 * SEC, 2.0, 20.0),  # 91 s to the next: not counted
        (T0 + 181 * SEC, 2.0, 8.0),  # just on, 30 s
        (T0 + 211 * SEC, 2.0, 7.9),  # off, 30 s
        (T0 + 241 * SEC, -1.0, 30.0),  # on in another band, 30 s
        (T0 + 271 * SEC, -1.0, 30.0),
    ]
    got = cabinheat.on_time(air, T0, T0 + HOUR, D)
    assert got.covered_ms == 180 * SEC
    assert got.on_ms == {0: 120 * SEC, -5: 30 * SEC}
    # Only the part inside the trip.
    got = cabinheat.on_time(air, T0 + 60 * SEC, T0 + 191 * SEC, D)
    assert got.covered_ms == 40 * SEC and got.on_ms == {0: 40 * SEC}
    assert cabinheat.on_time([], T0, T0 + HOUR, D).covered_ms == 0


def learned():
    """Heater on at -3 °C (5 kW) and 7 °C (3 kW), off at 18 °C (0.5 kW)."""
    air = reads(T0, 10, -3.0, 25.0)
    air += reads(T0 + HOUR, 10, 7.0, 15.0)
    air += reads(T0 + 2 * HOUR, 10, 18.0, 1.0)
    power = still(T0, 10, 5.0) + still(T0 + HOUR, 10, 3.0) + still(T0 + 2 * HOUR, 10, 0.5)
    return air, power


def test_heater_kw_per_band_from_standstill():
    air, power = learned()
    assert cabinheat.heater_kw(air, power, D) == {-5: 4.5, 5: 2.5}
    # The A/C on a hot day does not join the off side.
    hot = reads(T0 + 3 * HOUR, 60, 30.0, -10.0)
    more = still(T0 + 3 * HOUR, 60, 2.0)
    assert cabinheat.heater_kw(air + hot, power + more, D) == {-5: 4.5, 5: 2.5}
    # In the cold, a heater that has just started is not "off".
    start = reads(T0 + 3 * HOUR, 60, -3.0, 0.0)
    more = still(T0 + 3 * HOUR, 60, 5.0)
    assert cabinheat.heater_kw(air + start, power + more, D) == {-5: 4.5, 5: 2.5}
    # Reads every 5 min do not tell that the heater was on in between.
    rare = reads(T0, 60, 2.0, 25.0, 5 * MIN)
    assert cabinheat.heater_kw(rare + air[21:], still(T0, 60, 5.0) + power, D).keys() == {5}
    # A mean that goes over the next read does not count.
    assert cabinheat.heater_kw(air, [(t + 1, kw) for t, kw in power], D) == {}
    # Under 10 min on one side: no kW. The power counts only near a read.
    assert cabinheat.heater_kw(air, power[1:], D) == {5: 2.5}
    assert cabinheat.heater_kw(air, power[:-1], D) == {}
    assert cabinheat.heater_kw(air[21:], power, D) == {5: 2.5}


def journey(t, minutes=20, price=0.2):
    return Journey(trips=[Trip(t, t + minutes * MIN, kwh=4.0, price_eur_per_kwh=price)], stops=[])


def test_estimate_ok_rough_and_none():
    kws = {-5: 4.5, 5: 3.0}
    j = journey(T0)
    cabinheat.estimate(j, reads(T0, 20, 7.0, 20.0), kws, D)
    assert (j.heat_min, j.heat_quality) == (20.0, "ok")
    assert j.heat_kwh_est == pytest.approx(1.0) and j.heat_eur_est == pytest.approx(0.2)
    # 2 °C has no kW of its own. Both neighbours are as near: the colder one.
    j = journey(T0)
    cabinheat.estimate(j, reads(T0, 20, 2.0, 20.0), kws, D)
    assert j.heat_quality == "rough" and j.heat_kwh_est == pytest.approx(1.5)
    # The heater off: 0, not unknown.
    j = journey(T0)
    cabinheat.estimate(j, reads(T0, 20, 7.0, 1.0), kws, D)
    assert (j.heat_min, j.heat_kwh_est, j.heat_eur_est, j.heat_quality) == (0, 0, 0, "ok")
    # Reads every 5 min, or in only half of the trip: too few.
    for air in (reads(T0, 20, 7.0, 20.0, 5 * MIN), reads(T0, 10, 7.0, 20.0)):
        j = journey(T0)
        cabinheat.estimate(j, air, kws, D)
        assert (j.heat_min, j.heat_kwh_est, j.heat_quality) == (None, None, "none")
    # No band has a kW yet.
    j = journey(T0)
    cabinheat.estimate(j, reads(T0, 20, 7.0, 20.0), {}, D)
    assert (j.heat_min, j.heat_kwh_est, j.heat_quality) == (20.0, None, "none")
    # No price: the kWh stay.
    j = journey(T0, price=None)
    cabinheat.estimate(j, reads(T0, 20, 7.0, 20.0), kws, D)
    assert j.heat_kwh_est == pytest.approx(1.0) and j.heat_eur_est is None


def test_summarize_keeps_good_reads_and_standstill():
    def air(t, vent=30.0, cabin=10.0, outside=2.0):
        return {"time": t, "vent_driver_c": vent, "cabin_c": cabin, "outdoor_c": outside}

    def power(t, v=0.0, ign=1, kw=3.5):
        return {"time": t, "speed_kph": v, "ignition": ign, "hv_kw": kw}

    got = cabinheat.summarize(
        [air(T0 + DAY), air(T0), air(T0 + 1, vent=None), air(T0 + 2, cabin=-40.0)],
        [power(T0), power(T0 + 1, v=1.6), power(T0 + 2, ign=0), power(T0 + 3, kw=None)],
        UTC,
    )
    assert got == {
        "2026-01-10": {"air": [[T0, 2.0, 20.0]], "still": [[T0, 3.5]]},
        "2026-01-11": {"air": [[T0 + DAY, 2.0, 20.0]], "still": []},
    }


def test_apply_fills_journeys_months_and_outputs():
    air, power = learned()
    t = T0 + 10 * HOUR
    j, bare, old = journey(t), journey(t + HOUR), journey(T0 - 100 * DAY)
    old.trips[0].source = "ovms"
    for x in (j, bare, old):
        x.label = "commute"
    m = Month(start=T0 - 9 * DAY, key="2026-01")
    r = Result(trips=[], journeys=[old, j, bare], outings=[], months=[m])
    days = {"2026-01-10": {"air": air + reads(t, 20, 7.0, 20.0), "still": power}}
    cabinheat.apply(r, days, D, UTC)
    assert r.heater_kw == {-5: 4.5, 5: 2.5}
    kwh = 2.5 / 3
    assert j.heat_kwh_est == pytest.approx(kwh) and m.heat_kwh_est == pytest.approx(kwh)
    assert m.heat_eur_est == pytest.approx(kwh * 0.2)
    assert bare.heat_quality == "none" and bare.heat_kwh_est is None
    # Not computed: InfluxDB keeps what it has, the API says none.
    assert old.heat_quality is None and outputs.journey_item(old)["heat_quality"] == "none"

    lines = outputs.influx_lines(r)
    row = next(x for x in lines if x.startswith("ev_journeys") and x.endswith(str(t)))
    assert 'heat_quality="ok"' in row and "heat_min=20.0" in row and "heat_kwh_est=0.8" in row
    assert "heat_kwh_est=0.8" in next(x for x in lines if x.startswith("ev_month"))
    s = outputs.summary(r, t + 2 * HOUR, UTC)
    assert s["month"]["heat_kwh_est"] == 0.83 and s["journeys"][1]["heat_eur_est"] == 0.17
    assert s["journeys"][0]["heat_kwh_est"] is None

    rows = journey_rows(r, [(t, 7.0)])
    assert [x["heat_kwh_est"] for x in rows] == [j.heat_kwh_est, None]
    three = [rows[0], {**rows[0], "heat_kwh_est": 0.0}, {**rows[0], "heat_kwh_est": None}]
    assert compare(three)[0]["heat_kwh_est"] == pytest.approx(kwh / 2)


def test_setting():
    assert Settings.from_env({}).heat_vent_delta_c == 8.0
    assert Settings.from_env({"EVJ_HEAT_VENT_DELTA_C": "10"}).heat_vent_delta_c == 10.0


def test_dry_run_leaves_the_store_alone(monkeypatch, tmp_path):
    from ev_journal import __main__ as cli

    store = tmp_path / "ev-journal.sqlite"
    store.write_bytes(b"the store")
    seen = []

    def dry_run(s):
        copy = s.data_dir / store.name
        seen.append(copy.read_bytes())
        copy.write_bytes(b"changed")

    monkeypatch.setattr(cli, "dry_run", dry_run)
    monkeypatch.setattr(cli.sys, "argv", ["ev-journal", "dry-run"])
    monkeypatch.setenv("EVJ_DATA_DIR", str(tmp_path))
    cli.main()
    assert seen == [b"the store"] and store.read_bytes() == b"the store"
