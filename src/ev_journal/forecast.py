"""Forecast of tomorrow's energy need, and charging advice (#9).

Rules and the numbers behind them: docs/forecast.md.
"""

import bisect
import math
import statistics
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from ev_journal import calendar_keys as ck
from ev_journal.homecharge import quantile
from ev_journal.journeys import Result

POOL_DAYS = 28  # learn from the days of the same kind in this many days before
MIN_POOL = 3
BAD_MARGIN_KWH = 2.0
SCORE_DAYS = 91  # about the last 3 months
STEP_MIN = 15  # default step of the car's charge timer, in minutes
TARGET_STEP = 5  # the target SoC is rounded up to this many %
# The effects model (#25)
EFFECT_DAYS = 365  # the pick of key families is scored on these last days
SHRINK = 10  # an effect is shrunk toward 0 by n / (n + SHRINK)
MIN_COUNT = 8  # a key value needs this many past days to have an effect
MAX_KEYS = 3
NOISE_Z = 2.0  # a key value's effect counts only if its median is this many standard errors from 0
MIN_GAIN = 0.015  # a key is added only if it lowers the normal-day error by this share

# The car's AC levels: (name, meter kW, battery kW), measured 2024-11 → 2026-10.
# The defaults until the home charges teach better ones (levels(), #36).
LEVELS = [("low", 1.22, 0.92), ("mid", 1.93, 1.60), ("high", 2.64, 2.34)]
MIN_LEVEL_CHARGES = 2  # a level is learned from this many home charges at it
# Only charges with at least this much time at power teach a level. Short
# top-ups read too low: rounded kWh and SoC, and less power in the first minutes (#60).
MIN_LEVEL_HOURS = 3.0
# The car screen shows a display % that is not the BMS %: display = a + b × BMS.
# The default is the line through 38.5 → 39.5 and 84.5 → 88.5 (2026-11-08/09, #36).
DISPLAY = (-1.51, 49 / 46)
MIN_DISPLAY_PAIRS = 20
MIN_DISPLAY_SPAN = 20.0  # the pairs must span this many BMS %, so the slope is sound
# Low and mid charge about 6 % slower below 5 °C than above 15 °C (344 OVMS
# home charges, 2024-11 → 2025-12, #36). The band middles are about 20 °C
# apart, so the battery kW changes by this share per °C of the night.
TEMP_SLOPE = 0.003
REF_C = 12.0  # the temperature of the learned kW, when no charge has one
TEMP_RANGE = (-15.0, 35.0)  # a night temperature is clamped to this
LEVEL_BG = {"low": "ниско", "mid": "средно", "high": "високо"}
DETOUR = 1.3  # road km per km in a straight line, for km_home (#27)
DEFAULT_KWH_PER_KM = 0.18  # when the recent trips give no kWh per km


def level_rates(hc) -> dict[str, list[float]]:
    """Battery kW of the home charges (homecharge.HomeCharge), by level.

    A charge with at least MIN_LEVEL_HOURS at power belongs to the level
    whose meter kW is nearest to its meter kWh per hour at power. Its
    battery kW is battery kWh per hour at power."""
    by: dict[str, list[float]] = {}
    for c in hc:
        if c.hours < MIN_LEVEL_HOURS or not c.battery_kwh:
            continue
        kw = c.meter_kwh / c.hours
        name = min(LEVELS, key=lambda lv: abs(lv[1] - kw))[0]
        by.setdefault(name, []).append(c.battery_kwh / c.hours)
    return by


def levels(hc) -> list[tuple[str, float, float]]:
    """LEVELS with the battery kW learned from home charges: the median of
    a level's charges. A level with too few charges is scaled by meter kW
    from the learned level nearest to it in meter kW (#60); with no learned
    level at all it keeps the default."""
    by = level_rates(hc)
    learned = {
        name: (meter_kw, statistics.median(by[name]))
        for name, meter_kw, _kw in LEVELS
        if len(by.get(name, ())) >= MIN_LEVEL_CHARGES
    }
    out = []
    for name, meter_kw, kw in LEVELS:
        if name in learned:
            kw = learned[name][1]
        elif learned:
            ref_meter, ref_kw = min(learned.values(), key=lambda v: abs(v[0] - meter_kw))
            kw = meter_kw * ref_kw / ref_meter
        out.append((name, meter_kw, kw))
    return out


