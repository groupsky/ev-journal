"""Xweather quota shared by the road check and the car proxy."""

import hashlib
import json
import sqlite3
import sys
import threading
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

QUOTA_HEADER = "x-ratelimit-remaining-period"
HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS


def remaining(headers):
    try:
        return int(headers[QUOTA_HEADER])
    except (KeyError, ValueError, TypeError):
        return None


def reset_time(headers):
    value = headers.get("x-ratelimit-reset-period") or headers.get("x-ratelimit-reset")
    if not value:
        return None
    try:
        t = int(value)
        return t if t >= 10**12 else t * 1000
    except ValueError:
        pass
    for parse in (datetime.fromisoformat, parsedate_to_datetime):
        try:
            t = parse(value)
            if t.tzinfo is None:  # Xweather gives the time in GMT
                t = t.replace(tzinfo=UTC)
            return int(t.timestamp() * 1000)
        except (ValueError, TypeError, OverflowError):
            pass
    return None


@dataclass
class Reading:
    left: int | None = None
    reset: int | None = None
    start: int | None = None
    initial: int | None = None
    warned: bool = False


class Quota:
    def __init__(self, pairs, path=None, notify=None):
        self.pairs = pairs
        self.notify = notify
        self.lock = threading.Lock()
        self.events = []  # status messages to send after the lock is free
        self.active = 0
        self.invalid = {}  # key index: skip it until (ms)
        self.readings = [Reading() for _ in pairs]
        self.db = None
        if path:
            self.db = sqlite3.connect(path, check_same_thread=False)
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS road_quota (account TEXT PRIMARY KEY, reading TEXT)"
            )
            active = self.db.execute(
                "SELECT reading FROM road_quota WHERE account='active'"
            ).fetchone()
            for i, (name, _) in enumerate(pairs):
                account = hashlib.sha256(name.encode()).hexdigest()
                if active and active[0] == account:
                    self.active = i
                row = self.db.execute(
                    "SELECT reading FROM road_quota WHERE account=?", (account,)
                ).fetchone()
                if row:
                    self.readings[i] = Reading(**json.loads(row[0]))

    def current(self, i, now):
        r = self.readings[i]
        if r.reset is not None and now >= r.reset:
            self.readings[i] = r = Reading()
        return r

    def status(self, i, event):
        print(f"ev-journal: Xweather key {i + 1} {event}", file=sys.stderr)
        self.events.append({"key": i + 1, "status": event})

    def publish(self, events):
        for msg in events if self.notify else ():
            try:
                self.notify(msg)
            except Exception:
                print("ev-journal: road quota status publish failed", file=sys.stderr)

    def save(self, i):
        if not self.db:
            return
        account = hashlib.sha256(self.pairs[i][0].encode()).hexdigest()
        rows = [("active", account), (account, json.dumps(asdict(self.readings[i])))]
        try:
            with self.db:
                self.db.executemany("INSERT OR REPLACE INTO road_quota VALUES (?,?)", rows)
        except sqlite3.Error as e:  # keep the answer already paid for
            print(f"ev-journal: road quota not saved: {e}", file=sys.stderr)

    def record(self, i, now, headers, cost, exhausted):
        r = self.current(i, now)
        reset = reset_time(headers)
        if reset and reset > now:
            r.reset = reset
        if not r.reset:
            r.reset = now + HOUR_MS  # retry after an hour without a usable header
        left = remaining(headers)
        if exhausted:
            r.left = 0
        elif left is not None:
            r.left = left
        elif r.left is not None:
            r.left -= cost
        if r.left is not None and r.initial is None:
            r.initial, r.start = r.left, now
        # A day of use at least: one check just before another says nothing about the rate.
        if r.left and r.start is not None and now - r.start >= DAY_MS and not r.warned:
            # At the observed rate, will the use empty all keys before the reset?
            lefts = [self.current(k, now).left for k in self.usable(now)]
            if None not in lefts and (r.initial - r.left) * (r.reset - now) > sum(lefts) * (
                now - r.start
            ):
                r.warned = True
                self.status(i, "running_low")
        self.save(i)

    def usable(self, now):
        return [i for i in range(len(self.pairs)) if self.invalid.get(i, 0) <= now]

    def ask(self, call, now, cost, reserve):
        """Serialize selection and debit so two callers cannot spend the same balance."""
        events = []
        try:
            with self.lock:
                try:
                    return self._ask(call, now, cost, reserve)
                finally:
                    events, self.events = self.events, []
        finally:
            self.publish(events)

    def _ask(self, call, now, cost, reserve):
        balance, busy = 0, False
        usable = self.usable(now)
        for i in list(usable):
            left = self.current(i, now).left
            if left is not None and left < cost:
                balance = max(balance, left)
                continue
            # The reserve counts all keys: a nearly empty first key must
            # not stop the detail while the next key is full.
            lefts = [self.current(k, now).left for k in usable]
            if reserve and None not in lefts and sum(lefts) - cost < reserve:
                return left, None
            headers, data = call(self.pairs[i])
            error = data.get("error") if isinstance(data, dict) else None
            code = error.get("code") if isinstance(error, dict) else None
            if code in (401, 403):
                self.invalid[i] = now + HOUR_MS
                usable.remove(i)
                print(f"ev-journal: Xweather key {i + 1} rejected ({code})", file=sys.stderr)
                continue
            if code == "maxhits_min":  # not used up: only too many calls this minute
                busy = True
                continue
            exhausted = code == "maxhits"
            self.record(i, now, headers, cost, exhausted)
            if not exhausted:
                if self.active != i:
                    self.active = i
                    self.status(i, "switched")
                return self.readings[i].left, data
        if busy:
            raise RuntimeError("Xweather minute limit")
        if not usable:
            raise RuntimeError("Xweather accepts no key")
        i = self.active if self.active in usable else usable[-1]  # not a key just rejected
        last = self.current(i, now)
        if not reserve and not last.warned:  # no summary: say it once, also when use was fast
            last.warned = True
            self.status(i, "used_up")
            self.save(i)
        return balance, None
