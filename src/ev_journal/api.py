"""The HTTP API for the store. See docs/api.md and docs/openapi.json.

Every route needs `Authorization: Bearer <token>`. The token comes from a
file outside the repo (EVJ_API_TOKEN_FILE). Without a token, every request
is refused.
"""

import datetime as dt
import hmac
import json
import sqlite3
import statistics
import sys
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, FastAPI, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator, model_validator
from starlette.datastructures import Headers

from ev_journal import (
    charges,
    consumption,
    forecast,
    heating,
    homecharge,
    plans,
    proxy,
    tyredays,
    tyres,
    upkeep,
    ways,
)
from ev_journal import places as store
from ev_journal.geo import dist_m

Kind = Literal["home", "work", "station", "other"]
SUGGEST_RADIUS_M = 100.0
SUGGEST_MIN_VISITS = 3
PROXY_MAX_POINTS = 500
MAX_DAYS = 400  # the longest range of a daily series that reads raw frames
# What the car token may call (#70): the proxy and the GETs the car reads.
CAR_ROUTES = {
    ("POST", "/proxy/road"),
    ("POST", "/proxy/routes"),
    *(
        ("GET", path)
        for path in (
            "/places",
            "/advice",
            "/journeys",
            "/journeys/days",
            "/journeys/{journey_id}/track",
            "/charges",
            "/upkeep",
            "/tyres",
            "/tyres/daily",
            "/health/daily",
            "/health/fan",
            "/health/capacity",
            "/consumption/speed",
        )
    ),
}


class TokenFirst:
    """Answers 401 to every call without a good token, before the body is
    read. who tells whose token an Authorization header has, or None."""

    def __init__(self, app, who: Callable[[str], str | None]):
        self.app, self.who = app, who

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            who = self.who(Headers(scope=scope).get("authorization", ""))
            if who is None:
                answer = JSONResponse({"detail": "missing or wrong token"}, status_code=401)
                return await answer(scope, receive, send)
            scope.setdefault("state", {})["who"] = who
        await self.app(scope, receive, send)


class Error(BaseModel):
    detail: str


class Score(BaseModel):
    days: int
    covered_pct: float
    normal_error_kwh: float


class Advice(BaseModel):
    """Tomorrow's energy need and how to charge for it (docs/forecast.md)."""

    day: str
    day_type: str  # workday, weekend, holiday or an extra type from the settings
    normal_kwh: float
    bad_kwh: float
    plans: int = Field(0, description="Planned trips in the forecast (#19).")
    plan_kwh: float = Field(0, description="What they add to normal_kwh and bad_kwh.")
    soc_now: float
    target: float
    level: Literal["low", "mid", "high"] | None
    start: str | None
    end: str | None
    departure: str | None
    capped: bool
    preheat_off: bool
    night_temp_c: float | None = None  # forecast mean outside °C of the night zone (#36)
    message: str
    score: dict[str, Score]
    soc_arrival: float | None = None  # only with soc or km_home (#27)
    # A charge that runs now (#61): its level, since when, and the BMS % it
    # reaches if it is not stopped, at the end of the night zone and at departure.
    charging_now: bool = False
    now_level: Literal["low", "mid", "high"] | None = None
    now_since: str | None = None
    reach_zone_end: float | None = None
    reach_departure: float | None = None
    computed_at: str | None = None
    made_at: str  # when the recompute made the forecast, with the last SoC known then (#128)


class PlaceIn(BaseModel):
    name: str = Field(min_length=1)
    aliases: list[str] = []
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    radius_m: float = Field(default=150, gt=0)
    kind: Kind = "other"
    destination: bool = False
    version: int | None = Field(default=None, description="The version the client saw.")


class Place(BaseModel):
    id: str
    name: str
    aliases: list[str]
    lat: float
    lon: float
    radius_m: float
    kind: Kind
    destination: bool
    version: int
    updated_at: int


class RouteIn(BaseModel):
    name: str = Field(min_length=1)
    place_ids: list[str] = Field(min_length=1)
    version: int | None = Field(default=None, description="The version the client saw.")


class Route(BaseModel):
    id: str
    name: str
    place_ids: list[str]
    version: int
    updated_at: int


class Deleted(BaseModel):
    id: str
    version: int
    updated_at: int


class Written(BaseModel):
    id: str
    version: int
    updated_at: int
    stale: bool = Field(description="The client's version was old; its write still won.")


class PlaceList(BaseModel):
    items: list[Place]
    deleted: list[Deleted]
    cursor: int = Field(description="Send as changed_since next time.")


class RouteList(BaseModel):
    items: list[Route]
    deleted: list[Deleted]
    cursor: int = Field(description="Send as changed_since next time.")


class Suggestion(BaseModel):
    lat: float
    lon: float
    visits: int
    typical_hour: int = Field(description="Median local hour of arrival.")


class LabelIn(BaseModel):
    label: Literal["commute", "other"] | None = None
    not_me: bool = False


class Label(BaseModel):
    journey_id: int
    label: Literal["commute", "other"] | None
    not_me: bool
    updated_at: int


class PlanIn(BaseModel):
    day: date = Field(description="Local day of the trip, today or later.")
    route_id: str | None = Field(None, description="A saved route. This or place_id, not both.")
    place_id: str | None = None

    @model_validator(mode="after")
    def _one_target(self):
        if (self.route_id is None) == (self.place_id is None):
            raise ValueError("needs route_id or place_id, not both")
        return self


class Plan(BaseModel):
    id: str
    day: str
    route_id: str | None
    place_id: str | None
    km: float | None = Field(
        description="Estimated road km from home along the places and back home. null when the"
        " route, one of its places or the home place is gone: the plan does not count then."
    )
    created_at: int


class CommandIn(BaseModel):
    client_id: str = Field(min_length=1, description="Unique per command; a repeat is ignored.")
    time: int
    text: str
    action: str
    place_id: str | None = None
    route_id: str | None = None


class Command(BaseModel):
    client_id: str
    time: int
    text: str
    action: str
    place_id: str | None
    route_id: str | None
    received_at: int


class ChargeItem(BaseModel):
    start: int = Field(description="Epoch seconds.")
    end: int = Field(description="Epoch seconds.")
    type: Literal["AC", "DC", "unknown"]
    at_home: bool
    place: str | None = Field(description="The place name, else the station name; null if none.")
    battery_kwh: float | None = Field(description="kWh into the battery.")
    soc_start: float | None = Field(description="BMS %.")
    soc_end: float | None = Field(description="BMS %.")
    cost_eur: float | None = Field(
        description="Money paid, or an estimate: see price_source. A home cost is"
        " without the preheats inside the charge. null when unknown."
    )
    price_source: Literal["receipt", "answer", "estimate", "home_meter"] | None
    peak_kw: float | None = Field(
        description="Highest charge power: at home on the house meter, away as the car"
        " logged it. null when the source has none (the car slept)."
    )
    battery_temp_max_c: float | None = Field(
        description="Highest battery temperature the car logged between start and end, °C."
        " null when it logged none (the car slept)."
    )


class ReceiptIn(BaseModel):
    amount_eur: float = Field(gt=0)
    network_kwh: float = Field(gt=0, description="The kWh the network reports.")
    time: int | None = Field(default=None, description="Time on the receipt, ms.")


class ChargePrice(BaseModel):
    charge_id: int
    price_eur_per_kwh: float | None = Field(description="EUR per battery kWh.")
    price_source: Literal["receipt", "answer", "estimate", "home_meter"] | None
    network_kwh: float | None
    cost_eur: float | None


class EstimateStation(BaseModel):
    id: str
    name: str
    max_power_kw: float | None


class PriceEstimate(BaseModel):
    station: EstimateStation | None = Field(description="The nearest station within 75 m.")
    match: Literal["ok", "unsure", "no station"]
    eur_per_battery_kwh: float | None
    source: Literal["last_receipt", "feed"] | None
    loss_ratio: float = Field(description="Network kWh per battery kWh.")


