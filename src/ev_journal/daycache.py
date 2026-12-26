"""Rows per local day, made from raw car frames once and then kept.

A day that is over does not change. So each day before yesterday is read
once and its row is stored in SQLite (NULL for a day without car data).
Yesterday and today are read on each request and never stored.
"""

import json
import sqlite3
import threading
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo


def init(db: sqlite3.Connection) -> None:
    db.execute(
        "CREATE TABLE IF NOT EXISTS day_rows (series TEXT NOT NULL, day TEXT NOT NULL,"
        " version INTEGER NOT NULL, data TEXT, PRIMARY KEY (series, day))"
    )


class DayCache:
    """One series of day rows.

    rows(start_ms, end_ms) gives {day: row} of a window; a row is plain JSON.
    It can read more than the window: other days are left out.
    Raise version when the rules of a series change: the stored days of an
    older version are then made again on the next request.
    """

    def __init__(
        self,
        db_path: Path,
        tz: ZoneInfo,
        series: str,
        version: int,
        rows: Callable[[int, int], dict[str, dict]],
        now: Callable[[], float] = time.time,
    ):
        self.db_path, self.tz, self.rows, self.now = db_path, tz, rows, now
        self.series, self.version = series, version
        self.lock = threading.Lock()

    def _ms(self, d: date) -> int:
        return int(datetime(d.year, d.month, d.day, tzinfo=self.tz).timestamp() * 1000)

    def _read(self, first: date, last: date) -> dict[str, dict]:
        got = self.rows(self._ms(first), self._ms(last + timedelta(days=1)))
        return {k: v for k, v in got.items() if first.isoformat() <= k <= last.isoformat()}

    def today(self) -> date:
        return datetime.fromtimestamp(self.now(), self.tz).date()

    def days(self, first: date, last: date) -> dict[str, dict]:
        """Rows of the days first..last that have car data, oldest first."""
        today = self.today()
        last = min(last, today)
        fresh = today - timedelta(days=1)  # from here on: read again, not stored
        out: dict[str, dict] = {}
        with self.lock:
            conn = sqlite3.connect(self.db_path)
            try:
                init(conn)
                have = dict(
                    conn.execute(
                        "SELECT day, data FROM day_rows WHERE series = ? AND version = ?"
                        " AND day BETWEEN ? AND ?",
                        (self.series, self.version, first.isoformat(), last.isoformat()),
                    ).fetchall()
                )
                missing = [
                    first + timedelta(days=i)
                    for i in range((min(last, fresh - timedelta(days=1)) - first).days + 1)
                    if (first + timedelta(days=i)).isoformat() not in have
                ]
                months: dict[tuple[int, int], list[date]] = {}
                for d in missing:
                    months.setdefault((d.year, d.month), []).append(d)
                for ds in months.values():  # one read per month
                    got = self._read(ds[0], ds[-1])
                    with conn:
                        for d in ds:
                            row = got.get(d.isoformat())
                            have[d.isoformat()] = json.dumps(row) if row else None
                            conn.execute(
                                "INSERT OR REPLACE INTO day_rows VALUES (?, ?, ?, ?)",
                                (self.series, d.isoformat(), self.version, have[d.isoformat()]),
                            )
            finally:
                conn.close()
        for key, data in have.items():
            if data:
                out[key] = json.loads(data)
        if last >= fresh:
            out.update(self._read(max(first, fresh), last))
        return dict(sorted(out.items()))
