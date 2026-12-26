"""Daily battery health series and the fan table (#49).

Rules and reasons: docs/design.md ("Health series").
"""

import bisect
import json
import sqlite3
import statistics
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from ev_journal.daycache import DayCache

QUIET_A = 5.0  # cell spread median only over frames with |hv_a| below this

# Physical bounds. A value outside them is a garbage frame and is dropped.
# Cell voltage and module temperature are the bounds of homy's
# ioniq-cell-health bot; the others are plain sanity limits.
CELL_V = (1.0, 5.0)
MODULE_SPREAD_C = (0.0, 140.0)  # module temperatures -40..100 °C
SOH = (50.0, 110.0)
ISOLATION_KOHM = (1.0, 10_000.0)  # 0 is "not measured"
FAN_FEEDBACK = (0.0, 255.0)
FAN_STEPS = range(1, 10)
SOC = (0.5, 100.0)  # 0 is what a wrong frame reads

# The gap between the two charge levels: a soc_display is paired with the
# nearest soc within this time. A 50 kW charge moves about 0.5 % in 10 s.
SOC_PAIR_MS = 10_000
SOC_HIGH = 70.0  # from this BMS % up a pair counts for the high gap
SOC_LOW = 40.0  # up to this BMS % for the low gap

# The weakest cell: the three groups of 32 cells and the current of one set.
CELL_GROUPS = (1, 33, 65)
CELL_SET_MS = 10_000  # the groups of a set are read within this time (usually 0.3 s)
CELL_HV_MS = 5_000  # the pack current is read this close to the set
MIN_CELL_SETS = 5  # a day needs this many sets that tell cells apart
MIN_CELL_SHARE = 0.5  # the weakest cell is the lowest in this share of them
MIN_CELL_LEAD = 0.1  # and leads the second cell by this share

FIELDS = (
    "soh_max",
    "isolation_min_kohm",
    "cell_spread_mv",
    "cell_spread_mv_max",
    "module_temp_spread_c_max",
    "soc_gap_pct",
    "soc_gap_pct_high",
    "soc_gap_pct_low",
    "weakest_cell",
    "weakest_cell_share",
)
# Always null: the car has no true resting reading of the 12 V battery (#66, #102).
NO_SOURCE = ("aux_12v_rest", "aux_12v_night_drop")


# Raise it when a rule changes, so the stored days are made again.
VERSION = 2


def init(db: sqlite3.Connection) -> None:
    """The days live in day_rows (daycache.py). health_days is the older cache:
    its rows lack the later fields, and every row can be made again."""
    db.execute("DROP TABLE IF EXISTS health_days")


@dataclass
class Frames:
    """Raw car frames of one time window."""

    bms: list[dict] = field(default_factory=list)  # bms/2101 rows with "time"
    soh: list[tuple[int, float | None]] = field(default_factory=list)  # bms/2105
    module_spread: list[tuple[int, float | None]] = field(default_factory=list)
    soc_display: list[tuple[int, float | None]] = field(default_factory=list)  # bms/2105
    # first cell number (CELL_GROUPS) -> rows of (time, JSON list of 32 voltages)
    cells: dict[int, list[tuple[int, str | None]]] = field(default_factory=dict)


def _nearest(times: list[int], t: int, within: int) -> int | None:
    """The index of the time nearest to t, at most `within` ms away."""
    i = bisect.bisect_left(times, t)
    near = [k for k in (i - 1, i) if 0 <= k < len(times) and abs(times[k] - t) <= within]
    return min(near, key=lambda k: abs(times[k] - t), default=None)


def soc_gaps(fr: Frames) -> list[tuple[int, float, float]]:
    """(time, BMS %, display % - BMS %) of each display reading with a BMS
    reading close in time."""
    soc = sorted((int(r["time"]), r["soc"]) for r in fr.bms if _in(r.get("soc"), SOC))
    times = [t for t, _v in soc]
    out = []
    for t, shown in fr.soc_display:
        k = _nearest(times, t, SOC_PAIR_MS) if _in(shown, SOC) else None
        if k is not None:
            out.append((t, soc[k][1], shown - soc[k][1]))
    return out


def _voltages(raw: str | None) -> list[float] | None:
    """The 32 voltages of one group; None when it is not a full, plausible one."""
    try:
        v = json.loads(raw or "null")
    except ValueError:
        return None
    ok = isinstance(v, list) and len(v) == 32
    ok = ok and all(isinstance(x, int | float) and _in(x, CELL_V) for x in v)
    return [round(x, 3) for x in v] if ok else None


def cell_sets(fr: Frames) -> list[tuple[int, list[float]]]:
    """(time, 96 voltages) of each full set read at low current."""
    groups = []
    for first in CELL_GROUPS:
        rows = [(t, _voltages(raw)) for t, raw in fr.cells.get(first, [])]
        groups.append(sorted((t, v) for t, v in rows if v is not None))
    amps = sorted((int(r["time"]), r["hv_a"]) for r in fr.bms if r.get("hv_a") is not None)
    amp_times = [t for t, _a in amps]
    others = [(g, [t for t, _v in g]) for g in groups[1:]]
    out = []
    for t, v in groups[0]:
        k = _nearest(amp_times, t, CELL_HV_MS)
        if k is None or abs(amps[k][1]) >= QUIET_A:
            continue
        rest = [(g, _nearest(ts, t, CELL_SET_MS)) for g, ts in others]
        if all(i is not None for _g, i in rest):
            out.append((t, v + [x for g, i in rest for x in g[i][1]]))
    return out