def ref_temp(hc) -> float:
    """The outside °C the learned level kW stand for: the median of the
    charges that teach a level (as in level_rates) and have a temperature;
    REF_C when none has one."""
    ts = [
        c.temp_c
        for c in hc
        if c.temp_c is not None and c.hours >= MIN_LEVEL_HOURS and c.battery_kwh
    ]
    return statistics.median(ts) if ts else REF_C


def at_temp(levels, temp_c: float | None, ref_c: float = REF_C) -> list:
    """The levels with the battery kW scaled to the night temperature:
    kW × (1 + TEMP_SLOPE × (t − ref_c)). None: the levels as they are."""
    if temp_c is None:
        return list(levels)
    t = min(max(temp_c, TEMP_RANGE[0]), TEMP_RANGE[1])
    f = 1 + TEMP_SLOPE * (t - ref_c)
    return [(name, meter_kw, kw * f) for name, meter_kw, kw in levels]


def display_map(pairs: list[tuple[float, float]]) -> tuple[float, float]:
    """(a, b) of display % = a + b × BMS %, a least-squares line through
    (BMS %, display %) pairs; DISPLAY with too few pairs or a narrow span."""
    xs = [x for x, _ in pairs]
    if len(pairs) < MIN_DISPLAY_PAIRS or max(xs) - min(xs) < MIN_DISPLAY_SPAN:
        return DISPLAY
    mx = statistics.fmean(x for x, _ in pairs)
    my = statistics.fmean(y for _, y in pairs)
    sxx = sum((x - mx) ** 2 for x, _ in pairs)
    b = sum((x - mx) * (y - my) for x, y in pairs) / sxx
    return my - b * mx, b


def on_screen(soc: float, disp: tuple[float, float] = DISPLAY) -> float:
    """The BMS % as the car screen shows it."""
    return min(max(disp[0] + disp[1] * soc, 0.0), 100.0)


def day_type(d: date, holidays: set[date], ranges=()) -> str:
    """workday, weekend or holiday (official holidays and extra days off).

    ranges: (name, first, last) date ranges of extra day types. A workday
    inside a range gets that name; weekends and holidays keep theirs.
    """
    if d.weekday() >= 5:
        return "weekend"
    if d in holidays:
        return "holiday"
    return next((name for name, a, b in ranges if a <= d <= b), "workday")


def kind(dtype: str) -> str:
    """Forecast pools: workdays (extra types too), and the rest ("off")."""
    return "off" if dtype in ("weekend", "holiday") else "workday"


def _skip(r: Result) -> set[int]:
    """The trips the forecast does not learn from: journeys marked "not me",
    and the old OVMS trips (#63)."""
    return {id(t) for j in r.journeys if j.not_me or j.source == "ovms" for t in j.trips}


def daily_need(r: Result, tz: ZoneInfo, until: date) -> dict[date, float]:
    """Battery kWh of the trips that start on each local day, up to and
    including until. Journeys marked "not me" and OVMS trips are left out. A day with no
    trips counts as 0."""
    skip = _skip(r)
    need: dict[date, float] = {}
    for t in r.trips:
        if id(t) in skip:
            continue
        d = datetime.fromtimestamp(t.start / 1000, tz).date()
        if d <= until:
            need[d] = need.get(d, 0.0) + (t.kwh or 0.0)
    if not need:
        return {}
    d, out = min(need), {}
    while d <= until:
        out[d] = need.get(d, 0.0)
        d += timedelta(days=1)
    return out


@dataclass
class Forecast:
    day: date
    day_type: str
    normal_kwh: float  # p50
    bad_kwh: float  # p90 + margin
    real_kwh: float | None = None
    start: int = 0  # the day's first ms, local time
    choice: tuple[str, ...] = ()  # the calendar keys of the pool
    effect_kwh: float = 0.0  # added by the effects model (#25)
    plans: int = 0  # planned trips in it (#19)
    plan_kwh: float = 0.0  # what they add to both days


