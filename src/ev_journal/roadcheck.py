"""Road check before the next likely trip (#55).

A set time before the next likely trip, ask the road weather along its usual
way: Xweather road weather where it has road data, a free Open-Meteo
estimate where it has none. The result has the worst level and the points
that are not GREEN, by km from the start. No place or road names.
"""

import json
import math
import re
import sys
import time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime
from urllib.error import HTTPError

from ev_journal.geo import dist_m
from ev_journal.roadids import NO_DATA, RoadIds
from ev_journal.roadquota import Quota, remaining

XWEATHER = "https://data.api.xweather.com/roadweather"
OPEN_METEO = "https://api.open-meteo.com/v1/forecast"
LEVELS = ("GREEN", "YELLOW", "RED")
STEP_M = 1000.0  # one point per km along the way
MINDIST = "100m"  # always sent: Xweather skips points closer than 1 km by default
DETAIL_COST = 5  # roadweather/conditions costs 5 accesses per point
SHARE_S = 30 * 60  # a shared timeline counts for a point this near one of its periods
HOUR_S = 3600  # the longest forecast step: a GREEN further away says nothing (#112)
METEO_BATCH = 50  # points per Open-Meteo call


@dataclass(frozen=True)
class Rules:
    """The estimate rules where Xweather has no road data. The car app uses
    the same first rules; keep them in step."""

    ice_yellow_c: float = 2.0  # air at or below this, with wet or near dew point
    ice_red_c: float = 0.0  # air at or below this, with precipitation
    dew_gap_c: float = 1.0  # dew point within this of the air
    precip_hours: int = 6
    fog_yellow_m: float = 1000.0  # visibility under this
    fog_red_m: float = 200.0


DEFAULT_RULES = Rules()


def due_at(trip: dict, lead_min: int) -> int | None:
    """When to check for this next trip (ways.next_trip), ms; None: no
    likely trip, or no usual way to check."""
    if not trip.get("found") or not trip.get("way"):
        return None
    return int(datetime.fromisoformat(trip["start"]).timestamp() * 1000) - lead_min * 60_000


def trip_key(trip: dict) -> tuple:
    return (trip["from"], trip["to"], trip["start"])


def points_along(coords: list, step_m: float = STEP_M) -> list[tuple[float, float, float]]:
    """(km from the start, lat, lon) every step_m along a GeoJSON line of
    [lon, lat], with the first and the last point."""
    if not coords:
        return []
    out = [(0.0, coords[0][1], coords[0][0])]
    done, nxt = 0.0, step_m
    for (lon1, lat1), (lon2, lat2) in zip(coords, coords[1:], strict=False):
        d = dist_m(lat1, lon1, lat2, lon2)
        while d > 0 and nxt <= done + d:
            f = (nxt - done) / d
            out.append((nxt / 1000, lat1 + f * (lat2 - lat1), lon1 + f * (lon2 - lon1)))
            nxt += step_m
        done += d
    if done - out[-1][0] * 1000 > step_m / 2:
        out.append((done / 1000, coords[-1][1], coords[-1][0]))
    return out


class Client:
    """HTTP calls with the outside keys. Errors never carry a key. Each call
    writes one log line: API, size, cost, quota left and time; never the
    URL or the body, so no coordinates and no keys (#70)."""

    def __init__(
        self, fetch, client_id: str | None, secret: str | None, *more_keys: str, quota=None
    ):
        self._fetch = fetch
        self.quota = quota or Quota([(client_id, secret)])
        self._keys = [k for k in (*more_keys, *(v for pair in self.quota.pairs for v in pair)) if k]

    def get(
        self,
        url: str,
        body: list | dict | None = None,
        api: str = "?",
        n: int = 1,
        cost: int | None = None,
        headers: dict | None = None,
    ) -> tuple[dict, object]:
        t0, left, ok = time.monotonic(), None, "failed"
        try:
            if headers:
                got, data = self._fetch(url, body, headers)
            else:
                got, data = self._fetch(url, body)
            got = {k.lower(): v for k, v in got.items()}
            left, ok = remaining(got), "ok"
            return got, data
        except HTTPError as e:
            if api.startswith("xweather") and e.code in (401, 403, 429):
                got = {k.lower(): v for k, v in (e.headers or {}).items()}
                return got, {"error": {"code": _limit(e, got) if e.code == 429 else e.code}}
            raise RuntimeError(f"HTTP error {e.code}") from None
        except Exception as e:
            if api.startswith("xweather"):
                raise RuntimeError(f"Xweather request failed: {type(e).__name__}") from None
            text = re.sub(r"(latitude|longitude)=[^&\s]*", r"\1=***", f"{type(e).__name__}: {e}")
            raise RuntimeError(self._clean(text)) from None
        finally:
            ms = round((time.monotonic() - t0) * 1000)
            print(
                f"ev-journal: call {api} {ok} n={n} cost={n if cost is None else cost}"
                f" quota_left={left} ms={ms}",
                file=sys.stderr,
            )

    def xweather(self, path, body, cost, now, reserve):
        def call(pair):
            q = urllib.parse.urlencode(
                {"client_id": pair[0], "client_secret": pair[1], "mindist": MINDIST}
            )
            api = "xweather" + (path.replace("/", "-") or "-summary")
            return self.get(f"{XWEATHER}{path}/route?{q}", body, api, len(body), cost * len(body))

        return self.quota.ask(call, now, cost * len(body), reserve)

    def _clean(self, text: str) -> str:
        for s in self._keys:
            text = text.replace(s, "***").replace(urllib.parse.quote(s, safe=""), "***")
        return text