def weakest_cell(sets: list[list[float]]) -> tuple[int, float] | tuple[None, None]:
    """(cell number 1-96, share of the sets where it has the lowest value).

    Every cell with the lowest value of a set counts for that set, so a tie
    counts for all its cells. A set where all cells are equal says nothing.
    (None, None) with too few sets or when no cell stands out."""
    sets = [v for v in sets if min(v) < max(v)]
    if len(sets) < MIN_CELL_SETS:
        return None, None
    n = Counter(i + 1 for v in sets for i, x in enumerate(v) if x == min(v))
    (cell, most), second = n.most_common(1)[0], 0
    if len(n) > 1:
        second = n.most_common(2)[1][1]
    share, lead = most / len(sets), (most - second) / len(sets)
    if share < MIN_CELL_SHARE or lead < MIN_CELL_LEAD:
        return None, None
    return cell, round(share, 2)


def _in(v, bounds: tuple[float, float]) -> bool:
    return v is not None and bounds[0] <= v <= bounds[1]


def summarize(fr: Frames, tz: ZoneInfo) -> dict[str, dict]:
    """One row per local day with any frame: the fields of FIELDS and
    "fan": {step: {feedback: count}}."""
    acc: dict[str, dict] = {}

    def day(t: int) -> dict:
        key = datetime.fromtimestamp(t / 1000, tz).date().isoformat()
        return acc.setdefault(
            key,
            {
                "soh": [],
                "iso": [],
                "quiet": [],
                "all": [],
                "mod": [],
                "fan": {},
                "gap": [],
                "cells": [],
            },
        )

    for t, v in fr.soh:
        d = day(t)
        if _in(v, SOH):
            d["soh"].append(v)
    for t, v in fr.module_spread:
        d = day(t)
        if _in(v, MODULE_SPREAD_C):
            d["mod"].append(v)
    for t, _v in fr.soc_display:
        day(t)
    for t, bms_soc, gap in soc_gaps(fr):
        day(t)["gap"].append((bms_soc, gap))
    for t, v in cell_sets(fr):
        day(t)["cells"].append(v)
    for r in fr.bms:
        t = int(r["time"])
        d = day(t)
        if _in(r.get("isolation_kohm"), ISOLATION_KOHM):
            d["iso"].append(r["isolation_kohm"])
        hi, lo = r.get("cell_max_v"), r.get("cell_min_v")
        if _in(hi, CELL_V) and _in(lo, CELL_V) and hi >= lo:
            mv = (hi - lo) * 1000
            d["all"].append(mv)
            if r.get("hv_a") is not None and abs(r["hv_a"]) < QUIET_A:
                d["quiet"].append(mv)
        step, fb = r.get("fan_status"), r.get("fan_feedback")
        if step is not None and int(step) == step and int(step) in FAN_STEPS:
            if _in(fb, FAN_FEEDBACK):
                h = d["fan"].setdefault(str(int(step)), {})
                k = str(round(fb))
                h[k] = h.get(k, 0) + 1

    def med(vals: list[float], digits: int = 1) -> float | None:
        return round(statistics.median(vals), digits) if vals else None

    out = {}
    for key, d in acc.items():
        cell, share = weakest_cell(d["cells"])
        out[key] = {
            "soh_max": max(d["soh"], default=None),
            "isolation_min_kohm": min(d["iso"], default=None),
            "cell_spread_mv": med(d["quiet"]),
            "cell_spread_mv_max": round(max(d["all"]), 1) if d["all"] else None,
            "module_temp_spread_c_max": max(d["mod"], default=None),
            "soc_gap_pct": med([g for _s, g in d["gap"]], 2),
            "soc_gap_pct_high": med([g for s, g in d["gap"] if s >= SOC_HIGH], 2),
            "soc_gap_pct_low": med([g for s, g in d["gap"] if s <= SOC_LOW], 2),
            "weakest_cell": cell,
            "weakest_cell_share": share,
            "fan": d["fan"],
        }
    return out


def _median_of(hist: dict[str, int]) -> float:
    return statistics.median(float(k) for k, n in hist.items() for _ in range(n))


class Health(DayCache):
    """The health series: read(start_ms, end_ms) gives the Frames of a window."""

    def __init__(
        self,
        db_path: Path,
        tz: ZoneInfo,
        read: Callable[[int, int], Frames],
        now: Callable[[], float] = time.time,
    ):
        super().__init__(
            db_path, tz, "health", VERSION, lambda a, b: summarize(read(a, b), tz), now
        )

    def daily(self, first: date, last: date) -> list[dict]:
        """One row per local day with car data, oldest first."""
        return [
            {"day": k, **{f: v[f] for f in FIELDS}, **dict.fromkeys(NO_SOURCE)}
            for k, v in self.days(first, last).items()
        ]

    def fan(self, months: int) -> list[dict]:
        """Per month and fan step: frame count and median fan_feedback,
        over the last `months` months with this one, oldest first."""
        today = self.today()
        y, m = today.year, today.month - (months - 1)
        while m < 1:
            y, m = y - 1, m + 12
        hists: dict[tuple[str, int], dict[str, int]] = {}
        for key, row in self.days(date(y, m, 1), today).items():
            for step, h in row["fan"].items():
                acc = hists.setdefault((key[:7], int(step)), {})
                for k, n in h.items():
                    acc[k] = acc.get(k, 0) + n
        return [
            {
                "month": month,
                "step": step,
                "count": sum(h.values()),
                "fan_feedback_median": _median_of(h),
            }
            for (month, step), h in sorted(hists.items())
        ]