def chain(choice: tuple[str, ...], dtype: str) -> list[tuple[str, ...]]:
    """The choices to try, simplest last: a pair, then its first key, then no
    key. A day of a named range tries the past days of the same name first."""
    out = [choice[:i] for i in range(len(choice), -1, -1)]
    if kind(dtype) == "workday" and dtype != "workday":
        out.insert(0, ("day_type",))
    return out


def forecast(
    need: dict[date, float], day: date, holidays: set[date], ranges=(), choices=None
) -> Forecast | None:
    """From the past days of the same kind and the same calendar keys.

    choices: the keys per kind ("workday", "off"); none: the 28 days before.
    A pool with fewer than MIN_POOL days falls back to the next simpler choice."""
    dtype = day_type(day, holidays, ranges)
    for choice in chain((choices or {}).get(kind(dtype), ()), dtype):
        first = day - timedelta(days=ck.window(choice, POOL_DAYS))
        v = ck.value(choice, day, dtype)
        pool = []
        for d, x in need.items():
            if first <= d < day:
                t = day_type(d, holidays, ranges)
                if kind(t) == kind(dtype) and ck.value(choice, d, t) == v:
                    pool.append(x)
        if len(pool) >= MIN_POOL:
            normal, bad = quantile(pool, 0.5), quantile(pool, 0.9) + BAD_MARGIN_KWH
            return Forecast(day, dtype, normal, bad, choice=choice)
    return None


def day_start(d: date, tz: ZoneInfo) -> int:
    return int(datetime.combine(d, time(), tz).timestamp() * 1000)


def backtest(
    need: dict[date, float],
    holidays: set[date],
    days: int = SCORE_DAYS,
    ranges=(),
    choices=None,
    only: str | None = None,
) -> list[Forecast]:
    """The forecast of each of the last days, made only from the days before it.
    only: a kind, to forecast only the days of that kind."""
    if not need:
        return []
    last = max(need)
    out = []
    for i in range(days, 0, -1):
        d = last - timedelta(days=i - 1)
        if only and kind(day_type(d, holidays, ranges)) != only:
            continue
        f = forecast(need, d, holidays, ranges, choices)
        if f is not None:
            f.real_kwh = need[d]
            out.append(f)
    return out


def score(fs: list[Forecast]) -> dict[str, dict]:
    """Per day type: days, share covered by the bad day, mean error of the
    normal day. The days of named ranges count as workdays."""
    out = {}
    for dtype in ("workday", "weekend", "holiday", "all"):
        g = [f for f in fs if dtype in ("all", f.day_type) or dtype == kind(f.day_type)]
        if g:
            out[dtype] = {
                "days": len(g),
                "covered_pct": sum(f.bad_kwh >= f.real_kwh for f in g) / len(g) * 100,
                "normal_error_kwh": statistics.fmean(abs(f.normal_kwh - f.real_kwh) for f in g),
            }
    return out


def beats(s: dict, base: dict, gain: float = 0.0) -> bool:
    """Bad-day coverage not lower, and normal-day error lower (by more than gain)."""
    return (
        s["covered_pct"] >= base["covered_pct"]
        and s["normal_error_kwh"] < base["normal_error_kwh"] - gain - 1e-9
    )


