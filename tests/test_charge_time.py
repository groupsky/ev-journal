"""Which time of a stop counts as charging (#118). A charge row spans the whole stop."""

from zoneinfo import ZoneInfo

import pytest
from week import HOME, LAKE, MIN, PLACES, STATION, WORK, Week, ms

from ev_journal import source
from ev_journal.journeys import build

UTC = ZoneInfo("UTC")


class Db:
    """ioniq_sessions as homy writes it: a charge row spans the whole stop."""

    def __init__(self, row):
        self.row = row

    def query(self, _q):
        return [self.row]


def journeys(w, row):
    return build(w.trips, source.charges(Db(row)), w.fixes, PLACES, UTC).journeys


def stop_on_the_way(stop_min, middle=STATION, **row):
    """The journeys of a drive with one stop, which has a charge row."""
    w = Week()
    a = w.drive(ms(5, 8), 30, HOME if middle != HOME else WORK, middle)
    b = a + stop_min * MIN
    w.drive(b, 30, middle, LAKE)
    return journeys(w, {"time": a, "end_ts": b, "energy_in_kwh": 20.0} | row)


def test_a_charge_at_work_ends_the_journey():
    w = Week()
    a = w.drive(ms(5, 8), 30, HOME, WORK)
    w.drive(ms(5, 17, 30), 30, WORK, HOME)
    # 1 h of charging in a stop of 9 h
    row = {"time": a, "end_ts": ms(5, 17, 30), "energy_in_kwh": 6.0}
    row |= {"duration_is_charge": True, "duration_sec": 3600.0}
    assert [j.label for j in journeys(w, row)] == ["commute", "commute"]


def test_charge_min_is_the_charging_time():
    (j,) = stop_on_the_way(45, duration_is_charge=True, duration_sec=25 * 60.0)
    assert (j.charge_min, j.waiting_min) == (25, 20)


def test_a_fast_charge_and_a_coffee_stay_inside_the_journey():
    (j,) = stop_on_the_way(55, duration_is_charge=True, duration_sec=40 * 60.0)
    assert (j.charge_min, j.waiting_min, len(j.charges)) == (40, 15, 1)


@pytest.mark.parametrize(
    "unknown",
    [
        # homy gives the length of the whole stop when the charging time is not known
        lambda m: {"duration_is_charge": False, "duration_sec": m * 60.0},
        lambda m: {"duration_is_charge": True, "duration_sec": None},
        lambda m: {},
    ],
)
def test_a_charge_of_unknown_length_ends_the_journey_after_30_min(unknown):
    assert len(stop_on_the_way(31, **unknown(31))) == 2
    (j,) = stop_on_the_way(30, **unknown(30))
    assert (j.charge_min, j.waiting_min) == (0, 30)
    assert (len(j.charges), j.kwh_charged) == (1, 20.0)


def test_plugged_in_all_day_is_not_charging():
    """bounds = connector: homy gives the time from plug in to plug out."""
    row = {"duration_is_charge": True, "bounds": "connector"}
    day, sleep = {"duration_sec": 530 * 60.0}, {"max_gap_sec": 500 * 60.0}
    assert len(stop_on_the_way(540, **row, **day, **sleep)) == 2
    # A fast charge keeps the car awake; it may sleep during the coffee after it.
    (j,) = stop_on_the_way(55, **row, duration_sec=40 * 60.0, max_gap_sec=14 * 60.0)
    assert (j.charge_min, j.waiting_min) == (40, 15)
    # How long it slept is not known: so is the charging time.
    assert len(stop_on_the_way(55, **row, duration_sec=40 * 60.0)) == 2
    # The house meter and the car's own data give the charging time itself.
    for bounds in ("meter", "awake"):
        known = {"duration_is_charge": True, "bounds": bounds, "duration_sec": 45 * 60.0}
        (j,) = stop_on_the_way(60, **known, **sleep)
        assert j.charge_min == 45


def test_trips_that_overlap_give_no_negative_charging_time():
    w = Week()
    a = w.drive(ms(5, 8), 30, HOME, STATION)
    w.drive(a - MIN, 30, STATION, LAKE)
    (j,) = build(w.trips, [], w.fixes, PLACES, UTC).journeys
    assert j.charge_min == 0


def test_a_short_stop_at_home_with_a_charge_of_unknown_length_ends_the_journey():
    assert len(stop_on_the_way(20, HOME, duration_is_charge=False, duration_sec=1200.0)) == 2


def test_a_charge_is_never_longer_than_its_stop():
    (j,) = stop_on_the_way(20, duration_is_charge=True, duration_sec=3600.0)
    assert (j.charge_min, j.waiting_min) == (20, 0)