class HealthDay(BaseModel):
    day: str = Field(description="Local day, YYYY-MM-DD.")
    soh_max: float | None = Field(description="The day's highest SoH, % (bms/2105 soh).")
    isolation_min_kohm: float | None = Field(description="The day's lowest isolation, kΩ.")
    cell_spread_mv: float | None = Field(
        description="Median cell spread (max − min cell voltage), mV, over frames"
        " with |hv_a| below 5 A."
    )
    cell_spread_mv_max: float | None = Field(description="The day's highest cell spread, mV.")
    module_temp_spread_c_max: float | None = Field(
        description="The day's highest module temperature spread, °C."
    )
    soc_gap_pct: float | None = Field(
        description="Median of the % on the car's display − the BMS %, over the day's pairs of"
        " readings at most 10 s apart. It grows with the charge level: compare days by the"
        " high and low values."
    )
    soc_gap_pct_high: float | None = Field(description="The same, over pairs at 70 BMS % or more.")
    soc_gap_pct_low: float | None = Field(description="The same, over pairs at 40 BMS % or less.")
    weakest_cell: int | None = Field(
        description="The cell (1–96) that had the lowest voltage most often, at low current."
        " Null when no cell stands out."
    )
    weakest_cell_share: float | None = Field(
        description="In which share of the day's full cell sets it was the lowest, 0..1."
    )
    aux_12v_rest: float | None = Field(
        description="Always null because resting 12 V voltage is unavailable."
    )
    aux_12v_night_drop: float | None = Field(
        description="Resting 12 V in the evening − the next morning, V. Always null because"
        " resting 12 V voltage is unavailable."
    )


class FanRow(BaseModel):
    month: str = Field(description="YYYY-MM.")
    step: int = Field(description="fan_status, 1–9.")
    count: int = Field(description="Frames at this step in the month.")
    fan_feedback_median: float


class CapacityMonth(BaseModel):
    """An estimate, not a measurement: see docs/design.md."""

    month: str = Field(description="YYYY-MM.")
    capacity_kwh: float | None = Field(
        description="Estimate: battery kWh per BMS % × 100, the median of the month's home"
        " charges that count. Null under 3 of them."
    )
    count: int = Field(
        description="Home charges of the month with a gain of 20 BMS % or more and a reading of"
        " the house charger meter."
    )


class SpeedBand(BaseModel):
    speed_from_kph: int
    speed_to_kph: int = Field(description="Not included: the next band begins here.")
    km: float = Field(description="Km at a steady speed in this band.")
    kwh_per_100km: float | None = Field(
        description="Battery kWh per 100 km, with heating and all else the battery feeds."
        " Null under 5 km."
    )


class HeatingGroup(BaseModel):
    band_c: list[int] = Field(
        description="Outside temperature band at the journey start, [low, high) °C."
    )
    preheat: bool = Field(description="Journeys with a preheat on the plug before them.")
    count: int
    preheat_kwh: float | None = Field(
        None, description="Mean preheat wall kWh. Null under 3 journeys."
    )
    battery_kwh: float | None = Field(
        None, description="Mean journey battery kWh. Null under 3 journeys."
    )
    eur: float | None = Field(
        None, description="Mean € of preheat + journey. Null under 3 journeys or no price."
    )
    kwh_per_100km: float | None = Field(
        None, description="Journey battery kWh per 100 km. Null under 3 journeys."
    )
    heat_kwh_est: float | None = Field(
        None,
        description="Mean estimated battery kWh of the cabin heater while driving, over the"
        " journeys that have an estimate. Null under 3 journeys or when none has one.",
    )


class UsualWay(BaseModel):
    from_: str = Field(alias="from", description="Place id where the way starts.")
    to: str = Field(description="Place id where the way ends.")
    found: bool = Field(description="false: no way has enough journeys; line is null.")
    journeys: int = Field(description="Journeys from `from` to `to` with a GPS track.")
    support: int = Field(description="Journeys that took the most driven way.")
    share: float = Field(description="support / journeys, 0..1.")
    first: str | None = Field(description="Local date of the first journey of the way.")
    last: str | None = Field(description="Local date of the last journey of the way.")
    line: dict | None = Field(
        description="GeoJSON LineString, [lon, lat] pairs, simplified to about 20 m."
    )


class NextTrip(BaseModel):
    found: bool = Field(
        description="false: no likely trip in the next 7 days, or the car's place is not known; "
        "all else null."
    )
    from_: str | None = Field(alias="from", description="Place id: where the car is now.")
    to: str | None = Field(description="Place id.")
    day: str | None = Field(description="Local date of the trip.")
    day_type: str | None = Field(description="workday, weekend, holiday or a named range.")
    start: str | None = Field(description="Window start: 25th percentile of past departures.")
    end: str | None = Field(description="Window end: 75th percentile of past departures.")
    sure: float | None = Field(description="Share of the pool days with this trip, 0..1.")
    pool_days: int = Field(description="Past days of the same calendar rhythm.")
    way: UsualWay | None = Field(description="The usual way of the trip, if found.")


class RoadItem(BaseModel):
    km: float = Field(description="Km from the start of the usual way.")
    level: str = Field(description="YELLOW or RED.")
    what: list[str] = Field(
        description="Road data: the surface (ice, snow, slush, wet, ...); estimate: ice, fog."
    )
    at: str = Field(description="When the car would pass, local time.")
    source: str = Field(description="road (Xweather road data) or estimate (Open-Meteo).")


class RoadCheck(BaseModel):
    trip: dict = Field(description="from, to (place ids), start and end of the trip window.")
    checked_at: str = Field(description="Local time of the check.")
    for_: str = Field(alias="for", description="The trip start the check is for.")
    level: str | None = Field(
        description="Worst level: GREEN, YELLOW or RED. Null: skipped, no point known, or "
        "no warning but not every point known."
    )
    points: int = Field(description="Points along the way, 1 km apart.")
    road_points: int = Field(description="Points with Xweather road data.")
    estimate_points: int = Field(description="Points with the Open-Meteo estimate.")
    items: list[RoadItem] = Field(description="The points that are not GREEN, by km.")
    skipped: str | None = Field(
        description="quota: no check, no key can pay for the summary; summary: quota: "
        "some points were not asked and have the estimate; detail: quota: "
        "the surface details were not asked; summary: failed, detail: failed: "
        "the same, because the call failed; estimate: the Open-Meteo call failed "
        "or does not cover the time of a point, or a value is missing; points without road data "
        "and without an estimate are not known. Several reasons are joined by '; '."
    )
    quota_left: int | None = Field(description="Xweather accesses left this period.")


