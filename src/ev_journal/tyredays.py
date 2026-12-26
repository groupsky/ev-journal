"""Tyre temperature and pressure per wheel and local day (#101).

Rules and reasons: docs/design.md ("Tyre readings by day").
"""

import bisect
import statistics
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

WHEELS = ("fl", "fr", "rl", "rr")
VALUES = ("cold_bar", "temp_c_max", "bar_max", "warmer_c")
VERSION = 1  # raise it when a rule changes, so the stored days are made again

PSI_PER_BAR = 14.5038
MIN = 60_000
DRIVE_GAP_MS = 30 * MIN  # this long without driving ends a drive
BAR = (1.0, 4.5)  # as homy's ioniq-tpms; a value outside is a wrong frame
TEMP_C = (-40.0, 100.0)
LEAD_MS = 180 * MIN  # read this long before a window, for a drive over midnight
MIN_COMPARE = 5  # warmer_c needs this many readings with all four wheels fresh


@dataclass
class Frames:
    """Readings of one time window."""

    # tpms rows: "time" and "<wheel>.psi", "<wheel>.c"
    tpms: list[dict] = field(default_factory=list)
    moving: list[int] = field(default_factory=list)  # starts of the minutes with driving speed
    # wheel -> (time, bar): homy's first fresh reading after a park of 6 h or more
    cold: dict[str, list[tuple[int, float | None]]] = field(default_factory=dict)


def _ok(v: float | None, bounds: tuple[float, float]) -> bool:
    return v is not None and bounds[0] <= v <= bounds[1]


def driving(fr: Frames) -> list[tuple[int, dict[str, tuple[float, float]]]]:
    """(time, {wheel: (bar, °C)}) of the readings while driving.

    The car keeps the last value of each sensor while it stands, so a drive
    begins with the values of the drive before it. A wheel counts from the
    first reading of the drive that differs from the one the drive began with."""
    moving = sorted(set(fr.moving))
    starts = [t for i, t in enumerate(moving) if not i or t - moving[i - 1] > DRIVE_GAP_MS]
    minutes = set(moving)
    out, drive, first, fresh = [], -1, {}, set()
    for r in sorted(fr.tpms, key=lambda r: r["time"]):
        t = int(r["time"])
        if t // MIN * MIN not in minutes:
            continue
        k = bisect.bisect_right(starts, t)
        if k != drive:
            drive, first, fresh = k, {}, set()
        now = {}
        for w in WHEELS:
            psi, c = r.get(f"{w}.psi"), r.get(f"{w}.c")
            bar = None if psi is None else psi / PSI_PER_BAR
            if not _ok(bar, BAR) or not _ok(c, TEMP_C):
                continue  # a wrong frame is no new value, and no old one
            if first.setdefault(w, (psi, c)) != (psi, c):
                fresh.add(w)
            if w in fresh:
                now[w] = (bar, c)
        out.append((t, now))
    return out


def summarize(fr: Frames, tz: ZoneInfo) -> dict[str, dict]:
    """{day: {wheel: {the fields of VALUES}}} for each local day with a reading."""

    def day(t: int) -> str:
        return datetime.fromtimestamp(t / 1000, tz).date().isoformat()

    out = {
        d: {w: dict.fromkeys(VALUES) for w in WHEELS}
        for d in {day(int(r["time"])) for r in fr.tpms}
        | {day(t) for rows in fr.cold.values() for t, _v in rows}
    }
    for w, rows in fr.cold.items():
        for t, bar in sorted(rows, reverse=True):  # the first of the day is set last
            if _ok(bar, BAR):
                out[day(t)][w]["cold_bar"] = round(bar, 3)
    by: dict[str, list[dict]] = {}
    for t, now in driving(fr):
        by.setdefault(day(t), []).append(now)
    for d, readings in by.items():
        full = [n for n in readings if len(n) == len(WHEELS)]
        for w in WHEELS:
            vals = [n[w] for n in readings if w in n]
            if vals:
                out[d][w]["bar_max"] = round(max(bar for bar, _c in vals), 3)
                out[d][w]["temp_c_max"] = max(c for _bar, c in vals)
            if len(full) >= MIN_COMPARE:
                warmer = [
                    n[w][1] - statistics.median(n[o][1] for o in WHEELS if o != w) for n in full
                ]
                out[d][w]["warmer_c"] = round(statistics.median(warmer), 1)
    return out


def with_sets(days: dict[str, dict], swaps: list[dict]) -> list[dict]:
    """The rows of GET /tyres/daily: each day with the set that is on.

    swaps: the swap log, oldest first. On the day of a swap the readings are
    of two sets, so every value is null."""
    out = []
    for d, wheels in sorted(days.items()):
        before = [s["set_id"] for s in swaps if s["date"] < d]
        until = [s["set_id"] for s in swaps if s["date"] <= d]
        old, new = (x[-1] if x else None for x in (before, until))
        swap = any(s != old for s in until[len(before) :])
        if swap:
            wheels = {w: dict.fromkeys(VALUES) for w in WHEELS}
        out.append({"day": d, "set_id": new, "swap": swap, **wheels})
    return out