def _limit(e: HTTPError, headers: dict) -> str:
    """Which limit a 429 is about: "maxhits" (the period) or "maxhits_min"."""
    try:
        code = json.loads(e.read())["error"]["code"]
    except Exception:  # no JSON: the headers tell
        code = None
    if code in ("maxhits", "maxhits_min"):
        return code
    return "maxhits_min" if remaining(headers) else "maxhits"


def _forecast(feature: dict) -> tuple[str | None, list]:
    """The forecast id and the periods; no periods when there is no road data."""
    props = feature.get("properties") or {}
    req = props.get("request") or {}
    if _skipped(feature) or req.get("success") is False:
        return None, []
    resp = props.get("response")
    if isinstance(resp, list):
        resp = resp[0] if resp else None
    periods = (resp or {}).get("periods") or []
    fid = (resp or {}).get("id")
    return (None if fid is None or not periods else str(fid)), periods


def _no_data(feature: dict) -> bool:
    """Xweather says there is no road data here. False on any other error or
    an empty timeline: that may pass, so it is not remembered."""
    req = (feature.get("properties") or {}).get("request") or {}
    code = (req.get("error") or {}).get("code")
    return not _forecast(feature)[1] and code == "warn_no_data"


def _skipped(feature: dict) -> bool:
    return bool(((feature.get("properties") or {}).get("request") or {}).get("skipped"))


def _nearest(periods: list, at_s: float, within_s: float = float("inf")) -> dict | None:
    """The forecast period nearest at_s, None when none is within within_s."""
    p = min(periods, key=lambda p: abs(p.get("timestamp", 0) - at_s), default=None)
    return p if p and abs(p.get("timestamp", 0) - at_s) <= within_s else None


def _level(period: dict | None) -> int | None:
    """The level index of a road data period; None when it gives no valid one."""
    try:
        lv = int((period or {}).get("summaryIndex"))
    except (TypeError, ValueError):
        return None
    return lv if 0 <= lv < len(LEVELS) else None


def _passed(periods: list, at_s: float, now_s: float) -> dict | None:
    """The summary period for a pass at at_s, the nearest one (#112). When it
    has no level, only a warning within an hour of the pass counts. A GREEN
    one does not count when it is over an hour from the pass (for a pass in
    the past: from the time between the pass and now); a warning does."""
    p = _nearest(periods, at_s)
    if p is not None and _level(p) is None:
        return _nearest([q for q in periods if _level(q)], at_s, HOUR_S)
    if p is None or _level(p) != 0:
        return p
    near = at_s - HOUR_S <= p.get("timestamp", 0) <= max(at_s, now_s) + HOUR_S
    return p if near else None


def _road_body(pts: list, times: list[float], now_ms: int) -> list[dict]:
    return [
        {"p": f"{lat:.6f},{lon:.6f}", "id": str(i), "from": f"+{_from(t, now_ms)}minutes"}
        for i, ((_km, lat, lon), t) in enumerate(zip(pts, times, strict=True))
    ]