def pick(
    need: dict[date, float], holidays: set[date], ranges=(), days: int = SCORE_DAYS
) -> tuple[dict[str, tuple[str, ...]], list[dict]]:
    """Per kind, the simplest choice of calendar keys that beats no key in the
    back-test: the single key with the lowest error among those that beat
    it; else the pair of the two single keys with the lowest error, if it
    beats it; else no key. Returns the picks and a row for each tried choice."""
    picks, rows = {}, []
    for k in ("workday", "off"):
        base_fs = backtest(need, holidays, days, ranges, only=k)
        if not base_fs:
            continue
        base_days = {f.day for f in base_fs}

        def run(choice, k=k, base_days=base_days):
            fs = backtest(need, holidays, days, ranges, {k: choice}, only=k)
            # Only the days that no key scores, so all choices compare alike.
            fs = [f for f in fs if f.day in base_days]
            s = score(fs)["all"]
            rows.append({"kind": k, "choice": choice, **s, "picked": False})
            return rows[-1]

        base = run(())
        singles = sorted((run((key,)) for key in ck.KEYS), key=lambda r: r["normal_error_kwh"])
        best = next((r for r in singles if beats(r, base)), None)
        if best is None:
            pair = run(singles[0]["choice"] + singles[1]["choice"])
            if beats(pair, base):
                best = pair
        best = best or base
        best["picked"] = True
        picks[k] = best["choice"]
    return picks, rows


class Effects:
    """What a list of key families learned: per key and value (the kind of
    day and the family's value), the sorted residuals of the past days."""

    def __init__(self, keys: tuple[str, ...]):
        self.keys = keys
        self.seen: list[dict[tuple, list[float]]] = [{} for _ in keys]

    def values(self, d: date, dtype: str) -> list[tuple]:
        return [(kind(dtype), ck.FAMILIES[k](d, dtype)) for k in self.keys]

    @staticmethod
    def effect(rs: list[float] | None) -> float:
        """The median residual, shrunk toward 0 by its count; 0 if it looks like noise."""
        if not rs or len(rs) < MIN_COUNT:
            return 0.0
        n, med = len(rs), statistics.median(rs)
        # Noise: the median is within NOISE_Z standard errors of 0.
        if abs(med) < NOISE_Z * 1.25 * statistics.stdev(rs) / math.sqrt(n):
            return 0.0
        return med * n / (n + SHRINK)

    def of(self, d: date, dtype: str) -> list[float]:
        """The effect of each key for a day, from the days learned so far."""
        return [
            self.effect(s.get(v)) for s, v in zip(self.seen, self.values(d, dtype), strict=True)
        ]

    def learn(self, d: date, dtype: str, residual: float) -> None:
        """Each key learns what is left after the keys before it."""
        effects = self.of(d, dtype)
        for s, v, e in zip(self.seen, self.values(d, dtype), effects, strict=True):
            bisect.insort(s.setdefault(v, []), residual)
            residual -= e

    def table(self) -> list[dict]:
        """Per key value with enough days: its effect and count."""
        return [
            {"key": k, "kind": v[0], "value": v[1], "effect_kwh": self.effect(rs), "n": len(rs)}
            for k, s in zip(self.keys, self.seen, strict=True)
            for v, rs in sorted(s.items(), key=lambda x: str(x[0]))
            if len(rs) >= MIN_COUNT
        ]


def shifted(f: Forecast, e: float) -> Forecast:
    """The forecast with an effect added; the need is never below 0."""
    normal, bad = max(f.normal_kwh + e, 0.0), max(f.bad_kwh + e, 0.0)
    return Forecast(f.day, f.day_type, normal, bad, f.real_kwh, f.start, f.choice, e)


def walk(base: list[Forecast], keys: tuple[str, ...]) -> tuple[list[Forecast], Effects]:
    """Walk forward in date order: each day's effects come only from the
    days before it, then the day is learned. base: the back-test of today's
    rule, with real_kwh."""
    m = Effects(keys)
    out = []
    for f in sorted(base, key=lambda f: f.day):
        out.append(shifted(f, sum(m.of(f.day, f.day_type))))
        m.learn(f.day, f.day_type, f.real_kwh - f.normal_kwh)
    return out, m


def select(base: list[Forecast], days: int = EFFECT_DAYS) -> tuple[tuple[str, ...], list[dict]]:
    """Forward selection of key families: add the family that lowers the
    walk-forward error of the last days most, while it beats the model
    before it; stop when none does. Returns the keys and a row per step."""
    if not base:
        return (), []
    first = max(f.day for f in base) - timedelta(days=days - 1)

    def run(keys):
        fs, _m = walk(base, keys)
        return {"keys": keys, **score([f for f in fs if f.day >= first])["all"]}

    keys, best = (), run(())
    rows = [best]
    while len(keys) < MAX_KEYS:
        tries = [run(keys + (k,)) for k in ck.FAMILIES if k not in keys]
        good = [t for t in tries if beats(t, best, best["normal_error_kwh"] * MIN_GAIN)]
        if not good:
            break
        best = min(good, key=lambda t: t["normal_error_kwh"])
        keys = best["keys"]
        rows.append(best)
    return keys, rows


