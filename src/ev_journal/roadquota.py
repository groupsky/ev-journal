"""Xweather quota shared by the road check and the car proxy."""

import hashlib
import json
import sqlite3
import sys
import threading
from dataclasses import asdict, dataclass
from datetime import datetime

QUOTA_HEADER = "x-ratelimit-remaining-period"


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
        try:
            return int(datetime.fromisoformat(value).timestamp() * 1000)
        except (ValueError, OverflowError):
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
        self.active = 0
        self.invalid = set()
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
        if self.notify:
            try:
                self.notify({"key": i + 1, "status": event})
            except Exception:
                print("ev-journal: road quota status publish failed", file=sys.stderr)

    def record(self, i, now, headers, cost, exhausted):
        r = self.current(i, now)
        reset = reset_time(headers)
        if reset and reset > now:
            r.reset = reset
        if not r.reset:
            r.reset = now + 3600000  # retry after an hour without a usable header
        left = remaining(headers)
        if exhausted:
            r.left = 0
        elif left is not None:
            r.left = left
        elif r.left is not None:
            r.left -= cost
        if r.left is not None and r.initial is None:
            r.initial, r.start = r.left, now
        if r.left and r.start is not None and now > r.start and not r.warned:
            # At the observed rate, will usage exceed the balance before reset?
            if (r.initial - r.left) * (r.reset - now) > r.left * (now - r.start):
                r.warned = True
                self.status(i, "running_low")
        if self.db:
            account = hashlib.sha256(self.pairs[i][0].encode()).hexdigest()
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO road_quota VALUES ('active',?)", (account,))
                self.db.execute(
                    "INSERT OR REPLACE INTO road_quota VALUES (?,?)",
                    (account, json.dumps(asdict(r))),
                )

    def ask(self, call, now, cost, reserve):
        """Serialize selection and debit so two callers cannot spend the same balance."""
        with self.lock:
            balance = 0
            for i, pair in enumerate(self.pairs):
                if i in self.invalid:
                    continue
                left = self.current(i, now).left
                if left == 0:
                    continue
                if left is not None and left < cost and not reserve:
                    balance = max(balance, left)
                    continue
                if left is not None and left - cost < reserve:
                    return left, None
                if self.active != i:
                    self.active = i
                    self.status(i, "switched")
                headers, data = call(pair)
                error = data.get("error") if isinstance(data, dict) else None
                code = error.get("code") if isinstance(error, dict) else None
                if code in (401, 403):
                    self.invalid.add(i)
                    print(f"ev-journal: Xweather key {i + 1} rejected ({code})", file=sys.stderr)
                    continue
                exhausted = code == "maxhits"
                self.record(i, now, headers, cost, exhausted)
                if not exhausted:
                    return self.readings[i].left, data
            return balance, None