def _from(t_ms: float, now_ms: int) -> int:
    """Minutes from now to the forecast step at or before t_ms, so that the
    timeline also fits the points soon after it. Xweather has a step every 15
    minutes for the first 2 hours, then every hour."""
    step = 900_000 if t_ms - now_ms <= 7_200_000 else 3_600_000
    return max(0, math.floor((t_ms // step * step - now_ms) / 60_000))


def _by_id(data: object) -> dict[str, dict]:
    """Route features by the id sent: the feature id, else the request id,
    else the position (the answer keeps the order of the points). A route
    where no point has road data may have success false: still a list."""
    feats = data.get("response") if isinstance(data, dict) else None
    if not isinstance(feats, list):
        err = data.get("error") if isinstance(data, dict) else None
        # Only the code: the description may repeat the points.
        raise RuntimeError(f"Xweather error: {err.get('code') if isinstance(err, dict) else '?'}")
    out = {}
    for k, f in enumerate(feats):
        fid = f.get("id") or ((f.get("properties") or {}).get("request") or {}).get("id")
        out[str(k if fid is None else fid)] = f
    return out


def _ask(
    client: Client,
    path: str,
    cost: int,
    ids: RoadIds,
    pts: list,
    times: list[float],
    now_ms: int,
    known: dict[int, str | None],
    left: int | None,
    reserve: int,
) -> tuple[dict[int, tuple[str | None, dict | None]], int | None, str | None]:
    """Xweather at the points of known (index: forecast id, None: not known,
    NO_DATA: do not ask, #83), one paid point per id (#80). A second call
    asks the points the first one did not answer: the id has changed, or its
    timeline does not reach the point's time. Returns index: (id, period),
    the quota left, and why points are missing: "quota" (the reserve),
    "failed" or None. A failed summary call raises only when there is no
    answer to keep."""
    asked = {i for i, fid in known.items() if fid == NO_DATA}  # answered: no road data
    got: dict[int, tuple[str | None, dict | None]] = {i: (None, None) for i in asked}

    def pick(periods: list, at_s: float) -> dict | None:
        return _nearest(periods, at_s) if path else _passed(periods, at_s, now_ms / 1000)

    def share() -> None:
        for i, fid in known.items():
            if i not in got and fid is not None:
                at_s = max(times[i], now_ms) / 1000  # no forecast for the past
                periods = ids.timeline(path, fid, at_s, now_ms)
                if _nearest(periods, at_s, SHARE_S):
                    got[i] = (fid, pick(periods, times[i] / 1000))

    share()
    # The first point of an id asks for all: its timeline starts at its own time.
    first: dict[str, int] = {}
    for i in sorted(known, key=lambda i: times[i]):
        if i not in got and known[i] is not None:
            first.setdefault(known[i], i)
    ask = [i for i in known if i not in got and (known[i] is None or first[known[i]] == i)]
    while ask:  # a point is asked at most once, so this ends (mostly after 1 or 2 calls)
        body = _road_body([pts[i] for i in ask], [times[i] for i in ask], now_ms)
        try:
            left, data = client.xweather(path, body, cost, now_ms, reserve)
            if data is None:
                return got, left, "quota"
            answers, seen = _by_id(data), []
        except RuntimeError as e:  # Client.get raises only this, without keys
            if not got and not path:
                raise
            print(f"ev-journal: road check call failed: {e}", file=sys.stderr)
            return got, left, "failed"
        for k, i in enumerate(ask):
            feature = answers.get(str(k), {})
            fid, periods = _forecast(feature)
            got[i] = (fid, pick(periods, times[i] / 1000))
            if fid is not None:
                start_s = now_ms / 1000 + _from(times[i], now_ms) * 60
                ids.keep(path, fid, start_s, periods, now_ms)
            asked.add(i)
            if not feature or _skipped(feature):
                continue
            seen.append((pts[i][1], pts[i][2], NO_DATA if _no_data(feature) else fid))
            if known[i] not in (None, fid):  # changed: ask all it stood for
                known = {j: None if v == known[i] else v for j, v in known.items()}
        if not path:  # only the summary tells which id a place has
            ids.learn(seen, now_ms)
        got = {i: got[i] for i in asked}  # share again, from the newest timelines
        share()
        ask = [i for i in known if i not in got]
    return got, left, None


def estimate(hourly: dict, at_s: float, rules: Rules) -> tuple[str | None, list[str]]:
    """Level and what (ice, fog) from Open-Meteo hourly data at at_s. The
    level is None when the data does not reach at_s, or when a missing value
    could hide ice or fog (#112)."""
    times = hourly.get("time") or []
    i = max((k for k, t in enumerate(times) if t <= at_s), default=None)
    if i is None or at_s - times[i] >= HOUR_S:
        return None, []

    def val(name, k):
        vals = hourly.get(name) or []
        return vals[k] if k < len(vals) else None

    # Open-Meteo: temperatures and visibility are values at the stamp;
    # precipitation (rain, showers, snow) is the sum of the hour before it (#110).
    # So between two stamps both count, with the worse value of each kind (#122).
    last = i + 1 if at_s > times[i] else i
    around = range(i, last + 1)
    airs = [val("temperature_2m", k) for k in around]
    dews = [val("dew_point_2m", k) for k in around]
    fogs = [val("visibility", k) for k in around]
    air = min((a for a in airs if a is not None), default=None)
    vis = min((v for v in fogs if v is not None), default=None)
    gaps = [a - d for a, d in zip(airs, dews, strict=True) if a is not None and d is not None]
    rain = [val("precipitation", k) for k in range(max(0, i - rules.precip_hours + 1), last + 1)]
    wet = sum(r for r in rain if r) > 0
    level, what = 0, []
    if air is not None:
        if air <= rules.ice_red_c and wet:
            level, what = 2, ["ice"]
        elif air <= rules.ice_yellow_c and (wet or (gaps and min(gaps) <= rules.dew_gap_c)):
            level, what = 1, ["ice"]
    if vis is not None and vis < rules.fog_yellow_m:
        level = max(level, 2 if vis < rules.fog_red_m else 1)
        what.append("fog")
    if level == 0 and (
        None in airs or None in fogs or (air <= rules.ice_yellow_c and None in dews + rain)
    ):
        return None, []
    return LEVELS[level], what


def _meteo(client: Client, pts: list, rules: Rules) -> list[dict]:
    out = []
    for b in range(0, len(pts), METEO_BATCH):
        part = pts[b : b + METEO_BATCH]
        q = urllib.parse.urlencode(
            {
                "latitude": ",".join(f"{p[1]:.4f}" for p in part),
                "longitude": ",".join(f"{p[2]:.4f}" for p in part),
                "hourly": "temperature_2m,dew_point_2m,precipitation,visibility",
                "past_days": 1,
                "forecast_days": 2,
                "timeformat": "unixtime",
                "timezone": "GMT",
            }
        )
        _h, data = client.get(f"{OPEN_METEO}?{q}", None, "open-meteo", len(part), 0)
        out += data if isinstance(data, list) else [data]
    return out


def night_temp(fetch, lat: float, lon: float, zone: tuple) -> float | None:
    """The mean Open-Meteo forecast temperature_2m (°C) of the hours in the
    night zone (start, end) at a place; None when no hour is in it (#36).
    fetch is urllib_fetch or a test stand-in."""
    q = urllib.parse.urlencode(
        {
            "latitude": f"{lat:.2f}",  # about 1 km: enough for a temperature
            "longitude": f"{lon:.2f}",
            "hourly": "temperature_2m",
            "past_days": 1,  # after midnight the zone started yesterday
            "forecast_days": 2,
            "timeformat": "unixtime",
            "timezone": "GMT",
        }
    )
    _h, data = fetch(f"{OPEN_METEO}?{q}")
    h = data.get("hourly") or {}
    z0, z1 = (z.timestamp() for z in zone)
    ts = [
        v
        for t, v in zip(h.get("time") or [], h.get("temperature_2m") or [], strict=False)
        if v is not None and z0 <= t < z1
    ]
    return sum(ts) / len(ts) if ts else None


def assess(
    pts: list,
    times: list[float],
    now_ms: int,
    client: Client,
    reserve: int = 1000,
    quota_left: int | None = None,
    rules: Rules = DEFAULT_RULES,
    ids: RoadIds | None = None,
) -> dict:
    """Road weather at points (km, lat, lon) at times (ms): Xweather summary
    first, detail only where not GREEN, the Open-Meteo estimate where there
    is no road data. ids knows which points share a forecast. Below reserve
    only the summary is asked. Returns per point the
    level index (None: unknown), what and source, with quota_left and
    skipped."""
    with client.quota.lock:
        reading = client.quota.current(client.quota.active, now_ms)
        if quota_left is not None:
            reading.left = quota_left
        quota_left = reading.left
    n = len(pts)
    out = {
        "levels": [None] * n,
        "what": [[] for _ in range(n)],
        "source": ["none"] * n,
        "quota_left": quota_left,
        "skipped": None,
    }
    ids = ids or RoadIds()
    known = {i: ids.link(p[1], p[2], now_ms) for i, p in enumerate(pts)}
    road, left, stopped = _ask(client, "", 1, ids, pts, times, now_ms, known, quota_left, 0)
    if stopped and not road:
        out["quota_left"] = left
        out["skipped"] = "quota"
        return out
    skipped = [f"summary: {stopped}"] if stopped else []
    levels: list[int | None] = [None] * n
    for i, (_fid, p) in road.items():
        levels[i] = _level(p)
    what = out["what"]
    bad = {i: road[i][0] for i in range(n) if levels[i]}
    detail, out["quota_left"], stopped = _ask(
        client, "/conditions", DETAIL_COST, ids, pts, times, now_ms, bad, left, reserve
    )
    if stopped:
        skipped.append(f"detail: {stopped}")
    for i, (_fid, p) in detail.items():
        cond = ((p or {}).get("roadSurface") or {}).get("condition")
        if cond:
            what[i] = [cond.lower()]
    source = ["road" if lv is not None else "estimate" for lv in levels]
    none = [i for i, lv in enumerate(levels) if lv is None]
    if none:
        try:
            answers = _meteo(client, [pts[i] for i in none], rules)
            if len(answers) != len(none):
                raise RuntimeError(f"Open-Meteo: {len(answers)} answers for {len(none)} points")
        except Exception as e:  # keep the road data already paid for
            print(f"ev-journal: road check estimate failed: {e!r}", file=sys.stderr)
            skipped.append("estimate")
            for i in none:
                source[i] = "none"
        else:
            for i, hourly in zip(none, answers, strict=True):
                lv, what[i] = estimate(hourly.get("hourly") or {}, times[i] / 1000, rules)
                if lv is None:
                    source[i] = "none"
                else:
                    levels[i] = LEVELS.index(lv)
            if any(levels[i] is None for i in none):
                skipped.append("estimate")
    out["levels"], out["source"] = levels, source
    out["skipped"] = "; ".join(skipped) or None
    return out


def check(
    coords: list,
    start_ms: int,
    now_ms: int,
    client: Client,
    tz,
    kmh: float = 50.0,
    reserve: int = 1000,
    quota_left: int | None = None,
    rules: Rules = DEFAULT_RULES,
    ids: RoadIds | None = None,
) -> dict:
    """Road weather along a usual way (GeoJSON coordinates) for a start at
    start_ms, at kmh. quota_left is the last known Xweather quota; below
    reserve the detail is skipped. Returns the result with the new
    quota_left."""
    pts = points_along(coords)
    times = [start_ms + km / kmh * 3_600_000 for km, _a, _b in pts]
    a = assess(pts, times, now_ms, client, reserve, quota_left, rules, ids)
    levels, source = a["levels"], a["source"]
    out = {
        "checked_at": _iso(now_ms, tz),
        "for": _iso(start_ms, tz),
        "level": None,
        "points": len(pts),
        "road_points": source.count("road"),
        "estimate_points": source.count("estimate"),
        "items": [],
        "skipped": a["skipped"],
        "quota_left": a["quota_left"],
    }
    for i, lv in enumerate(levels):
        if lv:
            out["items"].append(
                {
                    "km": round(pts[i][0], 1),
                    "level": LEVELS[lv],
                    "what": a["what"][i],
                    "at": _iso(times[i], tz),
                    "source": source[i],
                }
            )
    known = [lv for lv in levels if lv is not None]
    # GREEN only when every point is known (#112); a warning always stays.
    if known and (max(known) > 0 or len(known) == len(levels)):
        out["level"] = LEVELS[max(known)]
    return out


def at_points(
    points: list[tuple[float, float, float]],
    now_ms: int,
    client: Client,
    tz,
    reserve: int = 1000,
    quota_left: int | None = None,
    rules: Rules = DEFAULT_RULES,
    ids: RoadIds | None = None,
) -> dict:
    """The road check for points the car sends: (lat, lon, at ms). One
    answer per point, in the order sent (#70)."""
    pts = [(0.0, lat, lon) for lat, lon, _t in points]
    times = [float(t) for _a, _b, t in points]
    a = assess(pts, times, now_ms, client, reserve, quota_left, rules, ids)
    return {
        "points": [
            {
                "level": None if lv is None else LEVELS[lv],
                "what": what,
                "at": _iso(t, tz),
                "source": src,
            }
            for lv, what, t, src in zip(a["levels"], a["what"], times, a["source"], strict=True)
        ],
        "quota_left": a["quota_left"],
        "skipped": a["skipped"],
    }


def _iso(ms: float, tz) -> str:
    return datetime.fromtimestamp(ms / 1000, tz).isoformat(timespec="minutes")


def urllib_fetch(
    url: str, body: list | dict | None = None, headers: dict | None = None, timeout: float = 30
) -> tuple[dict, object]:
    """POST JSON when body is given, else GET. Returns (headers, JSON)."""
    import urllib.request

    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method="GET" if body is None else "POST")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return dict(r.headers.items()), json.loads(r.read())
