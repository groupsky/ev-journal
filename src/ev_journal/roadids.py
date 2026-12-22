"""Which Xweather forecast id each place belongs to (#80).

All points with the same id have the same forecast, so one paid point per id
is enough. A place is a cell of about 100 m. The links are on disk, in the
same SQLite file as places. The timelines are in memory, for 15 minutes.
"""

import math
import sqlite3
import sys
import threading

SCHEMA = """
CREATE TABLE IF NOT EXISTS road_ids (y INTEGER NOT NULL, x INTEGER NOT NULL,
  id TEXT NOT NULL, lat REAL NOT NULL, lon REAL NOT NULL, seen_at INTEGER NOT NULL,
  PRIMARY KEY (y, x, id));
"""
CELL_DEG = 0.0009  # of latitude: about 100 m
LINK_MS = 7 * 86_400_000  # ask again after this: a wrong link could hide ice
TIMELINE_MS = 15 * 60_000


def cell(lat: float, lon: float) -> tuple[int, int]:
    y = math.floor(lat / CELL_DEG)
    return y, math.floor(lon * math.cos(math.radians(y * CELL_DEG)) / CELL_DEG)


class RoadIds:
    """The links and the timelines. Used by the API threads and the loop."""

    def __init__(self, path=":memory:"):
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.executescript(SCHEMA)
        self._lock = threading.Lock()
        self._timelines: dict[tuple[str, str], tuple[int, list]] = {}

    def link(self, lat: float, lon: float, now_ms: int) -> str | None:
        """The id of this place; None: ask it (unknown, two ids, or not
        checked for 7 days)."""
        with self._lock:
            rows = self._db.execute(
                "SELECT id, seen_at FROM road_ids WHERE y = ? AND x = ?", cell(lat, lon)
            ).fetchall()
        if len(rows) != 1 or now_ms - rows[0][1] >= LINK_MS:
            return None
        return rows[0][0]

    def learn(self, seen: list[tuple[float, float, str | None]], now_ms: int) -> None:
        """Keep the ids Xweather gave for (lat, lon, id); id None: no road
        data. The same point with a new id replaces its old link. Another
        point of the cell with another id makes a place with two ids."""
        try:
            with self._lock, self._db:
                for lat, lon, fid in seen:
                    y, x = cell(lat, lon)
                    p = (round(lat, 5), round(lon, 5))
                    if fid is None:  # a single link is wrong now; two ids stay two
                        self._db.execute(
                            "DELETE FROM road_ids WHERE y = ? AND x = ? AND 1 ="
                            " (SELECT count(*) FROM road_ids WHERE y = ? AND x = ?)",
                            (y, x, y, x),
                        )
                        continue
                    self._db.execute(
                        "DELETE FROM road_ids WHERE y = ? AND x = ? AND lat = ? AND lon = ?",
                        (y, x, *p),
                    )
                    self._db.execute(
                        "INSERT OR REPLACE INTO road_ids VALUES (?, ?, ?, ?, ?, ?)",
                        (y, x, fid, *p, now_ms),
                    )
        except sqlite3.Error as e:  # keep the answer already paid for
            print(f"ev-journal: road ids not saved: {e!r}", file=sys.stderr)

    def timeline(self, kind: str, fid: str, now_ms: int) -> list:
        """The forecast periods of this id, [] when none is fresh."""
        at, periods = self._timelines.get((kind, fid), (0, []))
        return periods if now_ms - at < TIMELINE_MS else []

    def keep(self, kind: str, fid: str, periods: list, now_ms: int) -> None:
        with self._lock:
            old = self._timelines.get((kind, fid))
            if old and old[0] == now_ms and len(old[1]) >= len(periods):
                return  # several points of one call: the longest timeline wins
            fresh = {k: v for k, v in self._timelines.items() if now_ms - v[0] < TIMELINE_MS}
            self._timelines = fresh | {(kind, fid): (now_ms, periods)}