def night_zone(evening: date, tz: ZoneInfo) -> tuple[datetime, datetime]:
    """The night tariff zone that starts on the evening of a day.

    22:00–06:00 from 1 November to 31 March, 23:00–07:00 from 1 April to 31 October.
    """
    h = 22 if evening.month in (11, 12, 1, 2, 3) else 23
    start = datetime.combine(evening, time(h), tz)
    end = datetime.combine(evening + timedelta(days=1), time(h - 16), tz)
    return start, end


@dataclass
class Advice:
    target: float  # SoC % at departure
    level: str | None = None  # None: no charge needed
    start: datetime | None = None
    end: datetime | None = None
    capped: bool = False  # the night zone cannot reach the wanted target
    # capped with no level: no time is left in the night zone (#41)
    over_full: bool = False  # the bad day needs more than a full battery (#19)
    # A charge that already runs (#61): its level, start and the BMS % it
    # reaches if it is not stopped, at the zone end and at departure.
    charging_now: bool = False
    now_level: str | None = None
    now_since: datetime | None = None
    reach_zone_end: float | None = None
    reach_departure: float | None = None
    reach_at: tuple[datetime, datetime] | None = None  # the zone end and departure
    day_tariff: bool = False  # part of the running charge is outside the night zone
    change_to: str | None = None  # the level to set, when the running one does not reach


def advise(
    soc_now: float,
    bad_kwh: float,
    kwh_per_pct: float,
    zone: tuple[datetime, datetime],
    departure: datetime | None,
    reserve_pct: float,
    now: datetime | None = None,
    step_min: int = STEP_MIN,
    levels=LEVELS,
    running: tuple[float, datetime] | None = None,
) -> Advice:
    """The lowest level that reaches the target inside the night zone, ending
    as close to departure as the zone allows. The charge starts no earlier
    than now. Sums are in UTC, so the nights the clocks change are right.

    running: (meter kW now, start of the running block) when the meter
    shows a charge now (#61)."""
    a = _advise(soc_now, bad_kwh, kwh_per_pct, zone, departure, reserve_pct, now, step_min, levels)
    a.over_full = bad_kwh > 100 * kwh_per_pct
    if running is not None:
        _running(a, soc_now, kwh_per_pct, zone, departure, now, levels, *running)
    return a


def _running(a, soc_now, kwh_per_pct, zone, departure, now, levels, meter_kw, since) -> None:
    """Fill the fields of a running charge: the level nearest to its meter kW,
    and what it reaches from soc_now at now if it is not stopped."""
    t0 = (now or since).astimezone(UTC)
    by_meter = sorted(levels, key=lambda lv: lv[1])
    name, meter, kw = min(by_meter, key=lambda lv: abs(lv[1] - meter_kw))

    def reach(t: datetime, kw: float = kw) -> float:
        hours = max((t.astimezone(UTC) - t0).total_seconds() / 3600, 0.0)
        return min(soc_now + hours * kw / kwh_per_pct, 100.0)

    z0, z1 = zone
    end = departure if departure is not None else z1
    tz = z1.tzinfo
    a.charging_now, a.now_level, a.now_since = True, name, since.astimezone(tz)
    # A time already past has no reach.
    a.reach_zone_end = reach(z1) if z1 > t0 else None
    a.reach_departure = reach(end) if end > t0 else None
    a.reach_at = (z1, end.astimezone(tz))
    full = t0 + timedelta(hours=max(100.0 - soc_now, 0.0) * kwh_per_pct / kw)
    a.day_tariff = since < z0 or min(full, end) > z1
    if a.reach_departure is not None and a.reach_departure < a.target:
        faster = [lv for lv in by_meter if lv[1] > meter]
        a.change_to = next(
            (lv[0] for lv in faster if reach(end, lv[2]) >= a.target),
            faster[-1][0] if faster else None,
        )