class RoadPointIn(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    at: datetime = Field(description="When the car expects to pass, with a time zone.")

    @field_validator("at")
    @classmethod
    def _aware(cls, v: datetime) -> datetime:
        if v.tzinfo is None:
            raise ValueError("needs a time zone")
        return v


class RoadIn(BaseModel):
    points: list[RoadPointIn] = Field(min_length=1, max_length=PROXY_MAX_POINTS)


class RoadPoint(BaseModel):
    level: str | None = Field(description="GREEN, YELLOW or RED. Null: not known.")
    what: list[str] = Field(
        description="Road data: the surface (ice, snow, slush, wet, ...); estimate: ice, fog."
    )
    at: str = Field(description="The time of the point, local time.")
    source: str = Field(
        description="road (Xweather road data), estimate (Open-Meteo) or none (not known)."
    )


class RoadAnswer(BaseModel):
    points: list[RoadPoint] = Field(description="One per point sent, in the same order.")
    quota_left: int | None = Field(description="Xweather accesses left this period.")
    skipped: str | None = Field(description="As in GET /road-check.")


class LatLon(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)


class RoutesIn(BaseModel):
    origin: LatLon
    destination: LatLon
    departure: datetime | None = Field(
        None, description="With a time zone. Null or in the past: now."
    )

    @field_validator("departure")
    @classmethod
    def _aware(cls, v: datetime | None) -> datetime | None:
        if v is not None and v.tzinfo is None:
            raise ValueError("needs a time zone")
        return v


class RoutesAnswer(BaseModel):
    duration_s: int | None = Field(description="Driving time with traffic, s. Null: no route.")
    distance_m: int | None = Field(description="Distance, m. Null: no route.")
    polyline: str | None = Field(description="Encoded route polyline. Null if Google omits it.")


class TrackPoint(BaseModel):
    t: int = Field(description="Time of the GPS fix, ms.")
    lat: float
    lon: float
    kwh_per_100km: float | None = Field(
        description="Battery kWh per 100 km of the part since the point before."
        " null for the first point and where the energy counters have a gap."
    )


class JourneyItem(BaseModel):
    """One journey, the same fields as the items of the MQTT `journeys`."""

    id: int = Field(description="The journey id (its start, ms).")
    start: str
    end: str
    from_: str | None = Field(alias="from")
    to: str | None
    from_place_id: str | None = Field(description="Id of the start place; null if none.")
    to_place_id: str | None = Field(description="Id of the end place; null if none.")
    label: str | None
    not_me: bool
    km: float
    kwh_used: float | None = Field(description="null when a part of an old journey has none.")
    drive_min: int | None = Field(description="null when none of the driving was logged.")
    waiting_min: int | None = Field(description="null for an old journey: not known.")
    charge_min: int | None = Field(description="null for an old journey: not known.")
    charges: int | None = Field(description="null for an old journey: not known.")
    kwh_charged: float | None = Field(description="null for an old journey: not known.")
    cost_eur: float | None
    outside_temp_c: float | None = Field(
        description="Median outside temperature while driving, °C. null when none was logged."
    )
    heat_min: float | None = Field(
        description="Minutes the cabin heater was on while driving. null when the car sent too"
        " few air temperatures."
    )
    heat_kwh_est: float | None = Field(
        description="An estimate of the cabin heater's battery kWh while driving: the car gives"
        " no heater power. null when heat_quality is none."
    )
    heat_eur_est: float | None = Field(
        description="heat_kwh_est × the pool price. null without heat_kwh_est, or when a trip"
        " with the heater on has no price."
    )
    heat_quality: Literal["ok", "rough", "none"] = Field(
        description="rough: the heater power is from another outside temperature band."
        " none: no estimate."
    )
    source: Literal["live", "ovms"] = Field(description="ovms: from the old OVMS exports.")
    unlogged_km: float = Field(description="Part of km that was driven in a gap of the old log.")


class JourneyDay(BaseModel):
    """The journeys that start on one local day, summed."""

    day: str = Field(description="YYYY-MM-DD in the configured local time zone.")
    count: int
    km: float
    kwh_used: float | None = Field(description="null when no journey of the day has it.")
    kwh_charged: float | None = Field(description="null when no journey of the day has it.")
    cost_eur: float | None = Field(description="null when no journey of the day has a price.")


class JourneyFilter(BaseModel):
    """Filters of GET /journeys and GET /journeys/days. All apply together."""

    from_: int | None = Field(
        None, alias="from", description="Only journeys that start at or after this, ms."
    )
    to: int | None = Field(None, description="Only journeys that start at or before this, ms.")
    with_charge: bool | None = Field(
        None,
        description="true: only journeys with a charge; false: only without."
        " Old OVMS journeys match neither: their charges are not known.",
    )
    min_km: float | None = Field(None, description="Only journeys with at least this many km.")
    place: str | None = Field(None, description="Only journeys that start or end at this place id.")

    def keep(self, j: dict) -> bool:
        return (
            (self.from_ is None or j["id"] >= self.from_)
            and (self.to is None or j["id"] <= self.to)
            and (
                self.with_charge is None
                or (j["charges"] is not None and (j["charges"] > 0) == self.with_charge)
            )
            and (self.min_km is None or j["km"] >= self.min_km)
            and (self.place is None or self.place in (j["from_place_id"], j["to_place_id"]))
        )


class Question(BaseModel):
    id: int = Field(description="The charge id (its start, ms).")
    date: str = Field(description="Local date of the charge.")
    station_name: str | None
    battery_kwh: float | None
    opened_at: int


class AnswerIn(BaseModel):
    text: str = Field(description='The amount in EUR and the network kWh, e.g. "5.00 12.5".')


class UpkeepIn(BaseModel):
    name: str = Field(min_length=1)
    kind: Literal["paper", "service"]
    due_date: date | None = Field(default=None, description="A paper: the day it runs out.")
    every_months: int | None = Field(default=None, gt=0)
    every_km: float | None = Field(default=None, gt=0)
    last_date: date | None = None
    last_km: float | None = Field(default=None, ge=0)
    remind_days: list[int] = Field(default=[30, 7], description="The first one sets `soon`.")
    remind_km: float = Field(default=1000, ge=0)
    note: str | None = None
    version: int | None = Field(default=None, description="The version the client saw.")


class UpkeepItem(BaseModel):
    id: str
    name: str
    kind: Literal["paper", "service"]
    due_date: str | None
    every_months: int | None
    every_km: float | None
    last_date: str | None
    last_km: float | None
    remind_days: list[int]
    remind_km: float
    note: str | None
    version: int
    updated_at: int
    next_date: str | None = Field(description="due_date for a paper; last_date + every_months.")
    next_km: float | None = Field(description="last_km + every_km.")
    days_left: int | None
    km_left: float | None = Field(description="null without an odometer reading.")
    status: Literal["overdue", "soon", "ok"]


class UpkeepList(BaseModel):
    km_now: float | None = Field(description="The last odometer reading; null if none yet.")
    km_now_time: int | None = Field(description="Time of that reading, ms.")
    items: list[UpkeepItem] = Field(description="The most urgent first.")


class UpkeepDoneIn(BaseModel):
    date: dt.date | None = Field(default=None, description="Default: today.")
    km: float | None = Field(default=None, ge=0, description="Default: the last odometer reading.")
    due_date: dt.date | None = Field(default=None, description="A paper: the new end day. Needed.")
    note: str | None = None


class UpkeepLog(BaseModel):
    id: int
    item_id: str
    date: str
    km: float | None
    note: str | None
    due_date: str | None
    created_at: int


class TyreSetIn(BaseModel):
    name: str = Field(min_length=1)
    season: Literal["winter", "summer", "all"]
    size: str | None = None
    dot: str | None = Field(default=None, description='The DOT date code WWYY, e.g. "0721".')
    retired: bool = False
    note: str | None = None
    version: int | None = Field(default=None, description="The version the client saw.")

    @field_validator("dot")
    @classmethod
    def _dot(cls, v: str | None) -> str | None:
        if v:
            tyres.dot_date(v)  # ValueError: 422
        return v or None


class TyreSet(BaseModel):
    id: str
    name: str
    season: Literal["winter", "summer", "all"]
    size: str | None
    dot: str | None
    retired: bool
    note: str | None
    version: int
    updated_at: int
    km: float = Field(description="Sum of the odometer change over each time it was on.")
    age_years: float | None = Field(description="From the DOT code; null without one.")
    age_warning: bool = Field(description="Older than EVJ_TYRE_MAX_AGE_YEARS.")
    fitted_since: str | None = Field(description="The swap day, for the set on now.")


class Tyres(BaseModel):
    km_now: float | None = Field(description="The last odometer reading; null if none yet.")
    fitted: TyreSet | None = Field(description="The set put on by the last swap.")
    hint: Literal["winter", "summer"] | None = Field(description="Time to swap to this season.")
    age_warning: list[str] = Field(description="Names of sets, not retired, that are too old.")
    sets: list[TyreSet] = Field(description="By name.")


class TyreSwapIn(BaseModel):
    set_id: str
    date: dt.date | None = Field(default=None, description="Default: today.")
    km: float | None = Field(default=None, ge=0, description="Default: the last odometer reading.")


class TyreSwap(BaseModel):
    id: int
    date: str
    km: float
    set_id: str
    created_at: int


class TyreWheel(BaseModel):
    """One wheel on one day. A value is null when the car gave no valid one."""

    cold_bar: float | None = Field(
        description="The first new pressure after a park of 6 h or more, bar."
    )
    temp_c_max: float | None = Field(description="The highest tyre temperature in a drive, °C.")
    bar_max: float | None = Field(description="The highest pressure in a drive, bar.")
    warmer_c: float | None = Field(
        description="Median of this tyre's temperature − the median of the other three, while"
        " driving, °C. A wheel that is warmer on most days can be a dragging brake."
    )


class TyreDay(BaseModel):
    day: str = Field(description="Local day, YYYY-MM-DD.")
    set_id: str | None = Field(description="The tyre set on at the end of the day; see /tyres.")
    swap: bool = Field(
        description="A set swap on this day: all values are null, and the values after it are"
        " not comparable with the ones before."
    )
    fl: TyreWheel = Field(description="Front left.")
    fr: TyreWheel = Field(description="Front right.")
    rl: TyreWheel = Field(description="Rear left.")
    rr: TyreWheel = Field(description="Rear right.")


def _place(r: sqlite3.Row) -> Place:
    return Place(
        id=r["id"],
        name=r["name"],
        aliases=json.loads(r["aliases"]),
        lat=r["lat"],
        lon=r["lon"],
        radius_m=r["radius_m"],
        kind=r["kind"],
        destination=bool(r["destination"]),
        version=r["version"],
        updated_at=r["updated_at"],
    )


def _route(r: sqlite3.Row) -> Route:
    return Route(
        id=r["id"],
        name=r["name"],
        place_ids=json.loads(r["place_ids"]),
        version=r["version"],
        updated_at=r["updated_at"],
    )


def suggestions(
    stops: list[tuple[int, float, float]], known: list[store.Place], tz: ZoneInfo
) -> list[Suggestion]:
    """Frequent stops outside every place. stops are (t, lat, lon) of journey ends."""
    free = [s for s in stops if store.place_at(known, (s[1], s[2])) is None]
    near = [
        {j for j, b in enumerate(free) if dist_m(a[1], a[2], b[1], b[2]) <= SUGGEST_RADIUS_M}
        for a in free
    ]
    left = set(range(len(free)))
    out = []
    while left:
        # The stop with the most free neighbours starts the next group.
        centre = max(sorted(left), key=lambda i: len(near[i] & left))
        group = near[centre] & left
        if len(group) < SUGGEST_MIN_VISITS:
            break
        left -= group
        pts = [free[i] for i in sorted(group)]
        hours = [datetime.fromtimestamp(s[0] / 1000, tz).hour for s in pts]
        out.append(
            Suggestion(
                lat=statistics.fmean(s[1] for s in pts),
                lon=statistics.fmean(s[2] for s in pts),
                visits=len(pts),
                typical_hour=int(statistics.median_low(hours)),
            )
        )
    return out


class Fail(Exception):
    """An error answer: {"detail": "..."}."""

    def __init__(self, status: int, detail: str, headers: dict | None = None):
        self.status, self.detail, self.headers = status, detail, headers


@contextmanager
def write_tx(conn: sqlite3.Connection, mode: str = "IMMEDIATE"):
    """One transaction. IMMEDIATE locks the file for writing, so reads and
    writes inside it see no other writer. DEFERRED is a stable view for reads."""
    conn.execute(f"BEGIN {mode}")
    try:
        yield
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def create_app(
    db_path: Path,
    token: str | None,
    tz: ZoneInfo,
    stops: Callable[[], list[tuple[int, float, float]]] = list,
    journeys: Callable[[], list[tuple[int, int]]] = list,
    advice: Callable[[], dict | None] = lambda: None,
    advice_ctx: Callable[[], dict | None] = lambda: None,
    track: Callable[[int], list[dict] | None] = lambda _id: None,
    journey_list: Callable[[], list[dict]] = list,
    places_changed: Callable[[], None] = lambda: None,
    km_now: Callable[[], tuple[int, float] | None] = lambda: None,
    temps: Callable[[], list[float]] = list,
    tyre_rules: tyres.Rules | None = None,
    health_daily: Callable[[date, date], list[dict]] = lambda _a, _b: [],
    health_fan: Callable[[int], list[dict]] = lambda _n: [],
    heating_rows: Callable[[], list[dict]] = list,
    way_rows: Callable[[], list[dict]] = list,
    rhythm: Callable[[], dict | None] = lambda: None,
    road_check: Callable[[], dict | None] = lambda: None,
    *,
    car_token: str | None = None,
    road_proxy: Callable[[list[tuple[float, float, float]]], dict] | None = None,
    routes_proxy: Callable[[tuple, tuple, int | None], dict] | None = None,
    limit: proxy.RateLimit | None = None,
    tyre_days: Callable[[date, date], dict[str, dict]] = lambda _a, _b: {},
    speed_days: Callable[[date, date], dict[str, dict]] = lambda _a, _b: {},
    home_charges: Callable[[], list[homecharge.HomeCharge]] = list,
    advice_max_age_s: float = 3600,
) -> FastAPI:
    """stops gives the (t, lat, lon) of journey ends from the last recompute,
    journeys the (start, end) of each journey, advice the last advice,
    advice_ctx what is needed to make it again on request and track the
    points of a journey (None for an unknown journey) and journey_list the
    journeys of the last recompute as in the MQTT summary, oldest first.
    places_changed runs after a place is created, changed or deleted.
    km_now gives the last odometer reading (t, km), or None. temps gives one
    mean outside temperature per day with a reading, oldest first.
    health_daily and health_fan give the health series (#49). heating_rows
    gives the commute journeys of the last recompute (heating.journey_rows).
    way_rows gives the journeys with their place ids and fixes (ways.usual_way),
    rhythm the calendar rhythm of the last forecast (ways.next_trip).
    road_check gives the last road check (roadcheck.check), or None.
    car_token may call only CAR_ROUTES. road_proxy answers POST /proxy/road
    for (lat, lon, at ms) points and routes_proxy POST /proxy/routes for
    (origin, destination, departure ms); None: no key, 503. limit counts
    the proxy calls per token (#70). tyre_days gives the tyre readings per
    day (tyredays.summarize, #101). home_charges gives the home charges of
    the last recompute, for the capacity (#100). speed_days gives the steady
    km and kWh per day and speed band (consumption.summarize, #97).
    advice_max_age_s: an older advice is not served without soc (#128)."""
    tyre_rules = tyre_rules or tyres.Rules()

    def db():
        # FastAPI may close it in another pool thread than the one that opened it (#79).
        # Safe: one request uses the connection at a time.
        conn = sqlite3.connect(db_path, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def same(got: str, want: str | None) -> bool:
        return bool(want) and hmac.compare_digest(got.encode(), want.encode())

    def who(header: str) -> str | None:
        scheme, _, got = header.partition(" ")
        got = got.strip() if scheme.lower() == "bearer" else ""
        if same(got, token):
            return "full"
        return "car" if same(got, car_token) else None

    def allowed(request: Request):
        """What the car token may call; TokenFirst has checked the token."""
        if request.state.who == "full":
            return
        route = request.scope.get("route")
        if (request.method, getattr(route, "path", None)) not in CAR_ROUTES:
            raise Fail(403, "the car token may not call this")

    def rate(request: Request):
        if limit is None:
            return
        wait = limit.take(request.state.who, time.time())
        if wait is not None:
            raise Fail(429, "too many calls", {"Retry-After": str(wait)})

    def outside(call):
        """Run an outside call; its error is logged (no key, no coordinates
        in it) and answered as 502."""
        try:
            return call()
        except Exception as e:
            print(f"ev-journal: proxy call failed: {e}", file=sys.stderr)
            raise Fail(502, "the outside call failed") from None

    # No pages of the API itself: docs/openapi.json is in the repo.
    app = FastAPI(title="ev-journal", version="1", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TokenFirst, who=who)

    @app.exception_handler(Fail)
    def on_fail(_request, e: Fail):
        return JSONResponse({"detail": e.detail}, status_code=e.status, headers=e.headers)

    @app.exception_handler(RequestValidationError)
    def on_invalid(_request, e: RequestValidationError):
        msgs = [f"{'.'.join(str(x) for x in err['loc'])}: {err['msg']}" for err in e.errors()]
        return JSONResponse({"detail": "; ".join(msgs)}, status_code=422)

    r = APIRouter(
        dependencies=[Depends(allowed)],
        responses={
            401: {"model": Error},
            403: {"model": Error},
            # With its own text: Python 3.13 renamed this status (#91).
            422: {"model": Error, "description": "Unprocessable Entity"},
        },
    )
    nf = {404: {"model": Error}}

    # Places and routes share the same sync rules.
    def list_rows(conn, table, conv, changed_since):
        with write_tx(conn, "DEFERRED"):  # one view for the rows and the cursor
            cursor = conn.execute(f"SELECT COALESCE(MAX(seq), 0) FROM {table}").fetchone()[0]
            if changed_since is None:
                rows = list(conn.execute(f"SELECT * FROM {table} WHERE deleted = 0 ORDER BY id"))
            else:
                rows = list(
                    conn.execute(
                        f"SELECT * FROM {table} WHERE seq > ? ORDER BY seq", (changed_since,)
                    )
                )
        items = [conv(x) for x in rows if not x["deleted"]]
        gone = [
            Deleted(id=x["id"], version=x["version"], updated_at=x["updated_at"])
            for x in rows
            if x["deleted"]
        ]
        return items, gone, cursor

    def get_row(conn, table, id_):
        row = conn.execute(f"SELECT * FROM {table} WHERE id = ? AND deleted = 0", (id_,))
        row = row.fetchone()
        if row is None:
            raise Fail(404, "not found")
        return row

    def next_seq(conn, table) -> int:
        return conn.execute(f"SELECT COALESCE(MAX(seq), 0) + 1 FROM {table}").fetchone()[0]

    def save(conn, table, id_, cols, seen: int | None, create: bool) -> Written:
        with write_tx(conn):
            old = conn.execute(f"SELECT version, deleted FROM {table} WHERE id = ?", (id_,))
            old = old.fetchone()
            if (old is None or old["deleted"]) and not create:
                raise Fail(404, "not found")
            if callable(cols):
                cols = cols()
            version = (old["version"] if old else 0) + 1
            stale = old is not None and seen is not None and seen < old["version"]
            t = store.now_ms()
            cols = {
                **cols,
                "id": id_,
                "version": version,
                "updated_at": t,
                "deleted": 0,
                "seq": next_seq(conn, table),
            }
            names = ", ".join(cols)
            marks = ", ".join("?" for _ in cols)
            conn.execute(
                f"INSERT OR REPLACE INTO {table} ({names}) VALUES ({marks})", list(cols.values())
            )
        return Written(id=id_, version=version, updated_at=t, stale=stale)

    def remove(conn, table, id_, seen: int | None, check=None) -> Written:
        with write_tx(conn):
            old = get_row(conn, table, id_)
            if check:
                check()
            t = store.now_ms()
            conn.execute(
                f"UPDATE {table} SET deleted = 1, version = ?, updated_at = ?, seq = ?"
                " WHERE id = ?",
                (old["version"] + 1, t, next_seq(conn, table), id_),
            )
        stale = seen is not None and seen < old["version"]
        return Written(id=id_, version=old["version"] + 1, updated_at=t, stale=stale)

    def changed(w: Written) -> Written:
        """Tell about a place change; a failure there does not fail the write."""
        try:
            places_changed()
        except Exception as e:
            print(f"ev-journal: after a place change: {e!r}", file=sys.stderr)
        return w

    def place_cols(p: PlaceIn) -> dict:
        return {
            "name": p.name,
            "aliases": json.dumps(p.aliases),
            "lat": p.lat,
            "lon": p.lon,
            "radius_m": p.radius_m,
            "kind": p.kind,
            "destination": int(p.destination),
        }

    def route_cols(conn, p: RouteIn) -> dict:
        ids = p.place_ids
        marks = ",".join("?" * len(ids))
        known = {
            x["id"]
            for x in conn.execute(
                f"SELECT id FROM places WHERE deleted = 0 AND id IN ({marks})", ids
            )
        }
        if missing := [i for i in ids if i not in known]:
            raise Fail(422, f"unknown place ids: {missing}")
        return {"name": p.name, "place_ids": json.dumps(ids)}

    def not_in_a_route(conn, place_id):
        for x in conn.execute("SELECT id, place_ids FROM routes WHERE deleted = 0"):
            if place_id in json.loads(x["place_ids"]):
                raise Fail(409, f"route {x['id']} uses this place")

    @r.get("/places", response_model=PlaceList)
    def list_places(changed_since: int | None = None, conn=Depends(db)):
        items, gone, cursor = list_rows(conn, "places", _place, changed_since)
        return PlaceList(items=items, deleted=gone, cursor=cursor)

    @r.get("/places/suggestions", response_model=list[Suggestion])
    def place_suggestions(conn=Depends(db)):
        return suggestions(stops(), store.all_places(conn), tz)

    @r.post("/places", response_model=Written, status_code=201)
    def create_place(p: PlaceIn, conn=Depends(db)):
        return changed(save(conn, "places", uuid.uuid4().hex[:12], place_cols(p), None, True))

    @r.get("/places/{place_id}", response_model=Place, responses=nf)
    def get_place(place_id: str, conn=Depends(db)):
        return _place(get_row(conn, "places", place_id))

    @r.put("/places/{place_id}", response_model=Written, responses=nf)
    def put_place(place_id: str, p: PlaceIn, conn=Depends(db)):
        return changed(save(conn, "places", place_id, place_cols(p), p.version, False))

    @r.delete(
        "/places/{place_id}",
        response_model=Written,
        responses={**nf, 409: {"model": Error, "description": "A route uses this place."}},
    )
    def delete_place(place_id: str, version: int | None = None, conn=Depends(db)):
        return changed(
            remove(conn, "places", place_id, version, lambda: not_in_a_route(conn, place_id))
        )

    @r.get("/routes", response_model=RouteList)
    def list_routes(changed_since: int | None = None, conn=Depends(db)):
        items, gone, cursor = list_rows(conn, "routes", _route, changed_since)
        return RouteList(items=items, deleted=gone, cursor=cursor)

    @r.post("/routes", response_model=Written, status_code=201)
    def create_route(p: RouteIn, conn=Depends(db)):
        rid = uuid.uuid4().hex[:12]
        return save(conn, "routes", rid, lambda: route_cols(conn, p), None, True)

    @r.get("/routes/{route_id}", response_model=Route, responses=nf)
    def get_route(route_id: str, conn=Depends(db)):
        return _route(get_row(conn, "routes", route_id))

    @r.put("/routes/{route_id}", response_model=Written, responses=nf)
    def put_route(route_id: str, p: RouteIn, conn=Depends(db)):
        return save(conn, "routes", route_id, lambda: route_cols(conn, p), p.version, False)

    @r.delete("/routes/{route_id}", response_model=Written, responses=nf)
    def delete_route(route_id: str, version: int | None = None, conn=Depends(db)):
        return remove(conn, "routes", route_id, version)

    def plan_view(conn, row) -> Plan:
        km = plans.km(conn, row)
        return Plan(**{**dict(row), "km": None if km is None else round(km, 1)})

    @r.get("/plans", response_model=list[Plan])
    def list_plans(conn=Depends(db)):
        """The planned trips from today on, by day."""
        with write_tx(conn, "DEFERRED"):
            rows = conn.execute(
                "SELECT * FROM plans WHERE day >= ? ORDER BY day, created_at, id",
                (today().isoformat(),),
            ).fetchall()
            return [plan_view(conn, x) for x in rows]

    @r.post(
        "/plans",
        response_model=Plan,
        status_code=201,
        responses={200: {"model": Plan, "description": "A repeat; the plan is there already."}},
    )
    def create_plan(p: PlanIn, response: Response, conn=Depends(db)):
        """Plan a trip to a place or along a saved route on a day. The
        forecast adds its energy while the advice is for that day: from 12:00
        the day before to 12:00 of the day, local time."""
        if p.day < today():
            raise Fail(422, "day: it is over")
        table, target = ("routes", p.route_id) if p.route_id else ("places", p.place_id)
        with write_tx(conn):
            if not conn.execute(
                f"SELECT 1 FROM {table} WHERE id = ? AND deleted = 0", (target,)
            ).fetchone():
                raise Fail(422, f"unknown {table[:-1]} id: {target}")
            key = (p.day.isoformat(), p.route_id, p.place_id)
            same_plan = "SELECT * FROM plans WHERE day = ? AND route_id IS ? AND place_id IS ?"
            row = conn.execute(same_plan, key).fetchone()
            if row is not None:
                response.status_code = 200
            else:
                conn.execute(
                    "INSERT INTO plans VALUES (?, ?, ?, ?, ?)",
                    (uuid.uuid4().hex[:12], *key, store.now_ms()),
                )
                row = conn.execute(same_plan, key).fetchone()
            return plan_view(conn, row)

    @r.delete("/plans/{plan_id}", status_code=204, response_class=Response, responses=nf)
    def delete_plan(plan_id: str, conn=Depends(db)):
        with write_tx(conn):
            if not conn.execute("DELETE FROM plans WHERE id = ?", (plan_id,)).rowcount:
                raise Fail(404, "not found")

    def day_range(first: date, last: date) -> None:
        if last < first or (last - first).days >= MAX_DAYS:
            raise Fail(422, f"need from <= to and at most {MAX_DAYS} days")

    def upkeep_cols(p: UpkeepIn) -> dict:
        return {
            "name": p.name,
            "kind": p.kind,
            "due_date": p.due_date.isoformat() if p.due_date else None,
            "every_months": p.every_months,
            "every_km": p.every_km,
            "last_date": p.last_date.isoformat() if p.last_date else None,
            "last_km": p.last_km,
            "remind_days": json.dumps(p.remind_days),
            "remind_km": p.remind_km,
            "note": p.note,
        }

    def today() -> date:
        return datetime.now(tz).date()

    def odometer() -> tuple[int, float] | None:
        """The last odometer reading; None when it cannot be read."""
        try:
            return km_now()
        except Exception as e:
            print(f"ev-journal: no odometer reading: {e!r}", file=sys.stderr)
            return None

    def odo() -> float | None:
        got = odometer()
        return got[1] if got else None

    def upkeep_item(row) -> UpkeepItem:
        return UpkeepItem(**upkeep.derive(upkeep.row_dict(row), today(), odo()))

    @r.get("/upkeep", response_model=UpkeepList)
    def list_upkeep(conn=Depends(db)):
        """All upkeep items with their status, the most urgent first."""
        got = odometer()
        km = got[1] if got else None
        return UpkeepList(
            km_now=km,
            km_now_time=got[0] if got else None,
            items=upkeep.items(conn, today(), km),
        )

    @r.post("/upkeep", response_model=Written, status_code=201)
    def create_upkeep(p: UpkeepIn, conn=Depends(db)):
        return save(conn, "upkeep_items", uuid.uuid4().hex[:12], upkeep_cols(p), None, True)

    @r.get("/upkeep/{item_id}", response_model=UpkeepItem, responses=nf)
    def get_upkeep(item_id: str, conn=Depends(db)):
        return upkeep_item(get_row(conn, "upkeep_items", item_id))

    @r.put("/upkeep/{item_id}", response_model=Written, responses=nf)
    def put_upkeep(item_id: str, p: UpkeepIn, conn=Depends(db)):
        return save(conn, "upkeep_items", item_id, upkeep_cols(p), p.version, False)

    @r.delete("/upkeep/{item_id}", response_model=Written, responses=nf)
    def delete_upkeep(item_id: str, version: int | None = None, conn=Depends(db)):
        return remove(conn, "upkeep_items", item_id, version)

    @r.post("/upkeep/{item_id}/done", response_model=UpkeepItem, responses=nf)
    def upkeep_done(item_id: str, p: UpkeepDoneIn, conn=Depends(db)):
        """Log that the item was done, and move last_date and last_km (a paper:
        due_date too). date defaults to today, km to the last odometer reading."""
        day = (p.date or today()).isoformat()
        due = p.due_date.isoformat() if p.due_date else None
        km = p.km if p.km is not None else odo()

        def cols() -> dict:
            row = upkeep.row_dict(get_row(conn, "upkeep_items", item_id))
            if row["kind"] == "paper" and not due:
                raise Fail(422, "a paper needs due_date")
            conn.execute(
                "INSERT INTO upkeep_log (item_id, date, km, note, due_date, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (item_id, day, km, p.note, due, store.now_ms()),
            )
            keep = ("id", "version", "updated_at", "deleted", "seq")
            row = {k: v for k, v in row.items() if k not in keep}
            row["remind_days"] = json.dumps(row["remind_days"])
            row["last_date"] = day
            if km is not None:  # without a km, keep the old one and its next_km
                row["last_km"] = km
            if row["kind"] == "paper":
                row["due_date"] = due
            return row

        save(conn, "upkeep_items", item_id, cols, None, False)
        return upkeep_item(get_row(conn, "upkeep_items", item_id))

    @r.get("/upkeep/{item_id}/log", response_model=list[UpkeepLog], responses=nf)
    def upkeep_log(item_id: str, conn=Depends(db)):
        """What was done, newest first."""
        get_row(conn, "upkeep_items", item_id)
        rows = conn.execute(
            "SELECT * FROM upkeep_log WHERE item_id = ? ORDER BY date DESC, id DESC", (item_id,)
        )
        return [UpkeepLog(**dict(x)) for x in rows]

    def tyre_cols(p: TyreSetIn) -> dict:
        cols = p.model_dump(exclude={"version"})
        cols["retired"] = int(p.retired)
        return cols

    def tyre_view(conn) -> dict:
        with write_tx(conn, "DEFERRED"):
            sets, swaps = tyres.load(conn)
        try:
            days = temps()
        except Exception as e:  # no hint, the rest still answers
            print(f"ev-journal: no outside temperature: {e!r}", file=sys.stderr)
            days = []
        return tyres.overview(sets, swaps, today(), odo(), days, tyre_rules)

    @r.get("/tyres", response_model=Tyres)
    def get_tyres(conn=Depends(db)):
        """The set on now, km and age of each set, and the season-swap hint."""
        return tyre_view(conn)

    @r.get("/tyres/daily", response_model=list[TyreDay])
    def get_tyres_daily(
        from_: date = Query(alias="from", description="First local day."),
        to: date = Query(description="Last local day."),
        conn=Depends(db),
    ):
        """Pressure and temperature of each tyre, one row per local day with
        readings, oldest first. At most 400 days. Rules: docs/design.md."""
        day_range(from_, to)
        return tyredays.with_sets(tyre_days(from_, to), tyres.load(conn)[1])

    @r.get("/tyres/sets", response_model=list[TyreSet])
    def list_tyre_sets(conn=Depends(db)):
        return tyre_view(conn)["sets"]

    @r.post("/tyres/sets", response_model=Written, status_code=201)
    def create_tyre_set(p: TyreSetIn, conn=Depends(db)):
        return save(conn, "tyre_sets", uuid.uuid4().hex[:12], tyre_cols(p), None, True)

    @r.put("/tyres/sets/{set_id}", response_model=Written, responses=nf)
    def put_tyre_set(set_id: str, p: TyreSetIn, conn=Depends(db)):
        return save(conn, "tyre_sets", set_id, tyre_cols(p), p.version, False)

    @r.delete(
        "/tyres/sets/{set_id}", response_model=Written, responses={**nf, 409: {"model": Error}}
    )
    def delete_tyre_set(set_id: str, version: int | None = None, conn=Depends(db)):
        """A set with swaps cannot go (409): retire it instead."""

        def no_swaps():
            if conn.execute("SELECT 1 FROM tyre_swaps WHERE set_id = ?", (set_id,)).fetchone():
                raise Fail(409, "the set has swaps; retire it instead")

        return remove(conn, "tyre_sets", set_id, version, no_swaps)

    @r.post("/tyres/swaps", response_model=TyreSwap, status_code=201)
    def create_tyre_swap(p: TyreSwapIn, conn=Depends(db)):
        """Put a set on; the one on before comes off at the same moment."""
        km = p.km if p.km is not None else odo()
        if km is None:
            raise Fail(422, "km: needed, there is no odometer reading")
        day = (p.date or today()).isoformat()
        with write_tx(conn):
            if not conn.execute(
                "SELECT 1 FROM tyre_sets WHERE id = ? AND deleted = 0", (p.set_id,)
            ).fetchone():
                raise Fail(422, "set_id: no such set")
            cur = conn.execute(
                "INSERT INTO tyre_swaps (date, km, set_id, created_at) VALUES (?, ?, ?, ?)",
                (day, km, p.set_id, store.now_ms()),
            )
            row = conn.execute("SELECT * FROM tyre_swaps WHERE id = ?", (cur.lastrowid,))
            return TyreSwap(**dict(row.fetchone()))

    @r.get("/tyres/swaps", response_model=list[TyreSwap])
    def list_tyre_swaps(conn=Depends(db)):
        """The swap log, newest first."""
        rows = conn.execute("SELECT * FROM tyre_swaps ORDER BY date DESC, km DESC, id DESC")
        return [TyreSwap(**dict(x)) for x in rows]

    @r.put(
        "/journeys/{journey_id}/label",
        response_model=Label,
        responses={404: {"model": Error, "description": "No journey holds this time."}},
    )
    def put_label(journey_id: int, p: LabelIn, conn=Depends(db)):
        """Set the label and "not me" of the journey that contains this time.

        The journey id is its start time (ms). A recompute keeps the label.
        """
        if not any(a <= journey_id <= b for a, b in journeys()):
            raise Fail(404, "no journey holds this time (yet)")
        t = store.now_ms()
        with write_tx(conn):
            conn.execute(
                "INSERT OR REPLACE INTO labels VALUES (?, ?, ?, ?)",
                (journey_id, p.label, int(p.not_me), t),
            )
        return Label(journey_id=journey_id, label=p.label, not_me=p.not_me, updated_at=t)

    @r.get("/journeys", response_model=list[JourneyItem])
    def get_journeys(
        f: Annotated[JourneyFilter, Query()],
        before: int | None = Query(None, description="Only journeys that start before this, ms."),
        limit: int = Query(20, ge=1, le=100),
    ):
        """Journeys of the last recompute, newest first, for paging back.

        For the next page, pass the id of the last journey as `before`.
        The filters apply together with `before`.
        """
        items = [j for j in journey_list() if (before is None or j["id"] < before) and f.keep(j)]
        return items[::-1][:limit]

    @r.get("/journeys/days", response_model=list[JourneyDay])
    def get_journey_days(f: Annotated[JourneyFilter, Query()]):
        """One row per local day with journeys, newest first. Same filters as /journeys."""
        days: dict[str, list[dict]] = {}
        for j in journey_list():
            if f.keep(j):
                day = datetime.fromtimestamp(j["id"] / 1000, tz).date().isoformat()
                days.setdefault(day, []).append(j)

        def total(js: list[dict], key: str) -> float | None:
            vals = [j[key] for j in js if j[key] is not None]
            return round(sum(vals), 2) if vals else None

        out = []
        for day in sorted(days, reverse=True):
            js = days[day]
            out.append(
                JourneyDay(
                    day=day,
                    count=len(js),
                    km=round(sum(j["km"] for j in js), 1),
                    kwh_used=total(js, "kwh_used"),
                    kwh_charged=total(js, "kwh_charged"),
                    cost_eur=total(js, "cost_eur"),
                )
            )
        return out

    @r.get("/journeys/{journey_id}/track", response_model=list[TrackPoint], responses=nf)
    def get_track(journey_id: int):
        """The journey's real GPS fixes, one per 50 m like ev_track, for a map.

        The journey id is its start time (ms).
        """
        pts = track(journey_id)
        if pts is None:
            raise Fail(404, "no such journey")
        return pts

    @r.get("/usual-way", response_model=UsualWay, responses=nf)
    def get_usual_way(
        from_: str = Query(alias="from", description="Place id."),
        to: str = Query(description="Place id."),
        min_journeys: int = Query(ways.MIN_JOURNEYS, ge=1),
        min_share: float = Query(ways.MIN_SHARE, ge=0, le=1),
        conn=Depends(db),
    ):
        """The path most often driven from one place to another, learned from
        the journey tracks. found is false when no way has min_journeys
        journeys and min_share of them."""
        for pid in (from_, to):
            row = conn.execute("SELECT 1 FROM places WHERE id = ? AND deleted = 0", (pid,))
            if row.fetchone() is None:
                raise Fail(404, f"no such place: {pid}")
        return ways.usual_way(way_rows(), from_, to, tz, min_journeys, min_share)

    @r.get("/next-trip", response_model=NextTrip)
    def get_next_trip(min_sure: float = Query(ways.MIN_SURE, ge=0, le=1)):
        """The next likely departure from where the car is now, from the
        calendar rhythm the forecast finds, with its usual way. found is
        false when no trip starts on min_sure of the matching past days, or
        when the place where the car is now is not known."""
        return ways.next_trip(way_rows(), rhythm(), tz, store.now_ms(), min_sure)

    @r.get("/road-check", response_model=RoadCheck, responses=nf)
    def get_road_check():
        """The last road check before a likely trip: the worst level along
        the usual way and the points that are not GREEN. 404 before the
        first check."""
        out = road_check()
        if out is None:
            raise Fail(404, "no road check yet")
        return out

    @r.get("/health/daily", response_model=list[HealthDay])
    def get_health_daily(
        from_: date = Query(alias="from", description="First local day."),
        to: date = Query(description="Last local day."),
    ):
        """One row per local day with car data, oldest first. A field is
        null on a day without a valid value. Rules: docs/design.md."""
        if to < from_ or (to - from_).days > 3660:
            raise Fail(422, "need from <= to and at most 10 years")
        return health_daily(from_, to)

    @r.get("/health/fan", response_model=list[FanRow])
    def get_health_fan(months: int = Query(12, ge=1, le=120)):
        """Per month and fan step: frame count and median fan_feedback, over
        the last `months` months with this one, oldest first."""
        return health_fan(months)

    @r.get("/health/capacity", response_model=list[CapacityMonth])
    def get_health_capacity(months: int = Query(24, ge=1, le=120)):
        """An estimate of the battery capacity per month, from the home
        charges, over the last `months` months with this one, oldest first.
        Empty before the first recompute is done."""
        return homecharge.capacity(home_charges(), today(), months)

    @r.get("/consumption/speed", response_model=list[SpeedBand])
    def get_consumption_speed(
        from_: date = Query(alias="from", description="First local day."),
        to: date = Query(description="Last local day."),
    ):
        """kWh/100 km by speed band over the days, slowest band first. Only
        driving at a steady speed counts. At most 400 days. Rules: docs/design.md."""
        day_range(from_, to)
        return consumption.speed_table(speed_days(from_, to))

    @r.get("/heating/compare", response_model=list[HeatingGroup])
    def get_heating_compare(days: int = Query(90, ge=1, le=3660)):
        """Commute journeys of the last `days` days, with and without a
        preheat on the plug, by 5 °C band of the outside temperature at the
        start. A group under 3 journeys has only the count."""
        since = int(time.time() * 1000) - days * 86_400_000
        return heating.compare([j for j in heating_rows() if j["start"] >= since])

    @r.post(
        "/commands",
        response_model=Command,
        status_code=201,
        responses={200: {"model": Command, "description": "A repeat; ignored."}},
    )
    def post_command(c: CommandIn, response: Response, conn=Depends(db)):
        with write_tx(conn):
            cur = conn.execute(
                "INSERT OR IGNORE INTO commands VALUES (?, ?, ?, ?, ?, ?, ?)",
                (c.client_id, c.time, c.text, c.action, c.place_id, c.route_id, store.now_ms()),
            )
            row = conn.execute("SELECT * FROM commands WHERE client_id = ?", (c.client_id,))
            row = row.fetchone()
        if cur.rowcount == 0:
            response.status_code = 200
        return Command(**dict(row))

    def charge_price(conn, cid: int) -> ChargePrice:
        row = conn.execute(
            "SELECT id, price_eur_per_kwh, price_source, network_kwh, cost_eur"
            " FROM charges WHERE id = ?",
            (cid,),
        ).fetchone()
        return ChargePrice(
            charge_id=row[0],
            price_eur_per_kwh=row[1],
            price_source=row[2],
            network_kwh=row[3],
            cost_eur=row[4],
        )

    @r.post("/charges/{charge_id}/receipt", response_model=ChargePrice, responses=nf)
    def post_receipt(charge_id: int, p: ReceiptIn, conn=Depends(db)):
        """A receipt for a charge. It replaces an answer or an estimate."""
        with write_tx(conn):
            if not conn.execute("SELECT 1 FROM charges WHERE id = ?", (charge_id,)).fetchone():
                raise Fail(404, "no such charge")
            conn.execute(
                "INSERT OR REPLACE INTO receipts VALUES (?, ?, ?, ?, ?)",
                (charge_id, p.amount_eur, p.network_kwh, p.time, store.now_ms()),
            )
            charges.price(conn, charge_id)
        return charge_price(conn, charge_id)

    @r.get("/charges", response_model=list[ChargeItem])
    def get_charges(
        # The upper bound refuses a time in ms.
        before: int | None = Query(
            None,
            ge=0,
            le=99_999_999_999,
            description="Only charges that start before this, epoch seconds.",
        ),
        limit: int = Query(20, ge=1, le=100),
        conn=Depends(db),
    ):
        """Charges of the last recompute, home and away, newest first, for paging back.

        For the next page, pass the start of the last charge as `before`.
        """
        return charges.listing(conn, before, limit)

    @r.get("/charges/price-estimate", response_model=PriceEstimate)
    def price_estimate(
        lat: float = Query(ge=-90, le=90),
        lon: float = Query(ge=-180, le=180),
        kind: Literal["dc", "ac"] = Query(),
        conn=Depends(db),
    ):
        """The price per battery kWh for a charge here, for the car app's charge screen."""
        return charges.estimate_at(conn, (lat, lon), kind)

    @r.get("/questions", response_model=list[Question])
    def list_questions(conn=Depends(db)):
        """Open questions: away charges with no receipt and no answer."""
        rows = conn.execute(
            "SELECT q.charge_id, s.name, q.battery_kwh, q.opened_at FROM questions q"
            " JOIN charges c ON c.id = q.charge_id AND c.at_home = 0"
            " LEFT JOIN stations s ON s.id = c.station_id"
            " WHERE q.answered_at IS NULL"
            " AND q.charge_id NOT IN (SELECT charge_id FROM receipts)"
            " ORDER BY q.charge_id"
        )
        return [
            Question(
                id=q[0],
                date=datetime.fromtimestamp(q[0] / 1000, tz).date().isoformat(),
                station_name=q[1],
                battery_kwh=q[2],
                opened_at=q[3],
            )
            for q in rows
        ]

    @r.post("/questions/{question_id}/answer", response_model=ChargePrice, responses=nf)
    def answer(question_id: int, p: AnswerIn, conn=Depends(db)):
        """The owner's answer, plain: "<amount EUR> <network kWh>"."""
        try:
            amount, kwh = charges.parse_answer(p.text)
        except ValueError as e:
            raise Fail(422, str(e)) from e
        with write_tx(conn):
            q = conn.execute("SELECT 1 FROM questions WHERE charge_id = ?", (question_id,))
            if not q.fetchone():
                raise Fail(404, "no such question")
            conn.execute(
                "UPDATE questions SET answered_at = ?, amount_eur = ?, network_kwh = ?"
                " WHERE charge_id = ?",
                (store.now_ms(), amount, kwh, question_id),
            )
            charges.price(conn, question_id)
        return charge_price(conn, question_id)

    px = {429: {"model": Error}, 502: {"model": Error}, 503: {"model": Error}}

    @r.post("/proxy/road", response_model=RoadAnswer, responses=px, dependencies=[Depends(rate)])
    def post_proxy_road(p: RoadIn):
        """The road check at the points the car sends, with the server's
        Xweather key: summary first, detail only where not GREEN, the
        Open-Meteo estimate where there is no road data (#70)."""
        if road_proxy is None:
            raise Fail(503, "no Xweather key")
        pts = [(q.lat, q.lon, q.at.timestamp() * 1000) for q in p.points]
        return outside(lambda: road_proxy(pts))

    @r.post(
        "/proxy/routes", response_model=RoutesAnswer, responses=px, dependencies=[Depends(rate)]
    )
    def post_proxy_routes(p: RoutesIn):
        """Driving time with traffic, distance and encoded polyline from Google Routes,
        with the server's key (#70)."""
        if routes_proxy is None:
            raise Fail(503, "no Google Routes key")
        dep = None if p.departure is None else int(p.departure.timestamp() * 1000)
        if dep is not None and dep < store.now_ms():
            dep = None  # Google refuses a departure in the past
        o, d = (p.origin.lat, p.origin.lon), (p.destination.lat, p.destination.lon)
        return outside(lambda: routes_proxy(o, d, dep))

    @r.get("/advice", response_model=Advice, responses=nf)
    def get_advice(
        soc: float | None = Query(None, ge=0, le=100),
        km_home: float | None = Query(None, ge=0),
    ):
        now = datetime.now(tz)

        def current(a: dict) -> dict:
            """An advice for a morning that is over is no advice (#113)."""
            if a["day"] != forecast.advice_day(now).isoformat():
                raise Fail(404, "no advice for the next morning yet")
            return a

        def fresh(a: dict) -> dict:
            """While the runs fail, the SoC of the last good one gets old (#128)."""
            if forecast.advice_age_s(a, now) > advice_max_age_s:
                raise Fail(404, "the advice is too old: no good recompute since it was made")
            return a

        if soc is not None or km_home is not None:
            ctx = advice_ctx()  # one read: the advice and its inputs match
            if ctx is None:
                raise Fail(404, "no advice yet")
            a = current(ctx["advice"])
            if soc is None:
                fresh(a)
            return forecast.on_request(ctx, soc, km_home, now)
        a = advice()
        if a is None:
            raise Fail(404, "no advice yet")
        return fresh(current(a))

    app.include_router(r)
    return app


def openapi() -> dict:
    return create_app(Path("/nonexistent"), None, ZoneInfo("UTC")).openapi()


if __name__ == "__main__":
    # python -m ev_journal.api > docs/openapi.json
    json.dump(openapi(), sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
