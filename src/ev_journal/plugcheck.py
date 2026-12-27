"""The evening plug check (#43).

At EVJ_PLUG_CHECK_AT a notice goes out when a charge is needed (or there is
no advice), the car is at home and it is not known to be plugged in.
Rules: docs/forecast.md#plug-check.
"""

import sqlite3
from collections.abc import Callable
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from ev_journal.homecharge import ON_W

KIND = "plug_check"
LATE_MS = 2 * 3_600_000  # a start this soon after the check time still does the check
TEXT_OUT = "Колата не е включена за зареждане."
TEXT_UNKNOWN = "Не виждам дали колата е включена."
TEXT_NO_ADVICE = "Не знам дали е нужно зареждане: нивото на батерията не е известно."


def next_at(now: int, hhmm: str, tz: ZoneInfo) -> int:
    """The next time (ms) after now when the local clock shows hhmm."""
    local = datetime.fromtimestamp(now / 1000, tz)
    at = datetime.combine(local.date(), time.fromisoformat(hhmm), tz)
    if at.timestamp() * 1000 <= now:
        at = datetime.combine(local.date() + timedelta(days=1), time.fromisoformat(hhmm), tz)
    return int(at.timestamp() * 1000)


def plug_state(frames: list[tuple[int, bool]], meter_w: list[float | None]) -> str:
    """plugged, out or unknown, from the car frames since the trip end
    ((time, cable in)) and the charger meter power since then (W).

    Charging power says plugged. No power says nothing: the car's timer may
    start later. Else the last frame decides; none: unknown."""
    if any(w is not None and w > ON_W for w in meter_w):
        return "plugged"
    if not frames:
        return "unknown"
    return "plugged" if max(frames)[1] else "out"


def decide(advice: dict | None, at_home: bool, state: str) -> tuple[str | None, str]:
    """(notice text or None, the reason). No advice is not "no charge needed" (#116)."""
    if advice and advice.get("level") is None:
        return None, "no charge needed"
    need, message = (
        ("charge needed", advice["message"]) if advice else ("no advice", TEXT_NO_ADVICE)
    )
    if not at_home:
        return None, f"{need}, the car is not at home (or the place is unknown)"
    if state == "plugged":
        return None, f"{need}, the car is plugged in"
    head = TEXT_OUT if state == "out" else TEXT_UNKNOWN
    return f"{head} {message}", f"{need}, car at home, plug {state}"


def notice(evening: str, t_iso: str, text: str) -> dict:
    """The notice for one evening (local date). Its id is stable for that evening."""
    return {"id": f"{KIND}:{evening}", "kind": KIND, "time": t_iso, "text": text}


def no_advice_key(trip_start: int) -> str:
    """Kept in the store with the notice without an advice: one per last trip (#116)."""
    return f"{KIND}:no_advice:{trip_start}"


def was_sent(db: sqlite3.Connection, *keys: str | None) -> bool:
    """One of these ids or keys is in the store."""
    return any(db.execute("SELECT 1 FROM notices WHERE id = ?", (k,)).fetchone() for k in keys)


def send(
    db: sqlite3.Connection,
    n: dict,
    publish: Callable[[dict], None],
    now: int,
    once: str | None = None,
) -> bool:
    """Publish a notice once: an id in the store is never sent again. once: a
    second key that must not be in the store, and is kept there too."""
    keys = [n["id"]] + ([once] if once else [])
    if was_sent(db, *keys):
        return False
    publish(n)
    db.executemany("INSERT INTO notices (id, time) VALUES (?, ?)", [(k, now) for k in keys])
    db.commit()
    return True