def _advise(
    soc_now, bad_kwh, kwh_per_pct, zone, departure, reserve_pct, now, step_min, levels
) -> Advice:
    want = bad_kwh / kwh_per_pct + reserve_pct
    target = min(math.ceil(want / TARGET_STEP) * TARGET_STEP, 100)
    if soc_now >= target:
        return Advice(target=target)
    tz = zone[1].tzinfo
    z0, z1 = (z.astimezone(UTC) for z in zone)
    if now is not None:
        z0 = max(z0, now.astimezone(UTC))
    dep = departure.astimezone(UTC) if departure is not None else None
    end = dep if dep is not None and z0 < dep < z1 else z1
    window_min = max((end - z0).total_seconds() / 60, 0)
    for name, _meter_kw, kw in levels:
        minutes = (target - soc_now) * kwh_per_pct / kw * 60
        minutes = math.ceil(minutes / step_min) * step_min
        if minutes <= window_min:
            start = end - timedelta(minutes=minutes)
            return Advice(target, name, start.astimezone(tz), end.astimezone(tz))
    name, _meter_kw, kw = levels[-1]
    gain = window_min / 60 * kw / kwh_per_pct
    if gain < 1:  # the zone is over, or too short to add 1 % (#41)
        return Advice(target, capped=True)
    reach = math.floor(soc_now + gain)
    return Advice(min(reach, 100), name, z0.astimezone(tz), end.astimezone(tz), capped=True)


def message(
    f: Forecast,
    soc_now: float,
    a: Advice,
    preheat_off: bool,
    arrival: bool = False,
    disp: tuple[float, float] = DISPLAY,
) -> str:
    """The evening message, in Bulgarian. arrival: soc_now is the SoC at
    arrival home (#27). The % are BMS %, shown as the car screen shows them
    (#36)."""
    now = on_screen(soc_now, disp)
    s = f"Утре: около {f.normal_kwh:.0f} kWh (лош ден {f.bad_kwh:.0f})."
    if arrival:
        s = f"При пристигане около {now:.0f} % на екрана. " + s
    else:
        s += f" Сега {now:.0f} % на екрана."
    if f.plans:
        trips = "планирано пътуване" if f.plans == 1 else f"{f.plans} планирани пътувания"
        s += f" Включени са {f.plan_kwh:.0f} kWh за {trips}."
    if a.charging_now:
        s += _running_text(a, disp)
    elif a.level is None and a.capped:
        s += " Не остава време за зареждане в нощната зона."
    elif a.level is None:
        s += " Не е нужно зареждане тази вечер."
    else:
        s += (
            f" Нужни {on_screen(a.target, disp):.0f} % на екрана при тръгване."
            f" Задай: {LEVEL_BG[a.level]}, {a.start:%H:%M}–{a.end:%H:%M}."
        )
        if a.capped:
            s += " Повече не се достига в нощната зона."
    if a.over_full:
        s += " Лош ден иска повече от пълна батерия: ще трябва зареждане по пътя."
    if preheat_off:
        s += " Утре е почивен ден: изключи затоплянето."
    return s


def _running_text(a: Advice, disp: tuple[float, float]) -> str:
    """The message part of a running charge (#61), in car-screen %."""
    z1, dep = a.reach_at
    s = f" Зарежда сега на {LEVEL_BG[a.now_level]} от {a.now_since:%H:%M}."
    if a.reach_departure is None:  # departure is past
        return s
    s += " Без промяна: около"
    if dep != z1 and a.reach_zone_end is not None:
        s += f" {on_screen(a.reach_zone_end, disp):.0f} % на екрана в {z1:%H:%M},"
    s += f" {on_screen(a.reach_departure, disp):.0f} % на екрана в {dep:%H:%M}"
    s += f" (нужни {on_screen(a.target, disp):.0f} %)."
    if a.reach_departure < a.target:
        s += f" Не стига: смени на {LEVEL_BG[a.change_to]}." if a.change_to else " Не стига."
    if a.day_tariff:
        s += " Част от зареждането е в дневна тарифа."
    return s


