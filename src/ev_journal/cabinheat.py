"""The cabin heater's kWh and € while driving: an estimate (#48).

The car gives no heater power. The vent air tells when the heater is on, and
the battery power at standstill tells what it takes. Pure functions over
plain data. Rules and limits: docs/design.md, "Heating".
"""

import bisect
import statistics
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

from ev_journal.consumption import OUTSIDE_C
from ev_journal.heating import band
from ev_journal.journeys import Journey, Result, month_key

VERSION = 1  # of the stored days: raise it when summarize() changes
MAX_GAP_MS = 90_000  # reads further apart say nothing about the time between
STILL_MS = 10_000  # the standstill power comes in buckets of this length
MIN_STILL_MIN = 10  # standstill minutes needed with the heater on, and with it off
MIN_COVER = 0.7  # less of the driving time between good reads: no estimate
WARM_C = 15.0  # the "heater off" power comes from here up: in the cold, off is often warming up
COOLING_C = 5.0  # vent air this far below the cabin: the A/C runs
KW = (-100.0, 150.0)
AIR_C = (-39.0, 90.0)  # -40 is what a wrong frame reads

Air = tuple[int, float, float]  # time, outside °C, vent air minus cabin °C


def summarize(air: list[dict], still: list[dict], tz: ZoneInfo) -> dict[str, dict]:
    """{day: {"air": [[t, outside °C, vent − cabin °C]], "still": [[t, kW]]}}.

    air: hvac reads with vent_driver_c, cabin_c, outdoor_c. still: buckets of
    STILL_MS with the highest speed_kph, the lowest ignition and the mean
    hv_kw; only a bucket that stands still with the ignition on stays."""
    out: dict[str, dict] = {}

    def day(t: int) -> dict:
        key = datetime.fromtimestamp(t / 1000, tz).date().isoformat()
        return out.setdefault(key, {"air": [], "still": []})

    def ok(v, lim) -> bool:
        return v is not None and lim[0] <= v <= lim[1]

    for r in sorted(air, key=lambda r: r["time"]):
        vent, cabin, outside = r.get("vent_driver_c"), r.get("cabin_c"), r.get("outdoor_c")
        if ok(vent, AIR_C) and ok(cabin, AIR_C) and ok(outside, OUTSIDE_C):
            day(r["time"])["air"].append([r["time"], outside, round(vent - cabin, 1)])
    for r in sorted(still, key=lambda r: r["time"]):
        if r.get("speed_kph") == 0 and r.get("ignition") == 1 and ok(r.get("hv_kw"), KW):
            day(r["time"])["still"].append([r["time"], round(r["hv_kw"], 3)])
    return out


def heater_kw(air: list[Air], still: list[tuple[int, float]], delta_c: float) -> dict[int, float]:
    """Heater kW per outside band: the median standstill kW with the heater
    on in this band, minus the median with it off on warm days. Only bands
    with enough minutes on both sides."""
    times = [a[0] for a in air]
    on: dict[int, list[float]] = {}
    off: list[float] = []
    for t, kw in still:
        i = bisect.bisect_right(times, t)
        if not i or i == len(times) or times[i] - times[i - 1] > MAX_GAP_MS:
            continue
        if t + STILL_MS > times[i]:  # the next read may say something else
            continue
        _t, outside, delta = air[i - 1]
        if delta >= delta_c:
            on.setdefault(band(outside), []).append(kw)
        elif delta > -COOLING_C and outside >= WARM_C:
            off.append(kw)
    need = MIN_STILL_MIN * 60_000 / STILL_MS
    if len(off) < need:
        return {}
    base = statistics.median(off)
    kws = {b: statistics.median(v) - base for b, v in sorted(on.items()) if len(v) >= need}
    return {b: kw for b, kw in kws.items() if kw > 0}


@dataclass
class OnTime:
    covered_ms: int = 0  # time between reads that are close enough
    on_ms: dict[int, int] = field(default_factory=dict)  # by outside band


def on_time(air: list[Air], start: int, end: int, delta_c: float) -> OnTime:
    """The heater's on-time in [start, end]. A read holds until the next one,
    when that comes within MAX_GAP_MS."""
    out = OnTime()
    i = max(bisect.bisect_right(air, start, key=lambda a: a[0]) - 1, 0)
    for (t0, outside, delta), nxt in zip(air[i:], air[i + 1 :], strict=False):
        if t0 >= end:
            break
        ms = min(nxt[0], end) - max(t0, start)
        if nxt[0] - t0 > MAX_GAP_MS or ms <= 0:
            continue
        out.covered_ms += ms
        if delta >= delta_c:
            b = band(outside)
            out.on_ms[b] = out.on_ms.get(b, 0) + ms
    return out


def estimate(j: Journey, air: list[Air], kws: dict[int, float], delta_c: float) -> None:
    """Fill the heat_* fields of a journey."""
    j.heat_quality = "none"
    parts = [(t, on_time(air, t.start, t.end, delta_c)) for t in j.trips]
    drive_ms = sum(t.end - t.start for t in j.trips)
    if sum(o.covered_ms for _t, o in parts) < MIN_COVER * drive_ms or not drive_ms:
        return
    j.heat_min = sum(sum(o.on_ms.values()) for _t, o in parts) / 60_000
    if not kws:
        return  # not learned yet: a 0 for only the unheated journeys would mislead
    j.heat_quality = "ok"
    kwh, eur = 0.0, 0.0
    for t, o in parts:
        for b, ms in o.on_ms.items():
            near = min(kws, key=lambda k: (abs(k - b), k))
            if near != b:
                j.heat_quality = "rough"
            part = kws[near] * ms / 3_600_000
            kwh += part
            if t.price_eur_per_kwh is None:
                eur = None
            elif eur is not None:
                eur += part * t.price_eur_per_kwh
    j.heat_kwh_est, j.heat_eur_est = kwh, eur


def apply(r: Result, days: dict[str, dict], delta_c: float, tz: ZoneInfo) -> None:
    """The estimate of each live journey, and the sums of each month.
    days: the rows of summarize(), oldest first."""
    air = [tuple(a) for d in days.values() for a in d["air"]]
    still = [tuple(s) for d in days.values() for s in d["still"]]
    r.heater_kw = heater_kw(air, still, delta_c)
    months = {m.key: m for m in r.months}
    for j in r.journeys:
        if j.source != "live":
            continue
        estimate(j, air, r.heater_kw, delta_c)
        m = months.get(month_key(j.start, tz)[0])
        if m is None:
            continue
        if j.heat_kwh_est is not None:
            m.heat_kwh_est = (m.heat_kwh_est or 0.0) + j.heat_kwh_est
        if j.heat_eur_est is not None:
            m.heat_eur_est = (m.heat_eur_est or 0.0) + j.heat_eur_est
