"""The advice of each evening, kept as it was made (#9).

Rules: docs/forecast.md ("The advice of each evening").
"""

import sqlite3
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from ev_journal.forecast import advice_day

ON_TIME_MS = 10 * 60_000  # a plug check later than this may see a charge that has started
COLUMNS = (
    "made_ts",
    "said",
    "day_type",
    "normal_kwh",
    "bad_kwh",
    "target",
    "level",
    "start",
    "end",
)


def init(db: sqlite3.Connection) -> None:
    db.execute(
        "CREATE TABLE IF NOT EXISTS evening_advice (day TEXT PRIMARY KEY, made_ts INTEGER NOT NULL,"
        " said TEXT NOT NULL, day_type TEXT, normal_kwh REAL, bad_kwh REAL, target REAL,"
        ' level TEXT, start TEXT, "end" TEXT)'
    )


def closes_at(day: date, plug_check_at: str | None, tz: ZoneInfo) -> int:
    """The time (ms) the evening before day is over: the plug check time, or
    midnight without a plug check. A check time before 12:00 is on day itself."""
    t = time.fromisoformat(plug_check_at or "00:00")
    at = datetime.combine(day - timedelta(days=1) if t.hour >= 12 else day, t, tz)
    return int(at.timestamp() * 1000)


def said(advice: dict | None) -> str:
    if advice is None:
        return "no_advice"
    if advice["level"] is not None:
        return "charge"
    return "no_time" if advice["capped"] else "no_charge_needed"


def keep(
    db: sqlite3.Connection,
    advice: dict | None,
    now: int,
    plug_check_at: str | None,
    tz: ZoneInfo,
    check: bool = False,
) -> None:
    """Keep the advice for its morning. A later one of the same evening replaces
    it; after closes_at only the plug check itself (check) still may, once. A
    late check, after a restart, only fills a missing row."""
    made = datetime.fromisoformat(advice["made_at"]) if advice else None
    made_ts = int(made.timestamp() * 1000) if made else now
    day = advice_day(datetime.fromtimestamp(made_ts / 1000, tz))
    end = closes_at(day, plug_check_at, tz)
    if made_ts >= end and not check:
        return
    row = {**(advice or {}), "made_ts": made_ts, "said": said(advice)}
    cols = ", ".join(f'"{c}"' for c in COLUMNS)
    new = ", ".join(f'"{c}" = excluded."{c}"' for c in COLUMNS)
    db.execute(
        f"INSERT INTO evening_advice (day, {cols}) VALUES (?{', ?' * len(COLUMNS)})"
        f" ON CONFLICT (day) DO UPDATE SET {new} WHERE evening_advice.made_ts < ?",
        (day.isoformat(), *(row.get(c) for c in COLUMNS), end if made_ts < end + ON_TIME_MS else 0),
    )
    db.commit()


def by_day(db: sqlite3.Connection) -> dict[date, dict]:
    return {
        date.fromisoformat(r["day"]): {c: r[c] for c in COLUMNS}
        for r in db.execute("SELECT * FROM evening_advice")
    }