def holiday_set(country: str | None, days_off: tuple[str, ...], years: range) -> set[date]:
    """Official holidays of a country (python-holidays) plus extra days off."""
    out = {date.fromisoformat(d) for d in days_off}
    if country:
        import holidays

        out |= set(holidays.country_holidays(country, years=years))
    return out


def plan(
    r: Result,
    tz: ZoneInfo,
    now: int,
    soc_now: float | None,
    kwh_per_pct: float,
    hols: set[date],
    departure: str | None = None,
    reserve_pct: float = 10.0,
    preheat: bool = False,
    departures: dict[str, str | None] | None = None,
    ranges=(),
    step_min: int = STEP_MIN,
    levels=LEVELS,
    disp: tuple[float, float] = DISPLAY,
    running: tuple[float, datetime] | None = None,
    night_temp=None,
    ref_c: float = REF_C,
    planned: dict[date, list[float]] | None = None,
) -> dict | None:
    """Fill r.forecasts (the scored last days) and return the advice for the
    next morning: tomorrow in the evening, today after midnight.

    The pool takes the days up to the one before that morning, so in the
    evening today's trips count. Then the evening forecast is the same as
    the back-test's forecast for that day.

    night_temp(zone) gives the forecast mean outside °C of the night zone,
    or None; the level kW are scaled to it from ref_c (#36).

    planned: per day the km of each planned trip (#19). Only those of the
    morning's day count; their kWh come on top of the normal and the bad day."""
    local = datetime.fromtimestamp(now / 1000, tz)
    today = local.date()
    past = daily_need(r, tz, today - timedelta(days=1))
    picks, r.forecast_tries = pick(past, hols, ranges)
    r.rhythm = {"hols": hols, "ranges": ranges, "picks": picks}
    # The effects model (#25): today's rule plus the effects of the key
    # families that win the walk-forward back-test; none: today's rule.
    hist = backtest(past, hols, len(past), ranges, picks)
    keys, rows = select(hist)
    fs, m = walk(hist, keys)
    r.forecast_effects = {"keys": keys, "rows": rows, "table": m.table()}
    last = max(past) if past else today
    r.forecasts = [f for f in fs if f.day > last - timedelta(days=SCORE_DAYS)]
    for f in r.forecasts:
        f.start = day_start(f.day, tz)
    day = advice_day(local)
    need = daily_need(r, tz, min(day - timedelta(days=1), today))
    f = forecast(need, day, hols, ranges, picks)
    if f is None or soc_now is None:
        return None
    if keys:
        for d in sorted(set(need) - set(past)):  # today, in the evening
            b = forecast(need, d, hols, ranges, picks)
            if b is not None:
                m.learn(d, b.day_type, need[d] - b.normal_kwh)
        effects = m.of(day, f.day_type)
        f = shifted(f, sum(effects))
    else:
        effects = []
    per_km = kwh_per_km(r, now)
    if kms := (planned or {}).get(day):
        kwh = sum(kms) * per_km
        f = replace(
            f,
            normal_kwh=f.normal_kwh + kwh,
            bad_kwh=f.bad_kwh + kwh,
            plans=len(kms),
            plan_kwh=kwh,
        )
    # The departure of the day type; else the default. None: the zone end.
    hhmm = (departures or {}).get(f.day_type, departure)
    dep = datetime.combine(day, time.fromisoformat(hhmm), tz) if hhmm else None
    zone = night_zone(day - timedelta(days=1), tz)
    temp_c = night_temp(zone) if night_temp else None
    levels = at_temp(levels, temp_c, ref_c)
    a = advise(
        soc_now, f.bad_kwh, kwh_per_pct, zone, dep, reserve_pct, local, step_min, levels, running
    )
    preheat_off = preheat and f.day_type == "holiday"
    out = {
        "day": day.isoformat(),
        "day_type": f.day_type,
        "normal_kwh": round(f.normal_kwh, 1),
        "bad_kwh": round(f.bad_kwh, 1),
        "plans": f.plans,
        "plan_kwh": round(f.plan_kwh, 1),
        "soc_now": round(soc_now, 1),
        "target": a.target,
        "level": a.level,
        "start": a.start.isoformat() if a.start else None,
        "end": a.end.isoformat() if a.end else None,
        "departure": dep.isoformat() if dep else None,
        "capped": a.capped,
        "preheat_off": preheat_off,
        "night_temp_c": None if temp_c is None else round(temp_c, 1),
        **running_json(a),
        "message": message(f, soc_now, a, preheat_off, disp=disp),
        "made_at": local.isoformat(timespec="seconds"),  # stays in on_request (#128)
        "effects": [
            {"key": k, "value": v[1], "effect_kwh": round(e, 1)}
            for k, v, e in zip(keys, m.values(day, f.day_type), effects, strict=True)
        ],
        "score": score(r.forecasts),
    }
    r.advice_ctx = {
        "advice": out,
        "forecast": f,
        "zone": zone,
        "departure": dep,
        "kwh_per_pct": kwh_per_pct,
        "reserve_pct": reserve_pct,
        "step_min": step_min,
        "levels": levels,
        "disp": disp,
        "kwh_per_km": per_km,
    }
    return out


