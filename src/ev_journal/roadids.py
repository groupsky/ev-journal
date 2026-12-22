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
  lat REAL NOT NULL, lon REAL NOT NULL, id TEXT NOT NULL, seen_at INTEGER NOT NULL,
  PRIMARY KEY (y, x, lat, lon));
"""
NO_DATA = ""  # the id of a point without road data (#83)
CELL_DEG = 0.0009  # of latitude: about 100 m
LINK_MS = 7 * 86_400_000  # ask again after this: a wrong link could hide ice
TIMELINE_MS = 15 * 60_000


def cell(lat: float, lon: float) -> tuple[int, int]:
    lat, lon = round(lat, 6), round(lon, 6)  # as sent to Xweather
    y = math.floor(lat / CELL_DEG)
    return y, math.floor(lon * math.cos(math.radians(y * CELL_DEG)) / CELL_DEG)


class RoadIds:
    """The links and the timelines. Used by the API threads and the loop."""

    def __init__(self, path=":memory:"):
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.executescript(SCHEMA)
        self._lock = threading.Lock()
        self._timelines: dict[tuple[str, str], tuple[int, float, list]] = {}

    def link(self, lat: float, lon: float, now_ms: int) -> str | None:
        """The id of this place, NO_DATA when it has no road data; None: ask
        it (unknown, two ids, or not checked for 7 days)."""
        try:
            with self._lock:
                rows = self._db.execute(
                    "SELECT id, max(seen_at) FROM road_ids WHERE y = ? AND x = ? GROUP BY id",
                    cell(lat, lon),
                ).fetchall()
        except sqlite3.Error as e:
            print(f"ev-journal: road ids not read: {e!r}", file=sys.stderr)
            return None
        if len(rows) != 1 or now_ms - rows[0][1] >= LINK_MS:
            return None
        return rows[0][0]

    def learn(self, seen: list[tuple[float, float, str | None]], now_ms: int) -> None:
        """Keep the ids Xweather gave for (lat, lon, id); id NO_DATA: no road
        data; None: not known (an error), so ask this point again. Each point
        asked keeps its last id. A place has one id only when all its points
        have the same."""
        try:
            with self._lock, self._db:
                for lat, lon, fid in seen:
                    y, x = cell(lat, lon)
                    p = (round(lat, 6), round(lon, 6))
                    if fid is None:  # keep the row: a place with two ids stays one
                        self._db.execute(
                            "UPDATE road_ids SET seen_at = 0"
                            " WHERE y = ? AND x = ? AND lat = ? AND lon = ?",
                            (y, x, *p),
                        )
                        continue
                    self._db.execute(
                        "INSERT OR REPLACE INTO road_ids VALUES (?, ?, ?, ?, ?, ?)",
                        (y, x, *p, fid, now_ms),
                    )
        except sqlite3.Error as e:  # keep the answer already paid for
            print(f"ev-journal: road ids not saved: {e!r}", file=sys.stderr)

    def timeline(self, kind: str, fid: str, at_s: float, now_ms: int) -> list:
        """The forecast periods of this id when a fresh timeline starts at or
        before at_s, else []."""
        asked, start_s, periods = self._timelines.get((kind, fid), (0, 0, []))
        return periods if now_ms - asked < TIMELINE_MS and start_s <= at_s else []

    def keep(self, kind: str, fid: str, start_s: float, periods: list, now_ms: int) -> None:
        """Keep the timeline asked from start_s on."""
        with self._lock:
            fresh = {k: v for k, v in self._timelines.items() if now_ms - v[0] < TIMELINE_MS}
            old = fresh.get((kind, fid))
            new = (now_ms, start_s, periods)
            if old and old[1] < start_s:  # keep the earlier steps, with their age
                before = [p for p in old[2] if p.get("timestamp", 0) < start_s]
                new = (old[0], old[1], before + periods)
            self._timelines = fresh | {(kind, fid): new}
