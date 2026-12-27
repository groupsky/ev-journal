"""Outside temperature per journey, and kWh/100 km by speed (#97).

Rules and reasons: docs/design.md ("Consumption").
"""

import sqlite3
import statistics
from collections.abc import Callable
from datetime import datetime
from zoneinfo import ZoneInfo

from ev_journal.journeys import Journey

DAY_MS = 86_400_000
KEEP_AFTER_MS = 2 * DAY_MS  # a journey this old gets no late readings
OUTSIDE_C = (-39.0, 60.0)  # -40 is what a wrong frame reads

VERSION = 2  # of the speed days: raise it when a rule changes
MAX_GAP_MS = 15_000  # frames further apart are not one piece; the log has regular 12-15 s holes
PIECE_MS = 10_000
STEADY_KPH = 5.0  # in a piece the speed moves at most this much
DRIFT_KPH = 2.0  # and ends this close to where it began (one step is 1.6)
BAND_KPH = 10
MIN_BAND_KM = 5.0
SPEED_KPH = (0.0, 200.0)
STOP_KPH = 3.0  # a frame at this speed or less is a stop, as in homy
HV_V = (200.0, 450.0)  # 96 cells
HV_A = (-600.0, 600.0)

MAX_FAILED = 3  # after this many failed reads InfluxDB is down: no more in this run


def init(db: sqlite3.Connection) -> None:
    """c is NULL for a journey without a reading."""
    db.execute(
        "CREATE TABLE IF NOT EXISTS journey_temps (start INTEGER NOT NULL, end INTEGER NOT NULL,"
        " c REAL, PRIMARY KEY (start, end))"
    )


def median_c(j: Journey, readings: list[tuple[int, float | None]]) -> float | None:
    """The median of the plausible readings inside the journey's trips."""
    vals = [
        c
        for t, c in readings
        if c is not None
        and OUTSIDE_C[0] <= c <= OUTSIDE_C[1]
        and any(x.start <= t <= x.end for x in j.trips)
    ]
    return statistics.median(vals) if vals else None


def fill_temps(
    db: sqlite3.Connection,
    journeys: list[Journey],
    read: Callable[[int, int], list[tuple[int, float | None]]],
    now: int,
) -> None:
    """Set outside_c of each journey. read(start, end) gives (time, °C). A
    journey that is over for 2 days is read once and kept."""
    have = {(a, b): c for a, b, c in db.execute("SELECT start, end, c FROM journey_temps")}
    failed: list[Exception] = []
    for j in journeys:
        key = (j.start, j.end)
        if key in have:
            j.outside_c = have[key]
            continue
        if len(failed) >= MAX_FAILED:  # no more reads, but the kept values still go out
            continue
        try:
            j.outside_c = median_c(j, read(j.start, j.end))
        except Exception as e:
            failed.append(e)
            continue
        if j.end < now - KEEP_AFTER_MS:
            with db:  # one by one: a stopped first run goes on where it was
                db.execute("INSERT INTO journey_temps VALUES (?, ?, ?)", (*key, j.outside_c))
    if failed:
        raise failed[0]


def pieces(frames: list[dict]) -> list[tuple[int, float, float, float]]:
    """(start, km, kWh, mean km/h) of each steady piece of 10 to 25 s.

    frames: "time", "speed_kph", "hv_a" (above 0: out of the battery), "hv_v".
    A frame of a stop ends the piece."""
    rows, stops = [], 0
    for r in sorted(frames, key=lambda r: r["time"]):
        v, a, u = r.get("speed_kph"), r.get("hv_a"), r.get("hv_v")
        if v is not None and SPEED_KPH[0] <= v <= STOP_KPH:
            stops += 1
            continue
        if None in (v, a, u) or not (
            SPEED_KPH[0] <= v <= SPEED_KPH[1]
            and HV_A[0] <= a <= HV_A[1]
            and HV_V[0] <= u <= HV_V[1]
        ):
            continue
        rows.append((int(r["time"]), v, a * u / 1000, stops))
    out, i = [], 0
    for k in range(1, len(rows)):
        if rows[k][0] - rows[k - 1][0] > MAX_GAP_MS or rows[k][3] != rows[k - 1][3]:
            i = k
        elif rows[k][0] - rows[i][0] >= PIECE_MS:
            part = rows[i : k + 1]
            speeds = [r[1] for r in part]
            drift = abs(speeds[-1] - speeds[0])
            if max(speeds) - min(speeds) <= STEADY_KPH and drift <= DRIFT_KPH:
                km = kwh = 0.0
                for (t0, v0, p0, _), (t1, v1, p1, _) in zip(part, part[1:], strict=False):
                    h = (t1 - t0) / 3_600_000
                    km, kwh = km + (v0 + v1) / 2 * h, kwh + (p0 + p1) / 2 * h
                out.append((part[0][0], km, kwh, km / (part[-1][0] - part[0][0]) * 3_600_000))
            i = k
    return out


def summarize(frames: list[dict], tz: ZoneInfo) -> dict[str, dict]:
    """{day: {band: [km, kWh]}}: the steady pieces of each local day by the
    lower edge of their speed band."""
    by_day: dict[str, list[dict]] = {}
    for r in frames:  # first by day: a day's row is the same alone or in a longer read
        day = datetime.fromtimestamp(int(r["time"]) / 1000, tz).date().isoformat()
        by_day.setdefault(day, []).append(r)
    out: dict[str, dict] = {}
    for day, rows in by_day.items():
        for _t, km, kwh, kph in pieces(rows):
            # Rounded first: a mean of 89.9999… is 90 and starts the next band.
            band = str(int(round(kph, 3) // BAND_KPH) * BAND_KPH)
            acc = out.setdefault(day, {}).setdefault(band, [0.0, 0.0])
            acc[0] += km
            acc[1] += kwh
    return out


def speed_table(days: dict[str, dict]) -> list[dict]:
    """The rows of GET /consumption/speed, slowest band first."""
    total: dict[int, list[float]] = {}
    for bands in days.values():
        for band, (km, kwh) in bands.items():
            acc = total.setdefault(int(band), [0.0, 0.0])
            acc[0] += km
            acc[1] += kwh
    return [
        {
            "speed_from_kph": band,
            "speed_to_kph": band + BAND_KPH,
            "km": round(km, 1),
            "kwh_per_100km": round(kwh / km * 100, 1) if round(km, 3) >= MIN_BAND_KM else None,
        }
        for band, (km, kwh) in sorted(total.items())
    ]