def running_json(a: Advice) -> dict:
    """The advice JSON fields of a running charge (#61); BMS %."""
    return {
        "charging_now": a.charging_now,
        "now_level": a.now_level,
        "now_since": a.now_since.isoformat() if a.now_since else None,
        "reach_zone_end": None if a.reach_zone_end is None else round(a.reach_zone_end, 1),
        "reach_departure": None if a.reach_departure is None else round(a.reach_departure, 1),
    }


def kwh_per_km(r: Result, now: int, days: int = POOL_DAYS) -> float:
    """Battery kWh per km of the trips in the last days (journeys marked
    "not me" are left out); DEFAULT_KWH_PER_KM when they have no km."""
    skip = _skip(r)
    since = now - days * 86_400_000
    ts = [t for t in r.trips if id(t) not in skip and t.start >= since and t.km and t.kwh]
    km = sum(t.km for t in ts)
    return sum(t.kwh for t in ts) / km if km else DEFAULT_KWH_PER_KM


def advice_day(local: datetime) -> date:
    """The day an advice made at this local time is for: after 12:00
    tomorrow, before it today."""
    return (local + timedelta(hours=12)).date()


def advice_age_s(advice: dict, now: datetime) -> float:
    """Seconds since the recompute that made this advice (#128)."""
    return (now - datetime.fromisoformat(advice["made_at"])).total_seconds()


def on_request(ctx: dict, soc: float | None, km_home: float | None, now: datetime) -> dict:
    """The advice of the last recompute, made again for the SoC at arrival
    home and for now (#27). Cheap: the forecast is not made again."""
    base = ctx["advice"]
    soc = base["soc_now"] if soc is None else soc
    kpp = ctx["kwh_per_pct"]
    used = (km_home or 0.0) * DETOUR * ctx["kwh_per_km"]
    arrival = max(soc - used / kpp, 0.0)
    f = ctx["forecast"]
    a = advise(
        arrival,
        f.bad_kwh,
        kpp,
        ctx["zone"],
        ctx["departure"],
        ctx["reserve_pct"],
        now,
        ctx["step_min"],
        ctx.get("levels", LEVELS),
    )  # no running charge: the car is on the way home
    return {
        **base,
        "soc_now": round(soc, 1),
        "soc_arrival": round(arrival, 1),
        "computed_at": now.isoformat(),
        "target": a.target,
        "level": a.level,
        "start": a.start.isoformat() if a.start else None,
        "end": a.end.isoformat() if a.end else None,
        "capped": a.capped,
        **running_json(a),
        "message": message(
            f, arrival, a, base["preheat_off"], arrival=True, disp=ctx.get("disp", DISPLAY)
        ),
    }
