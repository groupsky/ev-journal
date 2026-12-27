"""Planned trips: a saved route or a place for a day (#19).

Rules: docs/forecast.md ("Planned trips").
"""

import json
import sqlite3
from datetime import date

from ev_journal import places
from ev_journal.forecast import DETOUR
from ev_journal.geo import dist_m


def init(db: sqlite3.Connection) -> None:
    db.execute(
        "CREATE TABLE IF NOT EXISTS plans (id TEXT PRIMARY KEY, day TEXT NOT NULL,"
        " route_id TEXT, place_id TEXT, created_at INTEGER NOT NULL)"
    )


def km(db: sqlite3.Connection, plan) -> float | None:
    """Road km from home along the places of the plan and back home. None
    when the route, one of its places or the home place is gone."""
    ids = [plan["place_id"]]
    if plan["route_id"] is not None:
        row = db.execute(
            "SELECT place_ids FROM routes WHERE id = ? AND deleted = 0", (plan["route_id"],)
        ).fetchone()
        if row is None:
            return None
        ids = json.loads(row["place_ids"])
    known = {p.id: p for p in places.all_places(db)}
    homes = sorted((p for p in known.values() if p.kind == "home"), key=lambda p: p.id)
    if not homes or any(i not in known for i in ids):
        return None
    way = [homes[0], *(known[i] for i in ids), homes[0]]
    metres = sum(dist_m(a.lat, a.lon, b.lat, b.lon) for a, b in zip(way, way[1:], strict=False))
    return metres / 1000 * DETOUR


def km_by_day(db: sqlite3.Connection, first: date) -> dict[date, list[float]]:
    """The km of each plan from the day first on. A plan without km is left out."""
    out: dict[date, list[float]] = {}
    for p in db.execute("SELECT * FROM plans WHERE day >= ?", (first.isoformat(),)).fetchall():
        d = km(db, p)
        if d is not None:
            out.setdefault(date.fromisoformat(p["day"]), []).append(d)
    return out
